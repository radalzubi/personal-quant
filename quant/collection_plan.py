"""Choose complete polling tasks within per-run, per-host and UTC-day limits."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from .store import atomic

VENUE = "external-api.kalshi.com"
# Independent allocations prevent an active book or a failing source from taking
# the entire venue allowance before another program's deadline.
LIMITS = {"weather": 120, "cpi": 64, "lifecycle": 36, "reference": 20}


@dataclass(frozen=True)
class Task:
    name: str
    host: str
    calls: int
    interval: int
    lane: str
    priority: int
    action: object


def schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS poll_task(name TEXT PRIMARY KEY, attempted TEXT, success INTEGER)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS poll_usage(day TEXT, lane TEXT, count INTEGER, PRIMARY KEY(day,lane))"
    )


def elapsed(a, b):
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def choose(db, clock, tasks, available=32):
    schema(db)
    day = clock[:10]
    hosts = Counter(
        dict(db.execute("SELECT host,count FROM requests WHERE day=?", (day,)))
    )
    lanes = Counter(
        dict(db.execute("SELECT lane,count FROM poll_usage WHERE day=?", (day,)))
    )
    previous = {r[0]: (r[1], r[2]) for r in db.execute("SELECT * FROM poll_task")}
    due, selected, deferred = [], [], {}
    for t in tasks:
        interval = t.interval
        last, success = previous.get(t.name, (None, None))
        if last and not success:
            interval = min(interval, 3600) if t.priority > 1 else min(interval, 900)
        if last and elapsed(last, clock) < interval:
            deferred[t.name] = "waiting for next poll"
        else:
            due.append((t, last or ""))
    followups = 0
    for t, _ in sorted(due, key=lambda item: (item[0].priority, item[1], item[0].name)):
        if t.lane == "lifecycle" and followups >= 2:
            deferred[t.name] = "deferred to next settlement rotation"
            continue
        if (
            t.calls > available
            or hosts[t.host] + t.calls > 240
            or (t.host == VENUE and lanes[t.lane] + t.calls > LIMITS[t.lane])
        ):
            deferred[t.name] = "deferred for request budget"
            continue
        if t.lane == "lifecycle":
            followups += 1
        selected.append(t)
        available -= t.calls
        hosts[t.host] += t.calls
        if t.host == VENUE:
            lanes[t.lane] += t.calls
    return selected, deferred


def before_request(db, day, host, lane):
    # Called inside the same write transaction as the host increment. A crash or
    # simultaneous manual collection cannot give back an already attempted call.
    if host != VENUE or lane is None:
        return
    row = db.execute(
        "SELECT count FROM poll_usage WHERE day=? AND lane=?", (day, lane)
    ).fetchone()
    if row and row[0] >= LIMITS[lane]:
        raise ValueError("daily research lane exhausted")
    db.execute(
        "INSERT INTO poll_usage VALUES(?,?,1) ON CONFLICT(day,lane) DO UPDATE SET count=count+1",
        (day, lane),
    )
