"""Score the announced policy corridor midpoint against overnight transactions."""

from datetime import date
from decimal import Decimal as D
from statistics import mean
from .store import record, unpack


def study(db, clock, rows):
    notices = [r for (k, _), r in rows.items() if k == "policy_notice"]
    if not notices:
        return
    rates = rows.get(("policy_reference", "EFFR"))
    rules = rows.get(("instrument_reference", "CBOT-22"))
    references = unpack(rates)["percent_by_date"] if rates else {}
    cases, missing = [], []
    for receipt in sorted(notices, key=lambda r: r["valid"]):
        n = unpack(receipt)
        prior, target = n["baseline_observation"], n["target_observation"]
        if not prior < n["publication"][:10] < target:
            raise ValueError("invalid policy event horizon")
        if prior not in references or target not in references:
            missing.append(target)
            continue
        baseline, actual = map(D, (references[prior], references[target]))
        forecast = (D(n["lower_pct"]) + D(n["upper_pct"])) / 2
        cases.append(
            dict(
                published=n["publication"],
                notice_first_seen=receipt["seen"],
                notice_id=receipt["id"],
                target_day=target,
                baseline_day=prior,
                midpoint_pct=str(forecast),
                last_published_pct=str(baseline),
                outcome_pct=str(actual),
                outcome_receipt=rates["id"],
                dissent=n["dissent"],
                midpoint_error_bp=float(abs(forecast - actual) * 100),
                persistence_error_bp=float(abs(baseline - actual) * 100),
            )
        )
    result = dict(
        state="retrospective notice evaluation",
        notice_count=len(notices),
        expected_notice_count=len(WINDOWS),
        missing_notices=sorted(set(WINDOWS)-{r["name"].removeprefix("FOMC-") for r in notices}),
        instrument_rules_receipt=rules["id"] if rules else None,
        scored=len(cases),
        missing_outcome_or_baseline=missing,
        cases=cases,
        midpoint_mae_bp=mean(x["midpoint_error_bp"] for x in cases) if cases else None,
        persistence_mae_bp=mean(x["persistence_error_bp"] for x in cases)
        if cases
        else None,
        model_worse_than_persistence=[
            x["target_day"]
            for x in cases
            if x["midpoint_error_bp"] > x["persistence_error_bp"]
        ],
        target="Next business day's transaction-based NY Fed effective federal funds rate, in percent.",
        baseline="Previous business day's EFFR, scheduled to be published before the afternoon statement.",
        source_independence="FOMC sets the corridor. NY Fed measures overnight trades. FRED republishes the NY Fed series and counts as one outcome source.",
        paper="vetoed",
        reasons=[
            "Four consecutive scheduled decisions; retrospective latest-vintage rate extracts. First-publication rate vintages are unavailable.",
            "CBOT 30-Day Federal Funds futures settle on a calendar-month average. A one-day EFFR estimate alone cannot value that payout.",
            "Executable pre/post-announcement depth, position margin and account-specific costs unavailable. No simulated order.",
        ],
    )
    return record(
        db,
        "FOMC notice to overnight funding rate",
        clock,
        notices + [r for r in (rates, rules) if r],
        {
            "model": "announced corridor midpoint",
            "interval": "first business day following decision",
            "version": 1,
        },
        result,
    )


# An explicitly bounded historical panel of four consecutive scheduled decisions.
WINDOWS = {
    "2024-09-18": ("2024-09-17", "2024-09-19"),
    "2024-11-07": ("2024-11-06", "2024-11-08"),
    "2024-12-18": ("2024-12-17", "2024-12-19"),
    "2025-01-29": ("2025-01-28", "2025-01-30"),
}


def decode_statement(key, raw):
    import re
    from datetime import datetime
    from fractions import Fraction
    from .bulletin import Text
    from .rules import NY
    from .store import instant

    day = key.removeprefix("FOMC-")
    prior, target = WINDOWS[day]
    parser = Text()
    parser.feed(raw.decode("utf-8"))
    body = " ".join(" ".join(parser.parts).split())
    heading = re.search(
        r"(\w+ \d{1,2}, \d{4}) Federal Reserve issues FOMC statement", body
    )
    time = re.search(r"For release at (\d+):(\d+) p\.m\. (EDT|EST)", body)
    bounds = re.search(
        r"target range for the federal funds rate (?:by [\d/]+ percentage point[s]? to|at) ([\d/-]+) to ([\d/-]+) percent",
        body,
    )
    if not (heading and time and bounds):
        raise ValueError("unrecognized policy statement")
    publication = datetime.strptime(heading[1], "%B %d, %Y").replace(
        hour=int(time[1]) % 12 + 12, minute=int(time[2]), tzinfo=NY
    )
    if publication.date().isoformat() != day or publication.tzname() != time[3]:
        raise ValueError("release identity or timezone mismatch")

    def pct(value):
        f = sum(Fraction(x) for x in value.split("-"))
        return str(D(f.numerator) / D(f.denominator))

    dissent = re.search(
        r"Voting against (?:this|the) (?:monetary policy )?action was .*?meeting\.|Voting against (?:this|the) action was .*?percent\.",
        body,
    )
    if "Voting against" in body and not dissent:
        raise ValueError("unrecognized dissent wording")
    return dict(
        publication=instant(publication.isoformat()),
        baseline_observation=prior,
        target_observation=target,
        lower_pct=pct(bounds[1]),
        upper_pct=pct(bounds[2]),
        dissent=dissent[0] if dissent else "No recorded vote against the decision.",
    )


def decode_rates(raw):
    import csv, io

    targets = {d for pair in WINDOWS.values() for d in pair}
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if set(rows.fieldnames or []) != {"observation_date", "EFFR"}:
        raise ValueError("unexpected funding-rate table")
    values = {
        r["observation_date"]: str(D(r["EFFR"]))
        for r in rows
        if r["observation_date"] in targets and r["EFFR"] not in ("", ".")
    }
    if not values or not all(D(v).is_finite() for v in values.values()):
        raise ValueError("no finite rates in panel")
    return dict(
        percent_by_date=values, publisher="Federal Reserve Bank of New York via FRED"
    )


def refresh(db):
    from .collect import Collector
    from .store import now

    c = Collector(db)
    work = [
        (
            "policy_statement",
            "FOMC-" + d,
            "https://www.federalreserve.gov/newsevents/pressreleases/monetary"
            + d.replace("-", "")
            + "a.htm",
        )
        for d in WINDOWS
    ]
    work.append(
        (
            "effr_csv",
            "EFFR",
            "https://fred.stlouisfed.org/graph/fredgraph.csv?id=EFFR&cosd=2024-09-17&coed=2025-01-30",
        )
    )
    result = {}
    for k, name, url in work:
        try:
            c.get(k, name, url)
            result[name] = "captured"
        except (OSError, ValueError) as err:
            result[name] = str(err)
            db.execute(
                "INSERT INTO incident VALUES(?,?,?)", (now(), name, str(err)[:180])
            )
    return result


if __name__ == "__main__":
    import argparse, json
    from pathlib import Path
    from .operator_config import settings
    from .store import connect, evidence, now
    from .collect import seed

    p = argparse.ArgumentParser()
    p.add_argument("--db", type=Path, default=settings().database)
    p.add_argument("--refresh", action="store_true")
    args = p.parse_args()
    db = connect(args.db)
    try:
        seed(db)
        transport = refresh(db) if args.refresh else {}
        clock = now()
        aid = study(db, clock, evidence(db, clock))
        out = json.loads(
            db.execute("SELECT result FROM attempt WHERE id=?", (aid,)).fetchone()[0]
        )
        print(json.dumps({"transport": transport, "result": out}, indent=2))
    finally:
        db.close()
