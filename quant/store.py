"""Immutable evidence with separate valid-time and availability-time clocks."""

import hashlib
import json
import sqlite3
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager, nullcontext

ROOT = Path(__file__).resolve().parents[1]


def instant(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("timezone required")
    return (
        t.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def now():
    return instant(datetime.now(timezone.utc).isoformat())


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(
        data if isinstance(data, bytes) else data.encode()
    ).hexdigest()


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.executescript("""
    PRAGMA foreign_keys=ON;
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS blob(hash TEXT PRIMARY KEY, data BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS receipt(id TEXT PRIMARY KEY, kind TEXT, name TEXT, url TEXT,
      seen TEXT, valid TEXT, representation TEXT, hash TEXT REFERENCES blob);
    CREATE INDEX IF NOT EXISTS clocks ON receipt(kind,name,seen,valid);
    CREATE TABLE IF NOT EXISTS attempt(id TEXT PRIMARY KEY, program TEXT, asof TEXT,
      config_hash TEXT, code_hash TEXT, inputs TEXT, result TEXT);
    CREATE TABLE IF NOT EXISTS incident(time TEXT, source TEXT, reason TEXT);
    CREATE TABLE IF NOT EXISTS generated(attempt_id TEXT PRIMARY KEY REFERENCES attempt, timestamp TEXT);
    CREATE TABLE IF NOT EXISTS decision(attempt_id TEXT PRIMARY KEY REFERENCES attempt, state TEXT, reasons TEXT);
    CREATE TABLE IF NOT EXISTS config(name TEXT PRIMARY KEY, value TEXT);
    INSERT OR IGNORE INTO config VALUES ('stop','0');
    CREATE TABLE IF NOT EXISTS paper_order(id TEXT PRIMARY KEY, market TEXT, cluster TEXT,
      side TEXT, action TEXT, quantity TEXT, limit_px TEXT, state TEXT, remaining TEXT,
      reserve TEXT, accumulator TEXT, intent TEXT);
    CREATE TABLE IF NOT EXISTS journal(id TEXT PRIMARY KEY, order_id TEXT, market TEXT,
      side TEXT, quantity TEXT, cash TEXT, fee TEXT, reason TEXT, evidence TEXT);
    CREATE TABLE IF NOT EXISTS consumed(book TEXT, side TEXT, price TEXT, qty TEXT,
      PRIMARY KEY(book,side,price));
    CREATE TABLE IF NOT EXISTS resolved(market TEXT PRIMARY KEY, value TEXT, evidence TEXT);
    CREATE TABLE IF NOT EXISTS paper_evaluation(id TEXT PRIMARY KEY, attempt_id TEXT REFERENCES attempt,
      market TEXT, receipt_id TEXT REFERENCES receipt, checked TEXT, outcome TEXT, reasons TEXT);
    CREATE TABLE IF NOT EXISTS paper_equity_mark(id TEXT PRIMARY KEY,checked TEXT NOT NULL,payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS cpi_market_cohort(event TEXT PRIMARY KEY,cutoff TEXT NOT NULL,sealed TEXT NOT NULL,commitment TEXT UNIQUE NOT NULL,payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS cpi_registration(period TEXT PRIMARY KEY,attempt_id TEXT UNIQUE REFERENCES attempt(id),sealed TEXT NOT NULL,commitment TEXT UNIQUE NOT NULL,payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS weather_cohort(id TEXT PRIMARY KEY,event TEXT,cutoff TEXT,sealed TEXT,payload TEXT);
    CREATE INDEX IF NOT EXISTS weather_cohort_time ON weather_cohort(event,sealed);
    CREATE TABLE IF NOT EXISTS order_terms(order_id TEXT PRIMARY KEY REFERENCES paper_order,decision_id TEXT REFERENCES decision(attempt_id),fee_version TEXT,sources TEXT);
    CREATE TABLE IF NOT EXISTS fee_audit(id TEXT PRIMARY KEY,order_id TEXT REFERENCES paper_order,at TEXT,action TEXT,version TEXT,detail TEXT);
    CREATE TABLE IF NOT EXISTS requests(day TEXT, host TEXT, count INTEGER,
      PRIMARY KEY(day,host));
    """)
    for table in [
        "blob",
        "receipt",
        "attempt",
        "journal",
        "resolved",
        "decision",
        "generated",
        "paper_evaluation",
        "cpi_registration",
        "cpi_market_cohort",
        "paper_equity_mark",
        "weather_cohort",
        "order_terms",
        "fee_audit",
    ]:
        for action in ("UPDATE", "DELETE"):
            con.execute(
                f"CREATE TRIGGER IF NOT EXISTS lock_{table}_{action} BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT,'append-only'); END"
            )
    return con


@contextmanager
def atomic(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def put(db, kind, name, url, raw, seen, valid=None, representation="HTTP body"):
    raw = raw.encode() if isinstance(raw, str) else raw
    seen = instant(seen)
    valid = instant(valid or seen)
    h = digest(raw)
    ident = digest(canonical([kind, name, url, seen, valid, representation, h]))
    db.execute("INSERT OR IGNORE INTO blob VALUES(?,?)", (h, raw))
    db.execute(
        "INSERT OR IGNORE INTO receipt VALUES(?,?,?,?,?,?,?,?)",
        (ident, kind, name, url, seen, valid, representation, h),
    )
    return ident


def evidence(db, clock, kind=None):
    t = instant(clock)
    rows = db.execute(
        """SELECT r.*, b.data FROM receipt r JOIN blob b ON b.hash=r.hash
       WHERE r.seen<=? AND r.valid<=? AND (? IS NULL OR kind=?) ORDER BY seen,id""",
        (t, t, kind, kind),
    )
    return {(r["kind"], r["name"]): dict(r) for r in rows}


@lru_cache(maxsize=1)
def project_version():
    return digest(
        canonical(
            {
                f.name: digest(f.read_bytes())
                for f in sorted((ROOT / "quant").glob("*.py"))
            }
        )
    )


def record(db, program, clock, inputs, config, result):
    ids = sorted({r["id"] for r in inputs})
    config_hash = digest(canonical(config))
    code = project_version()
    key = digest(canonical([program, clock, ids, config_hash, code]))
    payload = canonical(result)
    with nullcontext() if db.in_transaction else atomic(db):
        db.execute(
            "INSERT OR IGNORE INTO attempt VALUES(?,?,?,?,?,?,?)",
            (key, program, clock, config_hash, code, canonical(ids), payload),
        )
        db.execute("INSERT OR IGNORE INTO generated VALUES(?,?)", (key, now()))
        saved = db.execute("SELECT result FROM attempt WHERE id=?", (key,)).fetchone()[
            0
        ]
        if saved != payload:
            raise ValueError("nondeterministic replay")
    return key


def unpack(row):
    return json.loads(row["data"])


def check(db):
    bad = [
        h for h, data in db.execute("SELECT hash,data FROM blob") if digest(data) != h
    ]
    if (
        bad
        or db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("integrity failure")
    for row in db.execute(
        "SELECT id,kind,name,url,seen,valid,representation,hash FROM receipt"
    ):
        if row[0] != digest(canonical(list(row)[1:])):
            raise ValueError("receipt metadata digest mismatch")
    orphans = db.execute(
        "SELECT 1 FROM attempt a,json_each(a.inputs) i LEFT JOIN receipt r ON r.id=i.value WHERE r.id IS NULL LIMIT 1"
    ).fetchone()
    if orphans:
        raise ValueError("experiment refers to missing evidence")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "cpi_registration" in tables:
        from .release_watch import checked_proof
        for (period,) in db.execute("SELECT period FROM cpi_registration"):
            checked_proof(db, period)
    if "cpi_market_cohort" in tables:
        for event, cutoff, sealed, commitment, payload in db.execute("SELECT * FROM cpi_market_cohort"):
            fields = json.loads(payload)
            if digest(payload) != commitment or (event, cutoff, sealed) != (fields["event"], fields["cutoff"], fields["sealed"]):
                raise ValueError("CPI market cohort integrity failure")
    if "paper_equity_mark" in tables:
        for key,clock,payload in db.execute("SELECT id,checked,payload FROM paper_equity_mark"):
            if digest(canonical([clock,payload])) != key:
                raise ValueError("paper equity mark digest mismatch")
