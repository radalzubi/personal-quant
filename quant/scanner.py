"""Exact one-lot bounded portfolio search; conservative exceptional-state support."""

from decimal import Decimal as D
from itertools import product


def solve(legs, states, budget=D("5"), trial_cap=256):
    if not legs or not states:
        raise ValueError("payoff states required")
    if len({x["liquidity"] for x in legs}) != len(legs):
        raise ValueError(
            "duplicate or complementary representation of resting liquidity"
        )
    if len({x["rule_group"] for x in legs}) != 1:
        raise ValueError("incompatible settlement scopes")
    if any(len(s) != len(legs) or any(v < 0 or v > 1 for v in s) for s in states):
        raise ValueError("invalid payoff system")
    if any(l["cost"] < 0 or l["capacity"] < 1 for l in legs):
        raise ValueError("inadequate executable capacity")
    if (1 << len(legs)) > trial_cap:
        raise ValueError("enumeration budget exceeded")
    best = D(0)
    selection = []
    tested = 0
    for trade in product((0, 1), repeat=len(legs)):
        cost = sum((l["cost"] * q for l, q in zip(legs, trade)), D(0))
        if cost > budget:
            continue
        profit = min(sum(p * q for p, q in zip(s, trade)) for s in states) - cost
        tested += 1
        if profit > best:
            best = profit
            selection = [l["ticker"] for l, q in zip(legs, trade) if q]
    return {
        "bounded_portfolios": tested,
        "best_worst_case_net_usd": str(best),
        "selected_legs": selection,
        "scope": "One lot per leg; all ordinary winners plus an adverse zero-payout state. No simultaneous fill guarantee.",
    }
