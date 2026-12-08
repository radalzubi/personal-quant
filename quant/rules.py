from datetime import datetime
from decimal import Decimal as D
from math import prod
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


def bounds(m):
    rule = m["rules_primary"]
    if (
        not all(
            s in rule
            for s in (
                "maximum temperature",
                "New York City (CLINYC)",
                "The Weather Company",
            )
        )
        or m.get("market_type") != "binary"
    ):
        raise ValueError("unsupported contract")
    typ = m["strike_type"]
    if typ == "greater" and f"greater than {m['floor_strike']}°" in rule:
        return int(m["floor_strike"]) + 1, None
    if typ == "less" and f"less than {m['cap_strike']}°" in rule:
        return None, int(m["cap_strike"]) - 1
    if typ == "between" and f"between {m['floor_strike']}-{m['cap_strike']}°" in rule:
        return int(m["floor_strike"]), int(m["cap_strike"])
    raise ValueError("strike language does not match metadata")


def target_date(m):
    return datetime.strptime(m["event_ticker"].split("-")[1], "%y%b%d").date()


def forecast_period(m, periods):
    date = target_date(m)
    return next(
        (
            p
            for p in periods
            if p["isDaytime"]
            and datetime.fromisoformat(p["startTime"]).astimezone(NY).date() == date
        ),
        None,
    )


def partition(markets):
    bins = sorted(
        (bounds(m) for m in markets),
        key=lambda b: float("-inf") if b[0] is None else b[0],
    )
    return bool(
        bins
        and bins[0][0] is None
        and bins[-1][1] is None
        and all(
            a[1] is not None and b[0] is not None and a[1] + 1 == b[0]
            for a, b in zip(bins, bins[1:])
        )
    )


def split_threshold(cost, ordinary, special):
    if special == ordinary:
        return "constant", ordinary - cost
    return ("above" if special > ordinary else "below"), (cost - ordinary) / (
        special - ordinary
    )


def combo(payouts):
    if not payouts or any(x < 0 or x > 1 for x in payouts):
        raise ValueError("unknown leg payout")
    return prod(payouts)


def cricket(
    elapsed_minutes, official_winner=False, abandoned=False, cancelled_before_play=False
):
    if official_winner:
        return "official winner"
    if cancelled_before_play or abandoned:
        return "half"
    return "half" if elapsed_minutes > 48 * 60 else "pending"


def football(seconds, final=False, tied=False, tie_listed=False):
    if final:
        return (
            ("tie strike wins" if tie_listed else "half") if tied else "official result"
        )
    if seconds == 3300:
        return "interpretation required"
    return "review early stoppage" if seconds < 3300 else "review score and resumption"


def cpi_fallback(index, year_ago, at_actual_expiry, shutdown_extension_pending):
    if not at_actual_expiry or shutdown_extension_pending or min(index, year_ago) <= 0:
        return None
    return (index / year_ago) ** (D(1) / 12) - 1
