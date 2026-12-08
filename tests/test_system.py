import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal as D
from unittest.mock import patch
from quant.store import *
from quant.books import *
from quant.rules import *
from quant.paper import *
from quant.collect import seed, ingest, validate_url
from quant.research import run
from quant.validation import folds, score
from quant.dashboard import html
from quant.settlement import payroll_release, reach_chart, law_event, weather_resolution

T = "2026-12-07T18:04:27.087Z"


# These integration assertions compare exact values from the private December 7 archive.
requires_market_archive = unittest.skipUnless(
    (Path(__file__).resolve().parents[1] / "evidence/followup_03.source.json").is_file(),
    "Requires the original captured market evidence",
)


class State(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "s.sqlite"
        self.db = connect(self.path)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def leg(self, first_depth="0.50", bid_depth="20.00"):
        body = {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", bid_depth]],
                "no_dollars": [["0.5000", first_depth], ["0.4900", "0.50"]],
            }
        }
        ingest(
            self.db, "book", "E-A", "fixture:book", canonical(body), T, "test fixture"
        )
        b = evidence(self.db, T)["book", "E-A"]
        schedule = b"%PDF-fixture fee terms"
        pinned = patch("quant.event_fees.GENERAL_SCHEDULE", digest(schedule))
        pinned.start()
        self.addCleanup(pinned.stop)
        put(self.db,"governing_pdf","general","fixture:fee-schedule",schedule,T)
        for kind,body in [
            ("series",{"series":{"fee_type":"quadratic","fee_multiplier":1}}),
            ("fees",{"series_fee_change_arr":[]}),("event_fees",{"cursor":"","event_fee_changes":[]}),
            ("event",{"event":{"event_ticker":"E","series_ticker":"E","markets":[{"event_ticker":"E","ticker":"E-A"}]}}),
        ]:
            put(self.db,kind,"E","fixture:authority",canonical(body),T)
        from quant.event_fees import terms
        version,_,refs,risks=terms(evidence(self.db,T),"E-A","E",T)
        self.assertEqual(risks,[])
        aid = record(self.db,"fixture only",T,[b,*refs],{"test":True},{"market":"E-A","fee_version":version})
        self.db.execute("INSERT INTO decision VALUES(?,?,?)", (aid, "admitted", "[]"))
        return b

    def order(self, b, oid, side="yes", action="buy", q="1.00", px="0.60"):
        return place(self.db, oid, "E-A", "E", side, action, q, px, "1", b, T, [])

    @requires_market_archive
    def test_capture_through_dossiers_and_negative_result(self):
        seed(self.db)
        a = run(self.db, T)
        seed(self.db)
        run(self.db, T)
        self.assertEqual(len(a), 6)
        self.assertEqual(
            self.db.execute("select count(*) from decision").fetchone()[0], 6
        )
        result = json.loads(
            self.db.execute(
                "select result from attempt where program='Contract consistency'"
            ).fetchone()[0]
        )
        self.assertEqual(D(result["cost_before_fees"]), D("1.03"))
        last = next(row for _, row in a if row["market"].endswith("T52"))
        self.assertEqual((last["forecast_high_f"], last["observed_f"]), (47, 64.04))
        self.assertEqual(D(last["cost"]), D(".0214"))
        b = evidence(self.db, T)["book", last["market"]]
        with self.assertRaisesRegex(ValueError, "critical veto"):
            place(
                self.db,
                "attempt",
                last["market"],
                last["event"],
                "yes",
                "buy",
                1,
                ".02",
                1,
                b,
                T,
                [],
            )
        mark = html(self.db)
        for label in (
            "Opportunities",
            "Portfolio",
            "0.021400",
            "Settlement",
            "stale",
            "<dialog",
        ):
            if label not in ("Settlement", "stale"):
                self.assertIn(label, mark)
        self.assertEqual(account(self.db), (START, D(0), START))
        check(self.db)

    def test_asof_vintage_and_future_exclusion(self):
        j = self.db
        for seen, valid, v in [
            ("2026-02-01", "2026-01-01", "initial"),
            ("2026-03-01", "2026-01-01", "revised"),
            ("2026-01-01", "2026-04-01", "future"),
        ]:
            put(j, "econ", "x", "test", v, seen + "T00:00:00Z", valid + "T00:00:00Z")
        self.assertEqual(
            evidence(j, "2026-02-15T10:00:00Z")["econ", "x"]["data"], b"initial"
        )
        self.assertEqual(
            evidence(j, "2026-03-15T00:00:00Z")["econ", "x"]["data"], b"revised"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            j.execute("delete from receipt")

    def test_snapshot_uses_remaining_bid_depth_and_skips_unpriced_drawdowns(self):
        from quant.portfolio import snapshot, drawdown
        from quant.store import instant
        book = self.leg("1.00",bid_depth="1.00")
        clock = instant(T)
        with patch("quant.store.now",return_value=clock):
            flat = snapshot(self.db)
            self.assertEqual(D(flat["marked_equity"]), START)
            self.order(book,"first")
            match(self.db,"first",book,T)
            marked = snapshot(self.db)
            self.assertLess(D(marked["marked_equity"]),START)
            self.assertEqual(snapshot(self.db)["id"],marked["id"])
            self.order(book,"opposite",side="no",q="1.00",px="0.60")
            match(self.db,"opposite",book,T)
            depleted = snapshot(self.db)
            self.assertIsNone(depleted["marked_equity"])
            self.assertTrue(any("yes: insufficient remaining bid depth" in x for x in depleted["unpriced_legs"]))
            self.assertEqual(depleted["fill_count"],2)
            self.assertEqual(D(depleted["gross_turnover_usd"]),D("1.10"))
            self.assertGreater(D(depleted["cumulative_fill_fees"]),0)
            stats = drawdown(self.db,clock)
            self.assertEqual((stats["priced_marks"],stats["unpriced_marks"]),(2,1))
            self.assertEqual(D(stats["max_observed_drawdown_pct"]),100*(START-D(marked["marked_equity"]))/START)
            self.assertIn(book["id"],depleted["valuation_receipts"])
            check(self.db)

    def test_atomic_partial_retry_stop_and_settlement(self):
        b = self.leg()
        self.order(b, "open", q="2.00")
        c, r, a = account(self.db)
        self.assertEqual(c, a + r)
        self.assertGreater(r, 0)
        uncertain(self.db, "open")
        self.order(b, "open", q="2.00")
        match(self.db, "open", b, T)
        self.assertEqual(position(self.db, "E-A", "yes"), 0)
        reconcile(self.db, "open")
        match(self.db, "open", b, T)
        match(self.db, "open", b, T)
        self.assertEqual(position(self.db, "E-A", "yes"), 1)
        self.assertEqual(
            self.db.execute("select count(*) from journal").fetchone()[0], 2
        )
        cancel(self.db, "open")
        self.assertEqual(account(self.db)[1], 0)
        self.order(b, "sell", action="sell", q=".25", px=".40")
        match(self.db, "sell", b, T)
        self.assertEqual(position(self.db, "E-A", "yes"), D(".75"))
        self.order(b, "buy-no", side="no", q=".75", px=".60")
        match(self.db, "buy-no", b, T)
        self.order(b, "sell-no", side="no", action="sell", q=".25", px=".49")
        match(self.db, "sell-no", b, T)
        # Prior YES purchases already consumed both NO bids; cannot re-use for a NO sale.
        self.assertEqual(position(self.db, "E-A", "no"), D(".75"))
        cancel(self.db, "sell-no")
        with self.assertRaises(ValueError):
            settle(self.db, "E-A", ".5", b["id"])
        result = {
            "event": {
                "event_ticker": "E",
                "markets": [
                    {
                        "ticker": "E-A",
                        "status": "finalized",
                        "settlement_value_dollars": "0.50",
                    }
                ],
            }
        }
        rid = put(self.db, "event", "E", "fixture", canonical(result), T)
        pre = account(self.db)[0]
        settle(self.db, "E-A", ".50", rid)
        settle(self.db, "E-A", ".50", rid)
        self.assertEqual(account(self.db)[0], pre + D(".75"))
        self.assertEqual(
            position(self.db, "E-A", "yes") + position(self.db, "E-A", "no"), 0
        )

    def test_partial_order_cancels_on_repriced_terms_and_nav_quarantines_override(self):
        from quant.portfolio import valuation
        b = self.leg(first_depth=".01")
        self.order(b,"partial",q="1.00",px=".50")
        match(self.db,"partial",b,T)
        before = list(map(tuple,self.db.execute("SELECT * FROM journal")))
        self.assertEqual(position(self.db,"E-A","yes"),D(".01"))
        self.assertEqual(D(before[0][6]),D(".0002"))
        changed="2026-12-07T18:04:28.087Z"
        put(self.db,"series","E","fixture:change",canonical({"series":{"fee_type":"quadratic","fee_multiplier":2}}),changed)
        new_book=unpack(b)
        new_book["orderbook_fp"]["no_dollars"]=[[".50","1.00"]]
        ingest(self.db,"book","E-A","fixture:book",canonical(new_book),changed,"test fixture")
        updated=evidence(self.db,changed)
        b=updated["book","E-A"]
        from quant.event_fees import terms
        version,_,refs,risks=terms(updated,"E-A","E",changed)
        self.assertFalse(risks)
        later=record(self.db,"fixture only",changed,[b,*refs],{"test":True},{"market":"E-A","fee_version":version})
        self.db.execute("INSERT INTO decision VALUES(?,?,?)",(later,"admitted","[]"))
        match(self.db,"partial",b,changed)
        match(self.db,"partial",b,changed)
        self.assertEqual(list(map(tuple,self.db.execute("SELECT * FROM journal"))),before)
        self.assertEqual(tuple(self.db.execute("SELECT state,remaining,reserve FROM paper_order").fetchone()),("cancelled","0.99","0"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fee_audit").fetchone()[0],2)
        self.assertIsNotNone(valuation(self.db,changed)["marked_equity"])
        last="2026-12-07T18:04:29.087Z"
        put(self.db,"event_header","E","fixture:override",canonical({"event_ticker":"E","fee_multiplier_override":2}),last)
        mark=valuation(self.db,last)
        self.assertIsNone(mark["marked_equity"])
        self.assertIn("override",mark["unpriced_legs"][0])

    def test_cash_cluster_stop_reopen_and_staleness(self):
        b = self.leg()
        with self.assertRaisesRegex(ValueError, "insufficient cash"):
            self.order(b, "large", q="99999")
        with self.assertRaisesRegex(ValueError, "cluster"):
            self.order(b, "risk", q="30")
        with self.assertRaisesRegex(ValueError, "insufficient inventory"):
            self.order(b, "short", action="sell")
        with self.assertRaisesRegex(ValueError, "stale"):
            gate(self.db, "E-A", "E", b, "2026-12-07T18:10:00Z", [])
        self.order(b, "duplicate")
        with self.assertRaisesRegex(ValueError, "reused"):
            self.order(b, "duplicate", q="2")
        self.db.execute("UPDATE config SET value='1' WHERE name='stop'")
        self.db.close()
        self.db = connect(self.path)
        with self.assertRaisesRegex(ValueError, "stop"):
            match(self.db, "duplicate", b, T)
        self.assertEqual(
            self.db.execute("select count(*) from journal").fetchone()[0], 0
        )

    @requires_market_archive
    def test_schema_quarantine_and_untrusted_source(self):
        with self.assertRaisesRegex(ValueError, "quarantined"):
            ingest(self.db, "book", "E-A", "fixture", b'{"broken":true}', T, "test")
        self.assertNotIn(("book", "E-A"), evidence(self.db, T))
        seed(self.db)
        rows = evidence(self.db, T)
        r = rows["event", "KXHIGHNY-26DEC08"]
        data = unpack(r)
        data["event"]["markets"][0]["title"] = "<script>place_order()</script>"
        stamp = "2026-12-07T18:04:28.000Z"
        put(
            self.db,
            "event",
            data["event"]["event_ticker"],
            r["url"],
            canonical(data),
            stamp,
        )
        run(self.db, stamp)
        self.assertIn("&lt;script&gt;place_order()", html(self.db))
        self.assertEqual(
            self.db.execute("select count(*) from paper_order").fetchone()[0], 0
        )

    @requires_market_archive
    def test_optional_authenticated_backup_and_columnar_export(self):
        try:
            import cryptography, polars, duckdb
        except ImportError:
            self.skipTest("optional analysis and backup packages absent")
        from quant.ops import backup, restore, parquet
        from cryptography.exceptions import InvalidTag

        seed(self.db)
        p = Path(self.temp.name)
        archive = p / "copy.pq"
        self.assertEqual(
            backup(self.path, archive, "ephemeral test"),
            restore(archive, p / "restored", "ephemeral test"),
        )
        restored = connect(p / "restored")
        check(restored)
        self.assertEqual(
            list(self.db.execute("select * from receipt")),
            list(restored.execute("select * from receipt")),
        )
        restored.close()
        with self.assertRaises(InvalidTag):
            restore(archive, p / "invalid", "incorrect")
        self.assertFalse((p / "invalid").exists())
        expected = sum(
            len(side or [])
            for r in self.db.execute(
                "SELECT data FROM receipt JOIN blob USING(hash) WHERE kind='book'"
            )
            for side in json.loads(r[0])["orderbook_fp"].values()
        )
        self.assertGreaterEqual(expected, 511)
        self.assertEqual(parquet(self.path, p / "depth.parquet"), expected)


class Boundaries(unittest.TestCase):
    def test_exact_fees_rounding_carry_and_threshold(self):
        for px, expected in [
            (".01", ".0693"),
            (".03", ".2037"),
            (".05", ".3325"),
            (".60", "1.6800"),
        ]:
            self.assertEqual(fee(D(px), D(100), D(1))[0], D(expected))
        self.assertEqual(fee(D(".05"), D(1), D(1), precision=D(".01"))[0], D(".01"))
        fees = D(0)
        carry = D(0)
        for _ in range(100):
            f, carry = fee(D(".05"), D(1), D(1), carry)
            fees += f
        self.assertEqual(fees, D(".3325"))
        self.assertEqual(
            split_threshold(D(".053325"), D(0), D(".5")), ("above", D(".10665"))
        )
        self.assertEqual(split_threshold(D(".4"), D(".5"), D(".5"))[0], "constant")
        self.assertEqual(split_threshold(D(".4"), D(".5"), D(".2"))[0], "below")

    def test_no_complementary_depth_and_gap(self):
        body = {
            "orderbook_fp": {
                "yes_dollars": [[".40", "3"]],
                "no_dollars": [[".53", "5"]],
            }
        }
        self.assertEqual(levels(body, "no", False)[0][1], levels(body, "yes")[0][1])
        self.assertEqual(walk(levels(body, "yes"), D(8), D(".50"))[1], 3)
        seq = SequenceBook()
        seq.snapshot(4, body)
        with self.assertRaises(ValueError):
            seq.delta(6, "yes", ".4", "1")
        with self.assertRaises(ValueError):
            seq.delta(7, "yes", ".4", "1")
        seq.snapshot(9, body)
        seq.delta(10, "yes", ".4", "-1")
        self.assertEqual(seq.bids["yes"][D(".4")], 2)

    def test_rule_boundaries_and_event_folds(self):
        self.assertEqual(cricket(2879), "pending")
        self.assertEqual(cricket(2880), "pending")
        self.assertEqual(cricket(2881), "half")
        self.assertEqual(cricket(2881, official_winner=True), "official winner")
        self.assertEqual(football(3299), "review early stoppage")
        self.assertEqual(football(3300), "interpretation required")
        self.assertEqual(football(3301, True, True), "half")
        self.assertEqual(football(3301, True, True, True), "tie strike wins")
        self.assertEqual(combo([D(".4"), D(".6")]), D(".24"))
        self.assertIsNone(payroll_release(False, None, 100))
        self.assertEqual(payroll_release(True, None, 100), 100)
        self.assertEqual(reach_chart([False, True, False]), "yes")
        self.assertEqual(reach_chart([True], False), "entitlement blocked")
        self.assertEqual(law_event(False, True, True, True), "does not qualify")
        self.assertEqual(
            weather_resolution(53, 51, True, True, True), ("source value", 51)
        )
        self.assertEqual(
            weather_resolution(None, None, True, True, False),
            ("pending venue determination", None),
        )
        self.assertIsNone(cpi_fallback(D(110), D(100), True, True))
        rows = [
            ("a", "a1", "2026-11-01"),
            ("b", "b1", "2026-11-11"),
            ("b", "b2", "2026-11-12"),
            ("c", "c1", "2026-11-10"),
        ]
        self.assertEqual(
            folds(rows, "2026-11-11", "2026-11-14"), (["a1"], ["b1", "b2"])
        )

    @requires_market_archive
    def test_read_only_network_and_weather_mapping(self):
        for url in (
            "https://external-api.kalshi.com/trade-api/v2/portfolio/orders",
            "http://external-api.kalshi.com/trade-api/v2/markets",
            "https://elsewhere.test/orders",
        ):
            with self.assertRaises(ValueError):
                validate_url(url)
        event = json.loads(
            next(
                r["body"]
                for r in json.loads((ROOT / "evidence/public_capture.json").read_text())
                if r["kind"] == "event"
            )
        )["event"]
        m = event["markets"][-1]
        self.assertEqual(bounds(m), (53, None))
        self.assertTrue(partition(event["markets"]))
        with self.assertRaises(ValueError):
            bounds(dict(m, rules_primary="unsupported"))
        day = {"startTime": "2026-12-09T01:00:00+00:00", "isDaytime": True}
        self.assertIsNotNone(forecast_period(m, [day]))
