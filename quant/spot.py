"""Unlevered spot control measured at a fixed base-asset quantity."""

from decimal import Decimal as D
from datetime import datetime, timezone
from .store import unpack, record
from .paper import fresh


def validate(kind, data):
    if data["error"]:
        raise ValueError("exchange data error")
    item = data["result"]["XXBTZUSD"]
    if kind == "spot_pair":
        if (
            item["base"] != "XXBT"
            or item["quote"] != "ZUSD"
            or D(item["ordermin"]) <= 0
        ):
            raise ValueError("unrecognized spot instrument")
    else:
        for side in ("asks", "bids"):
            if not item[side] or any(
                len(x) != 3 or min(D(x[0]), D(x[1])) <= 0 for x in item[side]
            ):
                raise ValueError("unsupported spot depth")


def walk(levels, qty, reverse):
    left = qty
    value = D(0)
    stamps = []
    for p, n, t in sorted(levels, key=lambda x: D(x[0]), reverse=reverse):
        n = min(left, D(n))
        value += D(p) * n
        left -= n
        stamps.append(int(t))
        if left == 0:
            break
    return value, left, stamps


def evaluate(db, clock, rows):
    pair = rows.get(("spot_pair", "XBTUSD"))
    book = rows.get(("spot_book", "XBTUSD"))
    bars = rows.get(("crypto", "XBTUSD"))
    if not all((pair, book, bars)):
        return
    item = unpack(pair)["result"]["XXBTZUSD"]
    depth = unpack(book)["result"]["XXBTZUSD"]
    qty = D(".0002")
    buy, left, bt = walk(depth["asks"], qty, False)
    sell, rem, st = walk(depth["bids"], qty, True)
    reasons = []
    if left or rem or qty < D(item["ordermin"]) or buy < D(item["costmin"]):
        reasons.append("quantity or depth below instrument minimum")
    if not fresh(book["seen"], clock, 30):
        reasons.append("observed depth is stale")
    if not all(
        fresh(datetime.fromtimestamp(t, timezone.utc).isoformat(), clock, 30)
        for t in bt + st
    ):
        reasons.append(
            "displayed venue level timestamps do not establish a fresh quote at decision time"
        )
    if not item.get("fees"):
        reasons.append(
            "pair returned an empty taker schedule; actual transaction costs unknown"
        )
    reasons.extend(
        [
            "Directional forecast has no validated after-cost advantage.",
            "User venue eligibility unverified; spot simulation is separate from event-contract collateral.",
        ]
    )
    report = dict(
        state="rejected",
        quantity_xbt=str(qty),
        buy_usd=str(buy),
        sell_usd=str(sell),
        gross_round_trip_usd=str(sell - buy),
        observed_depth=book["seen"],
        min_order_xbt=item["ordermin"],
        net_pnl_usd=None,
        reasons=reasons,
    )
    record(
        db,
        "Spot depth control",
        clock,
        [bars, pair, book],
        {"instrument": "XBT/USD", "base_quantity": str(qty), "leverage": 0},
        report,
    )
    return report
