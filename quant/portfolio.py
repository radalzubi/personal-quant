from decimal import Decimal as D
from .paper import account, fresh, position, total
from .store import evidence, unpack
from .books import levels, fee


def valuation(db, clock):
    rows = evidence(db, clock)
    closed = total(
        db.execute(
            "SELECT cash FROM journal WHERE market IN (SELECT market FROM resolved)"
        )
    )
    cash, held, free = account(db)
    proceeds = D(0)
    missing = []
    for market, side in db.execute("SELECT DISTINCT market,side FROM journal"):
        qty = position(db, market, side)
        if qty <= 0:
            continue
        book = rows.get(("book", market))
        cluster = db.execute("SELECT cluster FROM paper_order WHERE market=? LIMIT 1",(market,)).fetchone()
        from .event_fees import terms
        _, mult, _, reasons = terms(rows,market,cluster[0] if cluster else "",clock)
        if not book or not fresh(book["seen"], clock, 30):
            reasons.append("current liquidation depth missing")
        if reasons:
            missing.append(market + " " + side + ": " + ", ".join(reasons))
            continue
        left = qty
        carry = D(0)
        for p, v in levels(unpack(book), side, False):
            fill = min(left, v)
            cost, carry = fee(p, fill, mult, carry, buy=False)
            proceeds += p * fill - cost
            left -= fill
            if not left:
                break
        if left:
            missing.append(market + " " + side)
    return {
        "settled_net": str(closed),
        "marked_equity": None if missing else str(cash + proceeds),
        "unpriced_legs": missing,
    }
