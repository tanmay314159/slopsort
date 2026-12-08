"""Type-specific handlers: turn a sorted reel into something usable.

places / itinerary -> places table, geocoded with OpenStreetMap Nominatim (cached, 1 request/s)
event              -> events table + .ics calendar file (reminders 1 week and 1 day before;
                      a ticket-sale date becomes its own entry); exports/calendar.ics has all events
recipe             -> recipes table
watch              -> watchlist table
info               -> notes table (title, topic, points, resources)
meme               -> 512x512 WebP sticker (WhatsApp format, under 100 KB)

Each handler replaces its rows for the reel, so re-running is safe.
"""
import json
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests
from PIL import Image

import db

ROOT = Path(__file__).resolve().parent
EXPORTS = ROOT / "exports"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "slopsort/0.1 (personal reel organiser)"
_last_geocode = 0.0


def log(msg):
    print(time.strftime("%H:%M:%S"), "[handlers]", msg, flush=True)


# ---------- geocoding ----------

def nominatim(conn, query):
    """One cached Nominatim lookup. Returns (lat, lng, display) or None."""
    global _last_geocode
    row = conn.execute("SELECT lat, lng, display FROM geocache WHERE query = ?", (query,)).fetchone()
    if row:
        return (row["lat"], row["lng"], row["display"]) if row["lat"] is not None else None

    wait = 1.1 - (time.monotonic() - _last_geocode)  # usage policy: max 1 request per second
    if wait > 0:
        time.sleep(wait)
    _last_geocode = time.monotonic()
    resp = requests.get(
        NOMINATIM,
        params={"q": query, "format": "jsonv2", "limit": 1, "accept-language": "en"},
        headers={"User-Agent": USER_AGENT},
        timeout=30,
    )
    resp.raise_for_status()
    hits = resp.json()
    hit = (float(hits[0]["lat"]), float(hits[0]["lon"]), hits[0]["display_name"]) if hits else None
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO geocache (query, lat, lng, display, fetched_at) VALUES (?, ?, ?, ?, ?)",
            (query, hit[0] if hit else None, hit[1] if hit else None, hit[2] if hit else None, db.now()),
        )
    return hit


LANDMARK_SUFFIX = (r"\s+(lake|temple|mandir|fort|falls|waterfall|beach|peak|monastery|gompa|valley|river|dam|"
                   r"palace|national park|wildlife sanctuary)$")


def clean_name(name):
    return re.sub(r"\s*\(.*?\)\s*", " ", name).strip()  # "Cafe (Branch at X)" -> "Cafe"


def geocode_place(conn, place):
    """Try the most specific query first, then fall back to the city or region.
    An exact match must mention the expected city/region/country, to avoid same-name places elsewhere."""
    name = clean_name(place["name"])
    city, region, country = place.get("city"), place.get("region"), place.get("country")
    area = [x for x in (city, region, country) if x]
    # A match must mention the most specific area we know (city, else region, else country), so a
    # same-name cafe in another city is rejected. Direction words do not count: "North Sikkim" -> "sikkim".
    specific = city or region or country or ""
    expect = [w for w in re.findall(r"[a-z]{4,}", specific.lower())
              if w not in {"north", "south", "east", "west", "central", "district", "upper", "lower"}]

    # Region names from reels often differ from OpenStreetMap's ("North Sikkim" vs "Mangan"),
    # so also try fewer area words. Every exact match is still checked against the expected area.
    # OpenStreetMap often drops the landmark word ("Gurudongmar" is tagged as a lake): try without it.
    bare = re.sub(LANDMARK_SUFFIX, "", name, flags=re.I).strip()
    attempts = []
    for parts in ([name, *area], [name, city], [name, country], [name],
                  *([[bare, *area], [bare, country], [bare]] if bare and bare != name else [])):
        query = ", ".join(x for x in parts if x)
        if ("exact", query) not in attempts:
            attempts.append(("exact", query))
    if city:
        attempts.append(("city", ", ".join(area)))
    elif region:
        attempts.append(("region", ", ".join(x for x in (region, country) if x)))

    # A place that is itself a city/region ("Kathmandu") matches on the first query.
    for quality, query in attempts:
        hit = nominatim(conn, query)
        if not hit:
            continue
        if quality == "exact" and expect and not any(e in hit[2].lower() for e in expect):
            continue
        return hit[0], hit[1], quality, hit[2]
    return None, None, "none", None


def handle_places(conn, reel_id, fields):
    places = fields.get("places") or []
    with conn:
        conn.execute("DELETE FROM places WHERE reel_id = ?", (reel_id,))
    found = 0
    for p in places:
        if not p.get("name"):
            continue
        try:
            lat, lng, quality, display = geocode_place(conn, p)
        except requests.RequestException as e:
            log(f"geocoding failed for {p['name']}: {e}")
            lat = lng = display = None
            quality = "none"
        found += lat is not None
        with conn:
            conn.execute(
                """INSERT INTO places (reel_id, name, city, region, country, category, day, price, note,
                                       lat, lng, geo_quality, geo_display)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (reel_id, p["name"], p.get("city"), p.get("region"), p.get("country"), p.get("category"),
                 p.get("day"), p.get("price"), p.get("note"), lat, lng, quality, display),
            )
    return {"places": len(places), "on_map": found}


# ---------- calendar ----------

def ics_text(value):
    return str(value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    """RFC 5545: lines over 75 octets continue on the next line after a space."""
    out, raw = [], line.encode()
    while len(raw) > 75:
        cut = 75
        while (raw[cut] & 0xC0) == 0x80:  # do not split a UTF-8 character
            cut -= 1
        out.append(raw[:cut].decode())
        raw = b" " + raw[cut:]
    out.append(raw.decode())
    return "\r\n".join(out)


def parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def vevent(uid, title, day, time_str, location, description, alarms):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}"]
    m = re.match(r"^(\d{1,2}):(\d{2})", time_str or "")
    if m:  # floating local time, 3 hours long
        start = f"{day:%Y%m%d}T{int(m.group(1)):02d}{m.group(2)}00"
        lines += [f"DTSTART:{start}", "DURATION:PT3H"]
    else:
        lines += [f"DTSTART;VALUE=DATE:{day:%Y%m%d}"]
    lines += [f"SUMMARY:{ics_text(title)}", f"DESCRIPTION:{ics_text(description)}"]
    if location:
        lines.append(f"LOCATION:{ics_text(location)}")
    for trigger, text in alarms:
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ics_text(text)}", f"TRIGGER:{trigger}", "END:VALARM"]
    lines.append("END:VEVENT")
    return lines


def calendar(vevents):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//slopsort//EN", "CALSCALE:GREGORIAN"]
    for v in vevents:
        lines += v
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


def event_vevents(shortcode, url, f):
    title = f.get("title") or "Event"
    out = []
    day = parse_date(f.get("event_date"))
    if day:
        out.append(vevent(f"{shortcode}-event@slopsort", title, day, f.get("event_time"), f.get("venue"),
                          f"Saved from {url}", [("-P7D", f"{title} in one week"), ("-P1D", f"{title} tomorrow")]))
    sale = parse_date(f.get("ticket_sale_date"))
    if sale:
        out.append(vevent(f"{shortcode}-tickets@slopsort", f"Tickets on sale: {title}", sale, None, None,
                          f"Saved from {url}", [("-P1D", f"Tickets for {title} go on sale tomorrow")]))
    return out


def write_full_calendar(conn):
    vevents = []
    for row in conn.execute(
        "SELECT r.shortcode, r.url, i.fields FROM events e JOIN reels r ON r.id = e.reel_id "
        "JOIN items i ON i.reel_id = e.reel_id"
    ):
        vevents += event_vevents(row["shortcode"], row["url"], json.loads(row["fields"] or "{}"))
    EXPORTS.mkdir(exist_ok=True)
    (EXPORTS / "calendar.ics").write_text(calendar(vevents))


def handle_event(conn, reel_id, fields, reel):
    vevents = event_vevents(reel["shortcode"], reel["url"], fields)
    ics_path = None
    if vevents:
        (EXPORTS / "events").mkdir(parents=True, exist_ok=True)
        ics_path = EXPORTS / "events" / f"{reel['shortcode']}.ics"
        ics_path.write_text(calendar(vevents))
    with conn:
        conn.execute(
            """INSERT INTO events (reel_id, title, event_date, event_time, venue, ticket_sale_date, ics_path)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (reel_id) DO UPDATE SET title = excluded.title, event_date = excluded.event_date,
                 event_time = excluded.event_time, venue = excluded.venue,
                 ticket_sale_date = excluded.ticket_sale_date, ics_path = excluded.ics_path""",
            (reel_id, fields.get("title") or "Event", fields.get("event_date"), fields.get("event_time"),
             fields.get("venue"), fields.get("ticket_sale_date"), str(ics_path) if ics_path else None),
        )
    write_full_calendar(conn)
    return {"ics": str(ics_path) if ics_path else None, "dated": bool(vevents)}


# ---------- recipe / watch ----------

def handle_recipe(conn, reel_id, fields):
    with conn:
        conn.execute(
            """INSERT INTO recipes (reel_id, title, ingredients, steps, time_minutes) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (reel_id) DO UPDATE SET title = excluded.title, ingredients = excluded.ingredients,
                 steps = excluded.steps, time_minutes = excluded.time_minutes""",
            (reel_id, fields.get("title"), json.dumps(fields.get("ingredients") or [], ensure_ascii=False),
             json.dumps(fields.get("steps") or [], ensure_ascii=False), fields.get("time_minutes")),
        )
    return {"ingredients": len(fields.get("ingredients") or [])}


def watch_titles(fields):
    """Every title a watch reel recommends. Older items stored a single title at the top level."""
    titles = fields.get("titles")
    if not titles and fields.get("title"):
        titles = [{k: fields.get(k) for k in ("title", "year", "kind", "genres", "description")}]
    return [t for t in titles or [] if (t.get("title") or "").strip()]


def handle_watch(conn, reel_id, fields):
    titles = watch_titles(fields)
    with conn:
        # re-running keeps the watched ticks of titles that are still there
        watched = {r["title"].lower(): r["watched"] for r in
                   conn.execute("SELECT title, watched FROM watchlist WHERE reel_id = ?", (reel_id,))}
        conn.execute("DELETE FROM watchlist WHERE reel_id = ?", (reel_id,))
        for i, t in enumerate(titles):
            conn.execute(
                """INSERT INTO watchlist (reel_id, position, title, year, kind, recommended_by, description, genres, watched)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (reel_id, i, t["title"].strip(), t.get("year"), t.get("kind"), fields.get("recommended_by"),
                 t.get("description"), json.dumps([g for g in t.get("genres") or [] if g], ensure_ascii=False),
                 watched.get(t["title"].strip().lower(), 0)),
            )
    return {"titles": len(titles)}


def handle_info(conn, reel_id, fields):
    points = [p for p in fields.get("points") or [] if p]
    resources = [r for r in fields.get("resources") or [] if r.get("name")]
    with conn:
        conn.execute(
            """INSERT INTO notes (reel_id, title, topic, points, resources) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (reel_id) DO UPDATE SET title = excluded.title, topic = excluded.topic,
                 points = excluded.points, resources = excluded.resources""",
            (reel_id, fields.get("title") or "Untitled note", fields.get("topic"),
             json.dumps(points, ensure_ascii=False), json.dumps(resources, ensure_ascii=False)),
        )
    return {"points": len(points)}


# ---------- meme sticker ----------

def make_sticker(src, dest, size=512, max_bytes=100_000):
    """WhatsApp static sticker: 512x512 WebP with transparent padding, under 100 KB."""
    img = Image.open(src).convert("RGBA")
    img.thumbnail((size, size))
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2))
    for quality in (90, 80, 70, 60, 50, 40, 30):
        canvas.save(dest, "WEBP", quality=quality)
        if dest.stat().st_size <= max_bytes:
            break
    return dest


def handle_meme(conn, reel_id, folder, reel):
    frames = (json.loads((folder / "frames.json").read_text()) if (folder / "frames.json").exists() else {}).get("frames")
    if frames:
        frame = folder / frames[len(frames) // 2]["file"]  # middle of the distinct frames
    else:
        images = sorted(folder.glob("*.jpg"))
        if not images:
            return {"sticker": None}
        frame = images[0]
    (EXPORTS / "stickers").mkdir(parents=True, exist_ok=True)
    dest = make_sticker(frame, EXPORTS / "stickers" / f"{reel['shortcode']}.webp")
    with conn:
        conn.execute(
            "INSERT INTO stickers (reel_id, path, frame) VALUES (?, ?, ?) "
            "ON CONFLICT (reel_id) DO UPDATE SET path = excluded.path, frame = excluded.frame",
            (reel_id, str(dest), str(frame)),
        )
    return {"sticker": str(dest)}


# ---------- dispatch ----------

def apply(conn, reel_id, result=None):
    """Run the handler for a reel's stored item. Returns a small summary for the bot card."""
    item = conn.execute("SELECT type, status, fields FROM items WHERE reel_id = ?", (reel_id,)).fetchone()
    reel = conn.execute("SELECT shortcode, url, folder FROM reels WHERE id = ?", (reel_id,)).fetchone()
    if not item or item["status"] != "sorted":
        return {}
    fields = json.loads(item["fields"] or "{}")
    folder = Path(reel["folder"]) if reel["folder"] else ROOT / "downloads" / reel["shortcode"]
    kind = item["type"]
    clear_other_types(conn, reel_id, kind)
    if kind in ("places", "itinerary"):
        return handle_places(conn, reel_id, fields)
    if kind == "event":
        return handle_event(conn, reel_id, fields, reel)
    if kind == "recipe":
        return handle_recipe(conn, reel_id, fields)
    if kind == "watch":
        return handle_watch(conn, reel_id, fields)
    if kind == "info":
        return handle_info(conn, reel_id, fields)
    if kind == "meme":
        return handle_meme(conn, reel_id, folder, reel)
    return {}


OUTPUTS = {"places": "places", "itinerary": "places", "event": "events", "recipe": "recipes",
           "watch": "watchlist", "info": "notes", "meme": "stickers"}


def clear_other_types(conn, reel_id, kind):
    """A reel refiled as another type leaves the old type's list (a recipe refiled as a note is no recipe)."""
    removed_event = False
    with conn:
        for table in set(OUTPUTS.values()) - {OUTPUTS.get(kind)}:
            n = conn.execute(f"DELETE FROM {table} WHERE reel_id = ?", (reel_id,)).rowcount
            removed_event |= table == "events" and n > 0
    if removed_event:
        write_full_calendar(conn)


def refile(conn, reel_id, kind):
    """Manual type change: set the type, extract that type's fields from the reel, run its handler."""
    import classify
    db.set_type(conn, reel_id, kind)
    reel = conn.execute("SELECT shortcode, folder FROM reels WHERE id = ?", (reel_id,)).fetchone()
    folder = Path(reel["folder"]) if reel["folder"] else ROOT / "downloads" / reel["shortcode"]
    if kind == "meme" and not (folder / "frames.json").exists():
        from frames import sample_folder
        sample_folder(folder)
    if kind not in ("meme", "other") and (folder / "metadata.json").exists():
        try:
            result, backend = classify.extract_as(folder, kind)
            db.set_fields(conn, reel_id, result.get("fields"), result.get("summary"), f"manual+{backend}")
        except Exception as e:  # keep the chosen type even if extraction fails (e.g. rate limited)
            log(f"could not extract {kind} fields for reel {reel_id}: {e}")
    return apply(conn, reel_id)
