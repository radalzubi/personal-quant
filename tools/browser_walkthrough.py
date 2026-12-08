"""Exercise the real HTTP app in Safari via the W3C WebDriver protocol on a Mac."""

import argparse, json, os, shutil, socket, subprocess, sys, tempfile, time
import sqlite3
from pathlib import Path
from urllib import request, error
from contextlib import ExitStack

ROOT = Path(__file__).resolve().parents[1]
http = request.build_opener(request.ProxyHandler({}))


def call(method, url, body=None):
    data = None if body is None else json.dumps(body).encode()
    with http.open(
        request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method=method
        ),
        timeout=8,
    ) as r:
        d = r.read()
    return json.loads(d)["value"] if d else None


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(fn, seconds=12):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            v = fn()
            if v:
                return v
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.2)
    raise TimeoutError("step timed out")


def start(stack, args, env):
    child = subprocess.Popen(
        args, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )

    def stop():
        child.terminate()
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    stack.callback(stop)
    return child


def verify(out):
    result = {
        "completed_steps": [],
        "browser": "Safari WebDriver",
        "scope": "private working copy of bundled ledger",
    }
    try:
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            origin = "http://127.0.0.1:" + str(port())
            wd = "http://127.0.0.1:" + str(port())
            env = dict(os.environ, PQ_HOME=tmp, PYTHONDONTWRITEBYTECODE="1")
            db = Path(tmp) / "research.sqlite"
            subprocess.run(
                [sys.executable, "-m", "quant.bootstrap", str(db)],
                cwd=ROOT,
                env=env,
                check=True,
            )
            serve = [
                sys.executable,
                "-m",
                "quant",
                "serve",
                "--db",
                str(db),
                "--port",
                origin.rsplit(":", 1)[1],
            ]
            app = start(stack, serve, env)
            wait(lambda: http.open(origin + "/health", timeout=1).read() == b"ok")
            start(stack, ["/usr/bin/safaridriver", "-p", wd.rsplit(":", 1)[1]], env)
            wait(lambda: call("GET", wd + "/status"))
            session = call(
                "POST",
                wd + "/session",
                {"capabilities": {"alwaysMatch": {"browserName": "Safari"}}},
            )["sessionId"]
            root = wd + "/session/" + session
            stack.callback(lambda: call("DELETE", root))

            def js(code):
                return call(
                    "POST", root + "/execute/sync", {"script": code, "args": []}
                )

            def visit(tab, refresh=False):
                call("POST", root + "/url", {"url": origin + "/#" + tab})
                if refresh:
                    call("POST", root + "/refresh", {})
                wait(
                    lambda: (
                        js("return document.querySelector('section.active')?.id") == tab
                    )
                )

            def mark(name):
                result["completed_steps"].append(name)

            with sqlite3.connect(db) as state:
                prior_job = state.execute("select coalesce(max(id),0) from job").fetchone()[0]
            visit("today")
            mark("launch")
            js(
                "Array.from(document.querySelectorAll('summary')).find(e=>e.textContent==='Getting started').click()"
            )
            assert js("return document.body.innerText.includes('synthetic account')")
            mark("onboarding")
            js(
                "document.querySelector('form[action=\"/jobs/refresh\"] button').click()"
            )
            mark("refresh requested")
            visit("research")
            js(
                "document.querySelector('form[action=\"/jobs/research\"] button').click()"
            )

            def terminal():
                with sqlite3.connect(db) as state:
                    jobs = state.execute("select id,kind,state,created from job where id>? and key like 'UI/%' order by id", (prior_job,)).fetchall()
                if {kind for _,kind,_,_ in jobs} != {"refresh","research"}:
                    return False
                if not all((status == "completed" if kind == "research" else status in ("completed","degraded")) for _,kind,status,_ in jobs):
                    return False
                visit("research", refresh=True)
                visible = js("return document.querySelector('#research').innerText")
                result["initiated_jobs"] = [{"id": i,"kind": k,"state": st} for i,k,st,_ in jobs]
                return all(st in visible and stamp in visible for _,_,st,stamp in jobs)

            wait(terminal, 200)
            mark("research job and completed work")
            visit("today")
            assert js("return document.body.innerText.includes('Source health')")
            mark("source health")
            # An explicit diagnostic failure is isolated in this temporary copy.

            with sqlite3.connect(db) as c:
                c.execute(
                    "insert into incident values(datetime('now'),'walkthrough fixture','simulated source timeout')"
                )
                c.commit()
            visit("today", refresh=True)
            assert js(
                "return document.body.innerText.includes('simulated source timeout')"
            )
            mark("source failure fixture")
            visit("opportunities")
            js("document.querySelector('#opportunities .dossier summary').click()")
            assert js(
                "return !!document.querySelector('#opportunities details[open] details.source')"
            )
            mark("opportunity evidence")
            visit("research")
            assert js(
                "return document.querySelector('#research').innerText.includes('rejected')"
            )
            mark("failed experiment")
            visit("portfolio")
            assert js("return document.body.innerText.includes('Orders and positions')")
            mark("paper positions")
            js("document.querySelector('form[action=\"/paper/stop\"] button').click()")
            wait(
                lambda: js(
                    "return document.body.innerText.includes('Paper stop active')"
                )
            )
            app.terminate()
            app.wait(timeout=4)
            start(stack, serve, env)
            wait(lambda: http.open(origin + "/health", timeout=1).read() == b"ok")
            visit("portfolio", refresh=True)
            assert js("return document.body.innerText.includes('Paper stop active')")
            mark("restart retained stop")
            result["status"] = "passed"
    except Exception as exc:
        result.update(status="unverified", blocker=f"{type(exc).__name__}: {exc}")
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    return result["status"] == "passed"


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, default=ROOT / "report/Browser-Walkthrough.json")
    a = p.parse_args()
    sys.exit(0 if verify(a.out) else 1)
