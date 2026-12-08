"""Release-unit walk-forward model, calibrated against archived first-announcement labels."""

from datetime import datetime
from decimal import Decimal as D
from math import log
from statistics import mean, median
from itertools import combinations
from .books import levels, walk, fee
from .paper import fresh
from .store import unpack, record, canonical, digest


def month_number(label):
    t = datetime.strptime(label.title(), "%B %Y")
    return t.year * 12 + t.month - 1


def model(history, target):
    # Ridge AR(1) on strictly consecutive release vintages. Fall back to the historical median after a gap.
    pairs = [(a, b) for (i, a), (j, b) in zip(history, history[1:]) if j == i + 1]
    if len(pairs) < 4:
        return None
    xs, ys = zip(*pairs)
    xbar, ybar = mean(xs), mean(ys)
    beta = sum((x - xbar) * (y - ybar) for x, y in pairs) / (
        1 + sum((x - xbar) ** 2 for x in xs)
    )
    point = (
        ybar + beta * (history[-1][1] - xbar)
        if history[-1][0] + 1 == target
        else median(ys)
    )
    residuals = [y - (ybar + beta * (x - xbar)) for x, y in pairs]
    return point, residuals


def threshold(point, residuals, strike):
    # Apply the strike to a one-decimal reported value. Half a tenth separates adjacent quoted outcomes.
    return (0.5 + sum(point + r > float(strike) + 0.05 for r in residuals)) / (
        len(residuals) + 1
    )


def cost(book, side, mult, quantity=D(1)):
    fills, left = walk(levels(unpack(book), side), quantity, D(1))
    total = D(0)
    carry = D(0)
    for px, q in fills:
        f, carry = fee(px, q, mult, carry)
        total += px * q + f
    if left:
        raise ValueError("insufficient depth")
    return total


def evaluate(db, clock, rows):
    from .bulletin import original_headlines

    names = {name for k, name in rows if k == "cpi_release"}
    rs = list(original_headlines(db, clock, names, official_only=True).values())
    monthly = sorted(
        (month_number(x["period"]), float(x["pct"]), r) for r in rs for x in [unpack(r)]
    )
    if not monthly:
        return []
    missing = [
        i
        for i in range(monthly[0][0], monthly[-1][0] + 1)
        if i not in {m for m, _, _ in monthly}
    ]
    observations = []
    for i, (target, y, r) in enumerate(monthly):
        hist = [(m, v) for m, v, s in monthly[:i] if s["valid"] < r["valid"]]
        fit = model(hist, target)
        if fit is None:
            continue
        point, resid = fit
        ref = median(v for _, v in hist[-3:])
        p = threshold(point, resid, D(".2"))
        q = (0.5 + sum(v > 0.2 for _, v in hist)) / (len(hist) + 1)
        observations.append(
            dict(
                period=unpack(r)["period"],
                actual=y,
                ridge=point,
                baseline=ref,
                brier=(p - int(y > 0.2)) ** 2,
                baseline_brier=(q - int(y > 0.2)) ** 2,
            )
        )
    if not observations:
        return []
    report = dict(
        state="evaluated retrospectively",
        included_issues=len(monthly),
        missing_months=[f"{n // 12}-{n % 12 + 1:02d}" for n in missing],
        walk_forward_releases=len(observations),
        ridge_MAE_pp=mean(abs(x["ridge"] - x["actual"]) for x in observations),
        trailing_median_MAE_pp=mean(
            abs(x["baseline"] - x["actual"]) for x in observations
        ),
        brier_above_0_2=mean(x["brier"] for x in observations),
        empirical_baseline_brier=mean(x["baseline_brier"] for x in observations),
        observations=observations,
        reasons=[
            "One score per official release. Unpublished months and multi-month headlines excluded. Feature availability is reconstructed from official embargo timestamps."
        ],
    )
    args = {
        "lambda": 1,
        "target": "BLS headline SA CPI-U first monthly change",
        "baseline": "trailing three observed releases",
        "smoothing": "Jeffreys half-count",
    }
    record(db, "First-release CPI distribution", clock, rs, args, report)
    series = rows.get(("series", "KXCPI"))
    fees = rows.get(("fees", "KXCPI"))
    rules = rows.get(("rule_inspection", "CPI"))
    if not series or not fees:
        return []
    ser = unpack(series)["series"]
    mult = D(str(ser["fee_multiplier"]))
    cases = []
    forecasts = []
    for (kind, name), r in rows.items():
        if kind != "macro_market":
            continue
        m = unpack(r)
        m = m.get("market", m)
        book = rows.get(("book", name))
        if not book:
            continue
        try:
            date = datetime.strptime(m["event_ticker"].split("-")[-1], "%y%b")
            target = date.year * 12 + date.month - 1
            k = D(str(m["floor_strike"]))
            hist = [(n, y) for n, y, _ in monthly if n < target]
            fit = model(hist, target)
            if not fit:
                continue
            point, res = fit
            p = threshold(point, res, k)
            entry = cost(book, "yes", mult)
            ask = levels(unpack(book), "yes")[0]
            bid = levels(unpack(book), "yes", False)[0]
        except (KeyError, ValueError, ArithmeticError, IndexError):
            continue
        from .event_fees import resolve

        override, fee_refs, event_risks = resolve(rows, m, clock)
        binding = digest(
            canonical(
                [
                    override,
                    [x["hash"] for x in fee_refs if x["kind"] == "event_fees"],
                    m["rules_primary"],
                    m["rules_secondary"],
                    m["close_time"],
                    m["latest_expiration_time"],
                    ser,
                    rules["hash"] if rules else None,
                    rows.get(("governing_pdf", "CPI"), {}).get("hash"),
                ]
            )
        )
        review = rows.get(("macro_review", name))
        signed = unpack(review) if review else {}
        from .event_fees import terms
        version, _, authority, fee_risks = terms(rows,name,m["event_ticker"],clock)
        reasons = list(dict.fromkeys(event_risks + fee_risks))
        if (
            signed.get("binding") != binding
            or signed.get("model_hash") != digest(canonical(args))
            or not all(
                signed.get(k) is True
                for k in (
                    "independent_review",
                    "shutdown_fallback_verified",
                    "forward_cost_reviewed",
                    "account_access_verified",
                )
            )
        ):
            reasons.append(
                "No matching independent model, eligibility and shutdown-fallback review."
            )
        docs = rows.get(("governing_pdf", "CPI"))
        if not docs or not fresh(docs["seen"], clock, 86400):
            reasons.append("current original CPI PDF required for admission")
        if not all(fresh(z["seen"], clock, 86400) for z in (series, fees)):
            reasons.append("series fee refresh overdue")
        # Stress the residual distribution by one published tick before allowing a hypothesis through.
        if threshold(point - 0.1, res, k) <= float(entry):
            reasons.append("one-tick adverse scenario fails the after-cost hurdle")
        if not fresh(book["seen"], clock, 30):
            reasons.append("stale executable depth")
        if not rules:
            reasons.append("governing text inspection unavailable at cutoff")
        if m["status"] != "active" or not m["open_time"] <= clock < m["close_time"]:
            reasons.append("market closed")
        if not hist or hist[-1][0] != target - 1:
            reasons.append("latest comparable monthly release unavailable")
        supported = (
            m["strike_type"] == "greater"
            and m["market_type"] == "binary"
            and f"more than {k}%" in m["rules_primary"]
            and "single-decimal" in m["rules_primary"]
            and ser["contract_terms_url"].endswith("/CPI.pdf")
            and ser["fee_type"] in ("quadratic", "quadratic_with_maker_fees")
            and not unpack(fees)["series_fee_change_arr"]
        )
        if not supported:
            reasons.append("unverified strike or fee class")
        if p <= float(entry):
            reasons.append("model probability does not cover purchase cost")
        ids = rs + [series, fees, r, book] + ([rules] if rules else [])
        ids.extend(z for z in (review, docs) if z)
        ids.extend(fee_refs + authority)
        outcome = dict(
            state="insufficient",
            series="KXCPI",
            close=m["close_time"],
            market=name,
            event=m["event_ticker"],
            title=m["title"],
            probability=p,
            midpoint=float((bid[0] + ask[0]) / 2),
            ask=str(ask[0]),
            bid=str(bid[0]),
            ask_size=str(ask[1]),
            quantity="1",
            cost=str(entry),
            fee=str(entry - ask[0]),
            paper="vetoed" if reasons else "experimental paper",
            reasons=reasons,
            quote_seen=book["seen"],
            rule=m["rules_primary"],
            event_fee_override=override,
            fee_version=version,
            override=m["rules_secondary"],
            rule_hash=binding,
            forecast_mean_pp=point,
            expected_release_month=date.strftime("%B %Y"),
            max_loss_usd=str(entry),
        )
        aid = record(db, "CPI threshold", clock, ids, args, outcome)
        db.execute(
            "INSERT OR IGNORE INTO decision VALUES(?,?,?)",
            (aid, "vetoed" if reasons else "admitted", canonical(reasons)),
        )
        forecasts.append((aid, outcome))
        if supported:
            cases.append((k, m, book, r))
    for (k, low, lb, lr), (h, high, hb, hr) in combinations(
        sorted(cases, key=lambda x: x[0]), 2
    ):
        if (
            low["event_ticker"] != high["event_ticker"]
            or low["rules_secondary"] != high["rules_secondary"]
            or low["close_time"] != high["close_time"]
            or k >= h
        ):
            continue
        cost_pair = cost(lb, "yes", mult) + cost(hb, "no", mult)
        record(
            db,
            "CPI threshold implication",
            clock,
            [lr, hr, lb, hb, series, fees] + ([rules] if rules else []),
            {"low": str(k), "high": str(h), "qty": "1 each"},
            dict(
                state="rejected" if cost_pair >= 1 else "unproven",
                event=low["ticker"] + " / " + high["ticker"],
                cost_usd=str(cost_pair),
                ordinary_floor_usd="1",
                ordinary_worst_net_usd=str(1 - cost_pair),
                size_per_leg="1",
                synchronized_fresh=all(fresh(x["seen"], clock, 30) for x in (lb, hb)),
                reasons=[
                    "Above the higher strike implies above the lower strike for the same scalar release. Ordinary payouts for YES(low) + NO(high) are 1, 2, 1.",
                    "Per-market discretionary payouts or incomplete fills can break the floor. Worst-case capital at risk is the full two-leg entry cost.",
                ],
            ),
        )
    return forecasts
