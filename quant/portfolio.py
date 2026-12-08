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
        series = rows.get(("series", market.split("-")[0]))
        if (
            not book
            or not fresh(book["seen"], clock, 30)
            or not series
            or unpack(series)["series"].get("fee_type")
            not in ("quadratic", "quadratic_with_maker_fees")
        ):
            missing.append(market + " " + side)
            continue
        left = qty
        carry = D(0)
        mult = D(str(unpack(series)["series"]["fee_multiplier"]))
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
