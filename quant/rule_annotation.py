"""Attach an optional grounded extraction to a retained weather rule."""

import argparse
import json
from pathlib import Path
import re

from . import inference_eval
from .operator_config import settings
from .store import canonical, connect, digest, evidence, now, record, unpack


def annotate(db, out, enable):
    at = now()
    rows = evidence(db, at, "event")
    options = [
        r
        for r in rows.values()
        if unpack(r)["event"].get("series_ticker") == "KXHIGHNY"
    ]
    if not options:
        return {
            "state": "insufficient",
            "reasons": ["No archived NYC weather market clause available."],
        }
    receipt = max(options, key=lambda r: (r["seen"], r["id"]))
    market = sorted(unpack(receipt)["event"]["markets"], key=lambda m: m["ticker"])[0]
    clause = market["rules_primary"]
    source = re.search(r"according to ([^,.]+)", clause)
    expected = source[1].strip() if source else ""
    case = dict(
        id=market["ticker"],
        question="Which named entity supplies the settlement measurement? Copy the exact name from the clause. Abstain if absent.",
        expected=expected,
        span=expected,
        task="entity",
        text=clause,
    )
    measured = inference_eval.run(out, enable, [case], retain_answers=True)
    first = measured["cases"][0]
    grade = first.get("model", {})
    accepted = bool(
        expected
        and grade.get("grounded")
        and grade.get("field_correct")
        and grade.get("schema")
    )
    result = dict(
        state="grounded extraction" if accepted else "deterministic extraction only",
        ticker=market["ticker"],
        rule_receipt=receipt["id"],
        source_measured_by_rule=expected,
        model_answer=expected if accepted else None,
        span_offsets=[source.start(1), source.start(1) + len(expected)]
        if expected
        else None,
        backend=measured["backend"],
        metrics=first.get("metrics"),
        paid_calls=0,
        reasons=[
            first.get("error")
            or measured.get("blocked")
            or (
                "Model returned the same cited name."
                if accepted
                else "No verified model answer available."
            )
        ],
    )
    ident = record(
        db,
        "Settlement source extraction",
        at,
        [receipt],
        dict(
            clause_sha256=digest(clause),
            prompt_sha256=first["prompt_sha256"],
            response_digest=digest(canonical(measured)),
        ),
        result,
    )
    return {"attempt": ident, **result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=settings().database)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--enable-apple-model", action="store_true")
    args = parser.parse_args()
    db = connect(args.db)
    try:
        print(json.dumps(annotate(db, args.out, args.enable_apple_model), indent=2))
    finally:
        db.close()
