"""Queue worker: takes one reel at a time from the jobs table and runs the full pipeline.

download (fetch_reel) -> pipeline (transcribe, tiers 1-3) -> items table

- Waits WORKER_DELAY seconds between reels, which keeps Instagram and Groq happy during bulk runs.
- Rate limits put the job back for later without using up an attempt.
- Other errors retry with backoff (1, 5, 30 min) and fail after 3 attempts.
"""
import json
import os
import signal
import sys
import time
import traceback
from pathlib import Path

import db
from hosted import RateLimited

DOWNLOADS = Path(__file__).resolve().parent / "downloads"
DELAY = float(os.getenv("WORKER_DELAY", "20"))  # seconds between reels
IDLE_POLL = float(os.getenv("WORKER_POLL", "10"))  # seconds between checks when the queue is empty

stopping = False


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def downloaded(folder):
    return (folder / "metadata.json").exists() and any(
        p.suffix in {".mp4", ".jpg"} for p in folder.iterdir()
    )


def run_job(conn, job):
    # Imported here so `slopsort.py add/list` stays fast and needs no ML libraries.
    from fetch_reel import fetch_reel
    from pipeline import process

    folder = DOWNLOADS / job["shortcode"]
    if folder.exists() and downloaded(folder):
        log("  already downloaded")
    else:
        log("  downloading")
        fetch_reel(job["url"], out_dir=str(DOWNLOADS))
    meta = json.loads((folder / "metadata.json").read_text())
    db.update_reel(conn, job["reel_id"], owner=meta.get("owner"), caption=meta.get("caption"), folder=str(folder))

    result = process(folder)
    db.save_item(conn, job["reel_id"], result)
    try:
        import handlers
        out = handlers.apply(conn, job["reel_id"])
        if out:
            log(f"  handler: {out}")
    except Exception as e:  # the classification is saved; a handler problem should not fail the reel
        log(f"  handler error: {type(e).__name__}: {e}")
    return result


def work(once=False):
    conn = db.connect()
    stale = db.recover_stale(conn)
    if stale:
        log(f"requeued {stale} job(s) left processing by an earlier run")

    while not stopping:
        job = db.claim(conn)
        if job is None:
            if once:
                log(f"queue empty: {db.counts(conn)}")
                return
            time.sleep(IDLE_POLL)
            continue

        log(f"job {job['job_id']}: {job['shortcode']} (attempt {job['attempts']})")
        try:
            result = run_job(conn, job)
            db.finish(conn, job["job_id"])
            log(f"  done: {result['status']} as {result['type']} (tier {result['tier']}) - {result.get('summary', '')}")
        except RateLimited as e:
            wait = max(e.retry_after, 60)
            db.postpone(conn, job["job_id"], wait, str(e))
            log(f"  rate limited, back in the queue in {wait:.0f}s")
        except Exception as e:
            outcome = db.fail(conn, job["job_id"], f"{type(e).__name__}: {e}")
            log(f"  error: {type(e).__name__}: {e} -> {outcome}")
            traceback.print_exc(file=sys.stderr)

        if not stopping:
            time.sleep(DELAY)


def stop(signum, frame):
    global stopping
    stopping = True
    log("stopping after the current reel")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    work(once="--once" in sys.argv)
