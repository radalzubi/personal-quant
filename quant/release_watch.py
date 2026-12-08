"""Freeze and score one market-blind forecast per scheduled BLS headline release."""

from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from html.parser import HTMLParser
import json
from statistics import mean, median
from . import store
from .bulletin import original_headlines
from .macro_study import model, month_number
from .rules import NY

CALENDAR = "https://www.bls.gov/schedule/news_release/cpi.htm"
PROGRAM = "Registered CPI release forecast"
DESIGN = {
    "target": "First monthly seasonally adjusted change in all-items US CPI-U, percentage points",
    "window_hours": 72,
    "calendar_max_age_hours": 48,
    "selection": "First eligible registration in the 72 hours preceding the scheduled release",
    "model": "Consecutive-release ridge AR(1), lambda 1, empirical fitted residuals rounded to tenths",
    "point_baseline": "Median of the last three first-release observations",
    "distribution_baseline": "Empirical distribution of all earlier first releases",
    "threshold_pp": "0.2",
    "metrics": [
        "absolute error (pp)",
        "Brier for strictly above 0.2",
        "discrete CRPS (pp)",
    ],
}
HOUR = 3600


class CalendarTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.table = self.row = self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("th", "td") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None


def calendar_from_html(body):
    p = CalendarTable()
    p.feed(body.decode("utf-8-sig"))
    tables = [
        t
        for t in p.tables
        if t and t[0] == ["Reference Month", "Release Date", "Release Time"]
    ]
    if len(tables) != 1:
        raise ValueError("unrecognized BLS CPI schedule table")
    events = {}
    for month, day, clock in tables[0][1:]:
        period = datetime.strptime(month, "%B %Y").strftime("%Y-%m")
        text = day.replace(".", "").replace("Sept ", "Sep ") + " " + clock
        for fmt in ("%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p"):
            try:
                release = datetime.strptime(text, fmt).replace(tzinfo=NY)
                break
            except ValueError:
                continue
        else:
            raise ValueError("unrecognized BLS release date or time")
        if period in events:
            raise ValueError("duplicate CPI reference month")
        events[period] = store.instant(release.isoformat())
    return validate_calendar(events)


def validate_calendar(events):
    if not isinstance(events, dict) or not 1 <= len(events) <= 48:
        raise ValueError("expected a bounded monthly CPI calendar")
    clean = {}
    for key, value in events.items():
        month = datetime.strptime(key, "%Y-%m")
        stamp = store.instant(value)
        if (
            month.strftime("%Y-%m") != key
            or datetime.fromisoformat(stamp).astimezone(NY).strftime("%Y-%m") <= key
        ):
            raise ValueError("invalid reference period for CPI release")
        clean[key] = stamp
    return clean


def calendar(db, clock):
    row = store.evidence(db, clock, "cpi_calendar").get(("cpi_calendar", "CPI"))
    if not row or row["url"] != CALENDAR:
        return {}, None
    return validate_calendar(store.unpack(row)["events"]), row


def gap(a, b):
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def near_release(db, clock):
    events, _ = calendar(db, clock)
    return any(-HOUR <= gap(clock, deadline) <= HOUR for deadline in events.values())


def hist_counts(values):
    return dict(
        sorted(
            Counter(
                str(
                    Decimal(str(v)).quantize(Decimal(".1"), rounding=ROUND_HALF_UP)
                    + Decimal("0.0")
                )
                for v in values
            ).items()
        )
    )


def forecasts(receipts, period):
    target = month_number(datetime.strptime(period, "%Y-%m").strftime("%B %Y"))
    history = sorted(
        (month_number(store.unpack(r)["period"]), store.unpack(r)["pct"])
        for r in receipts
    )
    if not history or history[-1][0] != target - 1:
        raise ValueError("preceding month's first release is missing")
    fit = model(history, target)
    if fit is None:
        raise ValueError("insufficient consecutive first-release pairs")
    point, residuals = fit
    return dict(
        point_pp=point,
        distribution_counts=hist_counts(point + r for r in residuals),
        baseline_point_pp=median(y for _, y in history[-3:]),
        baseline_distribution_counts=hist_counts(y for _, y in history),
        training_issues=len(history),
    )


def freeze(db):
    """This write path takes the real clock after obtaining the SQLite writer lock."""
    with store.atomic(db):
        cutoff = store.now()
        events, cal = calendar(db, cutoff)
        eligible = sorted(
            (deadline, key)
            for key, deadline in events.items()
            if 0 < gap(cutoff, deadline) <= DESIGN["window_hours"] * HOUR
        )
        if not eligible:
            return {
                "state": "waiting",
                "reason": "No scheduled release in the next 72 hours",
            }
        deadline, period = eligible[0]
        existing = db.execute(
            "SELECT commitment FROM cpi_registration WHERE period=?", (period,)
        ).fetchone()
        if existing:
            return {
                "state": "already registered",
                "period": period,
                "commitment": existing[0],
            }
        if gap(cal["seen"], cutoff) > DESIGN["calendar_max_age_hours"] * HOUR:
            return {"state": "blocked", "reason": "Calendar needs a new observation"}
        label = datetime.strptime(period, "%Y-%m").strftime("%B %Y").upper()
        observed = original_headlines(db, cutoff, official_only=True)
        if label in observed:
            return {"state": "blocked", "reason": "Target headline already observed"}
        history = [
            r for k, r in observed.items() if month_number(k) < month_number(label)
        ]
        try:
            prediction = forecasts(history, period)
        except ValueError as exc:
            return {"state": "blocked", "reason": str(exc)}
        result = dict(
            state="registered before release",
            period=period,
            scheduled=deadline,
            **prediction
        )
        aid = store.record(db, PROGRAM, cutoff, [cal, *history], DESIGN, result)
        sealed = store.now()
        if sealed < cutoff or sealed >= deadline:
            raise ValueError("release window closed or clock moved during registration")
        proof = dict(
            attempt=aid,
            period=period,
            input_cutoff=cutoff,
            sealed=sealed,
            scheduled=deadline,
            design=DESIGN,
            code_sha256=store.project_version(),
            input_receipts=sorted([cal["id"], *[r["id"] for r in history]]),
            forecast=result,
        )
        payload = store.canonical(proof)
        commitment = store.digest(payload)
        db.execute(
            "INSERT INTO cpi_registration VALUES(?,?,?,?,?)",
            (period, aid, sealed, commitment, payload),
        )
        return {
            "state": "registered",
            "period": period,
            "commitment": commitment,
            "forecast": result,
        }


def losses(point, counts, actual):
    dist = [(float(x), n / sum(counts.values())) for x, n in counts.items()]
    prob = sum(p for x, p in dist if x > float(DESIGN["threshold_pp"]))
    # CRPS = E|X-y| - E|X-X'|/2 for the frozen empirical distribution.
    crps = (
        sum(p * abs(x - actual) for x, p in dist)
        - sum(p * q * abs(x - z) for x, p in dist for z, q in dist) / 2
    )
    return dict(
        absolute_error_pp=abs(point - actual),
        brier=(prob - int(actual > float(DESIGN["threshold_pp"]))) ** 2,
        crps_pp=crps,
    )


def checked_proof(db, period):
    row = db.execute(
        """SELECT c.payload,c.commitment,c.sealed,c.attempt_id,a.asof,a.code_hash,
                  a.inputs,a.result,a.config_hash,g.timestamp
           FROM cpi_registration c JOIN attempt a ON a.id=c.attempt_id
           JOIN generated g ON g.attempt_id=a.id WHERE c.period=?""",
        (period,),
    ).fetchone()
    if not row:
        raise ValueError("no registered CPI forecast for " + period)
    (
        payload,
        commitment,
        sealed,
        attempt,
        cutoff,
        code,
        inputs,
        result,
        config,
        created,
    ) = row
    proof = json.loads(payload)
    if not (
        store.digest(payload) == commitment
        and store.canonical(proof) == payload
        and (proof["attempt"], proof["period"], proof["sealed"], proof["input_cutoff"])
        == (attempt, period, sealed, cutoff)
        and cutoff <= created <= sealed < proof["scheduled"]
        and proof["code_sha256"] == code
        and store.digest(store.canonical(proof["design"])) == config
        and proof["input_receipts"] == json.loads(inputs)
        and proof["forecast"] == json.loads(result)
        and attempt
        == store.digest(
            store.canonical([PROGRAM, cutoff, json.loads(inputs), config, code])
        )
    ):
        raise ValueError("CPI registration or supporting attempt failed verification")
    return payload


def report(db, asof):
    asof = store.instant(asof)
    releases = original_headlines(db, asof, official_only=True)
    rows = []
    for row in db.execute(
        "SELECT * FROM cpi_registration WHERE sealed<=? ORDER BY period", (asof,)
    ):
        p = json.loads(checked_proof(db, row["period"]))
        period = p["period"]
        f = p["forecast"]
        label = datetime.strptime(period, "%Y-%m").strftime("%B %Y").upper()
        out = dict(
            period=period,
            registered=p["sealed"],
            scheduled=p["scheduled"],
            commitment=row["commitment"],
            forecast_pp=f["point_pp"],
            baseline_pp=f["baseline_point_pp"],
            state="awaiting first release",
        )
        source = releases.get(label)
        if source:
            obs = store.unpack(source)
            if obs.get("correction_notice"):
                out["state"] = (
                    "excluded: first available copy carries a correction notice"
                )
            elif (
                source["valid"] <= p["sealed"]
                or source["seen"] <= p["sealed"]
                or obs.get("interval_months") != 1
            ):
                out["state"] = (
                    "excluded: release predates registration or target definition differs"
                )
            else:
                actual = obs["pct"]
                out.update(
                    state="scored",
                    actual_pp=actual,
                    source=source["id"],
                    published=source["valid"],
                    first_seen=source["seen"],
                    model=losses(f["point_pp"], f["distribution_counts"], actual),
                    baseline=losses(
                        f["baseline_point_pp"],
                        f["baseline_distribution_counts"],
                        actual,
                    ),
                )
        elif asof >= p["scheduled"]:
            out["state"] = "scheduled time passed; headline unavailable"
        rows.append(out)
    scored = [r for r in rows if r["state"] == "scored"]
    events, _ = calendar(db, asof)
    first_calendar = db.execute(
        "SELECT MIN(seen) FROM receipt WHERE kind='cpi_calendar' AND url=? AND seen<=? AND valid<=?",
        (CALENDAR, asof, asof),
    ).fetchone()[0]
    considered = (
        [
            key
            for key, day in sorted(events.items())
            if first_calendar <= day and gap(asof, day) <= DESIGN["window_hours"] * HOUR
        ]
        if first_calendar
        else []
    )
    missed = [key for key in considered if key not in {r["period"] for r in rows}]
    return dict(
        state="forward measurement",
        calendar_months_in_window=considered,
        months_without_registration=missed,
        registered_months=len(rows),
        scored_release_months=len(scored),
        pending_or_excluded=len(rows) - len(scored),
        observations=rows,
        mean_losses=(
            {
                name: {k: mean(r[name][k] for r in scored) for k in scored[0][name]}
                for name in ("model", "baseline")
            }
            if scored
            else None
        ),
        reasons=[
            "One observation per release month. Market-blind forecast; venue settlement, executable prices and P&L require separate evidence."
        ],
    )


def restore_registrations(source, target, commitments):
    """Recover published registrations into an existing operator ledger on upgrade."""
    if not source.execute(
        "SELECT 1 FROM sqlite_master WHERE name='cpi_registration'"
    ).fetchone():
        return
    for period, aid, sealed, digest, payload in source.execute(
        "SELECT * FROM cpi_registration"
    ):
        if commitments.get(period) != digest:
            continue
        with store.atomic(target):
            if target.execute(
                "SELECT 1 FROM cpi_registration WHERE period=?", (period,)
            ).fetchone():
                continue
            proof = json.loads(checked_proof(source, period))
            pending = list(proof["input_receipts"])
            copied = set()
            while pending:
                rid = pending.pop()
                if rid in copied:
                    continue
                row = source.execute(
                    """SELECT kind,name,url,data,seen,valid,representation FROM receipt JOIN blob USING(hash)
                       WHERE id=?""",
                    (rid,),
                ).fetchone()
                if row is None or store.put(target, *row) != rid:
                    raise ValueError("archived CPI input failed its receipt check")
                copied.add(rid)
                if row[0] in ("cpi_release", "cpi_calendar"):
                    parent = json.loads(row[3]).get("raw_receipt")
                    if parent:
                        pending.append(parent)
            attempt = source.execute(
                "SELECT * FROM attempt WHERE id=?", (aid,)
            ).fetchone()
            generated = source.execute(
                "SELECT * FROM generated WHERE attempt_id=?", (aid,)
            ).fetchone()
            target.execute(
                "INSERT OR IGNORE INTO attempt VALUES(?,?,?,?,?,?,?)", tuple(attempt)
            )
            target.execute(
                "INSERT OR IGNORE INTO generated VALUES(?,?)", tuple(generated)
            )
            target.execute(
                "INSERT INTO cpi_registration VALUES(?,?,?,?,?)",
                (period, aid, sealed, digest, payload),
            )
            checked_proof(target, period)


def upgrade_operator(dest, bundled):
    """An existing user's registration for the same period always takes precedence."""
    import sqlite3
    from contextlib import closing

    if not bundled.is_file() or dest.resolve() == bundled.resolve():
        return
    commitments = {
        p.name[:7]: p.read_text().split()[0]
        for p in (store.ROOT / "evidence/commitments").glob("????-??-cpi.sha256")
    }
    if commitments:
        with closing(
            sqlite3.connect(bundled.resolve().as_uri() + "?mode=ro", uri=True)
        ) as src, closing(store.connect(dest)) as target:
            restore_registrations(src, target, commitments)
