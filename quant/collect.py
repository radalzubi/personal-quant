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
    "www.federalreserve.gov": r"/newsevents/pressreleases/monetary(?:20240918|20241107|20241218|20250129)a\.htm",
    "fred.stlouisfed.org": r"/graph/fredgraph\.csv",
    "external-api.kalshi.com": r"/trade-api/v2/(?:series(?:/fee_changes|/[A-Z0-9]+)?|events(?:/fee_changes|/[A-Z0-9.-]+)?|markets(?:/[A-Z0-9.-]+(?:/orderbook)?)?|historical/(?:cutoff|markets))",
    "assets.kalshi.com": r"/contract_terms/(?:GLOBALTEMPERATURE|CPI|TSAW|PAYROLLS|CRICKETMATCHWIN|FOOTBALLGAMEWIN|TENNISMATCHWINNER)\.pdf",
    "kalshi.com": r"/docs/kalshi-fee-schedule\.pdf",
    "api.weather.gov": r"/(?:stations/KNYC/observations/latest|gridpoints/OKX/34,45/forecast)",
    "www.bls.gov": r"/(?:news\.release/cpi\.nr0\.htm|schedule/news_release/cpi\.htm)",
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
    if kind == "bls_calendar":
        from .release_watch import calendar_from_html
        calendar_from_html(body)
        return None
    if kind == "policy_statement":
        from .policy_notice import decode_statement
        return decode_statement(key,body)["publication"]
    if kind == "effr_csv":
        from .policy_notice import decode_rates
        decode_rates(body)
        return None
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
    if kind == "cpi_calendar":
        from .release_watch import validate_calendar
        validate_calendar(obj["events"])
        return None
    if kind == "policy_notice":
        from decimal import Decimal
        if not key.startswith("FOMC-") or key[5:] != obj["publication"][:10] or not Decimal(obj["lower_pct"]) < Decimal(obj["upper_pct"]):
            raise ValueError("invalid policy notice")
        return instant(obj["publication"])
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
        if kind == "bls_calendar":
            from .release_watch import calendar_from_html
            fields={"events":calendar_from_html(body),"raw_receipt":rid}
            put(db,"cpi_calendar","CPI",url,json.dumps(fields,sort_keys=True),seen,representation="monthly schedule extracted from archived HTTP body")
        if kind in ("policy_statement","effr_csv"):
            from .policy_notice import decode_statement,decode_rates
            result=decode_statement(key,body) if kind=="policy_statement" else decode_rates(body)
            put(db,"policy_notice" if kind=="policy_statement" else "policy_reference",key,url,
                json.dumps(dict(result,raw_receipt=rid),sort_keys=True),seen,valid,"extraction from archived HTTP body")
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
    def __init__(self, db, contact=None, job_id=None, refresh_books=False):
        self.refresh_books = refresh_books
        self.job_id = job_id
        self.captured_receipts = set()
        self.db = db
        from .operator_config import settings
        self.contact = settings().contact if contact is None else contact
        self.lane = None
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
            from .collection_plan import before_request
            before_request(self.db,day,host,self.lane)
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

        from .collection_plan import Task, choose, VENUE, elapsed
        from .eligibility import weather_times
        from .store import evidence, unpack
        from urllib.parse import urlsplit
        clock = now()
        tasks = []
        known = evidence(db,clock,"event")
        job = db.execute("SELECT key FROM job WHERE id=?",(self.job_id,)).fetchone() if self.job_id else None
        force_books = self.refresh_books or bool(job and "/after-gap/" in job[0])
        near = set()
        for r in known.values():
            ev = unpack(r)["event"]
            for m in ev["markets"]:
                if m["status"] == "active":
                    close = weather_times(m)["conservative_close"] if ev.get("series_ticker")=="KXHIGHNY" else instant(m["close_time"])
                    if 0 <= elapsed(clock,close) <= 5400:
                        near.add(ev.get("series_ticker"))
        seen_events = {}

        def read_event(key):
            if key not in seen_events:
                url = API + "/events/" + quote(key) + "?with_nested_markets=true"
                seen_events[key] = self.get("event", key, url)
            return seen_events[key]

        from .lifecycle import due_weather
        pending = set(due_weather(db,clock))
        for (_,key),r in known.items():
            if any(m["status"] not in ("finalized","settled") and instant(m["close_time"]) <= clock
                   for m in unpack(r)["event"]["markets"]):
                pending.add(key)
        for key in pending:
            tasks.append(Task("follow-up/"+key, VENUE,1,3600,"lifecycle",1,lambda key=key: read_event(key)))

        def weather_market():
            from datetime import datetime

            events, complete = self.pages(
                "events",
                {"series_ticker": "KXHIGHNY", "status": "open", "limit": "100"}, 2,
            )
            if not complete:
                raise ValueError("discovery incomplete")
            from .rules import NY
            local_day = datetime.fromisoformat(clock).astimezone(NY).date()
            tradable_dates = [e for e in events if datetime.strptime(e["event_ticker"].split("-")[1], "%y%b%d").date() >= local_day]
            for event in sorted(
                tradable_dates,
                key=lambda e: datetime.strptime(
                    e["event_ticker"].split("-")[1], "%y%b%d"
                ),
            )[:1]:
                key = event["event_ticker"]
                raw = read_event(key)
                self.get("event_fees", key, API+"/events/fee_changes?"+urlencode({"event_ticker":key}))
                markets = json.loads(raw)["event"]["markets"]
                if len(markets) != 6:
                    raise ValueError("unexpected weather universe; six-book cohort unavailable")
                for m in markets:
                    ticker = m["ticker"]
                    self.get(
                        "book", ticker, API + "/markets/" + quote(ticker) + "/orderbook"
                    )

        from .release_watch import CALENDAR, near_release
        bls_due=near_release(db,clock)
        jobs = [
            ("bls_calendar","CPI",CALENDAR),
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
            if not last or not fresh(last, clock, 72000):
                jobs.append(("governing_pdf", doc["key"], doc["url"]))
        intervals = {"series":43200,"fees":43200,"cutoff":86400,"governing_pdf":72000,
                     "obs":3600,"forecast":3600,"macro":21600,"bls_bulletin":300 if bls_due else 3600,"bls_calendar":21600,
                     "crypto":21600,"filing":21600,"gdelt":21600}
        for kind,key,url in jobs:
            tasks.append(Task(kind+"/"+key,urlsplit(url).hostname,1,intervals[kind],"reference",
                              0 if kind=="bls_bulletin" and bls_due else 2 if kind in ("obs","forecast") else 3,
                              lambda kind=kind,key=key,url=url:self.get(kind,key,url)))
        urgent = "KXHIGHNY" in near
        tasks.append(Task("event and books",VENUE,10,0 if force_books else 1800 if urgent else 14400,"weather",0 if urgent or force_books else 2,weather_market))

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
            from .macro_score import monitored_markets
            for m in monitored_markets(json.loads(raw)["event"]):
                ticker = m["ticker"]
                self.get("macro_market", ticker, API + "/markets/" + quote(ticker))
                self.get(
                    "book",
                    ticker,
                    API + "/markets/" + quote(ticker) + "/orderbook?depth=10",
                )

        urgent = "KXCPI" in near
        tasks.append(Task("CPI event and books",VENUE,10,0 if force_books else 1800 if urgent or force_books else 21600,"cpi",0 if urgent or force_books else 2,macro_market))

        def settlements():
            from .store import evidence, unpack
            from .paper import settle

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
            return f"{reconciled} paper market reconciliations"

        for kind,endpoint in (("spot_pair","AssetPairs?pair=XBTUSD"),("spot_book","Depth?pair=XBTUSD&count=3")):
            url="https://api.kraken.com/0/public/"+endpoint
            tasks.append(Task(kind+"/XBTUSD","api.kraken.com",1,43200 if kind=="spot_pair" else 3600,
                              "reference",2,lambda kind=kind,url=url:self.get(kind,"XBTUSD",url)))
        selected,deferred = choose(db,clock,tasks,32-self.count)
        results.update(deferred)
        for task in selected:
            self.lane = task.lane
            db.execute("INSERT INTO poll_task VALUES(?,?,0) ON CONFLICT(name) DO UPDATE SET attempted=excluded.attempted,success=0",
                       (task.name,clock))
            try:
                outcome = task.action()
                results[task.name] = outcome if isinstance(outcome,str) else "completed"
                db.execute("UPDATE poll_task SET success=1 WHERE name=? AND attempted=?",(task.name,clock))
            except (ValueError,OSError,KeyError,RuntimeError) as exc:
                reason = type(exc).__name__ + " " + str(exc)[:180]
                db.execute("INSERT INTO incident VALUES(?,?,?)",(now(),task.name,reason))
                results[task.name] = reason
        self.lane = None
        results["settlement follow-up"] = settlements()
        return results
