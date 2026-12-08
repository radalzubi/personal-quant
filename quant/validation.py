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
    from .eligibility import weather_times
    from .store import instant

    clock = instant(clock)
    events = list(evidence(db, clock, "event").values())
    paired, archived, model_losses, cohorts = {}, {}, [], []
    auxiliary = {"station_base_rate": [], "market_aware_scenario": []}
    finalized = 0
    for source in events:
        event = unpack(source)["event"]
        markets = event["markets"]
        outcomes = {m["ticker"]: int(m.get("result") == "yes") for m in markets}
        if (
            event["series_ticker"] != "KXHIGHNY"
            or len(outcomes) != 6
            or len(markets) != 6
            or sum(outcomes.values()) != 1
            or any(
                m["status"] != "finalized" or m.get("result") not in ("yes", "no")
                for m in markets
            )
        ):
            continue
        finalized += 1
        target = event["event_ticker"]
        first_result = db.execute(
            """SELECT min(r.seen) FROM receipt r JOIN blob b USING(hash),
             json_each(CAST(b.data AS TEXT),'$.event.markets') m WHERE r.kind='event' AND r.name=?
             AND r.seen<=? AND json_extract(m.value,'$.result') IN ('yes','no')""",
            (target, clock),
        ).fetchone()[0]
        stop = min(
            first_result or source["seen"],
            *(weather_times(m)["conservative_close"] for m in markets),
        )
        for row in db.execute(
            "SELECT * FROM weather_cohort WHERE event=? AND sealed<? AND cutoff<? ORDER BY sealed,id",
            (target, stop, stop),
        ):
            cohort = json.loads(row["payload"])
            if (
                not cohort.get("collection_receipts")
                or row["sealed"] >= cohort["earliest_close"]
                or row["sealed"] < row["cutoff"]
            ):
                continue
            preds = {}
            for member in cohort["members"]:
                if not row["cutoff"] <= member["timestamp"] <= row["sealed"]:
                    break
                a = db.execute(
                    "SELECT result FROM attempt WHERE id=?", (member["id"],)
                ).fetchone()
                f = json.loads(a[0])
                p = f.get("probability")
                if not isinstance(p, (int, float)) or not 0 <= p <= 1:
                    break
                preds[member["market"]] = f, member
            if preds.keys() != outcomes.keys():
                continue
            cohorts.append(row["id"])
            day, quotes, timely = [], [], True
            controls = {key: [] for key in auxiliary}
            for ticker, (f, member) in preds.items():
                y = outcomes[ticker]
                p = f["probability"]
                day.append(((p - y) ** 2, -log(max(1e-9, p if y else 1 - p))))
                q = f.get("midpoint")
                if isinstance(q, (int, float)) and 0 <= q <= 1:
                    quotes.append(
                        (
                            (p - y) ** 2,
                            (q - y) ** 2,
                            -log(max(1e-9, p if y else 1 - p)),
                            -log(max(1e-9, q if y else 1 - q)),
                        )
                    )
                stamp = f.get("quote_seen")
                bound = (
                    stamp
                    and db.execute(
                        """SELECT b.data FROM receipt JOIN blob b USING(hash) WHERE kind='book' AND name=? AND seen=?
                    AND id IN (SELECT value FROM json_each(?))""",
                        (ticker, stamp, member["inputs"]),
                    ).fetchone()
                )
                if bound and fresh(stamp, row["sealed"], 30):
                    from .books import levels

                    book_data = json.loads(bound[0])
                    bids, asks = (
                        levels(book_data, "yes", False),
                        levels(book_data, "yes", True),
                    )
                    timely = (
                        timely
                        and bool(bids and asks)
                        and q == float((bids[0][0] + asks[0][0]) / 2)
                    )
                else:
                    timely = False
                for k in controls:
                    if isinstance(f.get(k), (int, float)):
                        controls[k].append((f[k] - y) ** 2)
            model_losses.append(day)
            if len(quotes) == 6:
                archived[target] = quotes
                if timely:
                    paired[target] = quotes
            for k, v in controls.items():
                if len(v) == 6:
                    auxiliary[k].append(mean(v))
            break

    def metric(groups, index):
        return (
            mean(mean(r[index] for r in group) for group in groups) if groups else None
        )

    result = dict(
        state="insufficient"
        if len(paired) < 50
        else "evaluation pending independent review",
        settled_event_days=len(model_losses),
        observed_complete_binary_settlements=finalized,
        missing_preclose_forecast_days=finalized - len(model_losses),
        brier=metric(model_losses, 0),
        log_loss=metric(model_losses, 1),
        market_brier=metric(paired.values(), 1),
        market_log_loss=metric(paired.values(), 3),
        archived_midpoint_diagnostic={
            "days": len(archived),
            "brier": metric(archived.values(), 1),
        },
        timely_paired_events=sorted(paired),
        scored_cohort_ids=cohorts,
        paired_model_minus_market_brier=mean(
            mean(r[0] - r[1] for r in g) for g in paired.values()
        )
        if paired
        else None,
        paired_model_minus_market_block_interval=paired_interval(paired),
        comparison_policy="First registered complete forecast per station-day before settlement and close. All six bound books must be within 30 seconds of the cohort seal for paired comparisons.",
        review_threshold="Fifty matched event-days triggers review of dependence, calibration and economics.",
        reasons=[
            "Unregistered legacy forecasts are retained for audit. They cannot establish a prospective decision cohort."
        ],
    )
    result["matched_baselines"] = {
        k: {"complete_days": len(v), "brier": mean(v) if v else None}
        for k, v in auxiliary.items()
    }
    for k, i in (("timely_model", 0), ("timely_midpoint", 1)):
        result["matched_baselines"][k] = {
            "complete_days": len(paired),
            "brier": metric(paired.values(), i),
        }
    record(
        db,
        "Forward weather validation",
        clock,
        events,
        {"minimum_events": 50, "cohorts": cohorts},
        result,
    )
    return result
