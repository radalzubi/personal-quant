import argparse
import fcntl
import json
import os
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from .store import connect, now, instant, check
from .collect import seed, Collector
from .research import run
from .dashboard import html


from .http_ui import serve


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "replay",
            "collect",
            "discover",
            "dashboard",
            "serve",
            "desk",
            "verify",
            "stop",
            "status",
            "score",
            "freeze-cpi",
            "cpi-status",
            "cpi-proof",
            "mark-paper",
        ],
    )
    from .operator_config import settings
    parser.add_argument("--db", type=Path, default=settings().database)
    parser.add_argument("--refresh-books",action="store_true",help="request fresh weather and CPI books within existing quotas")
    parser.add_argument("--as-of")
    parser.add_argument("--period", help="CPI reference month, YYYY-MM, for cpi-proof")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    args.db = args.db.expanduser().resolve()
    if args.command in ("collect","freeze-cpi","mark-paper") and args.as_of:
        parser.error("--as-of applies only to historical reads and replay")
    db = connect(args.db)
    if args.command == "mark-paper":
        from .portfolio import snapshot
        try:
            print(json.dumps(snapshot(db),indent=2))
        finally:
            db.close()
        return
    if args.command == "cpi-proof":
        from .release_watch import checked_proof
        if not args.period or not args.out:
            parser.error("cpi-proof requires --period and --out")
        try:
            args.out.write_bytes(checked_proof(db,args.period).encode())
        finally:
            db.close()
        return
    if args.command in ("freeze-cpi","cpi-status"):
        from .release_watch import freeze, report
        try:
            seed(db)
            result=freeze(db) if args.command=="freeze-cpi" else report(db,args.as_of or now())
            output=json.dumps(result,indent=2)
            if args.out:
                args.out.write_text(output+"\n")
            print(output)
        finally:
            db.close()
        return
    if args.command in ("collect", "replay", "dashboard", "serve", "desk", "score"):
        lock = (args.db.parent / "research.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        seed(db)
        if args.command == "collect":
            collector = Collector(db, os.environ.get("PQ_SEC_CONTACT"), os.environ.get("PQ_COLLECTION_JOB"),args.refresh_books)
            print(json.dumps(collector.run(), indent=2))
            from .release_watch import freeze
            print(json.dumps(freeze(db)))
        clock = (
            instant(args.as_of)
            if args.as_of
            else db.execute("SELECT max(seen) FROM receipt").fetchone()[0]
        )
        if args.command == "collect":
            clock = now()
        results = run(db, clock, collector.captured_receipts if args.command=="collect" else ())
        if args.command == "collect":
            from .forward import submit_experiments

            submit_experiments(db, results, clock, collector.captured_receipts)
            from .portfolio import snapshot
            snapshot(db)
        from .validation import score

        score(db, clock)
        from .macro_score import score as score_cpi

        score_cpi(db, clock)
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    if args.command == "discover":
        from .discovery import audit

        print(json.dumps(audit(db), indent=2))
    elif args.command == "desk":
        import errno, urllib.request

        origin = "http://127.0.0.1:" + str(args.port)
        # Bind first. Reuse only a verified Personal Quant instance.
        try:
            serve(db, args.port, args.open)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                try:
                    with urllib.request.build_opener(
                        urllib.request.ProxyHandler({})
                    ).open(origin + "/identity", timeout=1) as r:
                        identity = r.read(128)
                except OSError:
                    identity = b""
                from .http_ui import ledger_identity
                if identity == ledger_identity(args.db).encode():
                    if args.open:
                        webbrowser.open(origin)
                    return
            if exc.errno not in (errno.EPERM, errno.EACCES, errno.EADDRINUSE):
                raise
            target = args.db.parent / "Dashboard.html"
            target.write_text(html(db))
            print(
                "Interactive listener unavailable:",
                exc,
                ". Saved offline dashboard at",
                target,
            )
            if args.open:
                webbrowser.open(target.resolve().as_uri())
    elif args.command == "serve":
        serve(db, args.port, args.open)
    elif args.command == "stop":
        db.execute("UPDATE config SET value='1' WHERE name='stop'")
    elif args.command == "dashboard":
        target = args.out or args.db.parent / "Dashboard.html"
        target.write_text(html(db))
        print(target)
    elif args.command == "verify":
        check(db)
        print("SQLite integrity, foreign keys and content hashes verified.")
    else:
        for table in ("receipt", "attempt", "decision", "paper_order", "journal"):
            print(table, db.execute("SELECT count(*) FROM " + table).fetchone()[0])
    db.close()


if __name__ == "__main__":
    main()
