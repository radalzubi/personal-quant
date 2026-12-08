"""Optional local system-model benchmark. Output cannot change decisions, orders or paper reviews."""

import argparse, fcntl, json, os, platform, re, statistics, subprocess, tempfile
from pathlib import Path
from .store import ROOT, digest, canonical, now
from .jobs import profile


def lexical(case):
    t = case["text"]
    if case["task"] == "number":
        m = re.search(r"closes at ([0-9:]+ [AP]M ET)", t)
    elif case["task"] == "entity":
        m = re.search(r"(?:taken from |according to )([^.,]+)", t)
    else:
        m = None
    return {"value": m[1] if m else "", "span": m[1] if m else ""}


def grade(case, output):
    try:
        if isinstance(output, str):
            output = json.loads(
                output.strip().removeprefix("```json").removesuffix("```").strip()
            )
        v, s = output["value"], output["span"]
        valid = (
            isinstance(v, str)
            and isinstance(s, str)
            and (
                (v == s == "")
                or (
                    bool(s)
                    and s in case["text"]
                    and (not case["span"] or case["span"] in s)
                )
            )
        )
    except (KeyError, TypeError, ValueError):
        return {
            "field_correct": False,
            "grounded": False,
            "abstained": False,
            "schema": False,
        }
    return {
        "field_correct": v == case["expected"],
        "grounded": valid,
        "abstained": v == "",
        "schema": set(output) == {"value", "span"},
    }


def run(out, enable, cases=None, retain_answers=False):
    if cases is None:
        cases = json.loads((ROOT / "docs/Inference-Cases.json").read_text())
    machine = profile()
    records = []
    prompts = []
    for c in cases:
        p = (
            "Question: "
            + c["question"]
            + ' Return {"value":"answer","span":"exact supporting substring"}. For abstention both strings must be empty. Evidence: '
            + c["text"]
        )
        prompts.append(dict(id=c["id"], prompt=p))
        records.append(
            dict(
                id=c["id"],
                task=c["task"],
                prompt_sha256=digest(p),
                deterministic=grade(c, lexical(c)),
            )
        )
    result = dict(
        at=now(),
        case_set_sha256=digest(canonical(cases)),
        cases=records,
        profile=machine,
        paid_calls=0,
        backend="disabled",
        model_output_can_trade=False,
    )
    if enable:
        work = out.parent
        work.mkdir(parents=True, exist_ok=True)
        with (
            (work / "inference.lock").open("a") as lock,
            tempfile.TemporaryDirectory() as d,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            sw = ROOT / "quant/apple_inference.swift"
            exe = Path(d) / "bench"
            result.update(
                backend="Apple on-device SystemLanguageModel.default",
                macos_build=subprocess.check_output(
                    ["sw_vers", "-buildVersion"], text=True
                ).strip(),
                adapter_sha256=digest(sw.read_bytes()),
                runtime_model_digest=None,
            )
            try:
                compiled = subprocess.run(
                    [
                        "swiftc",
                        "-parse-as-library",
                        "-module-cache-path",
                        d + "/cache",
                        str(sw),
                        "-o",
                        str(exe),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=100,
                )
                if compiled.returncode:
                    raise RuntimeError(compiled.stderr[-400:])
                actual = subprocess.run(
                    [str(exe)],
                    env=dict(os.environ, PQ_MODEL_CLIENT_LIMIT_BYTES=str(machine["inference_budget_gib"]*1024**3)),
                    input=json.dumps(prompts),
                    capture_output=True,
                    text=True,
                    timeout=140,
                )
                lines = [
                    json.loads(l)
                    for l in actual.stdout.splitlines()
                    if l.startswith("{")
                ]
                by_id = {l.get("id"): l for l in lines}
                result["runtime_exit"] = actual.returncode
                for c, row in zip(cases, records):
                    a = by_id.get(c["id"], {})
                    row["model"] = grade(c, a.get("text"))
                    if retain_answers and a.get("text"):
                        row["response"] = a["text"][:2048]
                    row["metrics"] = {
                        k: v for k, v in a.items() if k not in ("text", "id")
                    }
                    if "text" not in a:
                        row["error"] = (
                            a.get("error")
                            or (by_id.get(None) or {}).get("error")
                            or "No generated response"
                        )
                    if "output_tokens" in a and a["seconds"] > 0:
                        row["metrics"]["tokens_per_second"] = (
                            a["output_tokens"] / a["seconds"]
                        )
                result["generated"] = sum("error" not in row for row in records)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
                result["blocked"] = str(e)[:450]
                result["generated"] = 0
    def scores(valid_rows):
        return {
            "responses": len(valid_rows),
            "field_accuracy": statistics.mean(int(v["field_correct"]) for v in valid_rows) if valid_rows else None,
            "grounded_rate": statistics.mean(int(v["grounded"]) for v in valid_rows) if valid_rows else None,
        }
    result["deterministic_scores"] = scores([r["deterministic"] for r in records])
    result["model_scores"] = scores([r["model"] for r in records if "model" in r and "error" not in r])
    result["interpretation"] = (
        "Limited labeled extraction cases. OS model weights and accelerator-service peak memory are not exposed. Client RSS and build identity are available where generation succeeds. This score cannot promote a model."
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--enable-apple-model", action="store_true")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    r = run(a.out, a.enable_apple_model)
    print(r["backend"], r.get("generated", 0), r.get("blocked", ""))
