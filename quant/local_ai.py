"""Opt-in loopback extraction benchmark. Model names and digests must already exist locally."""

import argparse
import fcntl
import json
import time
import urllib.request
from pathlib import Path
from .store import digest

BASE = "http://127.0.0.1:11434"


def call(route, payload=None):
    if route not in ("/api/tags", "/api/generate", "/api/ps"):
        raise ValueError("unknown runtime route")
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + route, data=data, headers={"Content-Type": "application/json"}
    )

    class Reject(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise ValueError("loopback runtime redirected request")

    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), Reject())
    with client.open(request, timeout=60) as res:
        raw = res.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("oversize result")
    return json.loads(raw)


def benchmark(model, expected_digest, samples, workdir):
    if len(samples) > 16 or not samples:
        raise ValueError("benchmark allows 1–16 manually labeled fixtures")
    workdir.mkdir(parents=True, exist_ok=True)
    with (workdir / "inference.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        versions = {m["name"]: m for m in call("/api/tags")["models"]}
        if model not in versions or versions[model]["digest"] != expected_digest:
            raise ValueError("model digest mismatch")
        if versions[model]["size"] > 8 * 1024**3:
            raise ValueError("small extraction tier only")
        if call("/api/ps")["models"]:
            raise ValueError("another model is resident")
        started = time.monotonic()
        output = []
        for sample in samples:
            clause = sample["text"]
            if len(clause) > 5000 or time.monotonic() - started > 120:
                raise ValueError("benchmark limit")
            prompt = (
                "Extract the governing source name from this quoted clause. Return JSON with source and an exact supporting span. Abstain with empty strings when unavailable.\n"
                + clause
            )
            result = call(
                "/api/generate",
                {
                    "model": model,
                    "prompt": prompt,
                    "stream": False,
                    "format": "json",
                    "keep_alive": 0,
                    "options": {
                        "temperature": 0,
                        "seed": 1,
                        "num_ctx": 4096,
                        "num_predict": 100,
                    },
                },
            )
            try:
                parsed = json.loads(result["response"])
                supported = (
                    isinstance(parsed.get("span"), str)
                    and parsed["span"] in clause
                    and parsed.get("source") == sample["source"]
                    and (not parsed["source"] or parsed["source"] in parsed["span"])
                )
            except (TypeError, ValueError, KeyError, AttributeError):
                supported = False
            output.append(
                {
                    "grounded_and_correct": supported,
                    "tokens": result.get("eval_count"),
                    "eval_ns": result.get("eval_duration"),
                    "prompt_hash": digest(prompt),
                }
            )
        return {
            "role": "extraction benchmark only",
            "model_digest": expected_digest,
            "results": output,
            "seconds": time.monotonic() - started,
        }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--model", required=True)
    p.add_argument("--digest", required=True)
    p.add_argument("--labels", type=Path, required=True)
    a = p.parse_args()
    print(
        json.dumps(
            benchmark(
                a.model,
                a.digest,
                json.loads(a.labels.read_text()),
                Path.home() / "Library/Application Support/PersonalQuant",
            ),
            indent=2,
        )
    )
