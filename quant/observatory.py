"""Reconstruct versioned rule bindings from the evidence genuinely available at each cutoff."""

from dataclasses import asdict, dataclass
from decimal import Decimal as D
from enum import StrEnum
import argparse, json
from pathlib import Path
from .store import canonical, connect, digest, evidence, record, unpack


class Mechanism(StrEnum):
    BINARY = "binary"
    FIXED = "fixed fraction"
    REFERENCE = "venue reference required"
    MULTIPLIER = "selected-leg product"
    PUBLICATION = "published-day mean"
    FALLBACK = "alternative statistic"
    FIRST_PASSAGE = "first qualifying appearance"
    CONFLICT = "unresolved authority"


@dataclass(frozen=True)
class Payout:
    mechanism: Mechanism
    lower: D
    upper: D
    authority: str
    reason: str

    @property
    def fixed(self):
        return self.lower if self.lower == self.upper else None


def payoff(kind, *, success=None, scalar=None, legs=(), authority=""):
    k = Mechanism(kind)
    if k == Mechanism.FIXED and scalar is not None:
        v = D(str(scalar))
        if v.is_finite() and 0 <= v <= 1:
            return Payout(k, v, v, authority, "specified fraction")
        raise ValueError("invalid scalar")
    if k == Mechanism.MULTIPLIER and legs:
        from .settlement_extra import selected_combo

        state, value = selected_combo(legs)
        if value is None:
            return Payout(k, D(0), D(1), authority, state)
        return Payout(k, value, value, authority, "all named selections resolved")
    if (
        k
        in (
            Mechanism.BINARY,
            Mechanism.PUBLICATION,
            Mechanism.FIRST_PASSAGE,
            Mechanism.FALLBACK,
        )
        and type(success) is bool
    ):
        return Payout(
            k,
            D(int(success)),
            D(int(success)),
            authority,
            "qualifying state determined",
        )
    if k == Mechanism.REFERENCE and scalar is not None and authority:
        v = D(str(scalar))
        if not v.is_finite() or not 0 <= v <= 1:
            raise ValueError("invalid venue reference")
        return Payout(k, v, v, authority, "exchange published a final reference")
    return Payout(
        k, D(0), D(1), authority, "unresolved input or precedence; no exact payout"
    )


def snapshot(db, clock):
    rows = evidence(db, clock)
    out = {}
    for (kind, _), r in rows.items():
        if kind == "event":
            e = unpack(r)["event"]
            markets = e["markets"]
        elif kind == "macro_market":
            m = unpack(r)
            markets = [m.get("market", m)]
        else:
            continue
        for m in markets:
            name = m["ticker"]
            series = name.split("-")[0]
            sr = rows.get(("series", series))
            if not sr:
                continue
            s = unpack(sr)["series"]
            url = s.get("contract_terms_url", "")
            doc = url.rsplit("/", 1)[-1].removesuffix(".pdf")
            deps = [r, sr]
            f = rows.get(("fees", series))
            terms = rows.get(("governing_pdf", doc))
            interpret = rows.get(("rule_inspection", doc))
            fee_doc = rows.get(("governing_pdf", "general"))
            deps.extend(z for z in (f, terms, interpret, fee_doc) if z)
            rule = {
                k: m.get(k)
                for k in (
                    "rules_primary",
                    "rules_secondary",
                    "early_close_condition",
                    "can_close_early",
                    "close_time",
                    "latest_expiration_time",
                    "strike_type",
                    "floor_strike",
                    "cap_strike",
                    "price_ranges",
                    "settlement_bounds_type",
                    "notional_value_dollars",
                    "market_type",
                )
            }
            from .event_fees import resolve
            overrides, fee_refs, fee_blockers = resolve(rows,m,clock)
            deps.extend(fee_refs)
            binding = dict(
                event_fees=overrides,
                event_fee_receipts=[x["hash"] for x in fee_refs if x["kind"]=="event_fees"],
                market=name,
                market_fields=rule,
                governing_url=url,
                governing_sha256=terms["hash"] if terms else None,
                inspection_sha256=interpret["hash"] if interpret else None,
                fees_url=fee_doc["url"] if fee_doc else None,
                fee_pdf_sha256=fee_doc["hash"] if fee_doc else None,
                fee_model=s.get("fee_type"),
                fee_multiplier=s.get("fee_multiplier"),
                fee_changes=unpack(f) if f else None,
                series_restrictions=s.get("additional_prohibitions"),
                source_agencies=s.get("settlement_sources"),
            )
            out[name] = dict(
                version=digest(canonical(binding)),
                rule=binding,
                sources=[z["id"] for z in deps],
                mechanisms=[
                    Mechanism.BINARY,
                    Mechanism.REFERENCE if series == "KXHIGHNY" else Mechanism.FALLBACK,
                ],
                binary_captured=bool(terms),
                specific_override=bool(rule["rules_secondary"]),
                event_fee_blockers=fee_blockers,
            )
    return out


def timeline(db, clock):
    q = """SELECT DISTINCT seen FROM receipt WHERE seen<=? AND kind IN ('event','macro_market','series','fees','event_fees','event_header','governing_pdf','rule_inspection') ORDER BY seen"""
    history = {}
    for (stamp,) in db.execute(q, (clock,)):
        for ticker, value in snapshot(db, stamp).items():
            versions = history.setdefault(ticker, [])
            if not versions or versions[-1]["version"] != value["version"]:
                versions.append({"first_observed": stamp, **value})
    return history


def report(db, clock):
    data = snapshot(db, clock)
    if not data:
        return
    rows = evidence(db, clock)
    sources = {i for v in data.values() for i in v["sources"]}
    from .lifecycle import transitions
    updates = {}
    history_inputs = set()
    for (kind, name) in rows:
        if kind == "event" and name.startswith("KXHIGHNY-"):
            for market, entries in transitions(db, name, clock).items():
                updates[market] = entries
                history_inputs.update(entry[side]["receipt"] for entry in entries for side in ("before", "after"))
    current = dict(
        state="partial sampled universe",
        specific_markets=len(data),
        nyc_rest_transitions=updates,
        retained_original_pdfs=sorted(n for k,n in rows if k=="governing_pdf"),
        with_secondary_text=sum(v["specific_override"] for v in data.values()),
        with_original_terms=sum(v["binary_captured"] for v in data.values()),
        inspected_document_families=[
            n for k, n in rows if k == "rule_inspection" and n != "lifecycle"
        ],
        series=sorted({n.split("-")[0] for n in data}),
        conditional_payoffs=[
            {**asdict(p), "lower":str(p.lower), "upper":str(p.upper), "illustration":True}
            for p in (
                payoff(Mechanism.FIXED, scalar=".5"),
                payoff(Mechanism.REFERENCE),
                payoff(Mechanism.CONFLICT),
                payoff(Mechanism.MULTIPLIER, legs=[("no", D(".5")), ("yes", D(".5"))]),
                payoff(Mechanism.MULTIPLIER, legs=[("yes", None)]),
            )
        ],
        reasons=[
            "Counts cover observed records only. A dated template does not establish a current active market or a binding override. No exhaustive venue denominator or user trading entitlement verified."
        ],
    )
    record(
        db,
        "Settlement rule coverage",
        clock,
        [
            r
            for r in rows.values()
            if r["id"] in sources or r["kind"] == "rule_inspection"
        ] + [{"id": rid} for rid in history_inputs],
        {"schema": 1},
        current,
    )
    return current


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    c = connect(a.db)
    t = c.execute("select max(seen) from receipt").fetchone()[0]
    a.out.write_text(
        json.dumps(
            dict(cutoff=t, coverage=report(c, t), history=timeline(c, t)), indent=2
        )
        + "\n"
    )
    c.close()
