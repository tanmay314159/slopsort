"""slopsort command line.

  python slopsort.py add <url> [<url> ...]   queue reels (duplicates are skipped)
  python slopsort.py add -f links.txt         queue every Instagram link in a file
  python slopsort.py list [status]            jobs, newest first (pending/processing/done/failed)
  python slopsort.py show <shortcode>         the sorted item for a reel
  python slopsort.py retry [job_id]           requeue failed jobs
  python slopsort.py work [--once]            run the worker (--once: stop when the queue is empty)
  python slopsort.py bot                      run the Telegram bot together with the worker
  python slopsort.py handle [shortcode]       (re)run type handlers: geocode, calendar, sticker (default: all)
  python slopsort.py resort [shortcode ...]   sort reels again (default: every reel filed as other or unsorted)
  python slopsort.py ask "question"           ask about your saved reels ("a sports anime", "a chicken recipe")
  python slopsort.py web [--host 0.0.0.0]     local web UI on port 8321 (map, events, recipes, watchlist, inbox)
"""
import json
import re
import sys
from pathlib import Path

import db
from fetch_reel import URL_PATTERN, get_shortcode


def cmd_add(conn, args):
    urls = []
    if args[:1] == ["-f"]:
        text = open(args[1]).read()
        urls = [m.group(0) for m in re.finditer(r"https?://(?:www\.)?instagram\.com/\S+", text)]
    else:
        urls = args
    added = 0
    for url in urls:
        if not URL_PATTERN.search(url):
            print(f"skip (not a reel/post link): {url}")
            continue
        shortcode = get_shortcode(url)
        _, job_id, created = db.enqueue(conn, url, shortcode)
        added += created
        print(f"{'queued' if created else 'already queued'}: {shortcode} (job {job_id})")
    print(f"{added} new, queue: {db.counts(conn)}")


def cmd_list(conn, args):
    sql = """SELECT j.id, j.status, j.attempts, j.run_after, j.error, r.shortcode, i.type, i.status AS item_status, i.summary
             FROM jobs j JOIN reels r ON r.id = j.reel_id LEFT JOIN items i ON i.reel_id = r.id"""
    params = []
    if args:
        sql += " WHERE j.status = ?"
        params.append(args[0])
    for row in conn.execute(sql + " ORDER BY j.id DESC LIMIT 50", params):
        line = f"{row['id']:>4}  {row['status']:<10} {row['shortcode']:<14}"
        if row["type"]:
            line += f" {row['type']:<9} {row['item_status']:<8} {(row['summary'] or '')[:60]}"
        elif row["status"] == "pending" and row["attempts"]:
            line += f" retry after {row['run_after']}"
        if row["status"] == "failed" and row["error"]:
            line += f" {row['error'][:80]}"
        print(line)
    print(f"queue: {db.counts(conn)}")


def cmd_show(conn, args):
    row = conn.execute(
        """SELECT r.url, r.owner, i.* FROM reels r LEFT JOIN items i ON i.reel_id = r.id WHERE r.shortcode = ?""",
        (args[0],),
    ).fetchone()
    if not row:
        sys.exit(f"no reel {args[0]}")
    data = dict(row)
    data["fields"] = json.loads(data["fields"]) if data.get("fields") else None
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_retry(conn, args):
    n = db.retry(conn, int(args[0]) if args else None)
    print(f"requeued {n} job(s)")


def cmd_handle(conn, args):
    import handlers
    sql = "SELECT r.id, r.shortcode, i.type FROM reels r JOIN items i ON i.reel_id = r.id WHERE i.status = 'sorted'"
    params = []
    if args:
        sql += " AND r.shortcode = ?"
        params.append(args[0])
    for row in conn.execute(sql, params).fetchall():
        print(f"{row['shortcode']:<14} {row['type']:<10} {handlers.apply(conn, row['id'])}")


def cmd_resort(conn, args):
    """Run the cascade again on downloaded reels, e.g. after a new type was added. Reuses transcripts."""
    import handlers
    from pipeline import process
    sql = """SELECT r.id, r.shortcode, r.folder FROM reels r JOIN items i ON i.reel_id = r.id"""
    if args:
        rows = conn.execute(sql + f" WHERE r.shortcode IN ({','.join('?' * len(args))})", args).fetchall()
    else:
        rows = conn.execute(sql + " WHERE i.type = 'other' OR i.status = 'unsorted'").fetchall()
    for row in rows:
        folder = Path(row["folder"] or Path(__file__).resolve().parent / "downloads" / row["shortcode"])
        result = process(folder)
        db.save_item(conn, row["id"], result)
        out = handlers.apply(conn, row["id"])
        print(f"{row['shortcode']:<14} {result['type']:<9} {result['status']:<8} {out}")
    if not rows:
        print("nothing to sort again")


def cmd_ask(conn, args):
    import ask
    result = ask.ask(conn, " ".join(args))
    print(result["answer"])
    for item in result["items"]:
        print(f"  {item['kind']:<7} {item['title']}  {item['url']}")


def main():
    if len(sys.argv) < 2 or sys.argv[1] in {"-h", "--help", "help"}:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "work":
        import signal
        import worker
        signal.signal(signal.SIGINT, worker.stop)
        signal.signal(signal.SIGTERM, worker.stop)
        worker.work(once="--once" in args)
        return
    if cmd == "bot":
        import signal
        import bot
        import worker

        def stop(signum, frame):
            bot.stop_event.set()
            worker.stop(signum, frame)

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        bot.run()
        return
    if cmd == "web":
        import web
        host = args[args.index("--host") + 1] if "--host" in args else "127.0.0.1"
        web.serve(host=host)
        return
    commands = {"add": cmd_add, "list": cmd_list, "show": cmd_show, "retry": cmd_retry, "handle": cmd_handle, "resort": cmd_resort, "ask": cmd_ask}
    if cmd not in commands:
        sys.exit(__doc__)
    conn = db.connect()
    commands[cmd](conn, args)


if __name__ == "__main__":
    main()
