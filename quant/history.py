from collections import defaultdict
from datetime import datetime
from statistics import median, mean
from decimal import Decimal as D
from .store import unpack, record


def station_days(row):
    groups = defaultdict(list)
    for m in unpack(row)["markets"]:
        groups[m["event_ticker"]].append(m)
    samples = []
    for event, markets in groups.items():
        if (
            len({m["ticker"] for m in markets}) != 6
            or sum(m["result"] == "yes" for m in markets) != 1
        ):
            continue
        if any(
            m["status"] != "finalized"
            or "New York City (CLINYC)" not in m["rules_primary"]
            or "The Weather Company" not in m["rules_primary"]
            or not m["settlement_ts"]
            for m in markets
        ):
            continue
        values = {D(m["expiration_value"]) for m in markets if m["expiration_value"]}
        if len(values) != 1 or not all(m["expiration_value"] for m in markets):
            continue
        date = datetime.strptime(event.split("-")[1], "%y%b%d").date()
        samples.append(
            (date, float(values.pop()), max(m["settlement_ts"] for m in markets))
        )
    return sorted(samples)


def evaluate(db, clock, rows):
    r = rows.get(("historical_weather", "KXHIGHNY"))
    if not r:
        return
    samples = station_days(r)
    errors = []
    for i, (day, high, _) in enumerate(samples):
        # Decisions at 00:00 New York time, with a one-day purge. Only previously finalized labels.
        prior = [
            h
            for d, h, settled in samples[:i]
            if (day - d).days > 1 and settled[:10] < day.isoformat()
        ]
        if len(prior) >= 7:
            errors.append(abs(median(prior[-7:]) - high))
    result = {
        "state": "evaluated retrospectively",
        "complete_station_days": len(samples),
        "raw_market_rows": len(unpack(r)["markets"]),
        "scored_days": len(errors),
        "median_forecast_MAE_F": mean(errors) if errors else None,
        "reasons": [
            "One label per complete six-strike station-day. A partial page boundary is excluded.",
            "Trailing seven eligible highs, one-day purge. Archive was observed after the event dates. No claim of historical fills.",
        ],
    }
    record(
        db,
        "Station history",
        clock,
        [r],
        {
            "station": "CLINYC",
            "method": "seven eligible settled daily highs; expanding walk-forward",
        },
        result,
    )
    portal = rows.get(("settlement_portal", "CLINYC"))
    if portal:
        import re

        body = portal["data"].decode()
        date = re.search(r"Climate observations for (\w+ \d+, \d{4})", body)
        value = re.search(r'row "New York City NYC (-?\d+(?:\.\d+)?) ', body)
        if date and value:
            target = datetime.strptime(date[1], "%B %d, %Y").date()
            confirmed = next((s for s in samples if s[0] == target), None)
            if confirmed:
                record(
                    db,
                    "Settlement reconciliation",
                    clock,
                    [r, portal],
                    {"station": "CLINYC", "day": str(target)},
                    {
                        "state": "matched"
                        if confirmed[1] == float(value[1])
                        else "discrepancy",
                        "station_day": str(target),
                        "venue_F": confirmed[1],
                        "portal_F": float(value[1]),
                        "reasons": [
                            "Comparison of venue expiration value and a designated-source observation. No pre-close forecast was archived for this event."
                        ],
                    },
                )
