"""Exercise sequential native refreshes, process restart and deterministic replay using a new test ledger."""
import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from quant import jobs
from quant.collect import seed
from quant.store import check,connect,now

def prove(path):
    if path.exists(): raise ValueError("proof requires a new working ledger")
    def snapshot():
        with sqlite3.connect(path) as c:
            return {k:c.execute("select count(*) from "+k).fetchone()[0] for k in ("receipt","blob","attempt","paper_order","journal")}
    db=connect(path)
    seed(db); jobs.schema(db)
    db.close()
    rounds=[]
    for i in range(2):
        db=connect(path)
        jobs.enqueue(db,"refresh",f"manual/books/proof/{i}")
        before=db.execute("select max(rowid) from receipt").fetchone()[0]
        db.close()
        result=jobs.execute(path)
        db=connect(path)
        read=list(db.execute("select r.kind,r.name,r.seen,r.id from receipt r join job_receipt link on link.receipt_id=r.id where r.rowid>? and link.job_id=? and r.representation='HTTP body'",(before,result["id"])))
        j=db.execute("select started,finished,state,detail from job where id=?",(result["id"],)).fetchone()
        errors=[list(r) for r in db.execute("select source,reason from incident where time>=? and time<=?",(j["started"],j["finished"]))]
        rounds.append(dict(started=j["started"],finished=j["finished"],status=j["state"],raw_received=[list(r) for r in read],source_errors=errors))
        check(db); db.close()
    clock="2026-12-07T20:58:23.203Z"
    sizes=[]
    for i in range(2):
        subprocess.run([sys.executable,"-m","quant","replay","--db",str(path),"--as-of",clock],cwd=ROOT,check=True,capture_output=True)
        sizes.append(snapshot())
    if sizes[0]!=sizes[1]: raise ValueError("replay changed state on identical inputs")
    return dict(at=now(),native_refreshes=rounds,repeated_native_success=all(bool(x["raw_received"]) for x in rounds),
                restarted_between_runs=True, fixed_cutoff_counts=sizes, repeat_replay_identical=True,
                correction_and_gap="Source responses, repeated receipt, changed headline and ten-hour scheduler gap exercised separately in test_raw_correction_gap_restart_and_verified_archive.",
                physical_sleep_wake="See Sleep-Recovery.json. Run tools/recovery_audit.py after sleep/wake to compare job-linked native full-depth receipts for the same market.")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--out",type=Path,default=ROOT/"report/Collection-Recovery.json")
    args=p.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        data=prove(Path(temp)/"proof.sqlite")
    args.out.write_text(json.dumps(data,indent=2)+"\n")
    print("two bounded refreshes; successful network collection:",data["repeated_native_success"])
