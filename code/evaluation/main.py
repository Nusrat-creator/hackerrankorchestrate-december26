"""Deterministic structural and evidence evaluator for the campaign agent."""
from __future__ import annotations
import csv, json, math, sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

HEADER = ["case_id","allocations_json","unallocated_budget_usd","decision_metrics_json",
          "creative_recommendations_json","comparisons_json","evidence_refs_json","rationale"]
JSON_FIELDS = ["allocations_json","decision_metrics_json","creative_recommendations_json",
               "comparisons_json","evidence_refs_json"]

def read_csv(path: Path):
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader=csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)

def read_table(path: Path, table: str):
    con=sqlite3.connect("file:"+str(path.resolve())+"?mode=ro",uri=True)
    con.row_factory=sqlite3.Row
    try:
        return [dict(r) for r in con.execute('SELECT * FROM "'+table+'"')]
    finally:
        con.close()

def latest(rows, cutoff, effective=False):
    found=[]
    for r in rows:
        if r.get("reported_on") and str(r["reported_on"])[:10] > cutoff[:10]:
            continue
        if effective and r.get("effective_on") and str(r["effective_on"])[:10] > cutoff[:10]:
            continue
        found.append(r)
    found.sort(key=lambda r:(str(r.get("effective_on") or ""),str(r.get("reported_on") or ""),
                             str(r.get("limit_id") or "")))
    return found[-1] if found else None

def evaluate(request_path: Path, output_path: Path, data_dir: Path, report_dir: Path):
    _, requests=read_csv(request_path)
    header, outputs=read_csv(output_path)
    scopes={r["scope_id"]:r for r in read_table(data_dir/"case_scopes.sqlite","case_scopes")}
    ads={r["ad_id"]:r for r in read_table(data_dir/"ads.sqlite","ads")}
    delivery_rows=read_table(data_dir/"delivery_report.sqlite","delivery_report")
    outcomes=read_table(data_dir/"outcome_reports.sqlite","outcome_reports")
    secondary=read_table(data_dir/"secondary_reports.sqlite","secondary_reports")
    limits=read_table(data_dir/"ad_limits.sqlite","ad_limits")
    tests=read_table(data_dir/"ab_tests.sqlite","ab_tests")
    segments=read_table(data_dir/"video_segment_metrics.sqlite","video_segment_metrics")
    requests_by_id={r["case_id"]:r for r in requests}
    outputs_by_id=defaultdict(list)
    for r in outputs: outputs_by_id[r.get("case_id","")].append(r)
    deliveries={r["delivery_id"]:r for r in delivery_rows}
    metric_refs={r["report_id"] for r in outcomes}|{r["report_id"] for r in secondary}
    metric_refs|={r["limit_id"] for r in limits}
    metric_refs|={r["comparison_id"] for r in tests}
    metric_refs|={r["segment_report_id"] for r in segments}
    valid_refs=set(requests_by_id)|set(scopes)|set(ads)|set(deliveries)|metric_refs
    by_pair=defaultdict(list)
    for r in limits: by_pair[(r["scope_id"],r["ad_id"])].append(r)

    global_errors=[]
    if header != HEADER: global_errors.append("CSV header differs from the required output contract.")
    if len(outputs)!=len(requests): global_errors.append("Output record count differs from scored request count.")
    missing=sorted(set(requests_by_id)-set(outputs_by_id))
    extra=sorted(set(outputs_by_id)-set(requests_by_id))
    duplicates=sorted(k for k,v in outputs_by_id.items() if len(v)>1)
    if missing: global_errors.append("Missing case IDs: "+", ".join(missing[:20]))
    if extra: global_errors.append("Unexpected case IDs: "+", ".join(extra[:20]))
    if duplicates: global_errors.append("Duplicate case IDs: "+", ".join(duplicates[:20]))

    verdicts=[]
    totals={"cases":len(requests),"structural_pass":0,"review_note":0,"failed":0,
            "allocations":0,"allocated_usd":0.0,"unallocated_usd":0.0,"errors":0,"warnings":0}
    for case_id, request in requests_by_id.items():
        errors=[]; warnings=[]
        matched=outputs_by_id.get(case_id,[])
        if len(matched)!=1:
            errors.append("Expected exactly one output row for this case.")
            verdicts.append((case_id,"FAIL",errors,warnings,0,0.0))
            totals["failed"]+=1; totals["errors"]+=len(errors)
            continue
        row=matched[0]; parsed={}
        for field in JSON_FIELDS:
            try:
                parsed[field]=json.loads(row.get(field,""))
                if not isinstance(parsed[field],list): errors.append(field+" must be a JSON array.")
            except (TypeError,json.JSONDecodeError):
                parsed[field]=[]
                errors.append(field+" is not valid JSON.")
        allocations=parsed.get("allocations_json",[])
        metrics=parsed.get("decision_metrics_json",[])
        evidence=parsed.get("evidence_refs_json",[])
        if not isinstance(allocations,list): allocations=[]
        if not isinstance(metrics,list): metrics=[]
        if not isinstance(evidence,list): evidence=[]
        budget=float(request["budget_usd"]); spent=0.0; seen=set()
        for i,a in enumerate(allocations):
            if not isinstance(a,dict):
                errors.append("Allocation "+str(i)+" must be an object."); continue
            if set(a)!={"ad_variant_id","scope","allocation_usd"}:
                errors.append("Allocation "+str(i)+" must contain only ad_variant_id, scope, allocation_usd.")
            ad_id=a.get("ad_variant_id")
            scope_id=(a.get("scope") or {}).get("scope_id") if isinstance(a.get("scope"),dict) else None
            try: amount=float(a.get("allocation_usd"))
            except (TypeError,ValueError): amount=0.0; errors.append("Allocation amount is not numeric.")
            spent+=amount; totals["allocations"]+=1
            key=(scope_id,ad_id)
            if key in seen: errors.append("Duplicate scope/ad allocation: "+str(key))
            seen.add(key)
            scope=scopes.get(scope_id); ad=ads.get(ad_id)
            if scope is None: errors.append("Unknown scope "+str(scope_id)); continue
            if scope.get("case_id")!=case_id: errors.append("Scope belongs to another request: "+str(scope_id))
            if not scope.get("eligible"): errors.append("Ineligible scope allocated: "+str(scope_id))
            if ad is None or ad.get("campaign_id")!=request["campaign_id"] or ad.get("ad_source")!="campaign":
                errors.append("Unknown, peer, or wrong-campaign ad: "+str(ad_id))
            if amount<=0: errors.append("Allocation amount must be positive.")
            if scope.get("max_spend_usd") is not None and amount>float(scope["max_spend_usd"])+0.011:
                errors.append("Scope cap exceeded: "+str(scope_id))
            applicable=latest(by_pair.get((scope_id,ad_id),[]),request["as_of"],True)
            if applicable and applicable.get("max_spend_usd") is not None and amount>float(applicable["max_spend_usd"])+0.011:
                errors.append("Ad-specific cap exceeded: "+str(ad_id)+" / "+str(scope_id))
            metric=next((m for m in metrics if isinstance(m,dict) and m.get("ad_variant_id")==ad_id
                         and isinstance(m.get("scope"),dict) and m["scope"].get("scope_id")==scope_id),None)
            if metric is None:
                errors.append("Missing decision metrics for allocated ad/scope.")
            else:
                primary=metric.get("primary") or {}; sec=metric.get("secondary") or {}
                if primary.get("status")!="confirmed": errors.append("Allocated primary outcome is not confirmed.")
                if sec.get("status")!="confirmed" or sec.get("meets_limit") is not True:
                    errors.append("Allocated secondary metric is not confirmed as passing.")
        try: unallocated=float(row.get("unallocated_budget_usd",""))
        except (TypeError,ValueError): unallocated=float("nan"); errors.append("Unallocated budget is not numeric.")
        if not math.isnan(unallocated) and abs(spent+unallocated-budget)>0.011:
            errors.append("Allocations and unallocated budget do not reconcile to request budget.")
        if not math.isnan(unallocated) and unallocated < -0.011: errors.append("Unallocated budget is negative.")
        for e in evidence:
            if not isinstance(e,dict) or not e.get("source_id"):
                errors.append("Evidence reference lacks a source_id."); continue
            if str(e["source_id"]) not in valid_refs:
                errors.append("Unknown evidence source: "+str(e["source_id"]))
        if not row.get("rationale"): errors.append("Rationale is empty.")
        if not allocations: warnings.append("No rollout allocation; inspect rationale and cutoff evidence.")
        status="FAIL" if errors else ("PASS — REVIEW NOTE" if warnings else "STRUCTURAL PASS")
        verdicts.append((case_id,status,errors,warnings,len(allocations),spent))
        totals["allocated_usd"]+=spent
        if not math.isnan(unallocated): totals["unallocated_usd"]+=unallocated
        totals["errors"]+=len(errors); totals["warnings"]+=len(warnings)
        if errors: totals["failed"]+=1
        elif warnings: totals["review_note"]+=1
        else: totals["structural_pass"]+=1

    report_dir.mkdir(parents=True,exist_ok=True)
    lines=["# Full-run evaluation","","**Scope:** deterministic schema, case coverage, JSON, budget, scope eligibility, ad/campaign, spending cap, evidence reference, and reported-metric consistency checks.",
           "", "This evaluator checks programmatic invariants. It does not independently prove strategic optimality, creative suitability, attribution validity, causal conclusions, or statistical power.","","## Summary","","| Check | Result |","|---|---:|"]
    labels=[("cases","Scored cases"),("structural_pass","Structural passes"),("review_note","Passes with review note"),("failed","Failed cases"),("allocations","Allocation records"),("allocated_usd","Allocated USD"),("unallocated_usd","Unallocated USD"),("errors","Errors"),("warnings","Review notes")]
    for key,label in labels: lines.append("| "+label+" | "+str(totals[key])+" |")
    if global_errors:
        lines+=["","## Run-level errors"]+["- "+e for e in global_errors]
    lines+=["","## Per-case verdicts","","| Case | Verdict | Placements | Allocated USD | Notes |","|---|---|---:|---:|---|"]
    for case_id,status,errors,warnings,count,amount in verdicts:
        note="; ".join(errors+warnings) if errors or warnings else "All deterministic checks passed."
        lines.append("| "+case_id+" | "+status+" | "+str(count)+" | "+format(amount,".2f")+" | "+note.replace("|","/").replace("\n"," ")+" |")
    lines+=["","## Interpretation","","A structural pass verifies the listed deterministic invariants only. Human review is still required for decision logic, request-specific instructions, creative interpretation, completed A/B analysis, and test feasibility."]
    (report_dir/"evaluation.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    (report_dir/"evaluation_results.json").write_text(json.dumps({"summary":totals,"global_errors":global_errors,
       "verdicts":[{"case_id":c,"status":s,"errors":e,"warnings":w} for c,s,e,w,_,_ in verdicts]},indent=2)+"\n",encoding="utf-8")
    (report_dir/"usage_report.md").write_text(
       "# Agent usage and cost report\n\n"
       "The submitted implementation is deterministic Python and makes no model-provider or LLM API calls.\n\n"
       "| Metric | Full run | Per request |\n|---|---:|---:|\n"
       "| Model calls | 0 | 0 |\n| Input tokens | 0 | 0 |\n| Output tokens | 0 | 0 |\n"
       "| Total tokens | 0 | 0 |\n| Estimated model/API cost | USD 0.00 | USD 0.00 |\n\n"
       "The totals are zero because the agent uses local Python and the provided dataset only. "
       "Local compute/storage cost and human development time are excluded.\n",encoding="utf-8")
    if global_errors: raise ValueError("Run-level CSV checks failed: "+" ".join(global_errors))
    return totals
