"""Verify the operator-supplied research archive and replay its dated depth calculations."""
from collections import Counter, defaultdict
from decimal import Decimal as D, ROUND_HALF_UP
from pathlib import Path
import csv, io, json, zipfile, argparse
from .store import ROOT, digest, record, unpack

DIR=ROOT/"spec/supplemental"
ZIP="Personal_Quant_Research_Package.zip"

def inspect_package():
    path=DIR/ZIP
    with zipfile.ZipFile(path) as z:
        if z.testzip() is not None: raise ValueError("archive CRC failure")
        members={}
        for name in z.namelist():
            resolved=(DIR/name) if (DIR/name).is_file() else ROOT/"spec"/name
            if Path(name).name!=name or z.read(name)!=resolved.read_bytes():
                raise ValueError("mismatched archive member "+name)
            members[name]=digest(z.read(name))
    def csvrows(name):
        with (DIR/name).open(encoding="utf-8-sig",newline="") as f:return list(csv.DictReader(f))
    series=csvrows("Settlement_Catalog_Screen.csv")
    groups=csvrows("Settlement_Contract_URL_Groups.csv")
    screen=json.loads((DIR/"Settlement_Catalog_Screen_Manifest.json").read_text())
    m=json.loads((DIR/"Settlement_Evidence_Manifest.json").read_text())
    by_url=defaultdict(set)
    for r in series: by_url[r["contract_terms_url"]].add(r["series_ticker"])
    for g in groups:
        if set(g["series_tickers"].split("|"))!=by_url[g["contract_terms_url"]]:
            raise ValueError("URL membership disagreement")
    numbers={
        "metadata_series":len(series),"unique_tickers":len({r["series_ticker"] for r in series}),
        "distinct_terms_urls":len(by_url),"distinct_certifications":len({r["certification_url"] for r in series if r["certification_url"]}),
        "open_series_in_screen":sum(int(r["open_events_observed"])>0 for r in series),
        "filename_candidates":sum(bool(r["filename_candidate_families"]) for r in series),
        "open_filename_candidates":sum(bool(r["filename_candidate_families"]) and int(r["open_events_observed"])>0 for r in series),
        "observed_event_sum":sum(int(r["open_events_observed"]) for r in series),
    }
    for field,key in (("metadata_series","series_metadata_count"),("distinct_certifications","unique_certification_urls"),("distinct_terms_urls","unique_contract_terms_urls"),("open_series_in_screen","unique_series_with_open_events_observed"),("filename_candidates","filename_candidate_count"),("observed_event_sum","unique_events_observed")):
        if numbers[field]!=screen[key]: raise ValueError("catalog count mismatch "+field)
    if len(groups)!=len(by_url) or numbers["unique_tickers"]!=len(series):raise ValueError("catalog duplicates")
    if screen["pages"][-1].get("page")!=len(screen["pages"]) or not screen["pagination_exhausted"]:raise ValueError("incomplete page receipts")
    local_hashes={digest(p.read_bytes()):p.name for p in (ROOT/"evidence/documents").glob("*.pdf")}
    return dict(archive_sha256=digest(path.read_bytes()),member_sha256=members,counts=numbers,
                page_receipts=len(screen["pages"]),screen_from=screen["started_at_utc"],screen_to=screen["completed_at_utc"],
                selected_market_count=m["selected_nonsports_inventory"]["sum_markets_count"],
                referenced_capture_hashes=len(m["captured_record_hashes"]),
                referenced_file_presence={v["capture_name"]:v["sha256"] in members.values() or v["sha256"] in local_hashes for v in m["captured_record_hashes"]},
                governing_pdf_hash_matches={v["source"]:local_hashes.get(v["sha256"]) for v in m["nonsports_document_receipts"]},
                scope="Restored source package and verified CSV group memberships. Original raw series and open-event gzip named in the research manifests were not bundled. Reported pagination counts come from the included receipts.")

def economics(manifest):
    receipts={(r["market_id"],r["side"]):r for r in manifest["polymarket_book_receipts"] if r["kind"]=="book"}
    meta={int(r["data"]["id"]):r["data"] for r in manifest["polymarket_fee_metadata"]}
    rows=[]
    cases=[(7456826,"Wilder"),(1553195,"Yes"),(1553195,"No")]
    for expected,key in zip(manifest["calculation_receipts"],cases,strict=True):
        b=receipts[key]; book=b["book"]; m=meta[key[0]]
        tokens=dict(zip(json.loads(m["outcomes"]),json.loads(m["clobTokenIds"]),strict=True))
        if tokens[key[1]]!=book["asset_id"] or m["conditionId"]!=book["market"]:raise ValueError("unmatched token")
        rate=D(expected["rate"]); qty=D(expected["shares"]); left=qty; cost=D(0); fees=D(0)
        for level in sorted(book["best_5_asks"],key=lambda x:D(x["price"])):
            p=D(level["price"]); n=min(left,D(level["size"])); left-=n
            cost+=n*p; fees+=(n*rate*p*(1-p)).quantize(D(".00001"),rounding=ROUND_HALF_UP)
            if not left:break
        if left or cost+fees!=D(expected["entry_including_that_fee"]):raise ValueError("dated depth calculation mismatch")
        rows.append(dict(instrument=expected["name"],condition=book["market"],token=book["asset_id"],receipt_time=b["retrieved_at"],
                         book_reported_time_ms=book["timestamp"],quantity=str(qty),gross_usdc=str(cost),taker_fee_scenario_usdc=str(fees),
                         break_even_unit_payout=str((cost+fees)/qty),conditional_split_net_usdc=str(qty/2-cost-fees) if key[0]==7456826 else None))
    return rows

def study(db,clock,rows):
    r=rows.get(("supplement_manifest","Settlement_Evidence_Manifest"))
    archive=rows.get(("supplement_archive",ZIP))
    if not r or not archive:return
    out=dict(state="reproduced archived scenarios",observations=economics(unpack(r)),
             reasons=["Three dated taker scenarios linked to named token and condition IDs. Venue fee schedule assumptions and displayed depth are historical. No observed fill, current entitlement or estimated probability of a cancellation."])
    record(db,"Supplemental settlement replay",clock,[r,archive],{"unit":"USDC","rounding":"half up at each displayed level, 5 decimals"},out)
    return out

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--out",type=Path,default=ROOT/"report/Supplement-Verification.json")
    args=p.parse_args();data=inspect_package();args.out.write_text(json.dumps(data,indent=2)+"\n");print(data["counts"])
