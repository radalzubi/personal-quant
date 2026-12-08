import copy
import gzip
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from quant import jobs
from quant.collect import ingest, seed
from quant.filing_study import run_study
from quant.forward import submit_experiments
from quant.macro_study import evaluate
from quant.macro_score import score
from quant.observatory import Mechanism, payoff, timeline
from quant.store import canonical, connect, evidence, unpack


# These integration assertions compare exact values from the private December 7 archive.
requires_market_archive = unittest.skipUnless(
    (Path(__file__).resolve().parents[1] / "evidence/followup_03.source.json").is_file(),
    "Requires the original captured market evidence",
)


class ResearchWorkflows(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "data.sqlite"
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        seed(self.db)
        self.clock = self.db.execute("select max(seen) from receipt").fetchone()[0]
        self.rows = evidence(self.db, self.clock)

    @requires_market_archive
    def test_public_filings_and_chronological_macro(self):
        study = run_study(self.db, self.clock, self.rows)
        self.assertEqual(
            (
                study["filings"],
                study["unambiguous_scores"],
                study["signal_direction_hits"],
                study["always_outperform_hits"],
            ),
            (9, 7, 5, 4),
        )
        self.assertEqual(len(study["unavailable"]), 2)
        self.assertTrue(
            all(
                row["outcome_fy"] == row["filing_year"] + 2
                and row["filing"] != row["outcome_filing"]
                for row in study["observations"]
            )
        )
        f = evaluate(self.db, self.clock, self.rows)
        self.assertEqual(len(f), 3)
        data = json.loads(
            self.db.execute(
                "SELECT result FROM attempt WHERE program='First-release CPI distribution'"
            ).fetchone()[0]
        )
        self.assertEqual(
            (data["included_issues"], data["walk_forward_releases"]), (32, 27)
        )
        self.assertEqual(data["missing_months"], ["2025-10", "2025-11"])
        inputs = copy.deepcopy(self.rows)
        inputs = {
            k: r
            for k, r in inputs.items()
            if k[0] != "cpi_release" or unpack(r)["period"] != "OCTOBER 2026"
        }
        evaluate(self.db, self.clock, inputs)
        changed = json.loads(
            self.db.execute(
                "SELECT result FROM attempt WHERE program='First-release CPI distribution' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
        )
        self.assertEqual(data["observations"][:-1], changed["observations"])
        submit_experiments(self.db, f, self.clock)
        submit_experiments(self.db, f, self.clock)
        self.assertEqual(
            self.db.execute(
                "select count(*) from paper_evaluation where outcome='rejected'"
            ).fetchone()[0],
            3,
        )
        self.assertEqual(
            self.db.execute("select count(*) from paper_order").fetchone()[0], 0
        )
        self.assertFalse(
            score(self.db, "2030-01-01T00:00:00Z")["scored_release_months"]
        )

    def test_scheduler_resumes_with_new_refresh_inside_existing_hour(self):
        jobs.schema(self.db)
        start = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        first = jobs.tick(self.db, start)
        self.db.execute("update job set state='completed' where id=?", (first,))
        resumed = jobs.tick(self.db, start + timedelta(minutes=15))
        self.assertNotEqual(first, resumed)
        self.assertIn("after-gap", self.db.execute("select key from job where id=?", (resumed,)).fetchone()[0])
        self.assertEqual(first, jobs.tick(self.db, start + timedelta(minutes=20)))
        self.assertEqual(self.db.execute("select count(*) from job where kind='refresh' and state='queued'").fetchone()[0], 1)

    @requires_market_archive
    def test_paper_rejects_prior_cycle_book_even_if_still_recent(self):
        from quant.forward import assess
        (_, ticker), row = next((k, v) for k, v in self.rows.items() if k[0] == "book")
        book = dict(row, representation="HTTP body")
        forecast = {"market": ticker, "paper": "experimental paper", "ask": ".50", "quantity": "1"}
        args = (self.db, "absent-admission", forecast, {("book",ticker):book}, row["seen"])
        _, rejected = assess(*args)
        _, captured = assess(*args, {book["id"]})
        self.assertTrue(any("this collection cycle" in r for r in rejected))
        self.assertFalse(any("this collection cycle" in r for r in captured))
        self.assertIn("missing admitted decision bound to forecast", captured)

    @requires_market_archive
    def test_sleep_recovery_requires_same_market_and_explicit_timer_job_receipts(self):
        from tools.recovery_audit import most_recent_sleep, verify
        jobs.schema(self.db)
        pair = most_recent_sleep(["2026-12-07 21:00:00 +0000 Sleep   Entering Sleep state",
                                  "2026-12-07 21:30:00 +0000 DarkWake  Background work",
                                  "2026-12-07 22:00:00 +0000 Wake  Wake from sleep"])
        self.assertEqual(pair[1].hour, 22)
        (_, ticker), book = next((k, v) for k, v in self.rows.items() if k[0] == "book")
        for i, stamp in enumerate(("2026-12-07T20:55:00.000Z", "2026-12-07T22:05:00.000Z")):
            job = jobs.enqueue(self.db,"refresh",f"timer/refresh/3600/{i}")
            self.db.execute("update job set state='running',started=? where id=?", (stamp,job))
            args = (self.db,"book",ticker,book["url"],book["data"],stamp,"HTTP body")
            ingest(*args)
            self.assertEqual(verify(self.db,pair)["status"], "unverified")
            ingest(*args,job_id=job)
            self.db.execute("update job set state='completed',finished=? where id=?", (stamp,job))
        result = verify(self.db, pair)
        self.assertEqual(result["status"],"verified")
        row, = result["paired_full_books"]
        self.assertNotEqual(row["before"]["receipt"],row["after"]["receipt"])
        self.assertNotEqual(row["before"]["job"],row["after"]["job"])

    @requires_market_archive
    def test_known_event_close_revision_is_bounded_and_not_a_trading_stop(self):
        from quant.lifecycle import due_weather, transitions
        from quant.eligibility import weather_times
        from quant.observatory import report
        key = "KXHIGHNY-26DEC08"
        original = self.rows["event", key]
        doc = unpack(original)
        market = doc["event"]["markets"][0]
        ticker = market["ticker"]
        written = weather_times(market)["written_cutoff"]
        self.assertEqual(due_weather(self.db, self.clock), [])
        self.assertIn(key, due_weather(self.db, written))
        changed = "2026-12-09T05:00:00.000Z"
        market["close_time"] = written
        rid = ingest(self.db, "event", key, original["url"], canonical(doc), changed, "fixture")
        self.assertFalse(transitions(self.db, key, written).get(ticker))
        delta = transitions(self.db, key, changed)[ticker]
        self.assertEqual(delta[-1]["after"]["receipt"], rid)
        timing = weather_times(market, delta)
        self.assertEqual(timing["observed_close_update"]["after"]["close"], written)
        self.assertIn("trading stopped is unconfirmed", timing["interpretation"])
        self.assertIsNone(timing["observed_status_update"])
        for m in doc["event"]["markets"]:
            m["status"] = "finalized"
        settled = "2026-12-09T08:00:00.000Z"
        ingest(self.db, "event", key, original["url"], canonical(doc), settled, "fixture")
        end = transitions(self.db, key, settled)[ticker]
        self.assertEqual(end[-1]["after"]["status"], "finalized")
        self.assertEqual(len(report(self.db, settled)["nyc_rest_transitions"][ticker]), 2)
        self.assertNotIn(key, due_weather(self.db, settled))
        market["status"] = "active"
        ingest(self.db, "event", key, original["url"], canonical(doc), settled, "fixture")
        self.assertIn("ordering is unknown", weather_times(market, transitions(self.db,key,settled)[ticker])["interpretation"])

    @requires_market_archive
    def test_supplement_spot_and_fee_authority(self):
        from quant.catalog import economics, inspect_package
        from quant.spot import evaluate as spot
        from quant.event_fees import resolve
        from quant.eligibility import weather_times

        package = inspect_package()
        self.assertEqual(package["counts"]["metadata_series"], 17518)
        self.assertEqual(package["counts"]["distinct_terms_urls"], 3482)
        self.assertEqual(
            package["governing_pdf_hash_matches"][
                "https://assets.kalshi.com/contract_terms/CPI.pdf"
            ],
            "CPI.pdf",
        )
        scenarios = economics(
            unpack(self.rows["supplement_manifest", "Settlement_Evidence_Manifest"])
        )
        self.assertEqual(
            Decimal(scenarios[0]["conditional_split_net_usdc"]), Decimal(".83294")
        )
        result = spot(self.db, self.clock, self.rows)
        self.assertLess(Decimal(result["gross_round_trip_usd"]), 0)
        self.assertIsNone(result["net_pnl_usd"])
        m = unpack(self.rows["event", "KXHIGHNY-26DEC08"])["event"]["markets"][0]
        t = weather_times(m)
        self.assertTrue(t["can_close_early"])
        self.assertLess(t["conservative_close"], t["api_scheduled_close"])
        self.assertIsNone(t["observed_close_update"])
        _, refs, risks = resolve(self.rows, m, self.clock)
        self.assertFalse(risks)
        self.assertIn("event_fees", [r["kind"] for r in refs])
        _, _, risks = resolve(self.rows, m, "2027-01-01T00:00:00Z")
        self.assertTrue(risks)

    def test_energy_walk_forward_and_coverage(self):
        from quant.energy import study

        outcome = study(self.db, self.clock, self.rows)
        self.assertEqual(outcome["matched_months"], 44)
        self.assertEqual(outcome["gas_months_without_degree_days"], ["2026-09"])
        for point in outcome["observations"]:
            self.assertLess(point["last_training_month"], point["month"])
        rows = copy.deepcopy(self.rows)
        gas = rows["energy_observation", "eia_residential_gas"]
        data = unpack(gas)
        data["months"]["2026-08"] += 100000
        gas["data"] = canonical(data).encode()
        # Isolate the altered fixture, preserving the real receipt and attempt hashes.
        gas["id"] = ingest(
            self.db,
            "energy_observation",
            gas["name"],
            "fixture://sensitivity",
            gas["data"],
            self.clock,
            "test fixture",
        )
        sensitivity = study(self.db, self.clock, rows)
        self.assertEqual(outcome["observations"][:-1], sensitivity["observations"][:-1])
        self.assertEqual(
            outcome["observations"][-1]["weather_adjusted"],
            sensitivity["observations"][-1]["weather_adjusted"],
        )

    @requires_market_archive
    def test_rule_version_and_unknown_scalar(self):
        fixed = payoff(
            Mechanism.MULTIPLIER, legs=[("no", Decimal(".2")), ("yes", Decimal(".25"))]
        )
        self.assertEqual(fixed.fixed, Decimal(".20"))
        unknown = payoff(Mechanism.MULTIPLIER, legs=[("no", None)])
        self.assertIsNone(unknown.fixed)
        self.assertIsNone(payoff(Mechanism.REFERENCE, scalar=".3").fixed)
        self.assertEqual(
            payoff(Mechanism.REFERENCE, scalar=".3", authority="official result").fixed,
            Decimal(".3"),
        )
        h = timeline(self.db, self.clock)
        self.assertTrue(any(v[-1]["binary_captured"] for v in h.values()))
        self.assertTrue(
            all(v[-1]["rule"]["fee_multiplier"] is not None for v in h.values())
        )
        m = self.rows["macro_market", "KXCPI-26NOV-T-0.2"]
        raw = unpack(m)
        raw.get("market", raw)["rules_secondary"] += " bounded correction fixture"
        later = "2030-01-01T00:00:00Z"
        ingest(
            self.db,
            "macro_market",
            m["name"],
            m["url"],
            canonical(raw),
            later,
            "test fixture",
        )
        new = timeline(self.db, later)[m["name"]]
        self.assertNotEqual(new[-1]["version"], h[m["name"]][-1]["version"])
        self.assertEqual(timeline(self.db, self.clock)[m["name"]], h[m["name"]])

    def test_raw_correction_gap_restart_and_verified_archive(self):
        url = "https://www.bls.gov/news.release/cpi.nr0.htm"
        template = (
            "8:30 a.m. (ET) Thursday, December 10, 2026 USDL-26-9999 "
            "CONSUMER PRICE INDEX - NOVEMBER 2026 The Consumer Price Index for All Urban Consumers (CPI-U) increased {} percent on a seasonally adjusted basis."
        )
        first, second = "2026-12-10T13:31:00Z", "2026-12-10T13:35:00Z"
        for t, v in [(first, "0.3"), (first, "0.3"), (second, "0.4")]:
            ingest(
                self.db,
                "bls_bulletin",
                "CPI",
                url,
                template.format(v).encode(),
                t,
                "test transport",
            )
        issue = evidence(self.db, first)["cpi_release", "USDL-26-9999"]
        from quant.bulletin import original_headlines

        self.assertEqual(unpack(issue)["pct"], 0.3)
        self.assertEqual(
            unpack(original_headlines(self.db, second)["NOVEMBER 2026"])["pct"], 0.3
        )
        self.assertEqual(
            unpack(evidence(self.db, second)["cpi_release", "USDL-26-9999"])["pct"], 0.4
        )
        self.assertEqual(
            self.db.execute(
                "select count(*) from receipt where kind='bls_bulletin'"
            ).fetchone()[0],
            2,
        )
        jobs.schema(self.db)
        t = datetime(2026, 12, 7, 20, tzinfo=timezone.utc)
        jobs.tick(self.db, t)
        c = connect(self.path)
        try:
            jobs.tick(c, t + timedelta(hours=10))
            self.assertIn(
                "require fresh REST",
                c.execute(
                    "select reason from incident where source='scheduler'"
                ).fetchone()[0],
            )
            out = jobs.archive(c, self.path)
            for day in out:
                f = next((self.path.parent / "depth-archive").glob(day["day"] + "*.gz"))
                self.assertEqual(
                    hashlib.sha256(gzip.decompress(f.read_bytes())).hexdigest(),
                    day["sha256"],
                )
            self.assertEqual(out, jobs.archive(c, self.path))
        finally:
            c.close()
