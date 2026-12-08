"""Bounded public GET client. No authenticated or order-writing client exists."""

import json
import re
import shutil
import time
from urllib.parse import urlencode, urlsplit, quote
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .store import ROOT, atomic, now, put, digest, instant
from .books import levels

API = "https://external-api.kalshi.com/trade-api/v2"
ALLOWED = {
    "external-api.kalshi.com": r"/trade-api/v2/(?:series(?:/fee_changes|/[A-Z0-9]+)?|events(?:/fee_changes|/[A-Z0-9.-]+)?|markets(?:/[A-Z0-9.-]+(?:/orderbook)?)?|historical/(?:cutoff|markets))",
    "assets.kalshi.com": r"/contract_terms/(?:GLOBALTEMPERATURE|CPI|TSAW|PAYROLLS|CRICKETMATCHWIN|FOOTBALLGAMEWIN|TENNISMATCHWINNER)\.pdf",
    "kalshi.com": r"/docs/kalshi-fee-schedule\.pdf",
    "api.weather.gov": r"/(?:stations/KNYC/observations/latest|gridpoints/OKX/34,45/forecast)",
    "www.bls.gov": r"/news.release/cpi\.nr0\.htm",
    "api.bls.gov": r"/publicAPI/v2/timeseries/data/CUUR0000SA0",
    "api.kraken.com": r"/0/public/(?:OHLC|Depth|AssetPairs)",
    "data.sec.gov": r"/submissions/CIK0000320193.json",
    "data.gdeltproject.org": r"/gdeltv2/lastupdate.txt",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("redirect requires explicit review")


def validate_url(url):
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or u.netloc not in ALLOWED
        or not re.fullmatch(ALLOWED[u.netloc], u.path)
    ):
        raise ValueError("public data route not allowed")
    return u.netloc


def parse(kind, key, body):
    if kind == "bls_bulletin":
        from .bulletin import extract

        return extract(body)["published"]
    if kind == "governing_pdf":
        if not body.startswith(b"%PDF-") or b"%%EOF" not in body[-1024:]:
            raise ValueError("invalid governing PDF")
        return None
    if kind in (
        "gdelt",
        "settlement_portal",
        "terms",
        "fee_schedule",
        "research_document",
    ):
        if not body.strip():
            raise ValueError("empty document")
        return None
    obj = json.loads(body)
    if kind == "energy_observation":
        from datetime import date
        if obj["unit"] not in ("US population-weighted heating degree days","million cubic feet") or not obj["months"]:
            raise ValueError("unknown energy series or unit")
        for month, value in obj["months"].items():
            date.fromisoformat(month+"-01")
            if type(value) is not int or value<0:raise ValueError("invalid energy observation")
        return None
    if kind == "sec_annual":
        from datetime import datetime
        from .rules import NY

        if (
            obj.get("cik") != "0000320193"
            or obj["form"] != "10-K"
            or len(obj["net_sales_usd_millions_newest_first"]) != 3
            or any(v <= 0 for v in obj["net_sales_usd_millions_newest_first"])
        ):
            raise ValueError("invalid issuer table")
        return (
            datetime.strptime(obj["accepted_et"], "%Y-%m-%d %H:%M:%S")
            .replace(tzinfo=NY)
            .isoformat()
        )
    if kind == "event_header":
        if obj["event_ticker"]!=key:raise ValueError("unexpected event metadata")
        return obj["last_updated_ts"]
    if kind in ("spot_pair","spot_book"):
        from .spot import validate
        validate(kind,obj)
        return None
    if kind == "event_fees":
        if not isinstance(obj["cursor"],str) or not isinstance(obj["event_fee_changes"],list) or any(
            x["event_ticker"]!=key or not x["scheduled_ts"] for x in obj["event_fee_changes"]
        ):
            raise ValueError("invalid event fee history")
        return None
    if kind == "macro_market":
        m = obj.get("market", obj)
        if (
            m["ticker"] != key
            or m["market_type"] != "binary"
            or not m["rules_primary"]
            or "rules_secondary" not in m
        ):
            raise ValueError("invalid CPI contract")
        return m.get("updated_time")
    if kind == "cpi_release":
        if obj["release"] != key or not isinstance(obj["pct"], (int, float)):
            raise ValueError("invalid BLS issue extraction")
        return obj["published"]
    if kind == "book":
        levels(obj, "yes")
    elif kind == "obs":
        p = obj["properties"]
        if (
            p["stationId"] != key
            or p["temperature"]["value"] is None
            or p["temperature"]["unitCode"] != "wmoUnit:degC"
        ):
            raise ValueError("station/temperature mismatch")
        return p["timestamp"]
    elif kind == "forecast":
        p = obj["properties"]
        if not p["periods"] or any(x["temperatureUnit"] != "F" for x in p["periods"]):
            raise ValueError("unsupported forecast units")
        return p["updateTime"]
    elif kind == "event":
        event = obj["event"]
        if event["event_ticker"] != key or not isinstance(event["markets"], list) or not event["markets"]:
            raise ValueError("unexpected event")
        tickers = set()
        for market in event["markets"]:
            ticker = market["ticker"]
            if (market["event_ticker"] != key or ticker in tickers
                    or not ticker.startswith(key + "-") or not market["status"]):
                raise ValueError("unexpected market in event")
            instant(market["close_time"])
            tickers.add(ticker)
    elif kind == "series":
        if obj["series"]["ticker"] != key:
            raise ValueError("series mismatch")
        return obj["series"]["last_updated_ts"]
    elif kind == "crypto":
        if obj["error"] or not obj["result"]["XXBTZUSD"]:
            raise ValueError("missing OHLC")
    elif kind == "macro":
        if (
            obj["status"] != "REQUEST_SUCCEEDED"
            or obj["Results"]["series"][0]["seriesID"] != key
        ):
            raise ValueError("missing BLS series")
    elif kind == "fees":
        if not isinstance(obj["series_fee_change_arr"], list):
            raise ValueError("unknown fee response")
    elif kind == "filing":
        if obj["cik"] != key or "filings" not in obj:
            raise ValueError("issuer mismatch")
    elif kind == "cutoff":
        if not obj["market_settled_ts"]:
            raise ValueError("unknown cutoff")
    return None


def ingest(db, kind, key, url, body, seen, representation, job_id=None):
    try:
        valid = parse(kind, key, body)
    except (ValueError, KeyError, TypeError, ArithmeticError, IndexError) as e:
        with atomic(db):
            ident = put(
                db,
                "quarantine",
                kind + "/" + key,
                url,
                body,
                seen,
                representation=representation,
            )
            db.execute(
                "INSERT INTO incident VALUES(?,?,?)",
                (seen, key, "schema quarantine " + ident),
            )
        raise ValueError("quarantined " + kind + " " + key) from e
    with atomic(db):
        rid = put(db, kind, key, url, body, seen, valid, representation)
        if job_id is not None:
            linked = db.execute("""INSERT OR IGNORE INTO job_receipt(job_id,receipt_id)
                SELECT id,? FROM job WHERE id=? AND kind='refresh' AND state='running'""", (rid, job_id))
            if not linked.rowcount and not db.execute("SELECT 1 FROM job_receipt WHERE job_id=? AND receipt_id=?", (job_id,rid)).fetchone():
                raise ValueError("capture has no owning refresh job")
        if kind == "bls_bulletin":
            from .bulletin import extract

            bulletin = extract(body)
            bulletin["raw_receipt"] = rid
            put(
                db,
                "cpi_release",
                bulletin["release"],
                url,
                json.dumps(bulletin),
                seen,
                valid,
                "validated extraction from archived HTTP body",
            )
        return rid


def seed(db):
    from .catalog import DIR, ZIP
    if (DIR / "Import-Receipt.json").is_file():
        descriptor = json.loads((DIR/"Import-Receipt.json").read_text())
        package = (DIR/ZIP).read_bytes()
        if digest(package)!=descriptor["sha256"]:
            raise ValueError("supplemental archive differs from restored original")
        import zipfile,io
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            manifest = archive.read("Settlement_Evidence_Manifest.json")
        with atomic(db):
            put(db,"supplement_archive",ZIP,"operator://research-package",package,descriptor["first_seen"],representation="original supplied ZIP bytes")
            put(db,"supplement_manifest","Settlement_Evidence_Manifest","operator://research-package/Settlement_Evidence_Manifest.json",manifest,descriptor["first_seen"],representation="exact archive member bytes; dated discovery evidence")
    docs = ROOT / "evidence/documents"
    for desc in json.loads((docs / "manifest.json").read_text()):
        pdf = docs / desc["filename"]
        if not pdf.is_file():
            continue
        raw = pdf.read_bytes()
        if digest(raw) != desc["sha256"] or not raw.startswith(b"%PDF-"):
            raise ValueError("governing PDF digest mismatch")
        with atomic(db):
            put(
                db,
                "governing_pdf",
                desc["key"],
                desc["url"],
                raw,
                desc["seen"],
                representation="official PDF bytes",
            )
    bundle = json.loads((ROOT / "evidence/public_capture.json").read_text())
    for row in bundle:
        ingest(
            db,
            row["kind"],
            row["key"],
            row["url"],
            row["body"],
            row["seen"],
            row.get("representation", "public browser response text"),
        )
    for f in sorted((ROOT / "evidence").glob("*.source.json")):
        row = json.loads(f.read_text())
        ingest(
            db,
            row["kind"],
            row["key"],
            row["url"],
            row["body"],
            row["seen"],
            row["representation"],
        )


class Collector:
    def __init__(self, db, contact=None, job_id=None):
        self.job_id = job_id
        self.captured_receipts = set()
        self.db = db
        self.contact = contact
        self.count = 0
        self.started = time.monotonic()
        self.previous = {}
        self.client = build_opener(NoRedirect())

    def get(self, kind, key, url):
        host = validate_url(url)
        db_file = self.db.execute("PRAGMA database_list").fetchone()[2]
        from pathlib import Path
        if (
            self.count >= 32
            or time.monotonic() - self.started > 120
            or shutil.disk_usage(Path(db_file).parent).free < 2 * 1024**3
        ):
            raise ValueError("collection resource budget reached")
        if (
            self.db.execute("PRAGMA page_count").fetchone()[0]
            * self.db.execute("PRAGMA page_size").fetchone()[0]
            > 512 * 1024**2
        ):
            raise ValueError(
                "capture archive limit reached; preserve and rotate before collecting"
            )
        if host == "data.sec.gov" and not self.contact:
            raise ValueError("SEC collector requires a contact user agent")
        day = now()[:10]
        with atomic(self.db):
            count = self.db.execute(
                "SELECT count FROM requests WHERE day=? AND host=?", (day, host)
            ).fetchone()
            if count and count[0] >= 240:
                raise ValueError("daily host request budget reached")
            self.db.execute(
                "INSERT INTO requests VALUES(?,?,1) ON CONFLICT(day,host) DO UPDATE SET count=count+1",
                (day, host),
            )
        self.count += 1
        delay = 0.25 - (time.monotonic() - self.previous.get(host, 0))
        if delay > 0:
            time.sleep(delay)
        self.previous[host] = time.monotonic()
        req = Request(
            url,
            headers={
                "User-Agent": "PersonalQuant/0.1 "
                + (
                    self.contact
                    if host == "data.sec.gov" and self.contact
                    else "(personal research)"
                )
            },
            method="GET",
        )
        with self.client.open(req, timeout=6) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("response too large")
        rid = ingest(self.db, kind, key, url, raw, now(), "HTTP body", self.job_id)
        self.captured_receipts.add(rid)
        return raw

    def pages(self, resource, params, max_pages=3):
        cursor = ""
        seen = set()
        rows = []
        for _ in range(max_pages):
            query = dict(params)
            if cursor:
                query["cursor"] = cursor
            url = API + "/" + resource + "?" + urlencode(query)
            data = json.loads(self.get("discovery", url, url))
            rows.extend(data[resource.split("/")[-1]])
            cursor = data.get("cursor") or ""
            if not cursor:
                return rows, True
            if cursor in seen:
                raise ValueError("pagination cursor repeated")
            seen.add(cursor)
        return rows, False

    def run(self):
        db = self.db
        results = {}

        def task(name, op):
            try:
                outcome = op()
                results[name] = outcome if isinstance(outcome, str) else "completed"
            except (ValueError, OSError, KeyError, RuntimeError) as exc:
                reason = type(exc).__name__ + " " + str(exc)[:180]
                db.execute("INSERT INTO incident VALUES(?,?,?)", (now(), name, reason))
                results[name] = reason

        seen_events = {}

        def read_event(key):
            if key not in seen_events:
                url = API + "/events/" + quote(key) + "?with_nested_markets=true"
                seen_events[key] = self.get("event", key, url)
            return seen_events[key]

        from .lifecycle import due_weather
        for key in due_weather(db, now()):
            task("NYC close follow-up/" + key, lambda: read_event(key))

        def weather_market():
            from datetime import datetime

            events, complete = self.pages(
                "events",
                {"series_ticker": "KXHIGHNY", "status": "open", "limit": "100"},
            )
            if not complete:
                raise ValueError("discovery incomplete")
            for event in sorted(
                events,
                key=lambda e: datetime.strptime(
                    e["event_ticker"].split("-")[1], "%y%b%d"
                ),
            )[:1]:
                key = event["event_ticker"]
                raw = read_event(key)
                self.get("event_fees", key, API+"/events/fee_changes?"+urlencode({"event_ticker":key}))
                for m in json.loads(raw)["event"]["markets"][:8]:
                    ticker = m["ticker"]
                    self.get(
                        "book", ticker, API + "/markets/" + quote(ticker) + "/orderbook"
                    )

        jobs = [
            ("series", "KXHIGHNY", API + "/series/KXHIGHNY"),
            (
                "fees",
                "KXHIGHNY",
                API + "/series/fee_changes?series_ticker=KXHIGHNY&show_historical=true",
            ),
            ("series", "KXCPI", API + "/series/KXCPI"),
            (
                "fees",
                "KXCPI",
                API + "/series/fee_changes?series_ticker=KXCPI&show_historical=true",
            ),
            ("bls_bulletin", "CPI", "https://www.bls.gov/news.release/cpi.nr0.htm"),
            ("cutoff", "kalshi", API + "/historical/cutoff"),
            (
                "obs",
                "KNYC",
                "https://api.weather.gov/stations/KNYC/observations/latest",
            ),
            (
                "forecast",
                "CLINYC",
                "https://api.weather.gov/gridpoints/OKX/34,45/forecast",
            ),
            (
                "macro",
                "CUUR0000SA0",
                "https://api.bls.gov/publicAPI/v2/timeseries/data/CUUR0000SA0",
            ),
            (
                "crypto",
                "XBTUSD",
                "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1440",
            ),
            (
                "filing",
                "0000320193",
                "https://data.sec.gov/submissions/CIK0000320193.json",
            ),
            (
                "gdelt",
                "updates",
                "https://data.gdeltproject.org/gdeltv2/lastupdate.txt",
            ),
        ]
        from .paper import fresh

        documents = [doc for doc in json.loads(
            (ROOT / "evidence/documents/manifest.json").read_text()
        ) if doc["key"] in ("general","GLOBALTEMPERATURE","CPI")]
        for doc in documents:
            last = db.execute(
                "SELECT MAX(seen) FROM receipt WHERE kind='governing_pdf' AND name=?",
                (doc["key"],),
            ).fetchone()[0]
            if not last or not fresh(last, now(), 86400):
                jobs.append(("governing_pdf", doc["key"], doc["url"]))
        for kind, key, url in jobs:
            task(
                kind + "/" + key,
                lambda: self.get(kind, key, url),
            )
        task("event and books", weather_market)

        def macro_market():
            from .store import evidence

            events, complete = self.pages(
                "events", {"series_ticker": "KXCPI", "status": "open", "limit": 100}, 2
            )
            if not complete:
                raise ValueError("macro discovery incomplete")
            from datetime import datetime

            choices = sorted(
                events,
                key=lambda e: datetime.strptime(
                    e["event_ticker"].split("-")[-1], "%y%b"
                ),
            )
            if not choices:
                return "no open CPI events"
            key = choices[0]["event_ticker"]
            root = API + "/events/" + quote(key) + "?with_nested_markets=true"
            raw = self.get("event", key, root)
            self.get("event_fees",key,API+"/events/fee_changes?"+urlencode({"event_ticker":key}))
            candidates = [
                m
                for m in json.loads(raw)["event"]["markets"]
                if m.get("strike_type") == "greater" and m["status"] == "active"
            ]
            for m in sorted(
                candidates, key=lambda m: abs(float(m["floor_strike"]) - 0.2)
            )[:3]:
                ticker = m["ticker"]
                self.get("macro_market", ticker, API + "/markets/" + quote(ticker))
                self.get(
                    "book",
                    ticker,
                    API + "/markets/" + quote(ticker) + "/orderbook?depth=10",
                )

        task("CPI event and books", macro_market)

        def settlements():
            from .store import evidence, unpack
            from .paper import settle

            outstanding = []
            for (_, key), r in evidence(db, now(), "event").items():
                markets = unpack(r)["event"]["markets"]
                if any(
                    m["status"] != "finalized" and m["close_time"] < now()
                    for m in markets
                ):
                    outstanding.append(key)
            for key in sorted(outstanding)[:2]:
                read_event(key)
            reconciled = 0
            for (_, key), r in evidence(db, now(), "event").items():
                for m in unpack(r)["event"]["markets"]:
                    if (
                        m["status"] != "finalized"
                        or not db.execute(
                            "SELECT 1 FROM paper_order WHERE market=?", (m["ticker"],)
                        ).fetchone()
                    ):
                        continue
                    v = m.get("settlement_value_dollars")
                    if v is None:
                        v = {"yes": "1", "no": "0"}.get(m.get("result"))
                    if v is not None:
                        settle(db, m["ticker"], v, r["id"])
                        reconciled += 1
            return f"{min(len(outstanding), 2)} event refreshes, {reconciled} paper market reconciliations"

        task("settlement follow-up", settlements)
        for kind,endpoint in (("spot_pair","AssetPairs?pair=XBTUSD"),("spot_book","Depth?pair=XBTUSD&count=3")):
            task(kind+"/XBTUSD",lambda: self.get(kind,"XBTUSD","https://api.kraken.com/0/public/"+endpoint))
        return results
