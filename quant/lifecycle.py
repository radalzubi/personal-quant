"""Compare the exchange's reported schedule and market status across point-in-time REST snapshots."""
from collections import defaultdict
from datetime import datetime, timedelta
from .store import evidence, instant, unpack


def transitions(db, event, cutoff):
    """Only report changes actually present on two retained receipts for the same market."""
    clock = instant(cutoff)
    query = """SELECT r.*,b.data FROM receipt r JOIN blob b ON b.hash=r.hash
               WHERE r.kind='event' AND r.name=? AND r.seen<=? AND r.valid<=?
               ORDER BY r.seen,r.id"""
    previous = {}
    histories = defaultdict(list)
    for row in db.execute(query, (event, clock, clock)):
        for m in unpack(row)["event"]["markets"]:
            ticker = m["ticker"]
            point = dict(close=instant(m["close_time"]), status=m["status"],
                         seen=row["seen"], receipt=row["id"])
            before = previous.get(ticker)
            if before and (before["close"], before["status"]) != (point["close"], point["status"]):
                histories[ticker].append({"before": before, "after": point,
                                          "chronological": before["seen"] < point["seen"]})
            previous[ticker] = point
    return histories


def due_weather(db, clock):
    """Continue following a known event when it disappears from the open-event listing."""
    from .eligibility import weather_times

    clock = instant(clock)
    start = instant((datetime.fromisoformat(clock) - timedelta(hours=48)).isoformat())
    pending = []
    for (_, event), receipt in evidence(db, clock, "event").items():
        if not event.startswith("KXHIGHNY-"):
            continue
        for m in unpack(receipt)["event"]["markets"]:
            if m["status"] in ("finalized", "settled"):
                continue
            cutoff = weather_times(m)["conservative_close"]
            if start <= cutoff <= clock:
                pending.append((receipt["seen"], event))
                break
    return [event for _, event in sorted(pending)[:2]]
