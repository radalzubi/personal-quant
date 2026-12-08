"""Research-only contingency engine. It cannot place or settle an order."""

from decimal import Decimal as D
from .rules import split_threshold
from .store import record, evidence
from .books import fee


def payroll_release(at_expiry, qualifying_release, last_available):
    if qualifying_release is not None:
        return qualifying_release
    return last_available if at_expiry else None


def reach_chart(history, licensed=True, permanently_lost=False):
    if not licensed:
        return "entitlement blocked"
    if permanently_lost and any(history):
        return "review chronology"
    if any(history):
        return "yes"
    return "no" if permanently_lost else "pending"


def law_event(cohort_match, qualifying_instrument, enacted, in_window):
    if None in (cohort_match, qualifying_instrument, enacted, in_window):
        return "review"
    return (
        "qualifies"
        if all((cohort_match, qualifying_instrument, enacted, in_window))
        else "does not qualify"
    )


def weather_resolution(
    reading, corrected, material, expired, reliable, venue_scalar=None
):
    if material is None or (material and not expired and corrected is None):
        return "review", None
    if not reliable:
        if not expired or venue_scalar is None:
            return "pending venue determination", None
        if not 0 <= venue_scalar <= 1:
            raise ValueError("invalid reference payout")
        return "official scalar", venue_scalar
    return "source value", corrected if material and corrected is not None else reading


def register(db, clock):
    rows = evidence(db, clock)
    report = rows.get(("research_document", "Settlement_Asymmetry_Audit"))
    if not report:
        return
    items = [
        (
            "Cricket",
            "KXT20MATCH",
            "data blocked",
            "CRICKETMATCHWIN pp. 2–3 keeps a delayed match open through 48 hours and specifies half beyond. Original start and official result still require event evidence.",
        ),
        (
            "Tennis",
            "KXITFMATCH / KXATPMATCH / KXWTAMATCH",
            "interpretation blocked",
            "Market text and generic terms conflict on pre-first-point treatment.",
        ),
        (
            "NFL interruption",
            "KXNFLGAME",
            "interpretation blocked",
            "Official final, tie strike and the 55:00 boundary require game-specific facts.",
        ),
        (
            "Scalar combo",
            "KXMVECROSSCATEGORY",
            "data blocked",
            "Two selected legs at .40 and .60 produce .24 conditional on the others winning. No component-complete executable quote.",
        ),
        (
            "TSA average",
            "KXTSAW",
            "interpretation blocked",
            "Denominator and reporting-day revisions require governing text and dated daily observations.",
        ),
        (
            "Payroll / CPI",
            "KXPAYROLLS / KXCPI",
            "data blocked",
            "Fallback depends on actual expiration and extension. Latest-vintage CPI cannot prove a first release.",
        ),
        (
            "Bill enactment",
            "Congressional cohort",
            "data blocked",
            "Verify bill vs resolution, presentment, actual enactment and cutoff chronology.",
        ),
        (
            "IMDb chart",
            "Gamma 1553195",
            "entitlement blocked",
            "First passage requires an authorized chart observation history. Permanent source loss needs separate review.",
        ),
        (
            "Boxing",
            "Gamma 7456826",
            "research only",
            "Named tokens and contract-specific fixed split. Venue, fees and access remain unresolved.",
        ),
        (
            "Weather correction",
            "KXHIGHNY",
            "insufficient",
            "Report corrections and exchange fair-price fallback are distinct from ordinary temperature error.",
        ),
    ]
    base_fee, _ = fee(D(".05"), D(100), D(1))
    cost = D(".05") + base_fee / 100
    result = {
        "state": "research only",
        "reviewed_families": len(items),
        "break_even_example": str(split_threshold(cost, D(".05"), D(".5"))[1]),
        "assumptions": "Hypothetical 100-contract single taker fill at $0.05, multiplier 1, direct precision, conditional ordinary win probability 5%.",
        "reasons": [
            f"{name} ({market}) · {state}. {why}" for name, market, state, why in items
        ],
    }
    record(
        db,
        "Settlement mechanics",
        clock,
        [report],
        {"version": 1, "inputs": "dated audit, no automated admission"},
        result,
    )
