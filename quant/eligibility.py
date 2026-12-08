"""Contract precision and admission. Only exact bound rule evidence can clear ambiguity."""

from decimal import Decimal as D
from datetime import datetime, time
from .rules import target_date, NY
from .store import digest, canonical


def exact_weather(m, value):
    from .rules import bounds

    bounds(m)
    x = D(str(value))
    if m["strike_type"] == "greater":
        return x > D(str(m["floor_strike"]))
    if m["strike_type"] == "less":
        return x < D(str(m["cap_strike"]))
    return D(str(m["floor_strike"])) <= x <= D(str(m["cap_strike"]))


def weather_times(m, history=()):
    from .store import instant

    api = instant(m["close_time"])
    early = m.get("can_close_early")
    written = None
    if "11:59 PM local time" in m.get("early_close_condition", ""):
        written = instant(
            datetime.combine(target_date(m), time(23, 59), NY).isoformat()
        )
    revisions = [entry for entry in history if entry["before"]["close"] != entry["after"]["close"]]
    statuses = [entry for entry in history if entry["before"]["status"] != entry["after"]["status"]]
    changes = [entry for entry in revisions if entry["chronological"]]
    update = changes[-1] if changes else None
    if any(not entry["chronological"] for entry in history):
        interpretation = "Conflicting states share a receipt time. Their ordering is unknown."
    elif update:
        aligned = update["after"]["close"] == written and written is not None
        interpretation = ("Later REST schedule matches the written cutoff. " if aligned
                          else "Later REST schedule differs from the written cutoff. ")
        interpretation += "Snapshots bracket the revision. The time trading stopped is unconfirmed."
    elif early:
        interpretation = "Early close is permitted. A change to the published close has not been observed."
    else:
        interpretation = "Early closure not established."
    return dict(
        api_scheduled_close=api, written_cutoff=written, can_close_early=early,
        conservative_close=min(api, written) if written else api,
        observed_close_update=update,
        observed_status_update=statuses[-1] if statuses else None,
        interpretation=interpretation,
    )


def contract_risks(m, series, review, governing_documents=(), history=()):
    issues = []
    fingerprint = digest(
        canonical(
            [
                m["rules_primary"],
                m["rules_secondary"],
                m["latest_expiration_time"],
                m["early_close_condition"],
                m.get("can_close_early"),
                m["close_time"],
                m.get("strike_type"),
                m.get("floor_strike"),
                m.get("cap_strike"),
                series["contract_terms_url"],
                series.get("settlement_sources", []),
                series.get("additional_prohibitions", []),
                series.get("fee_type"),
                series.get("fee_multiplier"),
                sorted(governing_documents),
            ]
        )
    )
    if not review or review.get("rule_hash") != fingerprint:
        issues.append(
            "unreviewed source precision and expiry mapping for this rule version"
        )
    elif not all(
        review.get(x) is True
        for x in ("precision_confirmed", "expiry_confirmed", "fee_override_checked")
    ):
        issues.append("incomplete rule or fee review")
    if "The Weather Company" not in [
        x["name"] for x in series.get("settlement_sources", [])
    ]:
        issues.append("settlement source changed")
    if "last fair price" not in m["rules_secondary"].lower():
        issues.append("material-error fallback changed")
    if "11:59 PM local time" in m["early_close_condition"]:
        stated = datetime.combine(target_date(m), time(23, 59), NY)
        api_close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00"))
        difference = int((api_close - stated).total_seconds() / 60)
        if any(not entry["chronological"] for entry in history):
            issues.append("conflicting market states with identical receipt time")
        if abs(difference) > 1:
            issues.append(
                (
                    f"Scheduled API close is {difference} minutes after written cutoff; early close permitted, actual trading stop unconfirmed"
                    if m.get("can_close_early") is True and difference > 0
                    else f"Unresolved scheduled versus written close difference of {difference} minutes"
                )
            )
    return fingerprint, issues
