"""Forward BLS release scoring with an explicit data-availability cutoff."""

from collections import defaultdict
import json
from statistics import mean
from .store import evidence, record, unpack


def score(db, clock):
    from .bulletin import original_headlines

    releases = original_headlines(db, clock)
    candidates = db.execute(
        """SELECT a.*,g.timestamp AS created FROM attempt a JOIN generated g ON g.attempt_id=a.id
        WHERE a.program='CPI threshold' AND a.asof<=? AND g.timestamp<=? ORDER BY g.timestamp,a.rowid""",
        (clock, clock),
    )
    first = {}
    for row in candidates:
        out = json.loads(row["result"])
        key = out["market"]
        if key in first:
            continue
        first[key] = (row, out)
    from .paper import fresh

    days = defaultdict(list)
    matched_days = defaultdict(list)
    used = []
    pending, late, unsupported = [], [], []
    inputs = {}
    for key, (a, f) in first.items():
        release = releases.get(f["expected_release_month"].upper())
        if not release:
            pending.append(key)
            continue
        if max(a["asof"], a["created"]) >= release["valid"]:
            late.append(key)
            continue
        at = evidence(db, a["asof"], "macro_market").get(("macro_market", key))
        if not at or at["id"] not in json.loads(a["inputs"]):
            unsupported.append(key)
            continue
        m = unpack(at)
        m = m.get("market", m)
        if (
            m.get("strike_type") != "greater"
            or max(a["asof"], a["created"]) >= m["close_time"]
        ):
            unsupported.append(key)
            continue
        y = int(float(unpack(release)["pct"]) > float(m["floor_strike"]))
        days[release["id"]].append(
            ((f["probability"] - y) ** 2, (f["midpoint"] - y) ** 2)
        )
        if f.get("quote_seen") and fresh(f["quote_seen"], a["created"], 30):
            matched_days[release["id"]].append(days[release["id"]][-1])
        used.append(a["id"])
        inputs.update({r["id"]: r for r in (at, release)})
    result = {
        "state": "insufficient" if not days else "prospective release scores",
        "distinct_forecast_contracts": len(first),
        "scored_release_months": len(days),
        "pending_contracts": pending,
        "generated_too_late": late,
        "unsupported_contracts": unsupported,
        "execution_time_matched_release_months": len(matched_days),
        "execution_time_matched_market_brier": mean(
            mean(y for _, y in v) for v in matched_days.values()
        )
        if matched_days
        else None,
        "execution_time_matched_model_brier": mean(
            mean(x for x, _ in v) for v in matched_days.values()
        )
        if matched_days
        else None,
        "midpoint_clock": "Unqualified market_brier uses the stored book. Matched metrics additionally require a book within 30 seconds of actual model generation.",
        "model_brier": mean(mean(x for x, _ in v) for v in days.values())
        if days
        else None,
        "market_brier": mean(mean(y for _, y in v) for v in days.values())
        if days
        else None,
        "reasons": [
            "Score the first registered forecast per strike against the ordinary first monthly announcement. Weight releases equally. Venue settlement and any shutdown fallback require independent reconciliation."
        ],
    }
    record(
        db,
        "Forward CPI validation",
        clock,
        inputs.values(),
        {
            "eligible_forecasts": sorted(used),
            "candidate_forecasts": sorted(v[0]["id"] for v in first.values()),
        },
        result,
    )
    return result
