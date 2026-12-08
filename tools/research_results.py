"""Export each experiment's latest result and input receipts, preserving the matched-book comparison clocks."""
import argparse,json,sqlite3
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
def result(path):
    with sqlite3.connect(path) as db:
        db.row_factory=sqlite3.Row
        latest={}
        paired=[]
        for a in db.execute("select a.*,g.timestamp as generated from attempt a join generated g on a.id=g.attempt_id order by asof desc,a.rowid desc"):
            o=json.loads(a["result"])
            key=(a["program"],o.get("market",o.get("event","")))
            entry={"program":a["program"],"decision_cutoff":a["asof"],"first_generated":a["generated"],"id":a["id"],
                   "inputs":json.loads(a["inputs"]),"config_hash":a["config_hash"],"code_hash":a["code_hash"],"result":o}
            if key not in latest:latest[key]=entry
            if a["program"]=="CPI threshold implication" and a["asof"]=="2026-12-07T20:58:23.203Z" and not any(x["result"]["event"]==o["event"] for x in paired):
                paired.append(entry)
        return {"evidence_cutoff":db.execute("select max(seen) from receipt").fetchone()[0],
                "scope":"Stored evaluation and scanner results. Archived marks and fee scenarios. No real or simulated execution implied.",
                "receipt_count":db.execute("select count(*) from receipt").fetchone()[0],
                "genuine_paper_orders":db.execute("select count(*) from paper_order").fetchone()[0],
                "genuine_paper_matches":db.execute("select count(*) from journal where reason='paper depth match'").fetchone()[0],
                "independent_paper_checks":[dict(r) for r in db.execute("select market,outcome,count(*) as observations from paper_evaluation group by 1,2")],
                "latest":list(latest.values()),"matched_depth_replay":paired}
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--db",type=Path,default=ROOT/"report/personal_quant.sqlite")
    p.add_argument("--out",type=Path,default=ROOT/"report/Research-Results.json")
    a=p.parse_args();a.out.write_text(json.dumps(result(a.db),indent=2)+"\n")
