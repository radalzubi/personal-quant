"""Install or verify the Personal Quant user-level service on an operator's Mac."""

import argparse, json, os, plistlib, subprocess, sys, tempfile, time, uuid
from pathlib import Path
from .schedule import configuration
from .store import ROOT


def launch(*args):
    return subprocess.run(
        ["/bin/launchctl", *args], capture_output=True, text=True, timeout=12
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["install", "status", "remove", "prove"])
    a = p.parse_args()
    uid = "gui/" + str(os.getuid())
    from .operator_config import settings, persist
    operator = settings()
    cfg = configuration(operator)
    label = cfg["Label"]
    domain = uid + "/" + label
    if a.action == "prove":
        with tempfile.TemporaryDirectory(prefix="pq-timer-") as temp:
            root = Path(temp)
            db = root / "replay.sqlite"
            proof = label + ".proof." + uuid.uuid4().hex
            cfg.update(
                Label=proof,
                ProgramArguments=[
                    sys.executable,
                    "-m",
                    "quant.jobs",
                    "research",
                    "--db",
                    str(db),
                ],
                StartInterval=3,
                RunAtLoad=False,
                ThrottleInterval=1,
            )
            plist = root / "proof.plist"
            plist.write_bytes(plistlib.dumps(cfg))
            boot = launch("bootstrap", uid, str(plist))
            report = {
                "job": proof,
                "bootstrap_exit": boot.returncode,
                "message": boot.stderr.strip(),
                "completed_replays": 0,
            }
            if not boot.returncode:
                try:
                    import sqlite3

                    deadline = time.monotonic() + 25
                    while time.monotonic() < deadline:
                        if db.exists():
                            with sqlite3.connect(db) as c:
                                if c.execute(
                                    "select 1 from sqlite_master where name='job'"
                                ).fetchone():
                                    report["completed_replays"] = c.execute(
                                        "select count(*) from job where state='completed'"
                                    ).fetchone()[0]
                            if report["completed_replays"] >= 2:
                                break
                        time.sleep(0.5)
                finally:
                    report["cleanup_exit"] = launch(
                        "bootout", uid + "/" + proof
                    ).returncode
            print(json.dumps(report, indent=2))
            return 0 if report["completed_replays"] >= 2 else 1
    path = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    if a.action == "status":
        state = launch("print", domain)
        print(state.stdout or state.stderr)
        return state.returncode
    if a.action == "remove":
        if not path.is_file():
            return 0
        existing = plistlib.loads(path.read_bytes())
        if existing.get("Label") != label or existing.get("WorkingDirectory") != str(
            ROOT
        ):
            raise ValueError("service ownership mismatch")
        result = launch("bootout", domain)
        if result.returncode and launch("print", domain).returncode == 0:
            raise RuntimeError(result.stderr)
        path.unlink()
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = plistlib.loads(path.read_bytes()) if path.exists() else None
    if previous and (previous.get("Label") != label or previous.get("WorkingDirectory") != str(ROOT)):
        raise ValueError("another installation owns this service")
    running = launch("print", domain).returncode == 0
    if previous != cfg:
        if running:
            stopped = launch("bootout",domain)
            if stopped.returncode:
                raise RuntimeError(stopped.stderr)
            running = False
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            plistlib.dump(cfg,out)
            replacement = Path(out.name)
        os.replace(replacement,path)
    persist(operator)
    if running:
        return 0
    r = launch("bootstrap", uid, str(path))
    print(r.stdout or r.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
