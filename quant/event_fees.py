"""Bind a Kalshi series schedule to the market, parent event and fee-change timeline."""

from decimal import Decimal as D
from .paper import fresh
from .store import unpack, instant


def resolve(rows, market, clock):
    event_id = market["event_ticker"]
    parent = rows.get(("event", event_id))
    history = rows.get(("event_fees", event_id))
    header = rows.get(("event_header", event_id))
    if header and (not parent or header["seen"] > parent["seen"]):
        parent = header
    refs = [r for r in (parent, history) if r]
    reasons = []
    if (
        not parent
        or not history
        or not all(fresh(r["seen"], clock, 86400) for r in refs)
    ):
        reasons.append("current event-specific fee override evidence incomplete")
    data = unpack(parent) if parent else {}
    doc = data.get("event", data)
    if history:
        data = unpack(history)
        if data.get("cursor") or any(
            x["event_ticker"] != event_id for x in data["event_fee_changes"]
        ):
            reasons.append("event fee history incomplete or mismatched")
        elif any(instant(x["scheduled_ts"]) > clock for x in data["event_fee_changes"]):
            reasons.append("pending event fee change requires review")
    typ = doc.get("fee_type_override")
    mult = doc.get("fee_multiplier_override")
    expiry = market.get("fee_waiver_expiration_time")
    if typ is not None or mult is not None or (expiry and instant(expiry) > clock):
        reasons.append(
            "event fee override or active waiver requires a reviewed cost model"
        )
    return (
        {
            "event": event_id,
            "type_override": typ,
            "multiplier_override": mult,
            "waiver_end": expiry,
        },
        refs,
        reasons,
    )

# Reviewed local reproduction of the published general taker schedule.
GENERAL_SCHEDULE = "c326a69f596a11e8f8be2620402d39a8d4823920c21cc97c93a114d862699601"


def terms(rows, ticker, event, clock):
    """Resolve the authority available at the valuation or execution clock."""
    from .store import canonical, digest
    from .books import number

    parent = rows.get(("event", event))
    separate = rows.get(("macro_market", ticker))
    header = rows.get(("event_header", event))
    market = {}
    doc = unpack(parent)["event"] if parent else {}
    if parent:
        market = next((m for m in doc["markets"] if m["ticker"] == ticker), {})
    source = parent
    if separate and (not parent or separate["seen"] >= parent["seen"]):
        data = unpack(separate)
        market = data.get("market", data)
        source = separate
    series_name = doc.get("series_ticker") or event.split("-")[0]
    series = rows.get(("series", series_name))
    changes = rows.get(("fees", series_name))
    schedule = rows.get(("governing_pdf", "general"))
    reasons = []
    if not market or market.get("event_ticker") != event or market.get("ticker") != ticker:
        reasons.append("market-specific fee disposition unavailable")
    override, refs, override_risks = resolve(rows, dict(market, event_ticker=event), clock)
    reasons.extend(override_risks)
    for item in (source, parent, header, series, changes, schedule):
        if item and item not in refs:
            refs.append(item)
    if not all((source, series, changes, schedule)) or not all(fresh(r["seen"], clock, 86400) for r in (source,series,changes,schedule) if r):
        reasons.append("current market, series, fee history and general schedule required")
    if not schedule or schedule["hash"] != GENERAL_SCHEDULE:
        reasons.append("general fee document version requires review")
    spec = unpack(series)["series"] if series else {}
    mult = None
    try:
        mult = number(spec.get("fee_multiplier"))
        if mult < 0 or spec.get("fee_type") not in ("quadratic","quadratic_with_maker_fees"):
            reasons.append("unsupported series fee terms")
    except (ArithmeticError, ValueError):
        reasons.append("invalid series fee multiplier")
    history = unpack(changes) if changes else {}
    if history.get("series_fee_change_arr") != [] or history.get("cursor"):
        reasons.append("series fee history requires effective-date review")
    event_history = rows.get(("event_fees",event))
    if event_history and unpack(event_history).get("event_fee_changes") != []:
        reasons.append("event fee change requires effective-date review")
    version = digest(canonical([ticker, event, series_name, spec.get("fee_type"),
                                 str(mult.normalize()) if mult is not None else None, override,
                                 schedule["hash"] if schedule else None, history,
                                 unpack(event_history) if event_history else None, "quadratic-taker-v1"]))
    return version, mult, refs, list(dict.fromkeys(reasons))
