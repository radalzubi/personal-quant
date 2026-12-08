"""Atomic, fully collateralized, long-only YES/NO inventory. Dollars are Decimal strings."""

from decimal import Decimal as D, ROUND_CEILING
from datetime import datetime
from .books import fee, levels, number, ZERO as Z
from .store import atomic, canonical, digest, unpack

START = D("1000")
CLUSTER_CAP = D("10")
ACCOUNT_CAP = D("40")
TICK = D(".0001")


def total(rows):
    return sum((D(r[0]) for r in rows), Z)


def position(db, market, side):
    return total(
        db.execute(
            "SELECT quantity FROM journal WHERE market=? AND side=?", (market, side)
        )
    )


def account(db):
    cash = START + total(db.execute("SELECT cash FROM journal"))
    reserved = total(db.execute("SELECT reserve FROM paper_order"))
    return cash, reserved, cash - reserved


def exposure(db, cluster=None):
    # Remaining average cost is the premium at risk. Realized gains cannot subsidize reopened exposure.
    sql = """SELECT j.market,j.side,j.quantity,j.cash FROM journal j JOIN paper_order o ON o.id=j.order_id
           WHERE (? IS NULL OR o.cluster=?) AND j.market NOT IN (SELECT market FROM resolved) ORDER BY j.rowid"""
    holdings = {}
    for market, side, qty, cash in db.execute(sql, (cluster, cluster)):
        q = D(qty)
        key = (market, side)
        old_qty, basis = holdings.get(key, (Z, Z))
        if q > 0:
            basis -= D(cash)
        elif q < 0:
            if old_qty < -q:
                raise ValueError("inventory journal underflow")
            basis = Z if old_qty == -q else basis * (old_qty + q) / old_qty
        holdings[key] = (old_qty + q, basis)
    positions = sum((b for q, b in holdings.values() if q > 0), Z)
    reserves = total(
        db.execute(
            "SELECT reserve FROM paper_order WHERE ? IS NULL OR cluster=?",
            (cluster, cluster),
        )
    )
    return positions + reserves


def fresh(then, clock, seconds):
    interval = (
        datetime.fromisoformat(clock.replace("Z", "+00:00"))
        - datetime.fromisoformat(then.replace("Z", "+00:00"))
    ).total_seconds()
    return 0 <= interval <= seconds


def reserve_for(q, limit, mult):
    # Upper bound on all fills at or better than limit, plus per-level ceilings.
    return (q * (limit + D(".0175") * mult) + TICK * (q * 100 + 1)).quantize(
        TICK, rounding=ROUND_CEILING
    )


def gate(db, market, event, book, clock, findings):
    if db.execute("SELECT value FROM config WHERE name='stop'").fetchone()[0] != "0":
        raise ValueError("critical veto: paper stop")
    if db.execute("SELECT 1 FROM resolved WHERE market=?", (market,)).fetchone():
        raise ValueError("already settled")
    if findings:
        raise ValueError("critical veto: " + "; ".join(findings))
    decision = db.execute(
        """SELECT d.state,a.inputs,a.id,json_extract(a.result,'$.fee_version') AS fee_version FROM decision d JOIN attempt a ON a.id=d.attempt_id
        WHERE json_extract(a.result,'$.market')=? AND a.asof<=? ORDER BY a.asof DESC, a.rowid DESC LIMIT 1""",
        (market, clock),
    ).fetchone()
    if (
        not decision
        or decision["state"] != "admitted"
        or book["id"] not in __import__("json").loads(decision["inputs"])
    ):
        raise ValueError("critical veto: no approved decision for this book")
    if (
        book["kind"] != "book"
        or book["name"] != market
        or not market.startswith(event + "-")
        or not fresh(book["seen"], clock, 30)
    ):
        raise ValueError("stale or mismatched depth")
    return decision


def place(
    db, client_id, m, cluster, side, action, qty, price, mult, book, clock, findings
):
    qty, price, mult = map(number, (qty, price, mult))
    if (
        side not in ("yes", "no")
        or action not in ("buy", "sell")
        or not 0 < price < 1
        or qty <= 0
        or qty != qty.quantize(D(".01"))
        or price != price.quantize(TICK)
        or mult < 0
    ):
        raise ValueError("invalid intent")
    intent = canonical(
        [m, cluster, side, action, str(qty), str(price), str(mult), book["id"]]
    )
    with atomic(db):
        old = db.execute(
            "SELECT intent FROM paper_order WHERE id=?", (client_id,)
        ).fetchone()
        if old:
            if intent != old[0]:
                raise ValueError("client id reused for different intent")
            return client_id
        from .store import evidence
        from .event_fees import terms
        decision = gate(db, m, cluster, book, clock, findings)
        version, current_mult, refs, risks = terms(evidence(db, clock), m, cluster, clock)
        if risks or current_mult != mult or decision["fee_version"] != version:
            raise ValueError("unapproved fee terms: " + ", ".join(risks or ["decision or multiplier mismatch"]))
        hold = reserve_for(qty, price, mult) if action == "buy" else Z
        if action == "sell":
            pending = total(
                db.execute(
                    "SELECT remaining FROM paper_order WHERE market=? AND side=? AND action='sell' AND state IN ('open','partial','unknown')",
                    (m, side),
                )
            )
            if qty > position(db, m, side) - pending:
                raise ValueError("insufficient inventory")
        if hold > account(db)[2]:
            raise ValueError("insufficient cash")
        if hold and (
            hold + exposure(db, cluster) > CLUSTER_CAP
            or hold + exposure(db) > ACCOUNT_CAP
        ):
            raise ValueError("cluster or account loss limit")
        db.execute(
            "INSERT INTO paper_order VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                client_id,
                m,
                cluster,
                side,
                action,
                str(qty),
                str(price),
                "open",
                str(qty),
                str(hold),
                "0",
                intent,
            ),
        )
        db.execute("INSERT INTO order_terms VALUES(?,?,?,?)",
                   (client_id,decision["id"],version,canonical(sorted(r["id"] for r in refs))))
    return client_id


def remaining_terms(db, order, clock, rows):
    """Called inside the order transaction before reserving further execution."""
    from .event_fees import terms
    version, mult, refs, risks = terms(rows, order["market"], order["cluster"], clock)
    oid = order["id"]
    binding = db.execute("SELECT * FROM order_terms WHERE order_id=?", (oid,)).fetchone()
    sources = sorted(r["id"] for r in refs)
    if risks or not binding or binding["fee_version"] != version:
        reason = risks or ["fee version changed" if binding else "legacy intent missing fee binding"]
        db.execute("UPDATE paper_order SET state='cancelled',reserve='0' WHERE id=?", (oid,))
        db.execute("INSERT INTO fee_audit VALUES(?,?,?,?,?,?)",
                   (digest(canonical([oid,"cancel"])),oid,clock,"cancel remainder",version,
                    canonical(dict(reasons=reason,sources=sources,remaining=order["remaining"]))))
        return None
    return version, mult, sources


def remaining_depth(db, market, side, buy, book):
    """Share the same resting-liquidity accounting for matching and liquidation."""
    resting = ("no" if side == "yes" else "yes") if buy else side
    token = digest(market)
    for price, displayed in levels(unpack(book), side, buy):
        bid = str((1 - price if buy else price).normalize())
        row = db.execute("SELECT qty FROM consumed WHERE book=? AND side=? AND price=?",
                         (token,resting,bid)).fetchone()
        used = D(row[0]) if row else Z
        if displayed > used:
            yield price, displayed-used, token, resting, bid, used


def match(db, oid, book, clock, findings=()):
    with atomic(db):
        order = db.execute("SELECT * FROM paper_order WHERE id=?", (oid,)).fetchone()
        if not order:
            raise ValueError("unknown intent")
        if order["state"] not in ("open", "partial"):
            return
        m, s = order["market"], order["side"]
        from .store import evidence
        current = remaining_terms(db, order, clock, evidence(db, clock))
        if not current:
            return
        version, mult, sources = current
        decision = gate(db, m, order["cluster"], book, clock, findings)
        if decision["fee_version"] != version:
            raise ValueError("current decision has no matching fee version")
        buy = order["action"] == "buy"
        left, limit, carry = map(
            D, (order["remaining"], order["limit_px"], order["accumulator"])
        )
        for p, available, token, side, bid, earlier in remaining_depth(db,m,s,buy,book):
            if (buy and p > limit) or (not buy and p < limit) or left == 0:
                break
            take = min(available, left)
            fees, carry = fee(p, take, mult, carry, buy=buy)
            cash = p * take * (-1 if buy else 1) - fees
            journal_id = digest(canonical([oid, book["id"], bid, str(left)]))
            db.execute(
                "INSERT INTO journal VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    journal_id,
                    oid,
                    m,
                    s,
                    str(take if buy else -take),
                    str(cash),
                    str(fees),
                    "paper depth match",
                    book["id"],
                ),
            )
            db.execute(
                "INSERT OR REPLACE INTO consumed VALUES(?,?,?,?)",
                (token, side, bid, str(earlier + take)),
            )
            db.execute("INSERT INTO fee_audit VALUES(?,?,?,?,?,?)",
                       (journal_id,oid,clock,"fill",version,canonical(dict(
                           sources=sources, decision=decision["id"], book=book["id"],
                           multiplier=str(mult),fee=str(fees),quantity=str(take)))))
            left -= take
        state = (
            "filled"
            if left == 0
            else ("partial" if left < D(order["quantity"]) else "open")
        )
        reserved = reserve_for(left, limit, mult) if left and buy else Z
        db.execute(
            "UPDATE paper_order SET remaining=?,reserve=?,accumulator=?,state=? WHERE id=?",
            (str(left), str(reserved), str(carry), state, oid),
        )
        if account(db)[2] < 0 or position(db, m, s) < 0:
            raise ValueError("account invariant failure")


def cancel(db, oid):
    with atomic(db):
        db.execute(
            "UPDATE paper_order SET reserve='0',state='cancelled' WHERE id=? AND state IN ('open','partial')",
            (oid,),
        )


def uncertain(db, oid):
    with atomic(db):
        db.execute(
            "UPDATE paper_order SET state='unknown' WHERE id=? AND state IN ('open','partial')",
            (oid,),
        )


def reconcile(db, oid):
    # The local journal is authoritative only for this simulator.
    with atomic(db):
        row = db.execute("SELECT * FROM paper_order WHERE id=?", (oid,)).fetchone()
        if not row:
            raise ValueError("missing local order; manual review")
        if row["state"] == "unknown":
            done = abs(
                total(
                    db.execute("SELECT quantity FROM journal WHERE order_id=?", (oid,))
                )
            )
            if D(row["remaining"]) != D(row["quantity"]) - done:
                raise ValueError("journal mismatch; remain frozen")
            state = (
                "open" if done == 0 else "partial" if D(row["remaining"]) else "filled"
            )
            db.execute("UPDATE paper_order SET state=? WHERE id=?", (state, oid))


def settle(db, m, yes_value, evidence_id):
    value = number(yes_value)
    if not 0 <= value <= 1:
        raise ValueError("invalid settlement")
    with atomic(db):
        # Only an archived venue market with its final scalar or binary result can settle.
        row = db.execute(
            "SELECT r.*,b.data FROM receipt r JOIN blob b USING(hash) WHERE id=? AND kind='event'",
            (evidence_id,),
        ).fetchone()
        markets = unpack(row)["event"]["markets"] if row else []
        official = next(
            (x for x in markets if x["ticker"] == m and x["status"] == "finalized"), {}
        )
        raw = official.get("settlement_value_dollars")
        if raw is None:
            raw = {"yes": "1", "no": "0"}.get(official.get("result"))
        if raw is None or number(raw) != value:
            raise ValueError("unconfirmed venue resolution")
        existing = db.execute(
            "SELECT value FROM resolved WHERE market=?", (m,)
        ).fetchone()
        if existing:
            if D(existing[0]) != value:
                raise ValueError("settlement conflict")
            return
        if db.execute(
            "SELECT 1 FROM paper_order WHERE market=? AND state='unknown'", (m,)
        ).fetchone():
            raise ValueError("reconcile unknown order")
        db.execute(
            "UPDATE paper_order SET reserve='0', state='cancelled' WHERE market=? AND state IN ('open','partial')",
            (m,),
        )
        for side, v in (("yes", value), ("no", 1 - value)):
            q = position(db, m, side)
            if q:
                db.execute(
                    "INSERT INTO journal VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        digest(m + side + "settle"),
                        None,
                        m,
                        side,
                        str(-q),
                        str(q * v),
                        "0",
                        "venue settlement",
                        evidence_id,
                    ),
                )
        db.execute("INSERT INTO resolved VALUES(?,?,?)", (m, str(value), evidence_id))
