"""Record the independent execution check for each forecast in a native collection cycle."""

from decimal import Decimal as D
from .store import canonical, digest, evidence, unpack, now
from .paper import place, match, fresh


def assess(db, aid, forecast, rows, checked, captured_receipts=()):
    reasons = list(forecast.get("reasons", []))
    if forecast.get("paper") != "experimental paper":
        reasons.append("forecast admission declined")
    if db.execute("SELECT value FROM config WHERE name='stop'").fetchone()[0] != "0":
        reasons.append("paper stop active")
    b = rows.get(("book", forecast["market"]))
    if not b or not fresh(b["seen"], checked, 30):
        reasons.append("no executable snapshot within 30 seconds of execution check")
    if not b or b["representation"] != "HTTP body" or b["id"] not in captured_receipts:
        reasons.append(
            "order requires a native public response for this collection cycle"
        )
    if not forecast.get("ask") or D(forecast.get("quantity") or "0") != 1:
        reasons.append("requested one-contract depth unavailable")
    if not db.execute(
        "SELECT 1 FROM decision WHERE attempt_id=? AND state='admitted'", (aid,)
    ).fetchone():
        reasons.append("missing admitted decision bound to forecast")
    return b, list(dict.fromkeys(reasons))


def submit_experiments(db, forecasts, clock, captured_receipts=()):
    rows = evidence(db, clock)
    from .paper import remaining_terms
    from .store import atomic
    old_orders = db.execute("SELECT id FROM paper_order WHERE state IN ('open','partial')").fetchall()
    for pending in old_orders:
        checked = now()
        current = evidence(db,checked)
        with atomic(db):
            order = db.execute("SELECT * FROM paper_order WHERE id=?",(pending["id"],)).fetchone()
            if order["state"] not in ("open","partial") or not remaining_terms(db,order,checked,current):
                continue
        book = current.get(("book",order["market"]))
        if book and book["id"] in captured_receipts and fresh(book["seen"],checked,30):
            try:
                match(db,order["id"],book,checked)
            except ValueError as exc:
                db.execute("INSERT INTO incident VALUES(?,?,?)",(checked,"pending paper order",str(exc)[:180]))
    for aid, f in forecasts:
        checked = now()
        book, reasons = assess(db, aid, f, rows, checked, captured_receipts)
        outcome = "rejected"
        if not reasons:
            ser = unpack(rows["series", f.get("series", "KXHIGHNY")])["series"]
            try:
                place(
                    db,
                    aid,
                    f["market"],
                    f["event"],
                    "yes",
                    "buy",
                    D("1.00"),
                    D(f["ask"]),
                    D(str(ser["fee_multiplier"])),
                    book,
                    checked,
                    [],
                )
                match(db, aid, book, now())
                outcome = db.execute(
                    "SELECT state FROM paper_order WHERE id=?", (aid,)
                ).fetchone()[0]
            except ValueError as exc:
                reasons.append(str(exc))
        snapshot = book["id"] if book else None
        key = digest(canonical([aid, snapshot, outcome, reasons]))
        db.execute(
            "INSERT OR IGNORE INTO paper_evaluation VALUES(?,?,?,?,?,?,?)",
            (key, aid, f["market"], snapshot, checked, outcome, canonical(reasons)),
        )
