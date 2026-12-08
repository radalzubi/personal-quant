"""Durable bounded local jobs. A process lock owns execution and crash recovery."""

import argparse, fcntl, gzip, hashlib, json, os, shutil, socket, sqlite3, subprocess, sys, tempfile, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .store import ROOT, connect, evidence, unpack, instant, now, canonical, atomic

KINDS = {"refresh": (0, 155), "research": (1, 60), "checkpoint": (2, 90)}


def schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS job(id INTEGER PRIMARY KEY,key TEXT UNIQUE,kind TEXT NOT NULL,state TEXT NOT NULL,created TEXT,started TEXT,finished TEXT,detail TEXT);
    CREATE TABLE IF NOT EXISTS job_receipt(job_id INTEGER REFERENCES job, receipt_id TEXT REFERENCES receipt, PRIMARY KEY(job_id, receipt_id));
    CREATE TABLE IF NOT EXISTS archive_index(day TEXT PRIMARY KEY, receipts INTEGER, newest TEXT, digest TEXT);
    CREATE TABLE IF NOT EXISTS heartbeat(name TEXT PRIMARY KEY,at TEXT NOT NULL);
    """)


def enqueue(db, kind, key):
    if kind not in KINDS:
        raise ValueError("unknown job")
    with atomic(db):
        old = db.execute("SELECT id,state FROM job WHERE key=?", (key,)).fetchone()
        if old and old["state"] in ("interrupted","failed") and key.startswith(("timer/","daily-archive/")):
            key += "/retry"
            old = db.execute("SELECT id,state FROM job WHERE key=?", (key,)).fetchone()
        if old:
            return old["id"]
        if (
            db.execute(
                "SELECT count(*) FROM job WHERE state IN ('queued','running')"
            ).fetchone()[0]
            >= 8
        ):
            raise ValueError("queue full")
        return db.execute(
            "INSERT INTO job(key,kind,state,created) VALUES(?,?,'queued',?) RETURNING id",
            (key, kind, now()),
        ).fetchone()[0]


def cancel(db, job_id):
    return db.execute(
        "UPDATE job SET state='cancelled',finished=? WHERE id=? AND state='queued'",
        (now(), job_id),
    ).rowcount


def profile():
    memory = (
        os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        if "SC_PHYS_PAGES" in os.sysconf_names
        else 0
    )
    large = memory >= 60 * 1024**3
    return {
        "host_bytes": memory,
        "profile": "64 GB" if large else "conservative 24 GB or smaller",
        "batch_workers": 1,
        "threads": 2,
        "research_budget_gib": 8 if large else 2,
        "inference_budget_gib": 24 if large else 5,
        "min_free_gib": 2,
        "paid_calls": 0,
    }


def cadence(db, ts):
    from .eligibility import weather_times

    from .release_watch import near_release
    if near_release(db, instant(ts.isoformat())):
        return 300
    close = []
    for (k, _), r in evidence(db, instant(ts.isoformat())).items():
        if k == "event":
            for m in unpack(r)["event"]["markets"]:
                if m["status"] == "active":
                    close.append(
                        weather_times(m)["conservative_close"]
                        if m["event_ticker"].startswith("KXHIGHNY-")
                        else m["close_time"]
                    )
        if k == "macro_market":
            m = unpack(r)
            m = m.get("market", m)
            if m["status"] == "active":
                close.append(m["close_time"])
    # Poll both sides of a scheduled close, including delayed publication.
    return (
        300
        if any(
            abs((ts - datetime.fromisoformat(x.replace("Z", "+00:00"))).total_seconds())
            <= 5400
            for x in close
        )
        else 3600
    )


def tick(db, ts=None, kind="refresh", interval=None):
    ts = ts or datetime.now(timezone.utc)
    period = interval or cadence(db, ts)
    stamp = instant(ts.isoformat())
    prior = db.execute("SELECT at FROM heartbeat WHERE name='scheduler'").fetchone()
    gap = False
    if prior:
        drift = (
            ts - datetime.fromisoformat(prior[0].replace("Z", "+00:00"))
        ).total_seconds()
        # The launch agent ticks every five minutes even when market polling is hourly.
        gap = drift > 600
        if drift < 0 or gap:
            db.execute(
                "INSERT INTO incident VALUES(?,?,?)",
                (
                    stamp,
                    "scheduler",
                    "wall clock moved back"
                    if drift < 0
                    else f"collection gap {int(drift)} seconds; require fresh REST snapshots",
                ),
            )
    db.execute(
        "INSERT INTO heartbeat VALUES('scheduler',?) ON CONFLICT(name) DO UPDATE SET at=excluded.at",
        (stamp,),
    )
    key = f"timer/{kind}/{period}/{int(ts.timestamp()) // period}"
    if gap and kind == "refresh":
        key += "/after-gap/" + prior[0]
    job = enqueue(db, kind, key)
    if kind == "refresh":
        enqueue(db, "checkpoint", "daily-archive/" + stamp[:10])
    return job


def archive(db, path):
    """Content-addressed, verified daily snapshots plus 15-minute top-of-book samples."""
    from .books import levels

    folder = path.parent / "depth-archive"
    folder.mkdir(exist_ok=True)
    dates = [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT substr(seen,1,10) FROM receipt WHERE kind='book' ORDER BY 1"
        )
    ]
    schema(db)
    result = []
    for day in dates:
        summary = db.execute("SELECT count(*),max(seen) FROM receipt WHERE kind='book' AND substr(seen,1,10)=?",(day,)).fetchone()
        checkpoint = db.execute("SELECT receipts,newest,digest FROM archive_index WHERE day=?",(day,)).fetchone()
        if checkpoint and tuple(summary)==tuple(checkpoint[:2]):
            dest = folder/f"{day}-{checkpoint[2]}.jsonl.gz"
            daily = folder/(dest.name+".summary.json")
            if dest.exists() and daily.exists():
                with gzip.open(dest,"rb") as check:
                    valid = hashlib.file_digest(check,"sha256").hexdigest()==checkpoint[2]
                if valid:
                    result.append({"day":day,"rows":summary[0],"sha256":checkpoint[2],"compressed_bytes":dest.stat().st_size})
                    continue
        rows = db.execute(
            "SELECT r.id,r.name,r.seen,r.hash,b.data FROM receipt r JOIN blob b USING(hash) WHERE r.kind='book' AND substr(r.seen,1,10)=? ORDER BY r.seen,r.id",
            (day,),
        )
        h = hashlib.sha256()
        samples = {}
        n = 0
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
            file = Path(temp.name)
            try:
                with gzip.GzipFile(fileobj=temp, mode="wb", mtime=0) as gz:
                    for r in rows:
                        body = json.loads(r["data"])
                        line = (
                            canonical(
                                dict(
                                    receipt=r["id"],
                                    market=r["name"],
                                    seen=r["seen"],
                                    raw_sha256=r["hash"],
                                    book=body,
                                )
                            )
                            + "\n"
                        ).encode()
                        gz.write(line)
                        h.update(line)
                        n += 1
                        bucket = (
                            int(datetime.fromisoformat(r["seen"]).timestamp()) // 900
                        )
                        yes = levels(body, "yes")
                        bid = levels(body, "yes", False)
                        samples[(r["name"], bucket)] = [
                            r["name"],
                            bucket,
                            r["id"],
                            str(bid[0][0]) if bid else None,
                            str(yes[0][0]) if yes else None,
                        ]
            except BaseException:
                file.unlink(missing_ok=True)
                raise
        key = h.hexdigest()
        dest = folder / f"{day}-{key}.jsonl.gz"
        with gzip.open(file, "rb") as verified:
            if hashlib.file_digest(verified, "sha256").hexdigest() != key:
                file.unlink()
                raise ValueError("archive checksum")
        os.replace(file, dest)
        daily = folder / (dest.name + ".summary.json")
        values = dict(
            day=day,
            sha256=key,
            rows=n,
            compressed_bytes=dest.stat().st_size,
            quarter_hour_samples=list(samples.values()),
        )
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as f:
            json.dump(values, f)
            f.flush()
        os.replace(f.name, daily)
        db.execute("INSERT OR REPLACE INTO archive_index VALUES(?,?,?,?)",(day,*tuple(summary),key))
        # Earlier archives of this day are derived from the same append-only receipt set.
        # Remove redundant derived copies only after the new whole-day file verifies.
        for old in folder.glob(day + "-*.jsonl.gz"):
            if old != dest:
                old.unlink()
                (folder/(old.name+".summary.json")).unlink(missing_ok=True)
        result.append({k: v for k, v in values.items() if k != "quarter_hour_samples"})
    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    return result


def bounded_worker(args, env, seconds, memory_gib):
    """Supervise a single deterministic child. Inference runs separately."""
    deadline = time.monotonic() + seconds
    with tempfile.TemporaryFile() as output, subprocess.Popen(
        [sys.executable,"-m","quant.worker",str(memory_gib),*args[2:]], cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT
    ) as child:
        try:
            while child.poll() is None:
                if time.monotonic() >= deadline:
                    raise ValueError("worker exceeded runtime budget")
                try:
                    child.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        output.seek(max(0,output.tell()-3500))
        return output.read(3500).decode(errors="replace"),child.returncode


def execute(path):
    db = connect(path)
    schema(db)
    try:
        with (path.parent / "worker.lock").open("a") as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            db.execute(
                "UPDATE job SET state='interrupted',finished=?,detail='Previous owner ended before completion; rerun from immutable receipts' WHERE state='running'",
                (now(),),
            )
            row = db.execute(
                "SELECT * FROM job WHERE state='queued' ORDER BY CASE kind WHEN 'refresh' THEN 0 WHEN 'research' THEN 1 ELSE 2 END,id LIMIT 1"
            ).fetchone()
            if not row:
                return
            started = now()
            db.execute(
                "UPDATE job SET state='running',started=? WHERE id=?",
                (started, row["id"]),
            )
            kind = row["kind"]
            state = "completed"
            try:
                env = dict(
                    os.environ,
                    OMP_NUM_THREADS="2",
                    OPENBLAS_NUM_THREADS="2",
                    PYTHONDONTWRITEBYTECODE="1",
                )
                env.pop("PQ_COLLECTION_JOB", None)
                if kind == "refresh":
                    env["PQ_COLLECTION_JOB"] = str(row["id"])
                args = (
                    [sys.executable, "-m", "quant.jobs", "archive", "--db", str(path)]
                    if kind == "checkpoint"
                    else [
                        sys.executable,
                        "-m",
                        "quant",
                        "collect" if kind == "refresh" else "replay",
                        "--db",
                        str(path),
                    ]
                )
                if kind == "refresh" and row["key"].startswith(("manual/books/","UI/refresh/")):
                    args.append("--refresh-books")
                limits = profile()
                if shutil.disk_usage(path.parent).free < limits["min_free_gib"] * 1024**3:
                    raise ValueError("low disk: work deferred")
                detail, returncode = bounded_worker(args, env, KINDS[kind][1], limits["research_budget_gib"])
                if returncode:
                    state = "failed"
                elif (
                    kind == "refresh"
                    and db.execute(
                        "SELECT 1 FROM incident WHERE time>=? AND source!='scheduler'",
                        (started,),
                    ).fetchone()
                ):
                    state = "degraded"
                elif kind == "refresh" and not db.execute("SELECT 1 FROM job_receipt WHERE job_id=?",(row["id"],)).fetchone():
                    state = "deferred"
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                state = "failed"
                detail = str(e)[:350]
            db.execute(
                "UPDATE job SET state=?,finished=?,detail=? WHERE id=?",
                (state, now(), detail, row["id"]),
            )
            return {"id": row["id"], "kind": kind, "state": state}
    finally:
        db.close()


def diagnostics():
    report = {}
    for host in ("external-api.kalshi.com", "www.bls.gov", "data.sec.gov", "api.weather.gov"):
        try:
            socket.getaddrinfo(host, 443)
            report[host] = "DNS resolved"
        except OSError as e:
            report[host] = str(e)
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            report["loopback"] = "bound"
    except OSError as e:
        report["loopback"] = str(e)
    return {"at": now(), "transport": report, "resources": profile()}


def supervise(db, path, cycles=None, replay_interval=None):
    """Run periodic work in a foreground process without a login-domain service."""
    if cycles is not None and cycles < 1:
        raise ValueError("cycles must be positive")
    if replay_interval is not None and not 2 <= replay_interval <= 3600:
        raise ValueError("offline replay interval must be between 2 and 3600 seconds")
    period = replay_interval or 300
    completed = 0
    next_fire = time.monotonic() + (period if replay_interval else 0)
    while cycles is None or completed < cycles:
        time.sleep(max(0, next_fire - time.monotonic()))
        stamp = now()
        kind = "research" if replay_interval else "refresh"
        requested = tick(db, kind=kind, interval=replay_interval)
        result = execute(path)
        print(json.dumps({"fired": stamp, "supervisor_pid": os.getpid(),
                          "requested_job": requested, "worker_result": result}), flush=True)
        completed += 1
        next_fire += period
        if next_fire <= time.monotonic():
            next_fire = time.monotonic() + period


def prove_supervisor():
    with tempfile.TemporaryDirectory(prefix="pq-service-proof-") as folder:
        path = Path(folder)/"proof.sqlite"
        worker = subprocess.run([sys.executable, "-m", "quant.jobs", "supervise",
                                 "--cycles","2","--replay-interval","2","--db",str(path)],
                                cwd=ROOT, capture_output=True, text=True, timeout=145, check=True)
        firings = [json.loads(line) for line in worker.stdout.splitlines()]
        db = connect(path)
        try:
            rows = [dict(r) for r in db.execute("SELECT * FROM job ORDER BY id")]
        finally:
            db.close()
        if len(firings) != 2 or len(rows) != 2 or any(
            firing["requested_job"] != job["id"] or job["state"] != "completed"
            or not job["key"].startswith("timer/research/")
            for firing,job in zip(firings, rows)
        ):
            raise ValueError("scheduled replay did not complete both distinct jobs")
        return {"mode":"Separate foreground supervisor, two-second offline timer",
                "controller_pid":os.getpid(),"firings":firings,"ledger_jobs":rows}


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "action",
        choices=(
            "tick",
            "status",
            "diagnose",
            "archive",
            "worker",
            "research",
            "schedule-proof",
            "supervise",
            "cancel",
        ),
    )
    from .operator_config import settings
    p.add_argument("--db",type=Path,default=settings().database)
    p.add_argument("--id", type=int)
    p.add_argument("--cycles", type=int, help="stop the foreground supervisor after this many ticks")
    p.add_argument("--replay-interval", type=int, help="offline research-only supervisor cadence in seconds")
    a = p.parse_args()
    a.db = a.db.expanduser().resolve()
    if a.action == "schedule-proof":
        print(json.dumps(prove_supervisor(), indent=2))
        return
    if a.action == "diagnose":
        print(json.dumps(diagnostics(), indent=2))
        return
    db = connect(a.db)
    schema(db)
    try:
        if a.action == "status":
            res = [
                dict(r)
                for r in db.execute("SELECT * FROM job ORDER BY id DESC LIMIT 30")
            ]
        elif a.action == "archive":
            res = archive(db, a.db)
        elif a.action == "cancel":
            res = {"cancelled": cancel(db, a.id)}
        elif a.action == "supervise":
            supervise(db, a.db, a.cycles, a.replay_interval)
            return
        else:
            if a.action == "tick":
                tick(db)
            if a.action == "research":
                enqueue(db, "research", "manual/" + now())
            res = execute(a.db)
        print(json.dumps(res, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()
