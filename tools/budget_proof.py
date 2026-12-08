"""Run the production collector against an in-process synthetic HTTP transport for a UTC day."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant.collect import Collector
from quant.collection_plan import VENUE, LIMITS
from quant.store import canonical, connect, instant, put, evidence
from quant.jobs import cadence

START = datetime(2026, 12, 8, tzinfo=timezone.utc)
WEATHER = "KXHIGHNY-26DEC08"
CPI = "KXCPI-26NOV"
END = "2026-12-08T20:00:00.000Z"


def event(key):
    n = 6 if key == WEATHER else 3
    return {
        "event": {
            "event_ticker": key,
            "series_ticker": key.split("-")[0],
            "markets": [
                dict(
                    ticker=f"{key}-T{i}",
                    event_ticker=key,
                    close_time=END,
                    market_type="binary",
                    status="active",
                    floor_strike=i / 10,
                    strike_type="greater",
                    rules_primary="synthetic strike",
                    rules_secondary="",
                )
                for i in range(n)
            ],
        }
    }


class FixtureHTTP:
    def __init__(self):
        self.failures = 0

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        path = url.path
        if url.hostname == VENUE:
            key = path.split("/")[-1]
            if path.endswith("/events"):
                series = parse_qs(url.query)["series_ticker"][0]
                value = {
                    "events": [
                        {"event_ticker": WEATHER if series == "KXHIGHNY" else CPI}
                    ],
                    "cursor": "",
                }
            elif "fee_changes" in path:
                value = (
                    {"cursor": "", "event_fee_changes": []}
                    if "/events/" in path
                    else {"series_fee_change_arr": []}
                )
            elif "/events/" in path:
                value = event(key)
                if "OLD" in key:
                    for m in value["event"]["markets"]:
                        m.update(status="finalized", result="no")
            elif "orderbook" in path:
                value = {
                    "orderbook_fp": {
                        "yes_dollars": [[".40", "1"]],
                        "no_dollars": [[".40", "1"]],
                    }
                }
            elif "/markets/" in path:
                value = {
                    "market": next(
                        m for m in event(CPI)["event"]["markets"] if m["ticker"] == key
                    )
                }
            elif key == "cutoff":
                value = {"market_settled_ts": END}
            else:
                value = {
                    "series": {"ticker": key, "last_updated_ts": "2026-12-07T12:00:00Z"}
                }
        elif path.endswith(".pdf"):
            return BytesIO(b"%PDF-1.5 synthetic only %%EOF")
        elif url.hostname == "api.weather.gov":
            value = (
                {
                    "properties": {
                        "updateTime": "2026-12-07T10:00:00Z",
                        "periods": [{"temperatureUnit": "F"}],
                    }
                }
                if path.endswith("forecast")
                else {
                    "properties": {
                        "stationId": "KNYC",
                        "temperature": {"value": 6, "unitCode": "wmoUnit:degC"},
                        "timestamp": "2026-12-07T10:00:00Z",
                    }
                }
            )
        elif url.hostname == "api.bls.gov":
            value = {
                "status": "REQUEST_SUCCEEDED",
                "Results": {"series": [{"seriesID": "CUUR0000SA0"}]},
            }
        elif url.hostname == "www.bls.gov" and path.startswith("/schedule/"):
            return BytesIO(b"<table><tr><th>Reference Month</th><th>Release Date</th><th>Release Time</th></tr><tr><td>November 2026</td><td>Dec. 10, 2026</td><td>08:30 AM</td></tr></table>")
        elif url.hostname == "www.bls.gov":
            return BytesIO(
                b"8:30 a.m. (ET) Friday, November 13, 2026 USDL-26-9999 CONSUMER PRICE INDEX - OCTOBER 2026 The Consumer Price Index for All Urban Consumers (CPI-U) rose 0.1 percent on a seasonally adjusted basis."
            )
        elif url.hostname == "data.sec.gov":
            if not self.failures:
                self.failures += 1
                raise OSError("deliberate fixture outage")
            value = {"cik": "0000320193", "filings": {}}
        elif url.hostname == "data.gdeltproject.org":
            return BytesIO(b"synthetic discovery")
        else:
            item = {
                "AssetPairs": {"base": "XXBT", "quote": "ZUSD", "ordermin": ".01"},
                "Depth": {"asks": [["100", "1", 1]], "bids": [["99", "1", 1]]},
                "OHLC": [[1]],
            }[path.split("/")[-1]]
            value = {"error": [], "result": {"XXBTZUSD": item}}
        return BytesIO(canonical(value).encode())


def simulate():
    with tempfile.TemporaryDirectory() as d:
        db = connect(Path(d) / "test.sqlite")
        for key in ("OLD-A", "OLD-B"):
            past = event(key)
            for m in past["event"]["markets"]:
                m["close_time"] = "2026-12-07T22:00:00Z"
            put(
                db,
                "event",
                key,
                "fixture:prior",
                canonical(past),
                "2026-12-07T23:00:00Z",
            )
        fake = FixtureHTTP()
        completed = Counter()
        runs = []
        last = None
        for minute in range(0, 1440, 5):
            when = START + timedelta(minutes=minute)
            period = cadence(db, when)
            slot = (period, int(when.timestamp()) // period)
            if last == slot:
                continue
            last = slot
            with (
                patch("quant.collect.now", return_value=instant(when.isoformat())),
                patch("quant.collect.time.sleep"),
            ):
                c = Collector(db, "operator@example.test")
                c.client = fake
                results = c.run()
            completed.update(
                name for name, result in results.items() if result == "completed"
            )
            runs.append(c.count)
        require = {
            "event and books",
            "CPI event and books",
            "follow-up/OLD-A",
            "follow-up/OLD-B",
            "spot_book/XBTUSD",
            "spot_pair/XBTUSD",
            "filing/0000320193",
            "governing_pdf/general",
            "governing_pdf/CPI",
            "governing_pdf/GLOBALTEMPERATURE",
            "forecast/CLINYC",
            "obs/KNYC",
            "series/KXHIGHNY",
            "series/KXCPI",
            "fees/KXCPI",
            "fees/KXHIGHNY",
            "bls_bulletin/CPI",
            "macro/CUUR0000SA0",
            "cutoff/kalshi",
            "crypto/XBTUSD",
            "gdelt/updates",
        }
        assert require <= completed.keys(), require - completed.keys()
        host = dict(db.execute("SELECT host,count FROM requests"))
        usage = dict(db.execute("SELECT lane,count FROM poll_usage"))
        assert (
            max(runs) <= 32
            and max(host.values()) <= 240
            and all(v <= LIMITS[k] for k, v in usage.items())
        )
        # An unrelated read-only action may already have spent the remaining host allowance.
        db.execute("UPDATE requests SET count=240 WHERE host=?", (VENUE,))
        with (
            patch("quant.collect.now", return_value="2026-12-08T23:59:59.000Z"),
            patch("quant.collect.time.sleep"),
        ):
            c = Collector(db, "operator@example.test")
            c.client = fake
            c.run()
        assert (
            db.execute("SELECT count FROM requests WHERE host=?", (VENUE,)).fetchone()[
                0
            ]
            == 240
        )
        errors = [r[0] for r in db.execute("SELECT reason FROM incident")]
        assert len(errors) == 1 and "deliberate fixture outage" in errors[0], errors
        db.close()
        return dict(
            evidence="synthetic HTTP transport; real collector, parser, persisted budgets and cadence",
            scheduled_runs=len(runs),
            maximum_requests_per_run=max(runs),
            host_requests=host,
            venue_by_program=usage,
            completed_tasks=dict(completed),
            capped_host_stayed_at=240,
            source_failure_recovered=True,
        )


if __name__ == "__main__":
    print(json.dumps(simulate(), indent=2))
