"""Four read-only views generated from the persistent local ledger."""

from html import escape
from json import loads, dumps
from .store import ROOT
from .paper import account, exposure, position


def esc(x):
    return escape(str(x), quote=True)


def table(head, rows):
    return (
        "<div class=scroll><table><thead><tr>"
        + "".join("<th>" + esc(x) + "</th>" for x in head)
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join("<td>" + esc(v) + "</td>" for v in row) + "</tr>"
            for row in rows
        )
        + "</tbody></table></div>"
    )


def notes(values):
    return "<ul>" + "".join("<li>" + esc(v) + "</li>" for v in values) + "</ul>"


def html(db, token=None):
    all_attempts = list(
        db.execute(
            "SELECT a.*,g.timestamp AS created FROM attempt a LEFT JOIN generated g ON g.attempt_id=a.id ORDER BY a.asof DESC,a.rowid DESC"
        )
    )
    attempts = []
    distinct = set()
    for a in all_attempts:
        r = loads(a["result"])
        identity = (a["program"], r.get("market", r.get("event", "")))
        if identity not in distinct:
            attempts.append((a, r))
            distinct.add(identity)
    receipts = {
        r["id"]: r for r in db.execute("SELECT * FROM receipt ORDER BY seen DESC")
    }

    def source(r):
        from urllib.parse import urlsplit

        u = r["url"]
        link = (
            '<a rel="noreferrer" target="_blank" href="'
            + esc(u)
            + '">Original source ↗</a>'
            if urlsplit(u).scheme == "https"
            else ""
        )
        archived = (
            '<button type="button" data-pdf="'
            + esc(r["hash"])
            + '">Open archived PDF</button>'
            if r["kind"] == "governing_pdf"
            else ""
        )
        return (
            "<details class=source><summary>"
            + esc(r["kind"] + " · " + r["name"])
            + "</summary><p>"
            + esc(r["seen"])
            + " UTC receipt · "
            + esc(r["representation"])
            + "</p><code>"
            + esc(r["hash"])
            + "</code> "
            + link
            + archived
            + "</details>"
        )

    weather = [
        (a, r)
        for a, r in attempts
        if a["program"] == "NYC weather" and r.get("quote_seen")
    ]
    macro = [(a, r) for a, r in attempts if a["program"] == "CPI threshold"]
    opportunities = weather + macro
    cash, held, free = account(db)
    last = next(iter(receipts.values()), None)
    decisions = db.execute("SELECT count(*) FROM decision").fetchone()[0]
    today = "<h1>Today</h1><p class=lead>New York daily temperature</p>"

    def metrics(items):
        return (
            "<div class=metrics>"
            + "".join(
                "<article><small>"
                + esc(k)
                + "</small><strong>"
                + esc(v)
                + "</strong></article>"
                for k, v in items
            )
            + "</div>"
        )

    today += metrics(
        [
            ("Weather contracts", len(weather)),
            (
                "Paper fills",
                db.execute(
                    "SELECT count(*) FROM journal WHERE reason='paper depth match'"
                ).fetchone()[0],
            ),
            ("Available paper cash", f"${free:,.2f}"),
        ]
    )
    from .release_watch import report as release_report
    from .store import now
    release_track = release_report(db,now())
    for forecast in release_track["observations"]:
        if forecast["state"] == "awaiting first release":
            today += "<p>Next registered CPI release " + esc(forecast["scheduled"]) + " (UTC). Forecast " + esc(f'{forecast["forecast_pp"]:+.3f}%') + ".</p>"
            break
    today += "<p>Eligible paper opportunities " + str(sum(r["paper"]=="experimental paper" for _,r in opportunities)) + " of " + str(len(opportunities)) + " observed contracts.</p>"
    if opportunities:
        today += "<h2>Contract deadlines</h2>" + table(["Event", "Earliest documented trading cutoff (UTC)"], sorted({
            (r["event"],r.get("timing",{}).get("conservative_close") or r.get("close") or "See market rules")
            for _,r in opportunities}))
        quote_time = max((r["quote_seen"] for _,r in opportunities if r.get("quote_seen")), default="unavailable")
        today += "<p>Latest sampled market depth " + esc(quote_time) + ".</p>"
    if weather:
        a, r = weather[0]
        today += "<h2>Station and forecast</h2>" + table(
            ["Observation", "Observation time", "Target day", "NWS daytime forecast"],
            [
                [
                    str(r.get("observed_f", "—")) + " °F",
                    r.get("observation_time", "—"),
                    r.get("target_day", "—"),
                    str(r.get("forecast_high_f", "—")) + " °F",
                ]
            ],
        )
    today += (
        "<p>Latest evidence receipt <b>"
        + esc(last["seen"] if last else "none")
        + "</b>. Displayed prices belong to the archived observation.</p>"
    )
    today += "<h2>Source health</h2>" + table(
        ["Source", "Latest receipt or collection error"],
        [
            tuple(r)
            for r in db.execute(
                "SELECT kind,max(seen) FROM receipt GROUP BY kind ORDER BY kind"
            )
        ]
        + [
            tuple(r)
            for r in db.execute(
                "SELECT source,reason FROM incident ORDER BY rowid DESC LIMIT 12"
            )
        ],
    )
    opp = "<h1>Opportunities</h1><p class=lead>Weather and CPI contracts</p><label>Filter contracts <input id=filter type=search placeholder='Market, rule or reason'></label>"
    for a, r in opportunities:
        opp += (
            "<details class=dossier><summary><b>"
            + esc(r["title"])
            + "</b><span>"
            + esc(r["paper"])
            + "</span></summary>"
        )
        opp += (
            "<p>"
            + esc(r["rule"])
            + "</p>"
            + table(
                ["Bid", "Ask", "Ask size", "One-contract cost", "Modeled probability"],
                [
                    [
                        r.get("bid", "—"),
                        r.get("ask", "—"),
                        r.get("ask_size", "—"),
                        r.get("cost", "—"),
                        f"{r['probability']:.1%}" if "probability" in r else "—",
                    ]
                ],
            )
        )
        opp += "<p>" + esc(r.get("uncertainty", "")) + "</p>" + notes(r["reasons"])
        opp += (
            "<p>Historical cutoff "
            + esc(a["asof"])
            + " · calculated "
            + esc(a["created"])
            + "</p>"
        )
        opp += (
            "<p>Source-priority notice: "
            + esc(r.get("terms_notice", r.get("override", "")))
            + "</p>"
        )
        if r.get("timing"):
            opp += table(["Time field", "Value"], r["timing"].items())
        if r.get("sensitivity"):
            opp += (
                "<p>Weather scenario range "
                + esc(" to ".join(f"{v:.1%}" for v in r["sensitivity"]))
                + "</p>"
            )
        opp += table(
            ["Price basis", "Amount"],
            [
                ("Fee on one contract, USD", r.get("fee", "unknown")),
                ("Capital at risk, USD", r.get("cost", "unknown")),
            ],
        )
        if r.get("additional_prohibitions"):
            opp += "<h3>Series participation restrictions</h3>" + notes(
                r["additional_prohibitions"]
            )
        opp += (
            "".join(source(receipts[i]) for i in loads(a["inputs"]) if i in receipts)
            + "</details>"
        )
    research = "<h1>Research</h1><p class=lead>Experiments and negative results</p>"
    if release_track["observations"]:
        research += "<h2>Registered CPI forecasts</h2>" + table(
            ["CPI month", "Registered (UTC)", "Scheduled (UTC)", "Forecast (pp)", "Baseline (pp)", "Observed (pp)", "Evaluation"],
            [(r["period"],r["registered"],r["scheduled"],f'{r["forecast_pp"]:.3f}',f'{r["baseline_pp"]:.3f}',
              r.get("actual_pp","Pending"),r["state"]) for r in release_track["observations"]])
        if release_track["mean_losses"]:
            research += table(["Method","Mean absolute error (pp)","Threshold Brier","CRPS (pp)"],
                              [(k,v["absolute_error_pp"],v["brier"],v["crps_pp"]) for k,v in release_track["mean_losses"].items()])
    for a, r in attempts:
        if a["program"] == "NYC weather":
            continue
        research += (
            "<details class=dossier open><summary><b>"
            + esc(a["program"])
            + "</b><span>"
            + esc(r["state"])
            + "</span></summary>"
        )
        research += table(
            ["Measure", "Result"],
            [
                (k.replace("_", " "), v)
                for k, v in r.items()
                if k not in ("state", "reasons", "observations", "conditional_payoffs", "cases")
            ],
        )
        for field in ("observations", "conditional_payoffs", "cases"):
            samples = r.get(field, [])
            if samples and isinstance(samples[0], dict):
                keys = list(samples[0])
                research += "<details><summary>Individual observations and coverage</summary>" + table(
                    [key.replace("_", " ") for key in keys],
                    [[item.get(key, "—") for key in keys] for item in samples],
                ) + "</details>"
        research += (
            notes(r.get("reasons", []))
            + "".join(source(receipts[i]) for i in loads(a["inputs"]) if i in receipts)
            + "</details>"
        )
    private_result = ROOT / "report/index-control.json"
    if private_result.is_file():
        control = loads(private_result.read_text())
        research += "<details class=dossier><summary>S&amp;P 500 price-index control</summary>" + table(
            ["Scored trading days", "First observation", "Last observation", "Directional Brier", "Constant 50% Brier"],
            [[control[k] for k in ("scored_days", "from", "through", "brier", "constant_half_brier")]]
        ) + notes(control["reasons"]) + "<p>Aggregate results from a private, single-vintage FRED CSV. The raw index file is required to rerun this control.</p></details>"
    registry = loads((ROOT / "docs/Hypothesis-Registry.json").read_text())
    research += (
        "<details class=dossier><summary>Hypothesis registry</summary><p>"
        + esc(registry["priority_method"])
        + "</p>"
    )
    for item in sorted(registry["hypotheses"], key=lambda item: item["rank_band"]):
        research += (
            "<details><summary>"
            + esc(item["family"])
            + " · "
            + esc(item["evidence_state"])
            + "</summary>"
        )
        research += (
            table(
                ["Research design", "Registered assumption"],
                [
                    (key.replace("_", " "), value)
                    for key, value in item.items()
                    if key not in ("family", "evidence_state")
                ],
            )
            + "</details>"
        )
    research += "</details>"
    portfolio = (
        "<h1>Portfolio</h1><p class=lead>Synthetic paper bankroll</p>"
        + metrics(
            [
                ("Cash", f"${cash:,.4f}"),
                ("Reserved", f"${held:,.4f}"),
                ("Open premium at risk", f"${exposure(db):,.4f}"),
            ]
        )
    )
    orders = list(
        db.execute(
            "SELECT market,side,action,quantity,state FROM paper_order ORDER BY rowid DESC"
        )
    )
    portfolio += "<h2>Orders and positions</h2>" + (
        table(["Market", "Side", "Action", "Quantity", "State"], orders)
        if orders
        else "<p>No paper orders. The risk gate recorded "
        + str(decisions)
        + " decisions.</p>"
    )
    distinct_legs = db.execute("SELECT DISTINCT market,side FROM journal")
    positions = [
        (m, s, str(position(db, m, s))) for m, s in distinct_legs if position(db, m, s)
    ]
    if positions:
        portfolio += table(["Market", "Side", "Open quantity"], positions)
    from .portfolio import valuation
    from .store import now

    value = valuation(db, now())
    portfolio += table(
        ["Settled net P&L", "Liquidation equity at available depth", "Unpriced legs"],
        [
            [
                value["settled_net"],
                value["marked_equity"] or "Incomplete",
                ", ".join(value["unpriced_legs"]) or "None",
            ]
        ],
    )
    from .portfolio import drawdown
    marks = drawdown(db,now())
    if marks["priced_marks"] or marks["unpriced_marks"]:
        portfolio += table(["Priced observations", "Unpriced observations", "Largest observed drawdown (%)"],
                           [[marks["priced_marks"],marks["unpriced_marks"],marks["max_observed_drawdown_pct"] or "Unavailable"]])
        portfolio += "<p>Drawdown uses recorded liquidation values. Losses between observations are unmeasured.</p>"
    portfolio += "<h2>Cash movements</h2>" + table(
        ["Market", "Side", "Quantity", "Cash change", "Fee", "Reason"],
        db.execute(
            "SELECT market,side,quantity,cash,fee,reason FROM journal ORDER BY rowid DESC LIMIT 80"
        ),
    )
    portfolio += "<h2>Paper decisions</h2>" + table(
        ["Market", "Result", "Reasons"],
        [(r["market"], r["paper"], " · ".join(r["reasons"])) for _, r in opportunities],
    )
    checks = list(db.execute("SELECT checked,market,outcome,reasons FROM paper_evaluation ORDER BY checked DESC LIMIT 18"))
    if checks:
        portfolio += "<h2>Execution checks</h2>" + table(["Checked at","Instrument","Result","Reasons"],
            [(t,k,s," · ".join(loads(why))) for t,k,s,why in checks])
    settings = "<h2>Settings</h2>" + table(
        ["Control", "Setting"],
        [
            ("Order submission", "Disabled by design"),
            ("Paid services", "$0 daily and monthly"),
            ("Inference", "Off · deterministic core"),
            (
                "Paper stop",
                db.execute("SELECT value FROM config WHERE name='stop'").fetchone()[0],
            ),
            ("Research concurrency", "One process via launcher lock"),
            ("Host target", "64 GB Apple Silicon"),
        ],
    )

    settings += "<details><summary>Archived governing documents</summary>" + "".join(
        source(r) for r in receipts.values() if r["kind"]=="governing_pdf") + "</details>"

    def action(name, label):
        from html import escape

        return (
            "<form method=post action='"
            + name
            + "'><input type=hidden name=token value='"
            + escape(token, quote=True)
            + "'><button>"
            + label
            + "</button></form>"
        )

    mode = "Interactive · paper only" if token else "Offline snapshot · paper only"
    status = (
        "Paper stop active"
        if db.execute("SELECT value FROM config WHERE name='stop'").fetchone()[0] != "0"
        else "Paper risk checks active"
    )
    today += "<details><summary>Getting started</summary><p>Use Opportunities to inspect a contract and its evidence. Research shows scored experiments. Portfolio tracks your synthetic account.</p></details>"
    if token:
        today += action("/jobs/refresh", "Refresh public data")
        research += action("/jobs/research", "Run registered experiments")
    else:
        today += "<p>Use Refresh-Public-Data.command for new observations.</p>"
        research += "<p>Open the Mac launcher to run registered experiments.</p>"
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='job'"
    ).fetchone():
        jobrows = list(
            db.execute(
                "SELECT kind,state,created,coalesce(finished,'—') FROM job ORDER BY id DESC LIMIT 12"
            )
        )
        if jobrows:
            research += "<h2>Recent jobs</h2>" + table(
                ["Job", "Result", "Requested", "Finished"], jobrows
            )
    tabs = {
        "Today": today,
        "Opportunities": opp,
        "Research": research,
        "Portfolio": portfolio,
    }
    import base64

    pdfs = {
        r["hash"]: base64.b64encode(r["data"]).decode("ascii")
        for r in db.execute(
            "SELECT DISTINCT hash,data FROM receipt JOIN blob USING(hash) WHERE kind='governing_pdf'"
        )
    }
    template = (ROOT / "quant/ui.html").read_text().replace("{{PDFS}}", dumps(pdfs))
    return (
        template.replace(
            "{{PAGES}}",
            "".join(
                '<section id="' + k.lower() + '">' + v + "</section>"
                for k, v in tabs.items()
            ),
        )
        .replace(
            "{{NAV}}",
            "".join('<a href="#' + k.lower() + '">' + k + "</a>" for k in tabs),
        )
        .replace("{{SETTINGS}}", settings)
        .replace(
            "{{MODE}}",
            esc(mode)
            + " · "
            + esc(status)
            + (action("/paper/stop", "Stop paper trading") if token else ""),
        )
    )
