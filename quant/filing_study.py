"""One issuer, one filing each fiscal year, outcomes from later SEC-filed return graphs."""

from datetime import datetime
from statistics import mean
from zoneinfo import ZoneInfo
from .store import unpack, record

CONFIG = {
    "universe": "Apple common stock, CIK 0000320193; fiscal 2018–2026 10-Ks",
    "decision": "At the first September fiscal close following EDGAR acceptance. Score the following full fiscal year's total return.",
    "signal": "Current year-over-year revenue growth minus the preceding year's growth, both from the original report.",
    "target": "Positive Apple total return relative to the S&P 500 in that fiscal interval",
    "baseline": "Always predict outperformance, plus constant 50% comparator",
    "control": "Paired total returns over the same interval, unit benchmark exposure; sector comparison uses the Dow Jones technology index named in the outcome filing.",
    "design": "Retrospective fixed design. One issuer selected with hindsight. No estimated hedge beta or causal attribution.",
}


def run_study(db, clock, rows):
    filings = {
        v["fy"]: (r, v)
        for (kind, _), r in rows.items()
        if kind == "sec_annual"
        for v in [unpack(r)]
    }
    if not filings:
        return
    observations, unavailable = [], []
    for year, (source, doc) in sorted(filings.items()):
        future = filings.get(year + 2)
        if not future:
            unavailable.append([year, "outcome fiscal-year report unavailable"])
            continue
        accepted = datetime.strptime(doc["accepted_et"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=ZoneInfo("America/New_York")
        )
        if accepted.year > year or doc["cik"] != "0000320193":
            unavailable.append([year, "unmatched filing or delayed acceptance"])
            continue
        revenue, previous, earlier = doc["net_sales_usd_millions_newest_first"]
        acceleration = revenue / previous - previous / earlier
        graph = future[1]["wealth_last_two_fiscal_ends"]

        def change(label):
            start, end = graph[label]
            return end / start - 1

        asset = change("Apple Inc.")
        market = change("S&P 500 Index")
        sector_name = next((k for k in graph if k.startswith("Dow Jones")), None)
        # Published graph values are rounded unit wealth, so test sensitivity of the sign.
        a0, a1 = graph["Apple Inc."]
        m0, m1 = graph["S&P 500 Index"]
        lower = (a1 - 0.5) / (a0 + 0.5) - (m1 + 0.5) / (m0 - 0.5)
        upper = (a1 + 0.5) / (a0 - 0.5) - (m1 - 0.5) / (m0 + 0.5)
        observations.append(
            dict(
                filing_year=year,
                outcome_fy=year + 2,
                filing=source["id"],
                outcome_filing=future[0]["id"],
                acceleration_pp=round(100 * acceleration, 4),
                predict_outperformance=acceleration > 0,
                outperformed=asset > market,
                rounding_sign_stable=lower * upper > 0,
                market_excess_pp=round(100 * (asset - market), 4),
                sector_index=sector_name,
                sector_excess_pp=round(100 * (asset - change(sector_name)), 4)
                if sector_name
                else None,
            )
        )
    valid = [s for s in observations if s["rounding_sign_stable"]]
    result = dict(
        state="evaluated retrospectively",
        filings=len(filings),
        eligible_outcomes=len(observations),
        unambiguous_scores=len(valid),
        unavailable=unavailable,
        entity_map_failures=0,
        observations=observations,
        signal_direction_hits=sum(
            s["predict_outperformance"] == s["outperformed"] for s in valid
        ),
        always_outperform_hits=sum(s["outperformed"] for s in valid),
        chance_expected_hits=len(valid) / 2,
        sector_direction_hits=sum(
            s["predict_outperformance"] == (s["sector_excess_pp"] > 0)
            for s in valid
            if s["sector_excess_pp"] is not None
        ),
        reasons=[
            "SEC annual net sales and dividend-reinvested graph values. Outcome reports are used only for labels.",
            "Same-issuer research, shared macro regimes and rounded index levels limit independence and precision. The sector benchmark name changed in 2025.",
            "Research only. No licensed executable prices, hedging entitlements or verified borrow, spread, fee or capacity. No order or strategy P&L.",
        ],
    )
    record(
        db,
        "SEC filing event study",
        clock,
        [r for r, _ in filings.values()],
        CONFIG,
        result,
    )
    return result
