"""Private local FRED CSV replay. No index data redistribution or orders."""

import argparse, csv, io, json
from pathlib import Path
from statistics import mean
from datetime import date
from .store import connect, put, record, now, evidence


def evaluate(db, path):
    raw = path.read_bytes()
    observations = {}
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        day = date.fromisoformat(r["observation_date"])
        if r["SP500"].strip() in ("", "."):
            continue
        v = float(r["SP500"])
        if not 0 < v < 1e8:
            raise ValueError("invalid index level")
        if day in observations:
            raise ValueError("duplicate date")
        observations[day] = v
    days = sorted(observations)
    if len(days) < 62:
        raise ValueError("insufficient index observations")
    v = [observations[d] for d in days]
    wins = [b > a for a, b in zip(v, v[1:])]
    briers = [
        ((1 + sum(wins[i - 60 : i])) / 62 - wins[i]) ** 2 for i in range(60, len(wins))
    ]
    t = now()
    put(
        db,
        "index",
        "SP500",
        "https://fred.stlouisfed.org/series/SP500",
        raw,
        t,
        representation="operator-supplied FRED CSV; local personal use",
    )
    r = evidence(db, t, "index")["index", "SP500"]
    outcome = {
        "state": "evaluated retrospectively",
        "rows": len(days),
        "from": str(days[0]),
        "through": str(days[-1]),
        "scored_days": len(briers),
        "brier": mean(briers),
        "constant_half_brier": 0.25,
        "reasons": [
            "Price index without dividends; no tradable instrument or executable depth. Source vintage is the imported file."
        ],
    }
    record(
        db,
        "Equity index control",
        t,
        [r],
        {"window": 60, "model": "smoothed rolling up-frequency"},
        outcome,
    )
    return outcome


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("csv", type=Path)
    p.add_argument("--db", type=Path, required=True)
    a = p.parse_args()
    print(json.dumps(evaluate(connect(a.db), a.csv), indent=2))
