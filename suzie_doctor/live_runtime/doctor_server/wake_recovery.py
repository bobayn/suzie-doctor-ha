"""Local, fail-closed retirement of expired Wake transport, not medical cases."""
import json
import sqlite3
from datetime import datetime, timezone

READ_TOOLS = frozenset({
    "doctor.capabilities", "doctor.suite", "ha.config.read", "ha.repairs.list", "ha.config_entries.list",
    "supervisor.info", "supervisor.host.info", "supervisor.core.info",
    "supervisor.network.info", "supervisor.addons.list", "supervisor.mounts.list",
    "supervisor.backups.list",
})

def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS wake_recovery(
        call_id TEXT PRIMARY KEY, request_key TEXT NOT NULL, role TEXT NOT NULL,
        job_ids TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
        updated TEXT NOT NULL)""")
    db.commit()

def read_only(tool, raw, job_id):
    a=json.loads(raw)
    if not isinstance(a,dict):
        return False
    if tool=="doctor.diagnose":
        e=a.get("evidence")
        return (set(a)<={"evidence","execute","risk_assessment"} and a.get("execute") is False
                and isinstance(e,dict) and e.get("routing_intent")=="FIELD_CASE_DIAGNOSTIC"
                and type(e.get("field_case_id")) is int and e["field_case_id"]==job_id
                and not any(e.get(k) for k in ("experimental_protocol_id","field_action","field_action_request","execute","explicit_confirmation")))
    if tool not in READ_TOOLS:
        return False
    if tool=="ha.config_entries.list":
        return set(a)<={"domain"} and isinstance(a.get("domain",""),str)
    return not a

def safely_requeued(source, job, cid):
    """Prove canonical release, or prove this manifest member was never assigned.
    No owner, no result and no mutation; never reset a CASE here.
    """
    case=source.execute("""SELECT state,dialog_id,doctor_session_id,lease_expires,
        claim_token_hash,dispatch_token,closed_at,outcome FROM doctor_cases WHERE case_id=?""",(job,)).fetchone()
    if not case or case[0]!="FOR_SUZIE" or any(x is not None for x in case[1:]):
        return False
    events=source.execute("""SELECT action,session_id,detail_json,seq FROM doctor_journal_events
        WHERE case_id=? ORDER BY seq""",(job,)).fetchall()
    if not events:return False
    if len(events)==1 and events[0][0]=="CASE_ESCALATED_TO_SUZIE":
        return not source.execute("SELECT 1 FROM doctor_client_commands WHERE case_id=? LIMIT 1",(job,)).fetchone()
    # Require the last ownership lifecycle to be the exact expired Wake session.
    last=events[-1]
    if last[0]!="CASE_REQUEUED_STALE_SESSION" or not last[1]:return False
    sid=last[1]
    if json.loads(last[2]).get("reason")!="claim_lease_expired":return False
    session=source.execute("""SELECT status,current_case_id,closed_at,dialog_id,dispatch_job_id
        FROM doctor_sessions WHERE session_id=?""",(sid,)).fetchone()
    if not session or session[0]!="EXPIRED" or session[1] is not None or not session[2] or session[3]!="wake:"+cid or session[4]!=cid:
        return False
    own=[e for e in events if e[1]==sid]
    assigned=[e for e in own if e[0]=="WEB_DIALOG_ASSIGNED" and json.loads(e[2]).get("dialog_id")=="wake:"+cid and json.loads(e[2]).get("dispatch_job_id")==cid]
    claimed=[e for e in own if e[0]=="CASE_CLAIMED"]
    expired=[e for e in own if e[0]=="DOCTOR_SESSION_EXPIRED" and json.loads(e[2]).get("reason")=="claim_lease_expired"]
    return bool(len(assigned)==len(claimed)==len(expired)==1 and assigned[0][3]<claimed[0][3]<expired[0][3]<last[3])

def assess(source, ledger, row, now):
    key=row["request_key"]; cid=row["id"]
    bound=ledger.execute("SELECT role,state,call_id FROM delivery WHERE request_key=?",(key,)).fetchone()
    if not bound or bound["call_id"]!=cid or bound["state"]!="EXEC_TIMEOUT":
        return None,[], "no matching expired local receipt"
    role=bound["role"]
    jobs=ledger.execute("SELECT job_id,deadline FROM assigned WHERE request_key=? AND role=? ORDER BY job_id",(key,role)).fetchall()
    ids=[int(j[0]) for j in jobs]
    if not row.get("explicit_waiting"):
        return role,ids,"no explicit WAITING receipt before timeout"
    if not row.get("delivery_reconciled"):
        return role,ids,"browser delivery unreconciled"
    if not ids or any(j[1] is None or j[1]>=now.timestamp() for j in jobs):
        return role,ids,"missing manifest or unexpired assignment"
    if role not in ("field","red","house","wilson"):
        return role,ids,"unknown role"
    for job in ids:
        roles=("field","red") if role in ("field","red") else (role,role)
        other=ledger.execute("""SELECT 1 FROM assigned a JOIN delivery d USING(request_key)
            WHERE a.role IN (?,?) AND a.job_id=? AND a.request_key<>?
            AND d.state NOT IN ('COMPLETED','FAILED','CANCELLED') LIMIT 1""",
            (*roles,job,key)).fetchone()
        if other:
            return role,ids,"another unresolved assignment for job"
        if role in ("house","wilson"):
            table,col=("doctor_v2_house_jobs","house_job_id") if role=="house" else ("doctor_v2_wilson_jobs","wilson_job_id")
            case=source.execute(f"SELECT status FROM {table} WHERE {col}=?",(job,)).fetchone()
            if not case or case[0]!="DONE":
                if role=="wilson" and case and case[0] in ("WAITING","CLAIMED") and source.execute(
                    "SELECT 1 FROM doctor_wilson_submission_drafts WHERE wilson_job_id=? LIMIT 1",(job,)).fetchone():
                    # Existing explicit-waiting, reconciled-delivery, deadline and
                    # unique-assignment guards have passed; the same job has durable
                    # server state and can resume in a separate future assignment.
                    continue
                return role,ids,"canonical House/Wilson result not DONE; review required"
            continue
        case=source.execute("SELECT state,dialog_id,lease_expires,doctor_session_id,closed_at,outcome FROM doctor_cases WHERE case_id=?",(job,)).fetchone()
        if not case:
            return role,ids,"case missing"
        if case[0]=="FOR_SUZIE":
            if not safely_requeued(source,job,cid):
                return role,ids,"canonical release or never-assigned history not proven"
        elif case[1]!="wake:"+cid:
            return role,ids,"case ownership/state not proven"
        elif case[0] in ("RESOLVED","HUMAN_REQUIRED","FAILED"):
            # Canonical completion may precede transport timeout. Require exact
            # closed session, terminal journal event and no remaining owner.
            session=source.execute("SELECT status,current_case_id,closed_at,dialog_id FROM doctor_sessions WHERE session_id=?",(case[3],)).fetchone()
            finished=source.execute("SELECT 1 FROM doctor_journal_events WHERE case_id=? AND session_id=? AND action='CASE_FINISHED' LIMIT 1",(job,case[3])).fetchone()
            if not (case[4] and case[5] and not case[2] and session and session[0]=='CLOSED' and session[1] is None and session[2] and session[3]==case[1] and finished):
                return role,ids,"terminal CASE ownership/state not proven"
        elif case[0] in ("CLAIMED","VERIFYING"):
            if not case[2] or datetime.fromisoformat(case[2])>=now:
                return role,ids,"case lease not expired"
        else:
            return role,ids,"case ownership/state not proven"
        commands=source.execute("""SELECT tool_name,status,execution_state,arguments_json
            FROM doctor_client_commands WHERE case_id=?""",(job,)).fetchall()
        if any(c[1] not in ("COMPLETED","FAILED","CANCELLED") or c[2] not in (None,"REQUESTED")
               or not read_only(c[0],c[3],job) for c in commands):
            return role,ids,"active, non-read-only or uncertain command; review required"
    return role,ids,None

def recover(b,source,rpc,now):
    setup(b.db)
    reply=rpc({"op":"recovery_candidates"})
    if not reply.get("ok"):
        raise RuntimeError("Wake recovery candidates unavailable")
    for call in reply["calls"]:
        cid=call["id"]; key=call["request_key"]
        if call["state"]=="FAILED":
            # Recover a crash after the Wake commit but before the ledger commit.
            pending=b.db.execute("SELECT state FROM wake_recovery WHERE call_id=? AND request_key=?",
                                 (cid,key)).fetchone()
            if pending and pending[0] in ("QUARANTINED","BLOCKED"):
                with b.db:
                    b.db.execute("UPDATE delivery SET state=?,updated=?,result=? WHERE request_key=? AND call_id=? AND state='EXEC_TIMEOUT'",
                                 (call["state"],call["updated"],call.get("result"),key,cid))
                    b.db.execute("UPDATE wake_recovery SET state='RETIRED',updated=? WHERE call_id=?",
                                 (now.isoformat(),cid))
            continue
        try:
            role,ids,reason=assess(source,b.db,call,now)
        except (ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            print("Wake recovery assessment refused:",key,type(exc).__name__,flush=True)
            continue
        if not role:
            continue
        evidence=json.dumps({"role":role,"job_ids":ids,"expired":True,
                             "case_history":"preserved","replay":False},ensure_ascii=False)
        # Durable quarantine first: a crash between commits cannot redispatch this case.
        with b.db:
            b.db.execute("""INSERT INTO wake_recovery VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(call_id) DO UPDATE SET state=excluded.state,reason=excluded.reason,
                 updated=excluded.updated
               WHERE wake_recovery.state<>excluded.state OR wake_recovery.reason<>excluded.reason""",
               (cid,key,role,json.dumps(ids),"BLOCKED" if reason else "QUARANTINED",
                reason or evidence,now.isoformat()))
        if reason:
            continue
        result=rpc(dict(op="recover_expired",call_id=cid,expected_updated=call["updated"],evidence=evidence))
        if not result.get("ok"):
            with b.db:
                b.db.execute("UPDATE wake_recovery SET state='BLOCKED',reason=? WHERE call_id=?",
                             (str(result.get("error","recovery rejected"))[:300],cid))
            continue
        rec=result["call"]
        with b.db:
            b.db.execute("UPDATE delivery SET state=?,updated=?,result=? WHERE request_key=? AND call_id=?",
                         (rec["state"],rec["updated"],rec.get("result"),key,cid))
            b.db.execute("UPDATE wake_recovery SET state='RETIRED',updated=? WHERE call_id=?",(now.isoformat(),cid))
        print("Wake timeout retired:",key,"jobs",ids,flush=True)

def excluded_field(db):
    # Quarantine does not remove cases; it prevents implicit replay in a new batch.
    return {int(i) for r in db.execute("SELECT job_ids FROM wake_recovery WHERE role IN ('field','red') AND state IN ('QUARANTINED','RETIRED','BLOCKED')") for i in json.loads(r[0])}
