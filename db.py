"""SQLite storage: reels, the job queue, and sorted items.

One file (slopsort.db). Jobs move pending -> processing -> done / failed. A job claimed by a
worker that crashed is put back to pending when the next worker starts.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path(os.getenv("SLOPSORT_DB", Path(__file__).resolve().parent / "slopsort.db"))
MAX_ATTEMPTS = int(os.getenv("JOB_MAX_ATTEMPTS", "3"))
BACKOFF_MINUTES = [1, 5, 30]  # wait before retry 1, 2, 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS reels (
    id          INTEGER PRIMARY KEY,
    shortcode   TEXT NOT NULL UNIQUE,
    url         TEXT NOT NULL,
    owner       TEXT,
    caption     TEXT,
    folder      TEXT,
    source      TEXT,              -- cli, telegram, ...
    chat_id     INTEGER,           -- Telegram chat to report back to
    message_id  INTEGER,           -- the message that shared it
    added_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    reel_id     INTEGER NOT NULL REFERENCES reels(id),
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    run_after   TEXT NOT NULL,      -- not picked up before this time (backoff, rate limits)
    error       TEXT,
    created_at  TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT,
    notified_at TEXT                -- when the bot reported the result
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs (status, run_after);

CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY,
    reel_id     INTEGER NOT NULL UNIQUE REFERENCES reels(id),
    type        TEXT NOT NULL,
    status      TEXT NOT NULL,      -- sorted / unsorted
    summary     TEXT,
    confidence  REAL,
    fields      TEXT,               -- JSON
    tier        INTEGER,
    backend     TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Handler outputs (phase 6). Each handler replaces its rows for a reel when it re-runs.
CREATE TABLE IF NOT EXISTS places (
    id          INTEGER PRIMARY KEY,
    reel_id     INTEGER NOT NULL REFERENCES reels(id),
    name        TEXT NOT NULL,
    city        TEXT,
    region      TEXT,
    country     TEXT,
    category    TEXT,
    day         INTEGER,            -- itinerary day, if any
    price       TEXT,
    note        TEXT,
    lat         REAL,
    lng         REAL,
    geo_quality TEXT,               -- exact / city / region / none
    geo_display TEXT                -- what OpenStreetMap matched
);
CREATE INDEX IF NOT EXISTS places_reel ON places (reel_id);

CREATE TABLE IF NOT EXISTS events (
    id               INTEGER PRIMARY KEY,
    reel_id          INTEGER NOT NULL UNIQUE REFERENCES reels(id),
    title            TEXT NOT NULL,
    event_date       TEXT,           -- YYYY-MM-DD
    event_time       TEXT,           -- HH:MM
    venue            TEXT,
    ticket_sale_date TEXT,
    ics_path         TEXT
);

CREATE TABLE IF NOT EXISTS recipes (
    id           INTEGER PRIMARY KEY,
    reel_id      INTEGER NOT NULL UNIQUE REFERENCES reels(id),
    title        TEXT,
    ingredients  TEXT,               -- JSON list
    steps        TEXT,               -- JSON list
    time_minutes INTEGER
);

CREATE TABLE IF NOT EXISTS watchlist (       -- one row per title; a "top 5" reel has five
    id             INTEGER PRIMARY KEY,
    reel_id        INTEGER NOT NULL REFERENCES reels(id),
    position       INTEGER NOT NULL DEFAULT 0,
    title          TEXT NOT NULL,
    year           INTEGER,
    kind           TEXT,
    recommended_by TEXT,
    description    TEXT,
    genres         TEXT,             -- JSON list
    watched        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY,
    reel_id    INTEGER NOT NULL UNIQUE REFERENCES reels(id),
    title      TEXT NOT NULL,
    topic      TEXT,
    points     TEXT,                 -- JSON list
    resources  TEXT                  -- JSON list of {name, url, note}
);

CREATE TABLE IF NOT EXISTS embeddings (    -- search index for ask.py; rebuilt as items change
    doc_id     TEXT PRIMARY KEY,         -- e.g. recipe:3
    hash       TEXT NOT NULL,            -- of the text that was embedded
    vector     BLOB NOT NULL             -- float32
);

CREATE TABLE IF NOT EXISTS stickers (
    id       INTEGER PRIMARY KEY,
    reel_id  INTEGER NOT NULL UNIQUE REFERENCES reels(id),
    path     TEXT NOT NULL,
    frame    TEXT
);

CREATE TABLE IF NOT EXISTS geocache (
    query      TEXT PRIMARY KEY,
    lat        REAL,
    lng        REAL,
    display    TEXT,
    fetched_at TEXT NOT NULL
);
"""


def now(offset_seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat(timespec="seconds")


def connect(path=DB_PATH):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


# Columns added after the first release; ALTER them into older databases.
MIGRATIONS = {
    "reels": {"chat_id": "INTEGER", "message_id": "INTEGER"},
    "jobs": {"notified_at": "TEXT"},
    "watchlist": {"description": "TEXT", "genres": "TEXT"},
}


def migrate(conn):
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, kind in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    conn.commit()
    unique_watchlist(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS watchlist_reel ON watchlist (reel_id)")
    conn.commit()


def unique_watchlist(conn):
    """Older databases allowed one watchlist title per reel (reel_id UNIQUE): rebuild the table without it."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'watchlist'").fetchone()["sql"]
    if "UNIQUE" not in sql:
        return
    cols = "id, reel_id, title, year, kind, recommended_by, description, genres, watched"
    with conn:
        conn.execute("ALTER TABLE watchlist RENAME TO watchlist_old")
        conn.executescript(SCHEMA)
        conn.execute(f"INSERT INTO watchlist ({cols}) SELECT {cols} FROM watchlist_old")
        conn.execute("DROP TABLE watchlist_old")


def enqueue(conn, url, shortcode, source="cli", chat_id=None, message_id=None):
    """Add a reel and a pending job. Returns (reel_id, job_id, created). Duplicates are not re-added."""
    with conn:
        row = conn.execute("SELECT id FROM reels WHERE shortcode = ?", (shortcode,)).fetchone()
        if row:
            job = conn.execute(
                "SELECT id FROM jobs WHERE reel_id = ? ORDER BY id DESC LIMIT 1", (row["id"],)
            ).fetchone()
            return row["id"], job["id"] if job else None, False
        reel_id = conn.execute(
            "INSERT INTO reels (shortcode, url, source, chat_id, message_id, added_at) VALUES (?, ?, ?, ?, ?, ?)",
            (shortcode, url, source, chat_id, message_id, now()),
        ).lastrowid
        job_id = conn.execute(
            "INSERT INTO jobs (reel_id, run_after, created_at) VALUES (?, ?, ?)",
            (reel_id, now(), now()),
        ).lastrowid
        return reel_id, job_id, True


def claim(conn):
    """Atomically take the oldest ready job. Returns a row with job and reel columns, or None."""
    with conn:
        row = conn.execute(
            """
            UPDATE jobs SET status = 'processing', attempts = attempts + 1, started_at = ?
            WHERE id = (
                SELECT id FROM jobs WHERE status = 'pending' AND run_after <= ?
                ORDER BY run_after, id LIMIT 1
            )
            RETURNING id
            """,
            (now(), now()),
        ).fetchone()
    if not row:
        return None
    return conn.execute(
        """SELECT j.id AS job_id, j.attempts, r.id AS reel_id, r.shortcode, r.url
           FROM jobs j JOIN reels r ON r.id = j.reel_id WHERE j.id = ?""",
        (row["id"],),
    ).fetchone()


def finish(conn, job_id):
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'done', error = NULL, finished_at = ? WHERE id = ?", (now(), job_id)
        )


def fail(conn, job_id, error):
    """Retry later with backoff, or mark failed after MAX_ATTEMPTS."""
    with conn:
        attempts = conn.execute("SELECT attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()["attempts"]
        if attempts >= MAX_ATTEMPTS:
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                (error, now(), job_id),
            )
            return "failed"
        wait = BACKOFF_MINUTES[min(attempts, len(BACKOFF_MINUTES)) - 1] * 60
        conn.execute(
            "UPDATE jobs SET status = 'pending', error = ?, run_after = ? WHERE id = ?",
            (error, now(wait), job_id),
        )
        return f"retry in {wait // 60} min"


def postpone(conn, job_id, seconds, reason):
    """Put a job back without using up an attempt (rate limits are not the reel's fault)."""
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'pending', attempts = attempts - 1, error = ?, run_after = ? WHERE id = ?",
            (reason, now(seconds), job_id),
        )


def retry(conn, job_id=None):
    """Requeue one failed job, or all failed jobs. Returns how many."""
    with conn:
        sql = "UPDATE jobs SET status = 'pending', attempts = 0, run_after = ?, error = NULL WHERE status = 'failed'"
        args = [now()]
        if job_id is not None:
            sql += " AND id = ?"
            args.append(job_id)
        return conn.execute(sql, args).rowcount


def recover_stale(conn):
    """Jobs left 'processing' by a worker that died go back to pending."""
    with conn:
        return conn.execute(
            "UPDATE jobs SET status = 'pending', attempts = MAX(attempts - 1, 0), run_after = ? "
            "WHERE status = 'processing'",
            (now(),),
        ).rowcount


def update_reel(conn, reel_id, **cols):
    if not cols:
        return
    sets = ", ".join(f"{k} = ?" for k in cols)
    with conn:
        conn.execute(f"UPDATE reels SET {sets} WHERE id = ?", (*cols.values(), reel_id))


def save_item(conn, reel_id, result):
    """Store the pipeline's final classification for a reel (insert or replace)."""
    with conn:
        conn.execute(
            """
            INSERT INTO items (reel_id, type, status, summary, confidence, fields, tier, backend, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (reel_id) DO UPDATE SET
                type = excluded.type, status = excluded.status, summary = excluded.summary,
                confidence = excluded.confidence, fields = excluded.fields, tier = excluded.tier,
                backend = excluded.backend, updated_at = excluded.updated_at
            """,
            (
                reel_id, result.get("type"), result.get("status"), result.get("summary"),
                result.get("confidence"), json.dumps(result.get("fields") or {}, ensure_ascii=False),
                result.get("tier"), result.get("backend"), now(), now(),
            ),
        )


def queue_position(conn, job_id):
    """How many pending/processing jobs are ahead of this one."""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status IN ('pending', 'processing') AND id < ?", (job_id,)
    ).fetchone()[0]


def unnotified(conn):
    """Finished jobs from Telegram whose result has not been sent yet."""
    return conn.execute(
        """SELECT j.id AS job_id, j.status AS job_status, j.error, r.id AS reel_id, r.shortcode, r.url,
                  r.chat_id, r.message_id, i.type, i.status, i.summary, i.fields, i.tier
           FROM jobs j JOIN reels r ON r.id = j.reel_id LEFT JOIN items i ON i.reel_id = r.id
           WHERE j.status IN ('done', 'failed') AND j.notified_at IS NULL AND r.chat_id IS NOT NULL
           ORDER BY j.id"""
    ).fetchall()


def mark_notified(conn, job_id):
    with conn:
        conn.execute("UPDATE jobs SET notified_at = ? WHERE id = ?", (now(), job_id))


def set_type(conn, reel_id, kind):
    """Manual reclassification from the bot."""
    with conn:
        updated = conn.execute(
            "UPDATE items SET type = ?, status = 'sorted', backend = 'manual', updated_at = ? WHERE reel_id = ?",
            (kind, now(), reel_id),
        ).rowcount
        if not updated:
            conn.execute(
                "INSERT INTO items (reel_id, type, status, backend, created_at, updated_at) "
                "VALUES (?, ?, 'sorted', 'manual', ?, ?)",
                (reel_id, kind, now(), now()),
            )


def set_fields(conn, reel_id, fields, summary=None, backend=None):
    """Fields re-extracted after a manual type change."""
    with conn:
        conn.execute(
            "UPDATE items SET fields = ?, summary = COALESCE(?, summary), backend = COALESCE(?, backend), "
            "updated_at = ? WHERE reel_id = ?",
            (json.dumps(fields or {}, ensure_ascii=False), summary, backend, now(), reel_id),
        )


def counts(conn):
    return {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}
