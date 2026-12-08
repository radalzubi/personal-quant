from decimal import Decimal as D
from .paper import START, account, exposure, fresh, position, remaining_depth, total
from . import store
from .store import evidence
from .books import fee
import json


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
    sources = set()
    for market, side in db.execute("SELECT DISTINCT market,side FROM journal"):
        qty = position(db, market, side)
        if qty <= 0:
            continue
        book = rows.get(("book", market))
        cluster = db.execute(
            "SELECT cluster FROM paper_order WHERE market=? LIMIT 1", (market,)
        ).fetchone()
        from .event_fees import terms

        _, mult, fee_sources, reasons = terms(
            rows, market, cluster[0] if cluster else "", clock
        )
        sources.update(r["id"] for r in fee_sources)
        if book:
            sources.add(book["id"])
        if not book or not fresh(book["seen"], clock, 30):
            reasons.append("current liquidation depth missing")
        if reasons:
            missing.append(market + " " + side + ": " + ", ".join(reasons))
            continue
        left = qty
        carry = D(0)
        for p, v, *_ in remaining_depth(db, market, side, False, book):
            fill = min(left, v)
            cost, carry = fee(p, fill, mult, carry, buy=False)
            proceeds += p * fill - cost
            left -= fill
            if not left:
                break
        if left:
            missing.append(
                f"{market} {side}: insufficient remaining bid depth for {left} contracts"
            )
    return {
        "settled_net": str(closed),
        "marked_equity": None if missing else str(cash + proceeds),
        "unpriced_legs": missing,
        "valuation_receipts": sorted(sources),
    }


def snapshot(db):
    """Record current state under one writer lock. Historical replay cannot create marks."""
    with store.atomic(db):
        clock = store.now()
        value = valuation(db, clock)
        cash, reserved, free = account(db)
        fills = list(
            db.execute("SELECT cash,fee FROM journal WHERE reason='paper depth match'")
        )
        fees = sum((D(r[1]) for r in fills), D(0))
        turnover = sum((abs(D(r[0]) + D(r[1])) for r in fills), D(0))
        result = dict(
            **value,
            cash=str(cash),
            reserved=str(reserved),
            available=str(free),
            premium_and_reserves_at_risk=str(exposure(db)),
            gross_turnover_usd=str(turnover),
            cumulative_fill_fees=str(fees),
            fill_count=len(fills),
            journal_entries=db.execute("SELECT COUNT(*) FROM journal").fetchone()[0],
        )
        payload = store.canonical(result)
        key = store.digest(store.canonical([clock, payload]))
        db.execute(
            "INSERT OR IGNORE INTO paper_equity_mark VALUES(?,?,?)",
            (key, clock, payload),
        )
    return dict(checked=clock, id=key, **result)


def drawdown(db, asof):
    peak = START
    largest = D(0)
    observed = missing = 0
    for (payload,) in db.execute(
        "SELECT payload FROM paper_equity_mark WHERE checked<=? ORDER BY checked,rowid",
        (store.instant(asof),),
    ):
        equity = json.loads(payload)["marked_equity"]
        if equity is None:
            missing += 1
            continue
        mark = D(equity)
        observed += 1
        peak = max(peak, mark)
        largest = max(largest, (peak - mark) / peak)
    return dict(
        priced_marks=observed,
        unpriced_marks=missing,
        max_observed_drawdown_pct=str(100 * largest) if observed else None,
    )
