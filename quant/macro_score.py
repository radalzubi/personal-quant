"""Pre-release registration and paired release-level scoring for observed CPI books."""

from datetime import datetime
from decimal import Decimal
import json
from statistics import mean

from . import store
from .books import levels
from .bulletin import original_headlines
from .paper import fresh
from .release_watch import calendar


def monitored_markets(event):
    """Resolve ties by ticker so discovery and the forecast registry agree."""
    active = [
        m
        for m in event["markets"]
        if m.get("strike_type") == "greater" and m["status"] == "active"
    ]
    return sorted(
        active,
        key=lambda m: (
            abs(Decimal(str(m["floor_strike"])) - Decimal("0.2")),
            m["ticker"],
        ),
    )[:3]


def market_member(db, rows, captured, cutoff, expected, label, attempt, official):
    from .collect import API

    key = expected["ticker"]
    detail = rows.get(("macro_market", key))
    book = rows.get(("book", key))
    if not attempt or not detail or not book:
        raise ValueError("missing market detail, book or forecast")
    for r, path in ((detail, ""), (book, "/orderbook?depth=10")):
        if (
            r["id"] not in captured
            or r["representation"] != "HTTP body"
            or r["url"] != API + "/markets/" + key + path
        ):
            raise ValueError(
                "market detail and book must come from this bounded HTTP collection"
            )
    m = store.unpack(detail)
    m = m.get("market", m)
    strike = Decimal(str(m["floor_strike"]))
    primary = m["rules_primary"]
    if (
        m["ticker"] != key
        or m["event_ticker"] != expected["event_ticker"]
        or m["strike_type"] != "greater"
        or m["market_type"] != "binary"
        or m["status"] != "active"
        or any(
            m.get(k) != expected.get(k)
            for k in ("floor_strike", "rules_primary", "rules_secondary", "close_time")
        )
        or f"more than {strike}%" not in primary
        or "single-decimal" not in primary
        or label not in primary
        or m.get("result")
        or not store.instant(m["open_time"]) <= cutoff < store.instant(m["close_time"])
    ):
        raise ValueError(
            "target, governing text or trading interval differs from the event"
        )
    a = db.execute(
        """SELECT a.*,g.timestamp AS created FROM attempt a JOIN generated g ON g.attempt_id=a.id
                       WHERE a.id=? AND a.program='CPI threshold'""",
        (attempt,),
    ).fetchone()
    if not a or a["asof"] != cutoff:
        raise ValueError("forecast has a different collection cutoff")
    f = json.loads(a["result"])
    inputs = set(json.loads(a["inputs"]))
    if not {book["id"], detail["id"]} <= inputs or not official <= inputs:
        raise ValueError(
            "forecast lacks its bound market, book or first-release history"
        )
    issued = {
        r[0]
        for r in db.execute(
            "SELECT id FROM receipt WHERE kind='cpi_release' AND id IN (SELECT value FROM json_each(?))",
            (a["inputs"],),
        )
    }
    if issued != official:
        raise ValueError("forecast includes an unqualified CPI label")
    depth = store.unpack(book)
    bid = levels(depth, "yes", False)[0][0]
    ask = levels(depth, "yes")[0][0]
    midpoint = float((ask + bid) / 2)
    if (
        f["market"] != key
        or f["event"] != m["event_ticker"]
        or f["expected_release_month"] != label
        or f["quote_seen"] != book["seen"]
        or f["midpoint"] != midpoint
        or not 0 <= f["probability"] <= 1
    ):
        raise ValueError("forecast or midpoint disagrees with its bound evidence")
    return dict(
        ticker=key,
        attempt=attempt,
        rule_hash=f["rule_hash"],
        market=detail["id"],
        book=book["id"],
        quote_seen=book["seen"],
        generated=a["created"],
        close=store.instant(m["close_time"]),
        strike=str(strike),
        probability=f["probability"],
        midpoint=midpoint,
        code=a["code_hash"],
        config=a["config_hash"],
    )


def register(db, cutoff, rows, forecasts, captured):
    from .collect import API

    if not captured:
        return
    cutoff = store.instant(cutoff)
    by_market = {f["market"]: aid for aid, f in forecasts}
    for (kind, event), source in rows.items():
        if (
            kind != "event"
            or not event.startswith("KXCPI-")
            or source["id"] not in captured
        ):
            continue
        current = store.unpack(source)["event"]
        with store.atomic(db):
            if db.execute(
                "SELECT 1 FROM cpi_market_cohort WHERE event=?", (event,)
            ).fetchone():
                continue
            target = datetime.strptime(event.removeprefix("KXCPI-"), "%y%b")
            period, label = target.strftime("%Y-%m"), target.strftime("%B %Y")
            events, cal = calendar(db, cutoff)
            due = events.get(period)
            headlines = original_headlines(db, cutoff, official_only=True)
            inputs = [source]
            if cal:
                inputs.append(cal)
            try:
                if (
                    current["series_ticker"] != "KXCPI"
                    or current["event_ticker"] != event
                    or source["representation"] != "HTTP body"
                    or source["url"]
                    != API + "/events/" + event + "?with_nested_markets=true"
                ):
                    raise ValueError("missing native target event")
                if (
                    not due
                    or not fresh(cal["seen"], cutoff, 48 * 3600)
                    or not fresh(cutoff, due, 72 * 3600)
                    or label.upper() in headlines
                ):
                    raise ValueError(
                        "release calendar stale, target known or outside registration window"
                    )
                from .macro_study import month_number

                target_month = month_number(label)
                history = {
                    month_number(k): v
                    for k, v in headlines.items()
                    if month_number(k) < target_month
                }
                if target_month - 1 not in history:
                    raise ValueError("preceding first announcement unavailable")
                expected = monitored_markets(current)
                if (
                    len(expected) != 3
                    or len({m["floor_strike"] for m in expected}) != 3
                ):
                    raise ValueError("three distinct active thresholds required")
                members = [
                    market_member(
                        db,
                        rows,
                        captured,
                        cutoff,
                        m,
                        label,
                        by_market.get(m["ticker"]),
                        {r["id"] for r in history.values()},
                    )
                    for m in expected
                ]
                if len({(r["code"], r["config"]) for r in members}) != 1:
                    raise ValueError("forecast model versions differ")
                sealed = store.now()
                if (
                    sealed >= due
                    or any(
                        not cutoff <= r["generated"] <= sealed < r["close"]
                        for r in members
                    )
                    or any(not fresh(r["quote_seen"], sealed, 30) for r in members)
                ):
                    raise ValueError(
                        "quotes older than 30 seconds or market/release deadline passed"
                    )
            except (ValueError, KeyError, ArithmeticError, IndexError) as exc:
                store.record(
                    db,
                    "CPI cohort registration check",
                    cutoff,
                    inputs,
                    {
                        "captures": sorted(captured),
                        "forecasts": sorted(by_market.values()),
                        "reason": str(exc),
                    },
                    {"state": "excluded", "event": event, "reasons": [str(exc)]},
                )
                continue
            data = dict(
                event=event,
                period=period,
                cutoff=cutoff,
                sealed=sealed,
                scheduled=due,
                event_receipt=source["id"],
                calendar=cal["id"],
                members=members,
            )
            payload = store.canonical(data)
            db.execute(
                "INSERT INTO cpi_market_cohort VALUES(?,?,?,?,?)",
                (event, cutoff, sealed, store.digest(payload), payload),
            )


def score(db, clock):
    clock = store.instant(clock)
    releases = original_headlines(db, clock, official_only=True)
    months, pending, excluded, used, receipt_ids = [], [], [], [], set()
    registered_members = set()
    candidates = db.execute(
        """SELECT id,json_extract(result,'$.market') FROM attempt a JOIN generated g
            ON g.attempt_id=a.id WHERE program='CPI threshold' AND asof<=? AND timestamp<=?""",
        (clock, clock),
    ).fetchall()
    for row in db.execute(
        "SELECT * FROM cpi_market_cohort WHERE sealed<=? ORDER BY event", (clock,)
    ):
        if store.digest(row["payload"]) != row["commitment"]:
            raise ValueError("CPI market cohort digest mismatch")
        p = json.loads(row["payload"])
        used.append(row["commitment"])
        registered_members.update(m["attempt"] for m in p["members"])
        receipt_ids.update([p["event_receipt"], p["calendar"]])
        for m in p["members"]:
            receipt_ids.update((m["book"], m["market"]))
        label = datetime.strptime(p["period"], "%Y-%m").strftime("%B %Y").upper()
        release = releases.get(label)
        if not release:
            pending.extend(m["ticker"] for m in p["members"])
            continue
        receipt_ids.add(release["id"])
        if min(release["valid"], release["seen"]) <= p["sealed"] or store.unpack(
            release
        ).get("correction_notice"):
            excluded.append(p["event"])
            continue
        actual = Decimal(str(store.unpack(release)["pct"]))
        pairs = [(m, int(actual > Decimal(m["strike"]))) for m in p["members"]]
        months.append(
            dict(
                period=p["period"],
                cohort=row["commitment"],
                outcome=release["id"],
                contracts=len(pairs),
                model_brier=mean((m["probability"] - y) ** 2 for m, y in pairs),
                market_brier=mean((m["midpoint"] - y) ** 2 for m, y in pairs),
            )
        )
    model = mean(m["model_brier"] for m in months) if months else None
    market = mean(m["market_brier"] for m in months) if months else None
    result = dict(
        state="paired forward scores" if months else "insufficient",
        distinct_forecast_contracts=len({r[1] for r in candidates}),
        registered_events=len(used),
        unregistered_forecast_attempts=sum(
            r[0] not in registered_members for r in candidates
        ),
        scored_release_months=len(months),
        pending_contracts=pending,
        excluded_events=excluded,
        observations=months,
        model_brier=model,
        market_brier=market,
        execution_time_matched_release_months=len(months),
        execution_time_matched_model_brier=model,
        execution_time_matched_market_brier=market,
        reasons=[
            "Equal release weights. Three contemporaneous thresholds and two-sided books per event. "
            "Outcome is the ordinary BLS headline. Trade admission and venue settlement are evaluated separately."
        ],
    )
    store.record(
        db,
        "Forward CPI validation",
        clock,
        [{"id": i} for i in receipt_ids],
        {"registered": used, "candidates": sorted(r[0] for r in candidates)},
        result,
    )
    return result
