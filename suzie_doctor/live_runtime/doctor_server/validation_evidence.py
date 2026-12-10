"""Separate immutable reported validation facts from clinical admissibility.

No inferred treatment from an unverified observation, model report or quarantine.
"""
import json, sqlite3
from collections import Counter
from routing_identity import quarantine_ids, linked_case_ids, validate_case_route

def obj(raw):
    try:
        v=json.loads(raw or "{}") if isinstance(raw,str) or raw is None else raw
        return v if isinstance(v,dict) else {}
    except (ValueError,TypeError):return {}

def assess(db,row,held=None):
    try:return _assess(db,row,held)
    except (ValueError,TypeError,KeyError,IndexError,sqlite3.Error):return "MALFORMED_OR_INCOMPLETE_EVIDENCE"

def _assess(db,row,held=None):
    r=dict(row)
    held=quarantine_ids(db) if held is None else held
    ids=linked_case_ids(r.get("field_case_id"))
    if ids & held:return "ROUTING_QUARANTINE"
    if len(ids)!=1:return "UNBOUND_CASE"
    cid=next(iter(ids))
    try:
        case=db.execute("SELECT client_id,source_key,problem_json,result_json,state,outcome FROM doctor_cases WHERE case_id=?",(cid,)).fetchone()
    except sqlite3.OperationalError:return "MISSING_CASE_LEDGER"
    if not case:return "MISSING_CASE"
    client,source,praw,raw_result,state,outcome=case
    if client!=r.get("patient_id") or r.get("episode_key")!=f"field:{cid}":return "IDENTITY_MISMATCH"
    try:
        if not validate_case_route(db,cid):return "ROUTING_QUARANTINE"
    except (ValueError,TypeError,KeyError,sqlite3.Error):return "ROUTING_UNPROVEN"
    p=obj(praw);report=obj(obj(raw_result).get("experimental_validation"));e=obj(r.get("evidence_json"))
    if state not in ("RESOLVED","HUMAN_REQUIRED","FAILED") or not outcome:return "CASE_NOT_TERMINAL"
    if p.get("house_directive")!="VALIDATE_FIRST" or p.get("experimental_protocol_id")!=r["protocol_id"]:return "PROTOCOL_BINDING_UNPROVEN"
    if report.get("protocol_id")!=r["protocol_id"] or report.get("episode_key")!=r["episode_key"] or report.get("patient_id")!=client or str(report.get("field_case_id"))!=str(cid):return "REPORT_BINDING_UNPROVEN"
    if report.get("success") is not bool(r["success"]) or report.get("verified") is not bool(r["verified"]):return "REPORT_FLAG_MISMATCH"
    if report.get("attempted") is not True:return "OBSERVATION_ONLY"
    if not all(report.get(k) is True for k in ("independent_diagnosis_performed","disease_confirmed","applicable")) or report.get("risk_decision")!="PROCEED":return "PRECONDITION_UNPROVEN"
    ce=obj(report.get("evidence"))
    cmdid=e.get("signed_command_id")
    if not isinstance(cmdid,str) or not cmdid or ce.get("signed_command_id")!=cmdid:return "UNATTESTED_ATTEMPT"
    try:
        cmd=db.execute("SELECT client_id,case_id,tool_name,status,arguments_json,trusted_context_json,result_json FROM doctor_client_commands WHERE command_id=?",(cmdid,)).fetchone()
    except sqlite3.Error:return "MISSING_COMMAND_LEDGER"
    if not cmd:return "UNATTESTED_ATTEMPT"
    cclient,ccase,tool,status,ar,ct,rr=cmd
    a=obj(ar);ctx=obj(ct);ev=obj(a.get("evidence"))
    if not (cclient==client and ccase==cid and tool=="doctor.diagnose" and status=="COMPLETED" and a.get("execute") is True and ev.get("field_case_id")==cid and ev.get("experimental_protocol_id")==r["protocol_id"] and ev.get("routing_intent")=="FIELD_EXPERIMENTAL_VALIDATION" and ctx.get("source")=="doctor_ai" and ctx.get("case_id")==cid):
        return "COMMAND_BINDING_UNPROVEN"
    matches=[x for x in (obj(rr).get("execution_results") or []) if isinstance(x,dict) and x.get("protocol_id")==r["protocol_id"]]
    if len(matches)!=1:return "EXECUTION_UNPROVEN"
    x=matches[0]
    if x.get("simulated") is not False or x.get("execution_actor")!="field_suzie" or not x.get("protocol_run_id"):return "EXECUTION_UNPROVEN"
    if x.get("verify_performed") is not True:return "EXECUTION_OR_PRECONDITION_BLOCKED"
    if not r["verified"] or type(x.get("verify_passed")) is not bool or not isinstance(x.get("verify"),list) or not x["verify"]:return "VERIFICATION_UNPROVEN"
    steps=x.get("treatment")
    if not isinstance(steps,list) or not steps or not all(isinstance(s,dict) and s.get("ok") is True for s in steps):return "TREATMENT_NOT_COMPLETED"
    # The recorded canonical report and actual execution must agree.
    if r["success"] and report.get("treatment_result")=="SUCCESS" and report.get("verify_result")=="PASS" and x.get("result")=="SUCCESS" and x["verify_passed"] is True:return "ELIGIBLE_SUCCESS"
    if not r["success"] and report.get("treatment_result")=="FAILED" and report.get("verify_result")=="FAIL" and x.get("result")=="FAILED" and x["verify_passed"] is False:return "ELIGIBLE_NEGATIVE"
    return "VERIFICATION_FLAG_MISMATCH"

def rows(db,protocol_id=None):
    sql="SELECT * FROM doctor_v2_protocol_validation_episodes"
    cursor=db.execute(sql+(" WHERE protocol_id=?" if protocol_id is not None else ""), (str(protocol_id),) if protocol_id is not None else ())
    names=[x[0] for x in cursor.description]
    return [dict(zip(names,r)) for r in cursor]

def statistics(db,protocol_id):
    held=quarantine_ids(db);data=rows(db,protocol_id);counts=Counter();successes=set()
    for r in data:
        kind=assess(db,r,held);counts[kind]+=1
        if kind=="ELIGIBLE_SUCCESS":
            # No anonymous episode fallback: independently enrolled patients only.
            successes.add(r["patient_id"])
    n=len(successes)
    return {"verified_successes":n,"negative_episodes":counts["ELIGIBLE_NEGATIVE"],
            "eligible_negative_episodes":counts["ELIGIBLE_NEGATIVE"],
            "raw_negative_episodes":sum(not r["success"] for r in data),
            "raw_verified_success_episodes":sum(bool(r["success"] and r["verified"]) for r in data),
            "quarantined_negative_episodes":sum(not r["success"] and bool(linked_case_ids(r.get("field_case_id")) & held) for r in data),
            "excluded_episodes":len(data)-counts["ELIGIBLE_SUCCESS"]-counts["ELIGIBLE_NEGATIVE"],
            "evidence_dispositions":dict(counts),"validation_stage":f"{min(n,3)}/3"}

def evidence_case_links(value):
    # Only structured case-reference fields, not arbitrary integers in measurements.
    if isinstance(value,dict):
        refs=set()
        for k,v in value.items():
            if k in ("case_id","field_case_id","case_ref","case_ids","supporting_cases","internal_case_ids","source_case_ids","origin_case_id","related_case_ids"):
                refs |= linked_case_ids(v)
            elif isinstance(v,(dict,list)):refs |= evidence_case_links(v)
        return refs
    if isinstance(value,list):return {i for v in value for i in evidence_case_links(v)}
    return set()

def library_disposition(db,item,episode_map,held):
    """Keep raw library rows; filter the scientific search projection."""
    from routing_identity import linked_case_ids
    refs=set()
    for field in ("supporting_cases_json","provenance_json","payload_json"):
        try:
            value=json.loads(item.get(field) or "null")
            refs |= linked_case_ids(value) if field=="supporting_cases_json" else evidence_case_links(value)
        except (TypeError,ValueError):return "MALFORMED_PROVENANCE"
    kind=item.get("source_kind");ref=item.get("source_ref")
    if kind=="FIELD_CASE":refs |= linked_case_ids(ref)
    if refs & held:return "ROUTING_QUARANTINE"
    if kind=="VALIDATION_EPISODE":
        return episode_map.get(str(ref),"MISSING_VALIDATION")
    # Internal science claiming failed treatment must not inherit a
    # non-admissible validation's conclusion by referencing the same CASE.
    if kind=="WILSON_SCIENCE" and item.get("knowledge_type")=="NEGATIVE_EVIDENCE":
        prov=obj(item.get("provenance_json"));payload=obj(item.get("payload_json"))
        if str(prov.get("source_scope") or "").upper()=="INTERNAL":
            # Independent operational warnings remain available, but are never
            # passed off as measured failures of a treatment. Claims explicitly
            # based on unverified experimental validation remain in review.
            if refs and str(prov.get("claim_class") or payload.get("claim_class") or "").upper()=="NEGATIVE_RESULT":
                for cid in refs:
                    for (vid,) in db.execute("SELECT validation_id FROM doctor_v2_protocol_validation_episodes WHERE field_case_id=?",(str(cid),)):
                        if episode_map.get(str(vid))!="ELIGIBLE_NEGATIVE":
                            return "INTERNAL_NEGATIVE_REVIEW"
            return "OPERATIONAL_REFERENCE"
    if kind=="FIELD_CASE" and item.get("knowledge_type")=="NEGATIVE_EVIDENCE":
        return "OPERATIONAL_REFERENCE"
    return "REFERENCE"

def assess_report(db,report):
    if not isinstance(report,dict):return {"disposition":"MISSING_REPORT","treatment_efficacy_credit":False}
    r={**report,"evidence_json":report.get("evidence")}
    disposition=assess(db,r)
    return {"protocol_id":r.get("protocol_id"),"episode_key":r.get("episode_key"),
            "field_case_id":r.get("field_case_id"),"reported_success":r.get("success"),"reported_verified":r.get("verified"),
            "disposition":disposition,"treatment_efficacy_credit":disposition in {"ELIGIBLE_SUCCESS","ELIGIBLE_NEGATIVE"}}
