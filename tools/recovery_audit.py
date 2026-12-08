"""Correlate macOS sleep records and scheduled native full-depth receipts on the same market."""
import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant.store import instant, now


def most_recent_sleep(lines):
    event = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})\s+(Sleep|Wake)\s+")
    pending = None
    pair = None
    for line in lines:
        match = event.match(line)
        if not match:
            continue
        stamp = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S %z")
        if match[2] == "Sleep":
            pending = stamp
        elif pending is not None and pending < stamp:
            pair = pending, stamp
            pending = None
    return pair


def matching_books(db, begin, end):
    return db.execute("""SELECT r.name AS market,r.id AS receipt,r.seen,j.id AS job FROM job j
        JOIN job_receipt link ON link.job_id=j.id
        JOIN receipt r ON r.id=link.receipt_id AND r.seen BETWEEN j.started AND j.finished
        WHERE j.kind='refresh' AND j.key LIKE 'timer/refresh/%' AND j.state IN ('completed','degraded')
        AND r.kind='book' AND r.representation='HTTP body' AND r.seen BETWEEN ? AND ?
        ORDER BY r.seen,r.id""", (instant(begin.isoformat()), instant(end.isoformat()))).fetchall()


def verify(db, pair):
    sleep, wake = pair
    before = {r["market"]: dict(r) for r in matching_books(db, sleep-timedelta(hours=2), sleep)}
    after = {}
    for r in matching_books(db, wake, wake+timedelta(hours=2)):
        after.setdefault(r["market"], dict(r))
    matched = [{"before": before[k], "after": after[k]} for k in sorted(before.keys() & after.keys())
               if before[k]["job"] != after[k]["job"]]
    return {"sleep": instant(sleep.isoformat()), "wake": instant(wake.isoformat()),
            "pre_sleep_markets": len(before), "post_wake_markets": len(after),
            "paired_full_books": matched, "status": "verified" if matched else "unverified",
            "scope": "Matching native REST book receipts from distinct timer-tagged collection jobs within two hours on either side of the latest system sleep/wake."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("PQ_HOME", Path.home()/"Library/Application Support/PersonalQuant")) / "research.sqlite")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = {"at": now(), "status": "unverified"}
    try:
        data = subprocess.run(["/usr/bin/pmset", "-g", "log"], capture_output=True, text=True, timeout=15, check=True)
        pair = most_recent_sleep(data.stdout.splitlines())
        if pair is None:
            raise ValueError("No completed macOS Sleep/Wake pair visible in pmset log")
        with sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True) as db:
            db.row_factory = sqlite3.Row
            result.update(verify(db,pair))
        if not result["paired_full_books"]:
            result["blocker"] = "No matching before-and-after native depth receipts from scheduled collection jobs"
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        result["blocker"] = str(exc)
    args.out.write_text(json.dumps(result, indent=2)+"\n")
    print(json.dumps(result))
    return 0 if result["status"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())
