"""Fail-closed review of terminal Wake assignments; no clinical result or replay."""
import json
from datetime import datetime, timezone
from wake_recovery import read_only

def expired_readonly_case(source,ledger,case,now=None):
    now=now or datetime.now(timezone.utc)
    c=dict(case)
    try:
        cid=c["case_id"];dialog=c["dialog_id"];sid=c["doctor_session_id"]
        if c["state"] not in ("CLAIMED","VERIFYING") or not dialog.startswith("wake:") or not sid:return False
        if datetime.fromisoformat(c["lease_expires"])>now:return False
        session=source.execute("SELECT status,current_case_id,dialog_id,dispatch_job_id FROM doctor_sessions WHERE session_id=?",(sid,)).fetchone()
        if not session or tuple(session)!=("BUSY",cid,dialog,dialog[5:]):return False
        # Exact manifest and no concurrent ownership. WAITING/TIMEOUT are
        # retained for the existing timeout reconciliation path.
        rows=ledger.execute("""SELECT d.request_key,d.state,a.deadline FROM delivery d
            JOIN assigned a USING(request_key) WHERE d.call_id=? AND a.job_id=?
            AND a.role IN ('field','red') AND d.role=a.role""",(dialog[5:],cid)).fetchall()
        if len(rows)!=1:return False
        key,state,deadline=rows[0]
        if state not in ("WAITING","FAILED","COMPLETED","TIMEOUT","CANCELLED") or not 0<deadline<=now.timestamp():return False
        if ledger.execute("""SELECT 1 FROM assigned a JOIN delivery d USING(request_key)
            WHERE a.role IN ('field','red') AND a.job_id=? AND a.request_key<>?
            AND d.state NOT IN ('FAILED','COMPLETED','CANCELLED') LIMIT 1""",(cid,key)).fetchone():return False
        commands=source.execute("SELECT tool_name,status,execution_state,arguments_json,client_id FROM doctor_client_commands WHERE case_id=?",(cid,)).fetchall()
        return all(status in ("COMPLETED","FAILED","CANCELLED") and execution in (None,"REQUESTED")
                   and client==c["client_id"] and read_only(tool,args,cid)
                   for tool,status,execution,args,client in commands)
    except (KeyError,TypeError,ValueError,AttributeError):return False

def house_terminal_proof(source,ledger,key,now=None):
    """Return exact proof only for a fully committed failed House delivery."""
    now=now or datetime.now(timezone.utc)
    d=ledger.execute("SELECT role,state,call_id FROM delivery WHERE request_key=?",(key,)).fetchone()
    if not d or d[0]!="house" or d[1]!="FAILED" or not d[2]:return None
    rows=ledger.execute("SELECT role,job_id,deadline FROM assigned WHERE request_key=? ORDER BY job_id",(key,)).fetchall()
    if not rows or any(r[0]!="house" or not 0<r[2]<=now.timestamp() for r in rows):return None
    if source.execute("SELECT 1 FROM doctor_v2_role_slots WHERE role='HOUSE' AND state='BUSY'").fetchone():return None
    if source.execute("SELECT 1 FROM doctor_v2_web_dialogs WHERE role='HOUSE' AND state='OPEN'").fetchone():return None
    proof=[]
    for _,jid,_ in rows:
        if ledger.execute("""SELECT 1 FROM assigned a JOIN delivery d USING(request_key)
            WHERE a.role='house' AND a.job_id=? AND a.request_key<>?
            AND d.state NOT IN ('FAILED','COMPLETED','CANCELLED')""",(jid,key)).fetchone():return None
        j=source.execute("SELECT status,patient_id,card_version,completed_at FROM doctor_v2_house_jobs WHERE house_job_id=?",(jid,)).fetchone()
        ds=source.execute("SELECT decision_id,patient_id,card_version,decision FROM doctor_v2_house_decisions WHERE house_job_id=?",(jid,)).fetchall()
        if not j or j[0]!="DONE" or not j[3] or len(ds)!=1 or tuple(ds[0][1:3])!=tuple(j[1:3]):return None
        did,patient,_,decision=ds[0]
        if decision=="DISPATCH_SUZIE":
            qs=source.execute("SELECT patient_id,legacy_case_id FROM doctor_v2_field_queue WHERE source_house_decision_id=?",(did,)).fetchall()
            if len(qs)!=1 or qs[0][0]!=patient or qs[0][1] is None:return None
            from routing_identity import validate_case_route
            if not validate_case_route(source,qs[0][1]):return None
        proof.append({"house_job_id":jid,"decision_id":did})
    return {"kind":"EXACT_TERMINAL_HOUSE_CANONICAL_COMMIT","call_id":d[2],"decisions":proof,"replay":False}

def review_last_house(source,ledger,now=None):
    now=now or datetime.now(timezone.utc)
    r=ledger.execute("SELECT request_key,state FROM delivery WHERE role='house' ORDER BY created DESC LIMIT 1").fetchone()
    if not r or r[1]!="FAILED" or ledger.execute("SELECT 1 FROM failed_house_review WHERE request_key=?",(r[0],)).fetchone():return False
    evidence=house_terminal_proof(source,ledger,r[0],now)
    if not evidence:return False
    with ledger:
        ledger.execute("INSERT OR IGNORE INTO failed_house_review(request_key,reviewed_at,evidence) VALUES (?,?,?)",(r[0],now.isoformat(),json.dumps(evidence,sort_keys=True)))
    return True
