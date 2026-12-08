from decimal import Decimal as D


def tsa_week(publications, expiry):
    """Each input is (day, published-at, numeric screen count) for the contract's week."""
    chosen = {}
    for day, time, count in sorted(publications, key=lambda r: r[1]):
        if time < expiry:
            chosen[day] = D(count)
    if not chosen:
        return None
    return sum(chosen.values()) / len(chosen)


def football_team(
    seconds, will_resume, official_final, definitive, leading, tied, tie_listed
):
    if definitive is not None:
        return "fixed", D(int(definitive))
    if not official_final:
        if will_resume:
            return "pending", None
        if seconds == 3300:
            return "interpretation required", None
        if seconds < 3300:
            return "reference required", None
    if tied:
        return "fixed", D(0) if tie_listed else D(".5")
    if leading is None:
        return "interpretation required", None
    return "fixed", D(int(leading))


def tennis(market_clause, series_clause):
    if market_clause != series_clause:
        return "conflicting authorities", None
    if market_clause == "half":
        return "fixed", D(".5")
    if market_clause == "fair price":
        return "reference required", None
    return "interpretation required", None


def selected_combo(legs):
    if not legs:
        raise ValueError("missing legs")
    payout = D(1)
    for side, value in legs:
        if value is None:
            return "reference required", None
        if side not in ("yes", "no") or not 0 <= value <= 1:
            raise ValueError("invalid leg")
        payout *= value if side == "yes" else 1 - value
    return "fixed", payout
