"""Binary dollar books; quantity is counted only once per resting side."""

from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

ONE = D(1)
ZERO = D(0)
MICRO = D("0.000001")


def number(x):
    value = D(str(x))
    if not value.is_finite():
        raise ValueError("nonfinite number")
    return value


def levels(data, side, buy=True):
    if side not in ("yes", "no"):
        raise ValueError("unknown side")
    book = data["orderbook_fp"]
    sides = {}
    for key in ("yes", "no"):
        raw = book[key + "_dollars"]
        if raw is None:
            raw = []
        if not isinstance(raw, list):
            raise ValueError("invalid depth")
        parsed = [(number(p), number(q)) for p, q in raw]
        if any(
            not ZERO < p < ONE
            or q <= 0
            or p != p.quantize(D(".0001"))
            or q != q.quantize(D(".01"))
            for p, q in parsed
        ):
            raise ValueError("invalid level")
        if len({p for p, q in parsed}) != len(parsed):
            raise ValueError("duplicate price")
        sides[key] = sorted(parsed, reverse=True)
    if all(sides.values()) and sides["yes"][0][0] + sides["no"][0][0] > 1:
        raise ValueError("crossed binary book")
    if not buy:
        return sides[side]
    return [(ONE - p, q) for p, q in sides["no" if side == "yes" else "yes"]]


def walk(depth, quantity, limit):
    left = number(quantity)
    fills = []
    for p, available in depth:
        if p > limit or left <= 0:
            break
        q = min(left, available)
        if q > 0:
            fills.append((p, q))
            left -= q
    return fills, left


def fee(
    price, qty, multiplier, carry=ZERO, precision=D(".0001"), buy=True, rate=D(".07")
):
    if multiplier is None or multiplier < 0 or precision not in (D(".0001"), D(".01")):
        raise ValueError("unresolved fee configuration")
    trade = (rate * multiplier * qty * price * (ONE - price)).quantize(
        MICRO, rounding=ROUND_CEILING
    )
    revenue = price * qty * (-1 if buy else 1)
    aligned = (revenue - trade).quantize(precision, rounding=ROUND_FLOOR)
    rounding = revenue - trade - aligned
    rebate = (
        min((carry + rounding) // precision, (trade + rounding) // precision)
        * precision
    )
    return trade + rounding - rebate, carry + rounding - rebate


class SequenceBook:
    """A detected transport gap requires a new venue snapshot."""

    def __init__(self):
        self.seq = None
        self.bids = None

    def snapshot(self, seq, body):
        levels(body, "yes")
        self.bids = {
            k: {
                number(p): number(q)
                for p, q in (body["orderbook_fp"][k + "_dollars"] or [])
            }
            for k in ("yes", "no")
        }
        self.seq = seq

    def delta(self, seq, side, price, change):
        if self.seq is None or seq != self.seq + 1 or side not in ("yes", "no"):
            self.seq = self.bids = None
            raise ValueError("sequence gap; fresh snapshot required")
        p = number(price)
        q = self.bids[side].get(p, ZERO) + number(change)
        if not ZERO < p < ONE or q < 0:
            self.seq = self.bids = None
            raise ValueError("invalid delta; fresh snapshot required")
        if q:
            self.bids[side][p] = q
        else:
            self.bids[side].pop(p, None)
        self.seq = seq
