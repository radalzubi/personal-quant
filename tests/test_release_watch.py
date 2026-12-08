"""Exercise registration, matching, embargo and first-release clocks with isolated ledgers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from quant import jobs, macro_score, macro_study, release_watch as watch, store
from quant.collect import API, ingest

T = "2026-12-08T16:00:00.000Z"
DUE = "2026-12-10T13:30:00.000Z"
SEEN = "2026-12-10T13:32:00.000Z"
EVENT = "KXCPI-26NOV"
BULLETIN = "https://www.bls.gov/news.release/cpi.nr0.htm"


class ReleaseWatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ledger.sqlite"
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)
        for path in sorted((store.ROOT / "evidence").glob("USDL-*.source.json")):
            r = json.loads(path.read_text())
            ingest(
                self.db,
                r["kind"],
                r["key"],
                r["url"],
                r["body"].encode(),
                r["seen"],
                r["representation"],
            )

    def calendar(self, day="Dec. 10, 2026", seen=T):
        text = f"""<table><tr><th>Reference Month</th><th>Release Date</th><th>Release Time</th></tr>
            <tr><td>November 2026</td><td>{day}</td><td>08:30 AM</td></tr></table>"""
        return ingest(
            self.db,
            "bls_calendar",
            "CPI",
            watch.CALENDAR,
            text.encode(),
            seen,
            "HTTP body",
        )

    def bulletin(self, value="0.2", seen=SEEN, url=BULLETIN, note=""):
        text = f"""8:30 a.m. (ET) Thursday, December 10, 2026 USDL-26-9999
            CONSUMER PRICE INDEX - NOVEMBER 2026
            The Consumer Price Index for All Urban Consumers (CPI-U) rose {value} percent
            in November on a seasonally adjusted basis. {note}"""
        return ingest(
            self.db, "bls_bulletin", "CPI", url, text.encode(), seen, "HTTP body"
        )

    def test_registration_is_atomic_and_portable_after_restart(self):
        self.calendar()

        def register(_):
            with closing(store.connect(self.path)) as db:
                return watch.freeze(db)

        # Each connection competes for the first, pre-release registration.
        with patch("quant.store.now", return_value=T), ThreadPoolExecutor(
            max_workers=2
        ) as pool:
            results = list(pool.map(register, range(2)))
        self.assertEqual(
            {r["state"] for r in results}, {"registered", "already registered"}
        )
        self.assertEqual(len({r["commitment"] for r in results}), 1)
        payload = watch.checked_proof(self.db, "2026-11")
        self.assertEqual(store.digest(payload), results[0]["commitment"])
        f = json.loads(payload)["forecast"]
        self.assertEqual(f["training_issues"], 32)
        self.assertAlmostEqual(f["point_pp"], 0.299593044765, places=10)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM cpi_registration")
        with closing(store.connect(self.path)) as restarted:
            store.check(restarted)
            self.assertEqual(watch.checked_proof(restarted, "2026-11"), payload)
        self.assertFalse(watch.report(self.db, "2026-12-07T20:00:00Z")["observations"])
        self.assertEqual(
            watch.report(self.db, DUE)["observations"][0]["state"],
            "scheduled time passed; headline unavailable",
        )
        self.bulletin(url="https://example.test/not-bls", seen="2026-12-10T13:30:01Z")
        self.bulletin()
        self.assertEqual(
            watch.report(self.db, "2026-12-10T13:31:59Z")["scored_release_months"], 0
        )
        report = watch.report(self.db, SEEN)
        self.assertEqual(report["scored_release_months"], 1)
        self.assertAlmostEqual(
            report["mean_losses"]["baseline"]["absolute_error_pp"], 0.2
        )
        self.assertAlmostEqual(
            report["mean_losses"]["model"]["absolute_error_pp"],
            abs(f["point_pp"] - 0.2),
        )
        self.assertEqual(
            watch.losses(0.2, {"0.2": 1}, 0.2),
            dict(absolute_error_pp=0, brier=0, crps_pp=0),
        )
        self.bulletin(value="0.8", seen="2026-12-11T13:32:00Z", note="reissued")
        self.assertEqual(
            watch.report(self.db, "2026-12-12T13:30:00Z")["observations"],
            report["observations"],
        )

    def test_upgrade_recovers_only_committed_registration_and_preserves_operator_history(
        self,
    ):
        self.calendar()
        with patch("quant.store.now", return_value=T):
            reg = watch.freeze(self.db)
        with closing(store.connect(Path(self.tmp.name) / "existing.sqlite")) as target:
            marker = store.put(
                target, "control", "local", "offline", b"operator history", T
            )
            watch.restore_registrations(self.db, target, {"2026-11": "other-digest"})
            self.assertFalse(
                target.execute("SELECT 1 FROM cpi_registration").fetchone()
            )
            for _ in range(2):
                watch.restore_registrations(
                    self.db, target, {"2026-11": reg["commitment"]}
                )
            self.assertEqual(
                watch.checked_proof(target, "2026-11"),
                watch.checked_proof(self.db, "2026-11"),
            )
            self.assertTrue(
                target.execute("SELECT 1 FROM receipt WHERE id=?", (marker,)).fetchone()
            )
            self.assertEqual(
                target.execute("SELECT COUNT(*) FROM attempt").fetchone()[0], 1
            )
            store.check(target)

    def test_schedule_change_stale_calendar_and_embargo_rollback(self):
        self.calendar(seen="2026-12-05T14:00:00Z")
        with patch("quant.store.now", return_value=T):
            self.assertEqual(watch.freeze(self.db)["state"], "blocked")
        self.calendar("Dec. 15, 2026")
        self.assertEqual(jobs.cadence(self.db, datetime.fromisoformat(DUE)), 3600)
        self.assertEqual(
            jobs.cadence(self.db, datetime.fromisoformat("2026-12-15T13:30:00Z")), 300
        )
        self.calendar(seen="2026-12-08T16:00:01Z")
        with patch(
            "quant.store.now", side_effect=["2026-12-10T13:29:59.000Z"] * 2 + [DUE]
        ):
            with self.assertRaisesRegex(ValueError, "window closed"):
                watch.freeze(self.db)
        self.assertFalse(self.db.execute("SELECT 1 FROM cpi_registration").fetchone())
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM attempt WHERE program=?", (watch.PROGRAM,)
            ).fetchone()
        )
        self.assertEqual(
            watch.report(self.db, SEEN)["months_without_registration"], ["2026-11"]
        )

    def test_first_copy_marked_reissued_is_excluded(self):
        self.calendar()
        with patch("quant.store.now", return_value=T):
            watch.freeze(self.db)
        self.bulletin(note="This release was reissued.")
        result = watch.report(self.db, SEEN)
        self.assertEqual(result["scored_release_months"], 0)
        self.assertIn("correction notice", result["observations"][0]["state"])

    def markets(self, book_seen=T):
        self.calendar()
        markets = [
            dict(
                ticker=EVENT + "-T" + str(v),
                event_ticker=EVENT,
                floor_strike=v,
                strike_type="greater",
                market_type="binary",
                status="active",
                title="Test threshold",
                result="",
                rules_primary=f"If the CPI increases by more than {v}% (single-decimal) in November 2026.",
                rules_secondary="Fixture ordinary monthly headline",
                open_time="2026-12-01T12:00:00Z",
                close_time="2026-12-10T13:29:00Z",
                latest_expiration_time="2026-12-12T13:30:00Z",
            )
            for v in (0.1, 0.2, 0.3)
        ]
        event = dict(event_ticker=EVENT, series_ticker="KXCPI", markets=markets)

        def save(kind, key, path, body, seen=T):
            return ingest(
                self.db,
                kind,
                key,
                API + path,
                store.canonical(body).encode(),
                seen,
                "HTTP body",
            )

        captured = {
            save(
                "event",
                EVENT,
                "/events/" + EVENT + "?with_nested_markets=true",
                {"event": event},
            )
        }
        s = dict(
            ticker="KXCPI",
            last_updated_ts=T,
            fee_multiplier=1,
            fee_type="quadratic",
            contract_terms_url="https://assets.kalshi.com/contract_terms/CPI.pdf",
        )
        save("series", "KXCPI", "/series/KXCPI", {"series": s})
        save("fees", "KXCPI", "/series/fee_changes", {"series_fee_change_arr": []})
        for m in markets:
            key = m["ticker"]
            captured.add(save("macro_market", key, "/markets/" + key, {"market": m}))
            captured.add(
                save(
                    "book",
                    key,
                    "/markets/" + key + "/orderbook?depth=10",
                    {
                        "orderbook_fp": {
                            "yes_dollars": [["0.40", "2"]],
                            "no_dollars": [["0.50", "3"]],
                        }
                    },
                    book_seen,
                )
            )
        rows = store.evidence(self.db, T)
        forecasts = macro_study.evaluate(self.db, T, rows)
        self.assertEqual(len(forecasts), 3)
        return rows, forecasts, captured

    @patch("quant.store.now", return_value=T)
    def test_market_comparison_needs_each_bound_book_and_complete_invocation(
        self, _clock
    ):
        rows, forecasts, captured = self.markets()
        macro_score.register(self.db, T, rows, forecasts, ())
        macro_score.register(self.db, T, rows, forecasts[1:], captured)
        missed = rows[("book", forecasts[0][1]["market"])]["id"]
        macro_score.register(self.db, T, rows, forecasts, captured - {missed})
        self.assertEqual(macro_score.score(self.db, T)["registered_events"], 0)
        self.assertEqual(
            macro_score.score(self.db, T)["unregistered_forecast_attempts"], 3
        )
        macro_score.register(self.db, T, rows, forecasts, captured)
        macro_score.register(self.db, T, rows, forecasts, captured)
        before = macro_score.score(self.db, T)
        self.assertEqual(
            (before["registered_events"], len(before["pending_contracts"])), (1, 3)
        )
        self.bulletin()
        after = macro_score.score(self.db, SEEN)
        self.assertEqual(after["scored_release_months"], 1)
        self.assertEqual(after["observations"][0]["contracts"], 3)
        self.assertAlmostEqual(
            after["market_brier"], ((1 - 0.45) ** 2 + 2 * 0.45**2) / 3
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM paper_order").fetchone()[0], 0
        )
        store.check(self.db)

    @patch("quant.store.now", return_value=T)
    def test_old_book_cannot_supply_a_forward_score(self, _clock):
        rows, forecasts, captured = self.markets(book_seen="2026-12-08T15:59:29Z")
        macro_score.register(self.db, T, rows, forecasts, captured)
        self.bulletin()
        after = macro_score.score(self.db, SEEN)
        self.assertEqual(
            (after["scored_release_months"], after["unregistered_forecast_attempts"]),
            (0, 3),
        )
        self.assertIsNone(after["market_brier"])
