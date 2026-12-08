"""Telegram bot: share a reel to @slopsortbot, get a summary card back when it is sorted.

Long-polls the Bot API (no public server needed) and runs the queue worker in a background
thread, so one command does everything:  python slopsort.py bot

Only the Telegram user ids in TELEGRAM_ALLOWED_USERS (comma separated, in .env) are served.
Anyone else gets their id back, so you can add yourself.
"""
import html
import json
import os
import re
import threading
import time

from pathlib import Path

import requests

import config  # noqa: F401  (loads .env)
import db
import hosted
from fetch_reel import URL_PATTERN, get_shortcode

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
API = f"https://api.telegram.org/bot{TOKEN}"
ALLOWED = {int(x) for x in re.findall(r"\d+", os.getenv("TELEGRAM_ALLOWED_USERS", ""))}
POLL_TIMEOUT = 10  # seconds; also how often finished jobs are reported
LINK = re.compile(r"https?://(?:www\.)?instagram\.com/\S+")

TYPES = {
    "recipe": "🍲 Recipe",
    "places": "📍 Places",
    "itinerary": "🗺️ Itinerary",
    "event": "🎫 Event",
    "watch": "🎬 Watchlist",
    "info": "📝 Note",
    "meme": "😂 Meme",
    "other": "📥 Other",
}

stop_event = threading.Event()


def log(msg):
    msg = str(msg)
    if TOKEN:
        msg = msg.replace(TOKEN, "<token>")  # request errors include the API URL
    print(time.strftime("%H:%M:%S"), "[bot]", msg, flush=True)


def api(method, **params):
    resp = requests.post(f"{API}/{method}", json=params, timeout=POLL_TIMEOUT + 20)
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data.get('description')}")
    return data["result"]


def send(chat_id, text, reply_to=None, buttons=None):
    params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": buttons}
    return api("sendMessage", **params)


def send_file(method, field, chat_id, path, reply_to=None, **params):
    """sendDocument / sendSticker with a local file (multipart upload)."""
    data = {"chat_id": chat_id, **params}
    if reply_to:
        data["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    with open(path, "rb") as f:
        resp = requests.post(f"{API}/{method}", data=data, files={field: (Path(path).name, f)}, timeout=60)
    body = resp.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method}: {body.get('description')}")
    return body["result"]


def send_extras(conn, chat_id, reel_id, reply_to=None):
    """Attachments a handler produced: calendar file for events, sticker for memes."""
    ev = conn.execute("SELECT title, ics_path FROM events WHERE reel_id = ?", (reel_id,)).fetchone()
    if ev and ev["ics_path"] and Path(ev["ics_path"]).exists():
        send_file("sendDocument", "document", chat_id, ev["ics_path"], reply_to,
                  caption="📅 Tap to add to your calendar (reminders 1 week and 1 day before)")
    st = conn.execute("SELECT path FROM stickers WHERE reel_id = ?", (reel_id,)).fetchone()
    if st and Path(st["path"]).exists():
        send_file("sendSticker", "sticker", chat_id, st["path"], reply_to)


def map_line(conn, reel_id):
    rows = conn.execute("SELECT geo_quality FROM places WHERE reel_id = ?", (reel_id,)).fetchall()
    if not rows:
        return ""
    exact = sum(r["geo_quality"] == "exact" for r in rows)
    near = sum(r["geo_quality"] in ("city", "region") for r in rows)
    parts = [f"{exact} pinned"] + ([f"{near} near their city"] if near else [])
    missing = len(rows) - exact - near
    if missing:
        parts.append(f"{missing} not found")
    return "🗺️ " + ", ".join(parts)


# ---------- cards ----------

def esc(value):
    return html.escape(str(value)) if value not in (None, "") else ""


def bullet_list(items, limit=8):
    items = [esc(i) for i in items if i]
    more = f"\n<i>+{len(items) - limit} more</i>" if len(items) > limit else ""
    return "\n".join(f"• {i}" for i in items[:limit]) + more


CARD_SQL = """SELECT j.status AS job_status, j.error, r.id AS reel_id, r.shortcode, i.type, i.status, i.summary, i.fields
              FROM reels r JOIN jobs j ON j.id = (SELECT MAX(id) FROM jobs WHERE reel_id = r.id)
              LEFT JOIN items i ON i.reel_id = r.id WHERE r.id = ?"""


def card(row, conn=None):
    """Summary text for a finished job."""
    if row["job_status"] == "failed":
        return f"❌ Could not process <code>{esc(row['shortcode'])}</code>\n<i>{esc((row['error'] or '')[:200])}</i>"

    f = json.loads(row["fields"]) if row["fields"] else {}
    kind = row["type"] or "other"
    if row["status"] == "unsorted":
        head = "📥 <b>Not sure what this is</b>, pick a type:"
        return head + (f"\n<i>{esc(row['summary'])}</i>" if row["summary"] else "")

    lines = [f"<b>{TYPES.get(kind, kind)}</b>"]
    if kind == "recipe":
        lines.append(f"<b>{esc(f.get('title'))}</b>" + (f" · {f['time_minutes']} min" if f.get("time_minutes") else ""))
        if f.get("ingredients"):
            lines.append(bullet_list(f["ingredients"]))
    elif kind in ("places", "itinerary"):
        places = f.get("places") or []
        if kind == "itinerary" and f.get("title"):
            lines.append(f"<b>{esc(f['title'])}</b>")
        lines.append(bullet_list([
            (f"Day {p['day']}: " if p.get("day") else "") + p["name"]
            + (f" ({', '.join(x for x in (p.get('city'), p.get('region')) if x)})" if p.get("city") or p.get("region") else "")
            for p in places
        ]))
        if conn is not None:
            lines.append(map_line(conn, row["reel_id"]))
        if f.get("tips"):
            lines.append(f"💡 {len(f['tips'])} tips saved")
    elif kind == "event":
        lines.append(f"<b>{esc(f.get('title'))}</b>")
        lines.append(" · ".join(x for x in (esc(f.get("event_date")), esc(f.get("venue"))) if x))
        if f.get("ticket_sale_date"):
            lines.append(f"🎟️ Tickets: {esc(f['ticket_sale_date'])}")
    elif kind == "watch":
        from handlers import watch_titles
        titles = watch_titles(f)
        heading = lambda t: (f"<b>{esc(t['title'])}</b>" + (f" ({t['year']})" if t.get("year") else "")
                             + (f" · {esc(t['kind'])}" if t.get("kind") else ""))
        if len(titles) == 1:
            t = titles[0]
            lines.append(heading(t))
            if t.get("genres"):
                lines.append(esc(", ".join(t["genres"])))
            if t.get("description"):
                lines.append(esc(t["description"]))
        else:
            lines.append(f"{len(titles)} titles added:")
            lines.extend(f"{i}. {heading(t)}" + (f" · {esc(', '.join(t['genres']))}" if t.get("genres") else "")
                         for i, t in enumerate(titles, 1))
        if f.get("recommended_by"):
            lines.append(f"Recommended by {esc(f['recommended_by'])}")
    elif kind == "info":
        lines.append(f"<b>{esc(f.get('title'))}</b>" + (f" · {esc(f['topic'])}" if f.get("topic") else ""))
        points = f.get("points") or []
        if points:
            lines.append(bullet_list(points))
        names = [r["name"] for r in f.get("resources") or [] if r.get("name")]
        if names:
            lines.append("🔗 " + esc(", ".join(names)))
    if row["summary"] and kind not in ("recipe", "info", "watch"):
        lines.append(f"<i>{esc(row['summary'])}</i>")
    return "\n".join(l for l in lines if l)


def type_buttons(reel_id):
    keys = list(TYPES)
    rows = [keys[i:i + 3] for i in range(0, len(keys), 3)]
    return [[{"text": TYPES[k], "callback_data": f"t:{reel_id}:{k}"} for k in row] for row in rows]


def change_button(reel_id):
    return [[{"text": "✏️ Change type", "callback_data": f"c:{reel_id}"}]]


# ---------- handlers ----------

def handle_message(conn, msg):
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id")
    text = msg.get("text") or msg.get("caption") or ""

    if user_id not in ALLOWED:
        send(chat_id, f"This is a private bot. Your Telegram id is <code>{user_id}</code>.\n"
                      f"To use it, add <code>TELEGRAM_ALLOWED_USERS={user_id}</code> to .env and restart.")
        log(f"ignored user {user_id}")
        return

    if text.startswith("/start") or text.startswith("/help"):
        send(chat_id, "Share a reel to me (or paste its link) and I'll sort it.\n"
                      "Or ask about what you've saved: <i>suggest a sports anime</i>, "
                      "<i>a recipe with chicken and tomatoes</i>.\n"
                      "/queue - what's waiting\n/recent - last sorted reels\n/new - start a fresh conversation")
        return
    if text.startswith("/new"):
        chats.pop(chat_id, None)
        send(chat_id, "Fresh start. Ask me anything about your saved reels.")
        return
    if text.startswith("/queue"):
        c = db.counts(conn)
        send(chat_id, f"⏳ pending {c.get('pending', 0)} · ⚙️ processing {c.get('processing', 0)} · "
                      f"✅ done {c.get('done', 0)} · ❌ failed {c.get('failed', 0)}")
        return
    if text.startswith("/recent"):
        rows = conn.execute(
            """SELECT r.shortcode, i.type, i.status, i.summary FROM items i JOIN reels r ON r.id = i.reel_id
               ORDER BY i.updated_at DESC LIMIT 10"""
        ).fetchall()
        send(chat_id, "\n".join(
            f"{TYPES.get(r['type'], r['type']).split()[0]} {esc((r['summary'] or r['shortcode'])[:70])}" for r in rows
        ) or "Nothing sorted yet.")
        return

    links = [u for u in LINK.findall(text) if URL_PATTERN.search(u)]
    if not links:
        if text.strip() and not text.startswith("/"):
            answer_question(conn, chat_id, text.strip(), msg["message_id"])
        else:
            send(chat_id, "Send me an Instagram reel link, or ask about what you've saved.", reply_to=msg["message_id"])
        return
    for url in links:
        shortcode = get_shortcode(url)
        _, job_id, created = db.enqueue(conn, url, shortcode, source="telegram",
                                        chat_id=chat_id, message_id=msg["message_id"])
        if created:
            ahead = db.queue_position(conn, job_id)
            send(chat_id, "⏳ Queued" + (f", {ahead} ahead of it" if ahead else ", starting now"),
                 reply_to=msg["message_id"])
        else:
            send(chat_id, "Already saved, here it is:", reply_to=msg["message_id"])
            row = conn.execute("SELECT id FROM reels WHERE shortcode = ?", (shortcode,)).fetchone()
            item = conn.execute("SELECT 1 FROM items WHERE reel_id = ?", (row["id"],)).fetchone()
            if item:
                with conn:  # report the existing result again
                    conn.execute("UPDATE reels SET chat_id = ?, message_id = ? WHERE id = ?",
                                 (chat_id, msg["message_id"], row["id"]))
                    conn.execute("UPDATE jobs SET notified_at = NULL WHERE reel_id = ?", (row["id"],))


chats = {}  # chat_id -> recent question/answer turns, so follow-ups work


ICONS = {"recipe": "🍲", "place": "📍", "watch": "🎬", "note": "📝", "event": "🎫"}


def answer_question(conn, chat_id, question, reply_to):
    import ask
    api("sendChatAction", chat_id=chat_id, action="typing")
    history = chats.get(chat_id, [])
    try:
        result = ask.ask(conn, question, history)
    except hosted.RateLimited:
        send(chat_id, "Groq's free tier is busy. Ask again in a minute.", reply_to=reply_to)
        return
    except Exception as e:
        log(f"ask failed: {e}")
        send(chat_id, "I couldn't answer that just now. Try again in a moment.", reply_to=reply_to)
        return
    chats[chat_id] = (history + [{"role": "user", "content": question},
                                 {"role": "assistant", "content": result["answer"]}])[-ask.HISTORY_TURNS:]
    lines = [esc(result["answer"])]
    if result["items"]:
        lines.append("")
        lines.extend(f"{ICONS.get(i['kind'], '•')} <a href=\"{esc(i['url'])}\">{esc(i['title'])}</a>"
                     + (f" · {esc(i['subtitle'])}" if i.get("subtitle") else "") for i in result["items"])
    send(chat_id, "\n".join(lines), reply_to=reply_to)


def handle_callback(conn, cb):
    user_id = cb["from"]["id"]
    if user_id not in ALLOWED:
        api("answerCallbackQuery", callback_query_id=cb["id"])
        return
    msg = cb["message"]
    action, reel_id, *rest = cb["data"].split(":")
    reel_id = int(reel_id)
    if action == "c":  # show the type picker
        api("editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
            reply_markup={"inline_keyboard": type_buttons(reel_id)})
        api("answerCallbackQuery", callback_query_id=cb["id"])
    elif action == "t":  # set the type
        kind = rest[0]
        api("answerCallbackQuery", callback_query_id=cb["id"], text=f"Filing as {kind}…")
        try:  # re-extracts that type's fields, then makes the sticker / pins / note
            import handlers
            handlers.refile(conn, reel_id, kind)
            send_extras(conn, msg["chat"]["id"], reel_id)
        except Exception as e:
            db.set_type(conn, reel_id, kind)
            log(f"handler after manual type change failed: {e}")
        row = conn.execute(CARD_SQL, (reel_id,)).fetchone()
        text = (card(row, conn) if row else f"<b>{TYPES.get(kind, kind)}</b>") + "\n<i>Type set by you.</i>"
        api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], parse_mode="HTML",
            text=text, reply_markup={"inline_keyboard": change_button(reel_id)})
        log(f"reel {reel_id} set to {kind} by user")


def report_finished(conn):
    for row in db.unnotified(conn):
        try:
            unsorted = row["job_status"] == "done" and row["status"] == "unsorted"
            buttons = None
            if row["job_status"] == "done":
                buttons = type_buttons(row["reel_id"]) if unsorted else change_button(row["reel_id"])
            send(row["chat_id"], card(row, conn), reply_to=row["message_id"], buttons=buttons)
            if row["job_status"] == "done" and not unsorted:
                send_extras(conn, row["chat_id"], row["reel_id"], reply_to=row["message_id"])
        except Exception as e:
            log(f"could not report job {row['job_id']}: {e}")
        db.mark_notified(conn, row["job_id"])


# ---------- main loop ----------

def run(with_worker=True):
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set in .env")
    me = api("getMe")
    log(f"running as @{me['username']}; allowed users: {sorted(ALLOWED) or 'none yet'}")
    conn = db.connect()

    if with_worker:
        import worker
        threading.Thread(target=worker.work, name="worker", daemon=True).start()

    offset = None
    while not stop_event.is_set():
        try:
            updates = api("getUpdates", offset=offset, timeout=POLL_TIMEOUT,
                          allowed_updates=["message", "callback_query"])
        except Exception as e:
            log(f"poll failed: {e}")
            time.sleep(5)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "message" in update:
                    handle_message(conn, update["message"])
                elif "callback_query" in update:
                    handle_callback(conn, update["callback_query"])
            except Exception as e:
                log(f"update {update['update_id']} failed: {e}")
        report_finished(conn)


if __name__ == "__main__":
    import signal
    import worker

    def stop(signum, frame):
        stop_event.set()
        worker.stop(signum, frame)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    run()
