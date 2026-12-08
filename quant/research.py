"""Dated deterministic dossiers. No text model or remote execution."""

from decimal import Decimal as D
from statistics import NormalDist, mean
from math import log
from .books import levels, fee, walk
from .rules import bounds, forecast_period, partition, target_date
from .paper import fresh
from .store import evidence, record, unpack, canonical

POLICY = {
    "model": "NWS daytime proxy / Normal error scenario",
    "sigma_f": [2, 3, 4],
    "bias_f": [-2, 0, 2],
    "bankroll_usd": "1000",
    "trial_quantity": "1.00",
    "max_book_age_s": 30,
    "promotion": "Review after 50 settled event-days. Require dependence-aware paired scores, an untouched holdout and executable after-cost evidence for promotion.",
    "generation": "deterministic, no prompt or inference",
    "rule_version": "weather-source-precision-v1",
}


def prob(lo, hi, mu, sigma):
    n = NormalDist(mu, sigma)
    return (n.cdf(hi + 0.5) if hi is not None else 1) - (
        n.cdf(lo - 0.5) if lo is not None else 0
    )


def weather(db, asof, rows, event_row, captured_receipts=()):
    ev = unpack(event_row)["event"]
    if ev.get("series_ticker") != "KXHIGHNY":
        return []
    ev_id = ev["event_ticker"]
    from .eligibility import contract_risks, weather_times
    from .lifecycle import transitions
    changes = transitions(db, ev_id, asof)
    keys = [
        ("obs", "KNYC"),
        ("forecast", "CLINYC"),
        ("series", "KXHIGHNY"),
        ("fees", "KXHIGHNY"),
        ("terms", "GLOBALTEMPERATURE"),
        ("fee_schedule", "general"),
        ("settlement_portal", "CLINYC"),
    ]
    context = [rows[k] for k in keys if k in rows]
    governing = [
        rows[k]
        for k in (("governing_pdf", "GLOBALTEMPERATURE"), ("governing_pdf", "general"))
        if k in rows
    ]
    context.extend(governing)
    base = [event_row] + context
    from .store import digest
    cohort_context = digest(canonical([ev_id, asof, POLICY, sorted(r["id"] for r in rows.values())]))
    results = []
    for m in ev["markets"]:
        ticker = m["ticker"]
        b = rows.get(("book", ticker))
        inputs = base + ([b] if b else [])
        row = {
            "market": ticker,
            "event": ev_id,
            "cohort_context": cohort_context,
            "title": m["title"],
            "close": m["close_time"],
            "latest_expiry": m["latest_expiration_time"],
            "rule": m["rules_primary"],
            "source": "The Weather Company",
            "terms_notice": m["rules_secondary"],
            "state": "insufficient",
            "paper": "vetoed",
            "asof": asof,
            "quote_seen": b["seen"] if b else None,
        }
        history = changes.get(ticker, ())
        row["timing"] = weather_times(m, history)
        for change in history:
            inputs.extend({"id": change[side]["receipt"]} for side in ("before","after"))
        from .event_fees import resolve
        override, fee_receipts, veto = resolve(rows,m,asof)
        row["event_fee_override"]=override
        from .event_fees import terms
        version, _, authority, risks = terms(rows,ticker,ev_id,asof)
        row["fee_version"] = version
        inputs.extend(fee_receipts + authority)
        veto.extend(risks)
        try:
            lo, hi = bounds(m)
            f = unpack(rows[keys[1]])["properties"]
            p = forecast_period(m, f["periods"])
            if not p:
                raise ValueError("missing target-day forecast")
            center = p["temperature"]
            ob = unpack(rows[keys[0]])["properties"]
            obs_f = round(ob["temperature"]["value"] * 1.8 + 32, 2)
            distances = [
                prob(lo, hi, center + bias, sigma)
                for bias in POLICY["bias_f"]
                for sigma in POLICY["sigma_f"]
            ]
            row.update(
                forecast_high_f=center,
                observed_f=obs_f,
                observation_time=ob["timestamp"],
                forecast_issue=f["updateTime"],
                target_day=str(target_date(m)),
                probability=prob(lo, hi, center, 3),
                sensitivity=[min(distances), max(distances)],
                uncertainty="Scenario range for whole-degree reported highs. No fitted local residuals or correction probabilities.",
            )
            if not fresh(f["updateTime"], asof, 86400) or not fresh(
                ob["timestamp"], asof, 21600
            ):
                veto.append("stale physical evidence")
            if not b:
                raise ValueError("missing depth")
            d = unpack(b)
            ask = levels(d, "yes")
            bid = levels(d, "yes", False)
            if not ask or not bid:
                raise ValueError("one-sided book")
            s = unpack(rows[keys[2]])["series"]
            if (
                s["fee_type"] != "quadratic"
                or s["contract_terms_url"]
                != "https://assets.kalshi.com/contract_terms/GLOBALTEMPERATURE.pdf"
            ):
                raise ValueError("unreviewed series rules or fee type")
            if unpack(rows[keys[3]])["series_fee_change_arr"]:
                veto.append("fee change requires effective-date review")
            fills, unfilled = walk(ask, D("1"), D(1))
            costs = sum((p * q for p, q in fills), D(0))
            trade_fee = D(0)
            carry = D(0)
            for px, q in fills:
                net, carry = fee(px, q, D(str(s["fee_multiplier"])), carry)
                trade_fee += net
            row.update(
                ask=str(ask[0][0]),
                ask_size=str(ask[0][1]),
                bid=str(bid[0][0]),
                midpoint=float((bid[0][0] + ask[0][0]) / 2),
                quantity=str(1 - unfilled),
                fee=str(trade_fee),
                cost=str(costs + trade_fee),
                worst_case=str(costs + trade_fee),
            )
            row["market_aware_scenario"] = (row["probability"] + row["midpoint"]) / 2
            hist = rows.get(("historical_weather", "KXHIGHNY"))
            if hist:
                from .history import station_days
                from .eligibility import exact_weather

                days = [
                    h
                    for day, h, settled in station_days(hist)
                    if day < target_date(m) and settled < asof
                ]
                if days:
                    inputs.append(hist)
                    row["station_base_rate"] = sum(
                        exact_weather(m, h) for h in days
                    ) / len(days)
                    row["station_days"] = len(days)
            if unfilled:
                veto.append("insufficient depth at requested size")
            if not fresh(b["seen"], asof, 30):
                veto.append("stale depth")
            if min(distances) <= float(costs + trade_fee):
                veto.append("edge disappears under forecast sensitivity")
            if not (keys[4] in rows and keys[5] in rows):
                veto.append("governing terms or fee review missing at cutoff")
            if not (
                m["status"] == "active" and m["open_time"] <= asof < m["close_time"]
            ):
                veto.append("market closed")
            # A forecast-high proxy never resolves a source-precision or late-correction conflict.
            if asof >= row["timing"]["conservative_close"]:
                veto.append("earliest documented trading cutoff reached")

            review = rows.get(("contract_review", ticker))
            if review:
                inputs.append(review)
            rule_hash, rules = contract_risks(
                m,
                s,
                unpack(review) if review else None,
                [doc["hash"] for doc in governing],
                history,
            )
            row["additional_prohibitions"] = s.get("additional_prohibitions", [])
            if len(governing) != 2:
                veto.append("governing PDF bytes unavailable at cutoff")
            elif any(not fresh(doc["seen"], asof, 86400) for doc in governing):
                veto.append("governing PDF refresh overdue")
            if not all(fresh(rows[k]["seen"], asof, 86400) for k in (keys[2], keys[3])):
                veto.append("series or fee-change refresh overdue")
            row["rule_hash"] = rule_hash
            veto.extend(rules)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            veto.append(str(exc))
        row["reasons"] = list(dict.fromkeys(veto))
        row["paper"] = "vetoed" if veto else "experimental paper"
        ident = record(
            db, "NYC weather", asof, inputs, {**POLICY, "ticker": ticker, "cohort_context": cohort_context}, row
        )
        db.execute(
            "INSERT OR IGNORE INTO decision VALUES(?,?,?)",
            (ident, "vetoed" if veto else "admitted", canonical(veto)),
        )
        results.append((ident, row))
    from .cohorts import register
    relevant = [event_row, *[r for k,r in rows.items() if k in (("forecast","CLINYC"),("obs","KNYC"))
                            or k[0]=="book" and k[1] in {m["ticker"] for m in ev["markets"]}]]
    captured = sorted(r["id"] for r in relevant if r["id"] in captured_receipts and r["representation"]=="HTTP body")
    if captured:
        register(db, event_row, asof, [aid for aid, _ in results], POLICY, captured)
    return results


def basket(db, clock, rows, event):
    ev = unpack(event)["event"]
    contracts = ev["markets"]
    used = [event]
    result = {
        "event": ev["event_ticker"],
        "state": "rejected",
        "size": "1",
        "reasons": [],
    }
    try:
        if (
            len({m["ticker"] for m in contracts}) != len(contracts)
            or not ev["mutually_exclusive"]
            or not partition(contracts)
        ):
            raise ValueError("incomplete or overlapping event partition")
        total = D(0)
        legs = []
        for m in contracts:
            b = rows[("book", m["ticker"])]
            if not fresh(b["seen"], clock, 30):
                result["reasons"].append("depth older than 30 seconds")
            used.append(b)
            fills, left = walk(levels(unpack(b), "yes"), D(1), D(1))
            if left:
                raise ValueError("missing depth for basket")
            leg_cost = sum(p * q for p, q in fills)
            total += leg_cost
            srow = rows[("series", ev["series_ticker"])]
            if srow not in used:
                used.append(srow)
            series = unpack(srow)["series"]
            if series["fee_type"] != "quadratic":
                raise ValueError("unsupported fee class")
            mult = D(str(series["fee_multiplier"]))
            carry = D(0)
            for px, q in fills:
                fees, carry = fee(px, q, mult, carry)
                leg_cost += fees
            legs.append(
                dict(
                    ticker=m["ticker"],
                    cost=leg_cost,
                    capacity=D(1),
                    liquidity=m["ticker"] + "/no",
                    rule_group=ev["event_ticker"],
                )
            )
        from .scanner import solve

        states = [[D(i == j) for j in range(len(legs))] for i in range(len(legs))]
        ordinary = solve(legs, states)
        result["best_ordinary_net_usd"] = ordinary["best_worst_case_net_usd"]
        basket_cost = sum(leg["cost"] for leg in legs)
        result["all_yes_cost_with_fees_usd"] = str(basket_cost)
        result["ordinary_all_yes_net_usd"] = str(D(1) - basket_cost)
        states.append([D(0)] * len(legs))
        result.update(solve(legs, states))
        result.update(contracts=len(contracts), cost_before_fees=str(total))
        if total >= 1:
            result["reasons"].append(
                "basket costs at least its ordinary maximum payout before fees"
            )
        result["reasons"].append(
            "whole-degree partition alone cannot prove full-precision coverage or fair-price branch"
        )
    except (ValueError, KeyError) as exc:
        result["reasons"].append(str(exc))
    result["reasons"] = list(dict.fromkeys(result["reasons"]))
    record(
        db,
        "Contract consistency",
        clock,
        used,
        {"rule": "all YES legs, one share, independent books"},
        result,
    )
    return result


def crypto(db, clock, r):
    data = unpack(r)["result"]["XXBTZUSD"][:-1]  # Last Kraken candle is uncommitted.
    closes = [float(x[4]) for x in data]
    wins = [
        b > a if int(nxt[0]) - int(prev[0]) == 86400 else None
        for a, b, prev, nxt in zip(closes, closes[1:], data, data[1:])
    ]
    tests = []
    for i in range(61, len(wins)):
        if None in wins[i - 60 : i + 1]:
            continue
        p = (1 + sum(wins[i - 60 : i])) / 62
        label = int(wins[i])
        tests.append(((p - label) ** 2, -log(p if label else 1 - p)))
    if not tests:
        return
    result = {
        "state": "evaluated retrospectively",
        "market": "Kraken XBT/USD close-to-close direction",
        "holdout_days": len(tests),
        "unscored_windows_after_warmup": max(0,len(wins)-61)-len(tests),
        "non_daily_intervals": wins.count(None),
        "brier": mean(t[0] for t in tests),
        "coin_brier": 0.25,
        "log_loss": mean(t[1] for t in tests),
        "coin_log_loss": log(2),
        "reasons": [
            "one present-day REST vintage; old candle availability unverified",
            "no executable historical spread or fee evidence; no P&L",
        ],
        "forward_probability": (1 + sum(wins[-60:])) / 62 if None not in wins[-60:] else None,
    }
    record(
        db,
        "Crypto baseline",
        clock,
        [r],
        {
            "window": 60,
            "exclude_unclosed": True,
            "model": "Beta(1,1) rolling frequency",
        },
        result,
    )


def controls(db, clock, rows):
    from .bulletin import original_headlines
    issues = list(original_headlines(db,clock).values())
    if len(issues) >= 4:
        from statistics import median

        issues.sort(key=lambda r: r["valid"])
        actual = [unpack(r)["pct"] for r in issues]
        prev_errors = [abs(actual[i] - actual[i - 1]) for i in range(3, len(actual))]
        rolling_errors = [
            abs(actual[i] - median(actual[i - 3 : i])) for i in range(3, len(actual))
        ]
        record(
            db,
            "CPI release replay",
            clock,
            issues,
            {
                "window": 3,
                "target": "headline CPI-U SA monthly percent",
                "evaluation": "archived issue sequence",
            },
            {
                "state": "insufficient",
                "release_issues": len(issues),
                "scored_releases": len(prev_errors),
                "rolling_median_MAE_pp": mean(rolling_errors),
                "last_release_MAE_pp": mean(prev_errors),
                "last_issue": unpack(issues[-1])["period"],
                "reasons": [
                    "First-seen locally in December 2026. Evaluation uses ordered archived release headlines, not historical trading receipts.",
                    "Small dated sample; original intraday quotes, revision audit and locked holdout unavailable.",
                ],
            },
        )
    if ("macro", "CUUR0000SA0") in rows:
        r = rows["macro", "CUUR0000SA0"]
        ds = sorted(
            (int(x["year"]), int(x["period"][1:]), float(x["value"]))
            for x in unpack(r)["Results"]["series"][0]["data"]
            if x["period"] <= "M12" and x["value"] not in ("-", "", None)
        )
        change = [
            100 * (b[2] / a[2] - 1)
            for a, b in zip(ds, ds[1:])
            if (b[0] - a[0]) * 12 + b[1] - a[1] == 1
        ]
        record(
            db,
            "Macro releases",
            clock,
            [r],
            {"model": "median monthly change; all-items CPI-U NSA"},
            {
                "state": "insufficient",
                "latest_period": str(ds[-1][:2]),
                "level": ds[-1][2],
                "sample": len(ds),
                "next_change_baseline_pct": __import__("statistics").median(change),
                "reasons": [
                    "BLS latest-vintage non-seasonally-adjusted index; first-release vintages and matching contract definition required"
                ],
            },
        )
    if ("crypto", "XBTUSD") in rows:
        crypto(db, clock, rows["crypto", "XBTUSD"])
    for kind, key, program in [
        ("filing", "0000320193", "Filing transmission"),
        ("gdelt", "updates", "Global discovery"),
    ]:
        if (kind, key) not in rows:
            continue
        r = rows[kind, key]
        if kind == "filing":
            f = unpack(r)["filings"]
            f = f.get("recent", f)
            note = (
                f["form"][0]
                + " accepted "
                + f["acceptanceDateTime"][0]
                + " / "
                + f["accessionNumber"][0]
            )
        else:
            note = r["data"].decode().splitlines()[0]
        record(
            db,
            program,
            clock,
            [r],
            {"mode": "discovery"},
            {
                "state": "insufficient",
                "observation": note,
                "reasons": ["no timestamp-matched reaction and independent control"],
            },
        )


def run(db, clock, captured_receipts=()):
    rows = evidence(db, clock)
    weather_rows = []
    for (kind, key), event in rows.items():
        if kind == "event" and unpack(event)["event"]["series_ticker"] == "KXHIGHNY" and any(
            m["status"] == "active" for m in unpack(event)["event"]["markets"]
        ):
            weather_rows.extend(weather(db, clock, rows, event,captured_receipts))
            basket(db, clock, rows, event)
    controls(db, clock, rows)
    from .energy import study as energy_study
    energy_study(db, clock, rows)
    from .spot import evaluate as spot_control
    spot_control(db, clock, rows)
    from .filing_study import run_study
    from .macro_study import evaluate as macro_evaluate

    run_study(db, clock, rows)
    from .catalog import study as settlement_study
    settlement_study(db, clock, rows)
    macro_forecasts = macro_evaluate(db, clock, rows)
    from .macro_score import register as register_cpi
    register_cpi(db, clock, rows, macro_forecasts, captured_receipts)
    weather_rows.extend(macro_forecasts)
    from .history import evaluate

    evaluate(db, clock, rows)
    forum = rows.get(("forum", "quant-backtesting"))
    if forum:
        record(
            db,
            "Research discovery",
            clock,
            [forum],
            {"role": "lead only"},
            {
                "state": "catalogued",
                "discussions": len(unpack(forum)),
                "reasons": [q["title"] + " · " + q["link"] for q in unpack(forum)],
            },
        )
    from .settlement import register

    register(db, clock)
    from .policy_notice import study as policy_study
    policy_study(db,clock,rows)
    from .observatory import report

    report(db, clock)
    return weather_rows
