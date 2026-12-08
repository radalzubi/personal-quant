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
    cfg = configuration()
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
    if path.exists() and plistlib.loads(path.read_bytes()) != cfg:
        raise ValueError(
            "another installation owns this label; inspect existing service first"
        )
    if launch("print", domain).returncode == 0:
        return 0
    if not path.exists():
        with path.open("xb") as f:
            plistlib.dump(cfg, f)
    r = launch("bootstrap", uid, str(path))
    print(r.stdout or r.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
