"""Freeze the members of one weather forecast invocation before any settlement is scored."""

from datetime import datetime
import json

from . import store
from .eligibility import weather_times


def register(db, source, cutoff, attempt_ids, model, captured):
    event = store.unpack(source)["event"]
    target = event["event_ticker"]
    expected = sorted(m["ticker"] for m in event["markets"])
    member_rows = db.execute(
        """SELECT a.id,a.inputs,a.config_hash,a.code_hash,a.asof,g.timestamp,
                  json_extract(a.result,'$.cohort_context') AS context, json_extract(a.result,'$.market') AS market
           FROM attempt a JOIN generated g ON g.attempt_id=a.id
           WHERE a.id IN (SELECT value FROM json_each(?)) AND a.program='NYC weather'
           ORDER BY market""",
        (store.canonical(attempt_ids),),
    ).fetchall()
    if (
        any(m.get("result") in ("yes", "no") for m in event["markets"])
        or not captured
        or len(expected) != 6
        or len(set(expected)) != 6
        or [r["market"] for r in member_rows] != expected
        or source["seen"] > cutoff
        or any(
            r["asof"] != cutoff or source["id"] not in json.loads(r["inputs"])
            for r in member_rows
        )
        or not member_rows[0]["context"]
        or len({r["context"] for r in member_rows}) != 1
        or len({r["code_hash"] for r in member_rows}) != 1
    ):
        return None
    deadline = min(weather_times(m)["conservative_close"] for m in event["markets"])
    body = dict(
        event=target,
        cutoff=cutoff,
        collection_receipts=sorted(set(captured)),
        target_receipt=source["id"],
        model=model,
        earliest_close=deadline,
        horizon_seconds=(
            datetime.fromisoformat(deadline) - datetime.fromisoformat(cutoff)
        ).total_seconds(),
        selection="earliest complete frozen cohort",
        quote_policy="all six bound books observed within 30 seconds before cohort seal",
        code_hash=member_rows[0]["code_hash"],
        members=[dict(r) for r in member_rows],
    )
    payload = store.canonical(body)
    key = store.digest(payload)
    db.execute(
        "INSERT OR IGNORE INTO weather_cohort VALUES(?,?,?,?,?)",
        (key, target, cutoff, store.now(), payload),
    )
    return key
