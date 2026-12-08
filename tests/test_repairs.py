"""Regression cases use synthetic inputs and leave the operator ledger untouched."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from quant.cohorts import register
from quant.operator_config import persist, settings
from quant.schedule import configuration
from quant.store import canonical, connect, evidence, instant, put, record, ROOT
from quant.validation import score


def cohort_case(db, day, quote_age, split=False):
    def stamp(hours=0, seconds=0):
        return instant((day + timedelta(hours=hours, seconds=seconds)).isoformat())

    event = "KXHIGHNY-" + day.strftime("%y%b%d").upper()
    markets = [
        dict(
            ticker=event + "-B" + str(i),
            event_ticker=event,
            close_time=stamp(23),
            status="active",
            result="",
        )
        for i in range(6)
    ]
    data = {
        "event": {
            "event_ticker": event,
            "series_ticker": "KXHIGHNY",
            "markets": markets,
        }
    }
    put(db, "event", event, "fixture", canonical(data), stamp())
    source = evidence(db, stamp(), "event")["event", event]
    ids = []
    with patch("quant.store.now", return_value=stamp(12)):
        for i, m in enumerate(markets):
            mt = m["ticker"]
            seen = stamp(12, -quote_age)
            book = put(
                db,
                "book",
                mt,
                "fixture",
                canonical(
                    {
                        "orderbook_fp": {
                            "yes_dollars": [[".4", "2"]],
                            "no_dollars": [[".4", "2"]],
                        }
                    }
                ),
                seen,
            )
            context = "B" if split and i == 5 else "A"
            ids.append(
                record(
                    db,
                    "NYC weather",
                    stamp(12),
                    [source, {"id": book}],
                    dict(context=context, ticker=mt),
                    dict(
                        market=mt,
                        cohort_context=context,
                        probability=0.8 if i == 0 else 0.04,
                        midpoint=0.5,
                        quote_seen=seen,
                    ),
                )
            )
        cohort = register(db, source, stamp(12), ids, "fixture", [source["id"]])
        if cohort:
            assert (
                register(db, source, stamp(12), ids, "fixture", [source["id"]])
                == cohort
            )
    for i, m in enumerate(markets):
        m.update(status="finalized", result="yes" if i == 0 else "no")
    put(db, "event", event, "fixture", canonical(data), stamp(24))
    return cohort


class Repairs(unittest.TestCase):
    def test_cohort_selection_and_paired_intervals(self):
        db = connect(":memory:")
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for n in range(35):
            day = start + timedelta(days=n)
            self.assertIsNone(cohort_case(db, day, 3600, split=True))

        def result():
            return score(db, "2026-05-01T00:00:00.000Z")

        self.assertEqual(result()["settled_event_days"], 0)
        for n in range(35, 70):
            self.assertTrue(cohort_case(db, start + timedelta(days=n), 3600))
        stale = result()
        self.assertEqual(stale["archived_midpoint_diagnostic"]["days"], 35)
        self.assertEqual(stale["timely_paired_events"], [])
        self.assertTrue(
            all(
                item["interval"] is None
                for item in stale["paired_model_minus_market_block_interval"].values()
            )
        )
        for n in range(70, 105):
            self.assertTrue(cohort_case(db, start + timedelta(days=n), 5))
        timely = result()
        self.assertEqual(len(timely["timely_paired_events"]), 35)
        self.assertEqual(timely["settled_event_days"], 70)
        self.assertAlmostEqual(timely["paired_model_minus_market_brier"], -0.242)
        for item in timely["paired_model_minus_market_block_interval"].values():
            self.assertAlmostEqual(item["interval"][0], -0.242)
        db.close()

    def test_bounded_official_notice_ingest_and_counterexample(self):
        from quant.collect import ingest
        from quant.policy_notice import study

        db = connect(":memory:")
        seen = "2026-12-08T04:00:00.000Z"
        statement = b"<p>January 29, 2025</p><h1>Federal Reserve issues FOMC statement</h1><p>For release at 2:00 p.m. EST</p><p>The Committee decided to maintain the target range for the federal funds rate at 4-1/4 to 4-1/2 percent.</p>"
        root = ingest(
            db,
            "policy_statement",
            "FOMC-2025-01-29",
            "fixture",
            statement,
            seen,
            "fixture",
        )
        rates = ingest(
            db,
            "effr_csv",
            "EFFR",
            "fixture",
            b"observation_date,EFFR\n2025-01-28,4.33\n2025-01-30,4.33\n",
            seen,
            "fixture",
        )
        self.assertFalse(evidence(db, "2025-01-31T15:00:00Z"))
        rows = evidence(db, seen)
        self.assertEqual(
            json.loads(rows["policy_notice", "FOMC-2025-01-29"]["data"])["raw_receipt"],
            root,
        )
        self.assertEqual(
            json.loads(rows["policy_reference", "EFFR"]["data"])["raw_receipt"], rates
        )
        aid = study(db, seen, rows)
        result = json.loads(
            db.execute("SELECT result FROM attempt WHERE id=?", (aid,)).fetchone()[0]
        )
        self.assertEqual(result["midpoint_mae_bp"], 4.5)
        self.assertEqual(result["persistence_mae_bp"], 0)
        self.assertEqual(result["paper"], "vetoed")
        db.close()

    def test_concurrent_collectors_cannot_overspend_last_request(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from io import BytesIO
        from quant.collect import Collector, API
        from quant.collection_plan import schema, VENUE

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.sqlite"
            db = connect(path)
            schema(db)
            clock = "2026-12-08T00:00:00.000Z"
            db.execute("INSERT INTO requests VALUES(?,?,239)", (clock[:10], VENUE))
            db.close()
            barrier = Barrier(2)

            def last_request(_):
                conn = connect(path)
                try:
                    collector = Collector(conn, "synthetic")
                    collector.lane = "reference"
                    barrier.wait(timeout=5)
                    with patch.object(
                        collector.client,
                        "open",
                        return_value=BytesIO(
                            b'{"market_settled_ts":"2026-12-08T00:00:00Z"}'
                        ),
                    ):
                        collector.get("cutoff", "kalshi", API + "/historical/cutoff")
                    return "captured"
                except ValueError as err:
                    return str(err)
                finally:
                    conn.close()

            with (
                patch("quant.collect.now", return_value=clock),
                ThreadPoolExecutor(2) as pool,
            ):
                self.assertCountEqual(
                    pool.map(last_request, range(2)),
                    ["captured", "daily host request budget reached"],
                )
            db = connect(path)
            self.assertEqual(
                db.execute("SELECT count FROM requests").fetchone()[0], 240
            )
            self.assertEqual(
                db.execute("SELECT count FROM poll_usage").fetchone()[0], 1
            )
            db.close()

    def test_operator_configuration_without_shell_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp, "PATH": os.environ["PATH"]}
            location = Path(tmp).resolve() / "custom operator"
            with patch.dict(
                os.environ,
                {
                    **env,
                    "PQ_HOME": str(location),
                    "PQ_SEC_CONTACT": "operator@example.test",
                    "UNRELATED_SECRET": "test-only",
                },
                clear=True,
            ):
                persist(settings())
            with patch.dict(os.environ, env, clear=True):
                cfg = configuration()
                self.assertEqual(
                    cfg["ProgramArguments"][-2:],
                    ["--db", str(location / "research.sqlite")],
                )
                self.assertEqual(
                    cfg["EnvironmentVariables"]["PQ_SEC_CONTACT"],
                    "operator@example.test",
                )
                self.assertNotIn("UNRELATED_SECRET", cfg["EnvironmentVariables"])
                self.assertEqual(
                    subprocess.check_output(
                        [sys.executable, "-m", "quant.operator_config"],
                        cwd=ROOT,
                        env=env,
                        text=True,
                    ).strip(),
                    str(location),
                )
                for args in (
                    ["quant", "status"],
                    ["quant.jobs", "research"],
                    ["quant.jobs", "status"],
                ):
                    subprocess.run(
                        [sys.executable, "-m", *args],
                        cwd=ROOT,
                        env=env,
                        check=True,
                        capture_output=True,
                    )
                db = connect(location / "research.sqlite")
                self.assertEqual(
                    db.execute("select state from job").fetchone()[0], "completed"
                )
                db.close()
                self.assertFalse(
                    (
                        Path(tmp)
                        / "Library/Application Support/PersonalQuant/research.sqlite"
                    ).exists()
                )
