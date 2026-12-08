"""Local web UI: map, events, recipes, watchlist and inbox over the slopsort database.

  python slopsort.py web                 http://127.0.0.1:8321
  python slopsort.py web --host 0.0.0.0  reachable from other devices (e.g. your phone over Tailscale)
"""
import json
import subprocess
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import handlers

ROOT = Path(__file__).resolve().parent
DOWNLOADS = ROOT / "downloads"
TYPES = ["itinerary", "places", "event", "watch", "recipe", "info", "meme", "other"]

app = FastAPI(title="slopsort", docs_url=None, redoc_url=None)


def rows(sql, *params):
    conn = db.connect()
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


@app.get("/api/summary")
def summary():
    counts = {r["type"]: r["n"] for r in rows(
        "SELECT type, COUNT(*) AS n FROM items WHERE status = 'sorted' GROUP BY type")}
    return {
        "places": rows("SELECT COUNT(*) AS n FROM places")[0]["n"],
        "events": rows("SELECT COUNT(*) AS n FROM events")[0]["n"],
        "recipes": rows("SELECT COUNT(*) AS n FROM recipes")[0]["n"],
        "watch": rows("SELECT COUNT(*) AS n FROM watchlist WHERE watched = 0")[0]["n"],
        "notes": rows("SELECT COUNT(*) AS n FROM notes")[0]["n"],
        "inbox": rows("SELECT COUNT(*) AS n FROM items WHERE status = 'unsorted'")[0]["n"]
                 + rows("SELECT COUNT(*) AS n FROM jobs WHERE status = 'failed'")[0]["n"],
        "queue": rows("SELECT COUNT(*) AS n FROM jobs WHERE status IN ('pending', 'processing')")[0]["n"],
        "by_type": counts,
    }


@app.get("/api/places")
def places():
    return rows(
        """SELECT p.id, p.name, p.city, p.region, p.country, p.category, p.day, p.price, p.note,
                  p.lat, p.lng, p.geo_quality, r.shortcode, r.url, r.owner, i.type AS reel_type,
                  json_extract(i.fields, '$.title') AS reel_title, i.summary
           FROM places p JOIN reels r ON r.id = p.reel_id JOIN items i ON i.reel_id = p.reel_id
           ORDER BY COALESCE(p.city, p.region, p.country), p.day, p.id""")


@app.get("/api/events")
def events():
    return rows(
        """SELECT e.*, r.shortcode, r.url, r.owner FROM events e JOIN reels r ON r.id = e.reel_id
           ORDER BY e.event_date IS NULL, e.event_date""")


@app.get("/api/recipes")
def recipes():
    out = rows(
        """SELECT rc.*, r.shortcode, r.url, r.owner FROM recipes rc JOIN reels r ON r.id = rc.reel_id
           ORDER BY rc.id DESC""")
    for r in out:
        r["ingredients"] = json.loads(r["ingredients"] or "[]")
        r["steps"] = json.loads(r["steps"] or "[]")
    return out


@app.get("/api/watchlist")
def watchlist():
    out = rows(
        """SELECT w.*, r.shortcode, r.url, r.owner,
                  (SELECT COUNT(*) FROM watchlist x WHERE x.reel_id = w.reel_id) AS from_list
           FROM watchlist w JOIN reels r ON r.id = w.reel_id
           ORDER BY w.watched, w.reel_id DESC, w.position""")
    for w in out:
        w["genres"] = json.loads(w["genres"] or "[]")
    return out


@app.get("/api/notes")
def notes():
    out = rows(
        """SELECT n.*, r.shortcode, r.url, r.owner, i.summary FROM notes n
           JOIN reels r ON r.id = n.reel_id LEFT JOIN items i ON i.reel_id = n.reel_id
           ORDER BY n.id DESC""")
    for n in out:
        n["points"] = json.loads(n["points"] or "[]")
        n["resources"] = json.loads(n["resources"] or "[]")
    return out


class Question(BaseModel):
    question: str
    history: list[dict] = []


@app.post("/api/ask")
def ask_question(body: Question):
    import ask
    import hosted
    if not body.question.strip():
        raise HTTPException(400, "Type a question first")
    conn = db.connect()
    try:
        return ask.ask(conn, body.question.strip(), body.history)
    except hosted.RateLimited:
        raise HTTPException(429, "Groq's free tier is busy. Try again in a minute.")
    finally:
        conn.close()


class Watched(BaseModel):
    watched: bool


@app.post("/api/watchlist/{item_id}")
def set_watched(item_id: int, body: Watched):
    conn = db.connect()
    with conn:
        n = conn.execute("UPDATE watchlist SET watched = ? WHERE id = ?", (int(body.watched), item_id)).rowcount
    conn.close()
    if not n:
        raise HTTPException(404, "No such watchlist entry")
    return {"ok": True}


@app.get("/api/reels")
def reels():
    """Every reel with what it became, newest first (for the inbox)."""
    return rows(
        """SELECT r.id AS reel_id, r.shortcode, r.url, r.owner, r.added_at, j.status AS job_status, j.error,
                  i.type, i.status, i.summary, i.tier, i.backend
           FROM reels r
           JOIN jobs j ON j.id = (SELECT MAX(id) FROM jobs WHERE reel_id = r.id)
           LEFT JOIN items i ON i.reel_id = r.id
           ORDER BY r.id DESC""")


class TypeChange(BaseModel):
    type: str


@app.post("/api/reels/{reel_id}/type")
def change_type(reel_id: int, body: TypeChange):
    if body.type not in TYPES:
        raise HTTPException(400, f"Type must be one of: {', '.join(TYPES)}")
    conn = db.connect()
    try:
        if not conn.execute("SELECT 1 FROM reels WHERE id = ?", (reel_id,)).fetchone():
            raise HTTPException(404, "No such reel")
        handlers.refile(conn, reel_id, body.type)
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/reels/{reel_id}/retry")
def retry_reel(reel_id: int):
    conn = db.connect()
    job = conn.execute("SELECT id FROM jobs WHERE reel_id = ? ORDER BY id DESC LIMIT 1", (reel_id,)).fetchone()
    n = db.retry(conn, job["id"]) if job else 0
    conn.close()
    return {"requeued": n}


@app.get("/thumb/{shortcode}.jpg")
def thumb(shortcode: str):
    """First useful frame of a reel, made once with ffmpeg and cached next to the video."""
    folder = DOWNLOADS / shortcode
    if not folder.is_dir() or folder.parent != DOWNLOADS:
        raise HTTPException(404)
    out = folder / "thumb.jpg"
    if not out.exists():
        videos = sorted(folder.glob("*.mp4"))
        images = sorted(p for p in folder.glob("*.jpg") if p.name != "thumb.jpg")
        if videos:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "1", "-i", str(videos[0]),
                            "-frames:v", "1", "-vf", "scale=320:-2", str(out)], check=False)
        elif images:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(images[0]),
                            "-vf", "scale=320:-2", str(out)], check=False)
    if not out.exists():
        raise HTTPException(404)
    return FileResponse(out, headers={"Cache-Control": "max-age=86400"})


@app.get("/calendar.ics")
def calendar_feed():
    conn = db.connect()
    handlers.write_full_calendar(conn)
    conn.close()
    return Response((handlers.EXPORTS / "calendar.ics").read_text(), media_type="text/calendar")


@app.get("/sticker/{shortcode}.webp")
def sticker(shortcode: str):
    path = handlers.EXPORTS / "stickers" / f"{shortcode}.webp"
    if path.parent != handlers.EXPORTS / "stickers" or not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="static")


def serve(host="127.0.0.1", port=8321):
    import uvicorn
    print(f"slopsort web UI on http://{'localhost' if host == '127.0.0.1' else host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")
