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
