"""Read-only, deterministic Doctor science completeness audit. No treatment actions."""
from pathlib import Path
import json,re,collections
from knowledge_links import KnowledgeLinks,load_json

def audit(conn,root):
    root=Path(root)
    m=load_json(root/'forum_knowledge_base.json')
    n=load_json(root/'normalized_knowledge.json')
    links=KnowledgeLinks(conn,m,n)
    master=links.incidents
    indexed={str(r[0]):json.loads(r[1] or '{}') for r in conn.execute("SELECT source_ref,provenance_json FROM doctor_knowledge_items WHERE source_kind='MASTER_INCIDENT' AND knowledge_type='EXTERNAL_EVIDENCE'")}
    critical=[];historical=[]
    missing=sorted(set(master)-set(indexed))
    orphan=sorted(set(indexed)-set(master))
    if missing:critical.append({"kind":"MASTER_INCIDENT_MISSING_INDEX","ids":missing})
    if orphan:critical.append({"kind":"STALE_INDEX_INCIDENT","ids":orphan})
    badlinks=sorted(i for i in set(master)&set(indexed) if set(links.incident(i))!=set(indexed[i].get("linked_disease_ids") or []))
    if badlinks:critical.append({"kind":"DISEASE_LINK_MISMATCH","ids":badlinks})
    missing_drafts=[d for d in links.protocol_drafts if d not in links.diseases and not conn.execute("SELECT 1 FROM doctor_knowledge_items WHERE item_id=?",("disease-draft:"+d,)).fetchone()]
    if missing_drafts:critical.append({"kind":"EXPERIMENTAL_DISEASE_DRAFT_MISSING","ids":sorted(missing_drafts)})
    if len(m["incidents"])!=len(master):critical.append({"kind":"DUPLICATE_MASTER_IDS"})
    if len(n["diseases"])!=len(links.diseases):critical.append({"kind":"DUPLICATE_DISEASE_IDS"})
    actual_updates=collections.defaultdict(set)
    actual_keys=set()
    for j,k in conn.execute("SELECT wilson_job_id,update_key FROM doctor_wilson_knowledge_updates"):
        actual_updates[j].add(k);actual_keys.add(k)
    indexed_keys={r[0] for r in conn.execute("SELECT source_ref FROM doctor_knowledge_items WHERE source_kind='WILSON_SCIENCE'")}
    if actual_keys-indexed_keys:critical.append({"kind":"WILSON_UPDATE_MISSING_INDEX","ids":sorted(actual_keys-indexed_keys)})
    if sum(len(v) for v in actual_updates.values())!=len(actual_keys):critical.append({"kind":"WILSON_UPDATE_KEY_COLLISION"})
    episodes={(r[0],r[1]) for r in conn.execute("SELECT protocol_id,episode_key FROM doctor_v2_protocol_validation_episodes")}
    cases_reviewed=collections.defaultdict(set);coverage_gaps=[];failed=[];missing_validation=[];done_recoveries={};required=set();done_incidents=set()
    jobs=[]
    for jid,mode,status,b,r,output in conn.execute("SELECT wilson_job_id,mode,status,batch_json,result_json,output_cursor FROM doctor_v2_wilson_jobs"):
        batch=json.loads(b or '{}');res=json.loads(r or '{}')
        if not isinstance(batch,dict) or not isinstance(res,dict):continue
        jobs.append((jid,mode,status,batch,res,output))
        if status=='DONE':
            if batch.get("recovery_of_job_id") is not None:done_recoveries[int(batch["recovery_of_job_id"])]=jid
            for x in res.get("case_reviews") or []:
                if isinstance(x,dict) and x.get("case_id") is not None:cases_reviewed[str(x["case_id"])].add(jid)
            for x in res.get("incident_reviews") or []:
                if isinstance(x,dict) and x.get("master_incident_id"):done_incidents.add(x["master_incident_id"])
    for jid,mode,status,batch,res,output in jobs:
        for v in batch.get("required_validations") or []:
            if not isinstance(v,dict):continue
            ep=(v.get("protocol_id"),v.get("episode_key"));required.add(ep)
            if ep not in episodes:missing_validation.append({"job_id":jid,"job_status":status,"protocol_id":ep[0],"episode_key":ep[1]})
        if status=="DONE":
            wanted={u["update_key"] for u in res.get("library_updates") or [] if isinstance(u,dict) and u.get("update_key")}
            if wanted!=actual_updates[jid]:
                critical.append({"kind":"DONE_LIBRARY_PERSISTENCE_MISMATCH","job_id":jid,"missing":sorted(wanted-actual_updates[jid]),"unexpected":sorted(actual_updates[jid]-wanted)})
            if batch.get("knowledge_loop_contract_version",0)>=3:
                expected={str(x["case_id"]) for x in batch.get("case_reports") or [] if isinstance(x,dict) and x.get("case_id") is not None}
                if batch.get("case_id") is not None:expected.add(str(batch["case_id"]))
                own={str(x.get("case_id")) for x in res.get("case_reviews") or [] if isinstance(x,dict)}
                for cid in sorted(expected-own):
                    coverage_gaps.append({"job_id":jid,"case_id":cid,"reviewed_elsewhere":sorted(cases_reviewed[cid])})
        if status=="FAILED":
            raw=json.dumps(res,ensure_ascii=False)
            ids=sorted(set(re.findall(r'INC-INGEST-[A-Z0-9_-]+',raw)) & set(master))
            failed.append({"job_id":jid,"mode":mode,"existing_incident_ids":ids,"recovery_job_id":done_recoveries.get(jid),
                           "unreviewed_incident_ids":[x for x in ids if x not in done_incidents],
                           "reason":str(res.get("reason") or res.get("error") or res.get("blocker") or res.get("failure_reason") or "")[:300]})
    # Verify DONE candidates and the real publication boundary; zero successes is healthy.
    pids={r[0]:r[1] for r in conn.execute("SELECT protocol_id,state FROM doctor_v2_protocol_candidates")}
    publications={r[0]:r[1] for r in conn.execute("SELECT protocol_id,status FROM doctor_v2_protocol_publication_queue")}
    for jid,mode,status,batch,res,output in jobs:
        if status!="DONE":continue
        for p in res.get("protocol_candidates") or []:
            if isinstance(p,dict) and p.get("protocol_id") and p["protocol_id"] not in pids:
                critical.append({"kind":"DONE_CANDIDATE_MISSING","job_id":jid,"protocol_id":p["protocol_id"]})
    for pid,state in pids.items():
        if state=="VALIDATED_3_3" and pid not in publications:
            critical.append({"kind":"PUBLICATION_REVIEW_MISSING","protocol_id":pid})
    receipts=conn.execute("SELECT r.wilson_job_id,r.receipt_json,j.status FROM doctor_wilson_commit_receipts r JOIN doctor_v2_wilson_jobs j USING(wilson_job_id)").fetchall()
    for jid,raw,status in receipts:
        p=json.loads(raw or '{}')
        if p.get("status")!=status or not p.get("completed") or not p.get("submission_sha256"):critical.append({"kind":"RECEIPT_MISMATCH","job_id":jid})
    uncovered=[x for x in coverage_gaps if not x["reviewed_elsewhere"]]
    orphan_episodes=sorted(episodes-required)
    if orphan_episodes:critical.append({"kind":"UNATTESTED_FIELD_EPISODE","episodes":orphan_episodes})
    for x in missing_validation:
        if x["job_status"]=="DONE":critical.append({"kind":"DONE_FIELD_VALIDATION_MISSING",**x})
    unreviewed_failed=[x for x in failed if not x["recovery_job_id"]]
    from validation_evidence import rows as validation_rows, assess
    from routing_identity import quarantine_ids
    raw_validation=validation_rows(conn)
    holds=quarantine_ids(conn)
    dispositions=collections.Counter(assess(conn,v,holds) for v in raw_validation)
    scientific={"raw_validation_episodes":len(raw_validation),
        "raw_negative_episodes":sum(not v["success"] for v in raw_validation),
        "raw_verified_success_episodes":sum(bool(v["success"] and v["verified"]) for v in raw_validation),
        "eligible_positive_episodes":dispositions["ELIGIBLE_SUCCESS"],
        "eligible_negative_episodes":dispositions["ELIGIBLE_NEGATIVE"],
        "excluded_episodes":len(raw_validation)-dispositions["ELIGIBLE_SUCCESS"]-dispositions["ELIGIBLE_NEGATIVE"],
        "routing_hold_cases":len(holds),"dispositions":dict(dispositions)}

    return {"status":"CRITICAL" if critical else "REVIEW_BACKLOG" if unreviewed_failed or uncovered or missing_validation else "OK",
        "critical":critical,
        "scientific_evidence":scientific,
        "counts":{"master_incidents":len(master),"indexed_incidents":len(indexed),"linked_incidents":sum(bool(links.incident(i)) for i in master),"unclassified_incidents":sum(not links.incident(i) for i in master),
        "disease_drafts":len(links.protocol_drafts.keys()-links.diseases.keys()),"wilson_updates":len(actual_keys),"indexed_wilson_updates":len(indexed_keys),"failed_jobs":len(failed),"recovered_failed_jobs":len(failed)-len(unreviewed_failed),"unrecovered_failed_jobs":len(unreviewed_failed),
        "case_review_gaps_historical":len(coverage_gaps),"case_review_gaps_not_reviewed_elsewhere":len(uncovered),"missing_attested_validation":len(missing_validation),"commit_receipts":len(receipts),"publication_review_waiting":sum(v=="WAITING" for v in publications.values()),"protocol_candidates":len(pids)},
        "historical_failed":failed,"case_review_gaps":coverage_gaps,"missing_validation":missing_validation,
        "note":"No illnesses and zero successful Field validations are NOT an error. Unclassified incidents remain searchable; no automatic diagnosis/treatment."}
