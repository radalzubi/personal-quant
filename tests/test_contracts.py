import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from quant.collect import seed
from quant.store import connect, evidence, record, unpack, put
from quant.rules import bounds
from quant.eligibility import exact_weather, contract_risks
from quant.scanner import solve
from quant.settlement_extra import tsa_week, football_team, tennis, selected_combo
from quant.history import station_days
from quant.research import run
from quant.validation import score


# These integration assertions compare exact values from the private December 7 archive.
requires_market_archive = unittest.skipUnless(
    (Path(__file__).resolve().parents[1] / "evidence/followup_03.source.json").is_file(),
    "Requires the original captured market evidence",
)


class ContractTests(unittest.TestCase):
    def test_discretion_and_corrections(self):
        self.assertEqual(
            football_team(3299, False, False, None, True, False, False),
            ("reference required", None),
        )
        self.assertEqual(
            football_team(3300, False, False, None, True, False, False),
            ("interpretation required", None),
        )
        self.assertEqual(
            football_team(3301, False, False, None, True, False, False), ("fixed", D(1))
        )
        self.assertEqual(
            football_team(3299, False, True, None, False, True, False),
            ("fixed", D(".5")),
        )
        self.assertEqual(
            football_team(3299, False, True, None, False, True, True), ("fixed", D(0))
        )
        self.assertEqual(
            tennis("half", "fair price"), ("conflicting authorities", None)
        )
        self.assertEqual(
            selected_combo([("no", D(".60")), ("yes", D(".60"))]), ("fixed", D(".24"))
        )
        self.assertEqual(selected_combo([("yes", None)]), ("reference required", None))
        r = [
            ("Mon", "2026-01-02", 100),
            ("Tue", "2026-01-03", 110),
            ("Mon", "2026-01-04", 120),
            ("Tue", "2026-01-07", 900),
        ]
        self.assertEqual(tsa_week(r, "2026-01-06"), 115)
        self.assertEqual(tsa_week([], "2026-01-06"), None)

    def test_bounded_solver_and_market_equivalence(self):
        legs = [
            dict(ticker=k, cost=D(".45"), capacity=D(1), rule_group="ab", liquidity=k)
            for k in ("B yes", "A no")
        ]
        normal = [[1, 0], [0, 1], [1, 1]]
        self.assertEqual(D(solve(legs, normal)["best_worst_case_net_usd"]), D(".10"))
        self.assertEqual(
            D(solve(legs, normal + [[0, 0]])["best_worst_case_net_usd"]), 0
        )
        for patch in (
            {"liquidity": "B yes"},
            {"rule_group": "another date"},
            {"capacity": D(".5")},
        ):
            with self.assertRaises(ValueError):
                solve([legs[0], dict(legs[1], **patch)], normal)
        with self.assertRaises(ValueError):
            solve(legs, normal, trial_cap=3)

    @requires_market_archive
    def test_forward_scoring_requires_complete_preclose_predictions(self):
        from unittest.mock import patch
        from quant.store import canonical

        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "test.sqlite")
            seed(db)
            source = evidence(db, "2026-12-07T19:24:00Z")["event", "KXHIGHNY-26DEC08"]
            event = unpack(source)
            markets = event["event"]["markets"]
            for i, market in enumerate(markets):
                market.update(status="finalized", result="yes" if i == 0 else "no")
            outcome = "2026-12-10T12:00:00.000Z"
            put(
                db,
                "event",
                event["event"]["event_ticker"],
                "fixture://finalization",
                canonical(event),
                outcome,
            )
            before = "2026-12-08T23:00:00.000Z"
            after_written_cutoff = "2026-12-09T05:15:00.000Z"

            def forecast(market, generated_at):
                with patch("quant.store.now", return_value=generated_at):
                    return record(
                        db,
                        "NYC weather",
                        before,
                        [source],
                        {"fixture_clock": generated_at, "ticker": market["ticker"]},
                        {
                            "market": market["ticker"],
                            "probability": 0.25,
                            "cohort_context": "fixture-1",
                            "midpoint": 0.5,
                        },
                    )

            from quant.cohorts import register
            early = [forecast(m,before) for m in markets[:-1]]
            late = forecast(markets[-1],after_written_cutoff)
            with patch("quant.store.now", return_value=after_written_cutoff):
                register(db,source,before,[*early,late],"fixture",[source["id"]])
            self.assertEqual(score(db, outcome)["settled_event_days"], 0)
            last = forecast(markets[-1],before)
            with patch("quant.store.now", return_value=before):
                register(db,source,before,[*early,last],"fixture",[source["id"]])
            result = score(db,outcome)
            self.assertEqual(result["settled_event_days"],1)
            self.assertIsNone(result["market_brier"])
            self.assertEqual(result["archived_midpoint_diagnostic"]["brier"],.25)
            self.assertAlmostEqual(result["brier"], (0.75**2 + 5 * 0.25**2) / 6)
            db.close()

    @requires_market_archive
    def test_public_docs_prior_day_and_snapshot_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "s")
            seed(db)
            clock = db.execute("SELECT max(seen) FROM receipt").fetchone()[0]
            rows = evidence(db, clock)
            self.assertEqual(
                len(station_days(rows["historical_weather", "KXHIGHNY"])), 33
            )
            self.assertTrue(
                rows["governing_pdf", "GLOBALTEMPERATURE"]["data"].startswith(b"%PDF-")
            )
            m = unpack(rows["event", "KXHIGHNY-26DEC08"])["event"]["markets"][-1]
            s = unpack(rows["series", "KXHIGHNY"])["series"]
            self.assertTrue(exact_weather(m, D("52.1")))
            self.assertFalse(exact_weather(m, 52))
            stable = contract_risks(m, s, None)[0]
            document_hashes = [
                rows["governing_pdf", name]["hash"]
                for name in ("general", "GLOBALTEMPERATURE")
            ]
            reviewed = contract_risks(m, s, None, document_hashes)[0]
            self.assertNotEqual(
                reviewed,
                contract_risks(m, s, None, [document_hashes[0], "replacement"])[0],
            )
            review = dict(
                rule_hash=stable,
                precision_confirmed=True,
                expiry_confirmed=True,
                fee_override_checked=True,
            )
            self.assertTrue(
                any("61 minutes" in x for x in contract_risks(m, s, review)[1])
            )
            self.assertTrue(
                contract_risks(dict(m, early_close_condition="amended"), s, review)[1]
            )
            run(db, clock)
            self.assertEqual(score(db, clock)["settled_event_days"], 0)
            db.close()
