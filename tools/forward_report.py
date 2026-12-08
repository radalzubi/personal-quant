"""Recompute the committed CPI study and coverage from a read-only snapshot of a ledger."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant import macro_score, portfolio, release_watch, store


def verify(path):
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as src, closing(sqlite3.connect(":memory:")) as db:
        src.backup(db)
        db.row_factory = sqlite3.Row
        store.check(db)
        clock = store.now()
        result = release_watch.report(db, clock)
        manifests = []
        for observation in result["observations"]:
            period = observation["period"]
            payload = release_watch.checked_proof(db, period)
            proof = json.loads(payload)
            ids = proof["input_receipts"]
            history = db.execute(
                """SELECT r.*,b.data FROM receipt r JOIN blob b USING(hash)
                WHERE kind='cpi_release' AND r.id IN (SELECT value FROM json_each(?)) ORDER BY valid""",
                (json.dumps(ids),),
            ).fetchall()
            calendar = db.execute(
                """SELECT * FROM receipt WHERE kind='cpi_calendar'
                AND id IN (SELECT value FROM json_each(?))""",
                (json.dumps(ids),),
            ).fetchone()
            if calendar is None or any(
                max(r["valid"], r["seen"]) > proof["input_cutoff"]
                for r in [calendar, *history]
            ):
                raise ValueError("forecast input unavailable at original cutoff")
            rebuilt = release_watch.forecasts(history, period)
            if any(proof["forecast"][k] != v for k, v in rebuilt.items()):
                raise ValueError("forecast differs from recomputation")
            expected_file = ROOT / "evidence/commitments" / (period + "-cpi.sha256")
            expected = (
                expected_file.read_text().split()[0] if expected_file.exists() else None
            )
            manifests.append(
                dict(
                    period=period,
                    training_issues=len(history),
                    input_receipts=len(ids),
                    calendar_receipt=calendar["id"],
                    calendar_source=calendar["url"],
                    calendar_representation=calendar["representation"],
                    reproduced_frozen_points_and_distributions=True,
                    matches_release_commitment=(
                        expected == store.digest(payload) if expected else None
                    ),
                    code_hash=proof["code_sha256"],
                )
            )
        return dict(
            checked=clock,
            release_forecasts=result,
            proofs=manifests,
            paired_market_comparison=macro_score.score(db, clock),
            drawdown=portfolio.drawdown(db, clock),
            source_receipts=db.execute("SELECT count(*) FROM receipt").fetchone()[0],
            paper_checks=[
                dict(r)
                for r in db.execute(
                    "SELECT outcome,count(*) AS observations,count(DISTINCT market) AS contracts FROM paper_evaluation GROUP BY outcome"
                )
            ],
            fills=db.execute(
                "SELECT count(*) FROM journal WHERE reason='paper depth match'"
            ).fetchone()[0],
            registered_weather_cohorts=db.execute(
                "SELECT count(*) FROM weather_cohort"
            ).fetchone()[0],
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    output = json.dumps(verify(args.db), indent=2) + "\n"
    if args.out:
        args.out.write_text(output)
    else:
        print(output, end="")
