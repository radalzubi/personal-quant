"""Prospective event-level scores. A reconstructed forecast is never promoted to a live forecast."""

from datetime import datetime, timedelta
from math import log
from statistics import mean
from .store import evidence, unpack, record
import json


def folds(events, test_start, test_end, gap_days=1):
    start = datetime.fromisoformat(test_start)
    end = datetime.fromisoformat(test_end)
    grouped = {}
    for event, ticker, when in events:
        grouped.setdefault(event, []).append((ticker, datetime.fromisoformat(when)))
    train, test = [], []
    for group in grouped.values():
        earliest = min(t for _, t in group)
        latest = max(t for _, t in group)
        if latest < start - timedelta(days=gap_days):
            train.extend(k for k, _ in group)
        elif start <= earliest and latest < end:
            test.extend(k for k, _ in group)
    return train, test


def paired_interval(blocks):
    """Overlapping consecutive-day blocks; do not join observations across missing dates."""
    from datetime import datetime
    from random import Random
    import math

    differences = sorted(
        (
            datetime.strptime(k.rsplit("-", 1)[1], "%y%b%d").date(),
            mean(row[0] - row[1] for row in values),
        )
        for k, values in blocks.items()
    )
    out = {}
    for width in (3, 7):
        windows = [
            differences[i : i + width]
            for i in range(len(differences) - width + 1)
            if (differences[i + width - 1][0] - differences[i][0]).days == width - 1
        ]
        result = {
            "block_days": width,
            "observed_windows": len(windows),
            "interval": None,
        }
        if len(differences) >= max(20, 4 * width) and len(windows) >= 4 * width:
            rng = Random(618 + width)
            samples = []
            for _ in range(1000):
                draw = [
                    v
                    for _ in range(math.ceil(len(differences) / width))
                    for _, v in rng.choice(windows)
                ]
                samples.append(mean(draw[: len(differences)]))
            samples.sort()
            result["interval"] = [samples[24], samples[974]]
        out[str(width)] = result
    return out


def score(db, clock):
    from .paper import fresh
    from .rules import NY, target_date
    from datetime import time
    from .store import instant

    events = list(evidence(db, clock, "event").values())
    blocks, attempt_ids = {}, []
    comparisons = {
        k: []
        for k in (
            "station_base_rate",
            "market_aware_scenario",
            "timely_midpoint",
            "timely_model",
        )
    }
    eligible_finalized = 0
    for r in events:
        event = unpack(r)["event"]
        markets = event["markets"]
        if (
            event["series_ticker"] != "KXHIGHNY"
            or len({m["ticker"] for m in markets}) != 6
            or len(markets) != 6
            or sum(m.get("result") == "yes" for m in markets) != 1
            or any(
                m["status"] != "finalized" or m.get("result") not in ("yes", "no")
                for m in markets
            )
        ):
            continue
        eligible_finalized += 1
        entries, ids = [], []
        auxiliary = {k: [] for k in comparisons}
        for m in markets:
            deadline = instant(m["close_time"])
            if "11:59 PM local time" in m["early_close_condition"]:
                written = datetime.combine(target_date(m), time(23, 59), NY)
                deadline = min(deadline, instant(written.isoformat()))
            a = db.execute(
                """SELECT a.*,g.timestamp AS generated_at FROM attempt a JOIN generated g ON a.id=g.attempt_id
                WHERE a.program='NYC weather' AND json_extract(a.result,'$.market')=?
                AND a.asof<? AND g.timestamp<? AND json_type(a.result,'$.probability') IS NOT NULL
                AND json_type(a.result,'$.midpoint') IS NOT NULL
                ORDER BY g.timestamp,a.rowid LIMIT 1""",
                (m["ticker"], deadline, min(r["seen"], deadline)),
            ).fetchone()
            if not a:
                break
            f = json.loads(a["result"])
            y = int(m["result"] == "yes")
            p, q = [min(1 - 1e-9, max(1e-9, f[k])) for k in ("probability", "midpoint")]
            entries.append(
                (
                    (p - y) ** 2,
                    (q - y) ** 2,
                    -log(p if y else 1 - p),
                    -log(q if y else 1 - q),
                )
            )
            if f.get("quote_seen") and fresh(f["quote_seen"], a["generated_at"], 30):
                f["timely_midpoint"] = q
                f["timely_model"] = p
            for label in comparisons:
                if isinstance(f.get(label), (int, float)):
                    auxiliary[label].append((f[label] - y) ** 2)
            ids.append(a["id"])
        if len(entries) == len(markets):
            blocks[event["event_ticker"]] = entries
            attempt_ids.extend(ids)
            for label, values in auxiliary.items():
                if len(values) == len(markets):
                    comparisons[label].append(mean(values))
    result = {
        "state": "insufficient"
        if len(blocks) < 50
        else "evaluation pending independent review",
        "settled_event_days": len(blocks),
        "observed_complete_binary_settlements": eligible_finalized,
        "missing_preclose_forecast_days": eligible_finalized - len(blocks),
        "comparison_policy": "Model and timely midpoint require all six books to be within 30 seconds of generation. Other midpoint scores use the archived decision cutoff.",
        "matched_baselines": {
            k: {"complete_days": len(v), "brier": mean(v) if v else None}
            for k, v in comparisons.items()
        },
        "paired_model_minus_market_block_interval": paired_interval(blocks),
        "review_threshold": "50 complete station-days triggers review only; independence, calibration and economics require separate evidence.",
        "reasons": [
            "Only complete six-strike event-days with all forecasts generated before the earliest documented close and first observation of settlement. One weight per day."
        ],
    }
    if blocks:
        for i, label in enumerate(
            ("brier", "market_brier", "log_loss", "market_log_loss")
        ):
            result[label] = mean(mean(v[i] for v in group) for group in blocks.values())
    record(
        db,
        "Forward weather validation",
        clock,
        events,
        {"minimum_events": 50, "scored_attempt_ids": sorted(attempt_ids)},
        result,
    )
    return result
