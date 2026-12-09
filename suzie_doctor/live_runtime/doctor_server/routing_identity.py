"""Problem identity is owned by the immutable trigger, never patient-wide context."""
import re
import hashlib

def anchor(payload):
    if not isinstance(payload,dict): return {}
    excluded={'related_findings','history','recent_history','patient_card','field_action_capabilities','previous_attempts','do_not_repeat'}
    def clean(x):
        if isinstance(x,dict): return {k:clean(v) for k,v in x.items() if k not in excluded}
        if isinstance(x,list): return [clean(v) for v in x]
        return x
    return clean(payload)

def canonical_key(fp,e):
    fp=str(fp or '')
    if e.get('kind')!='ha_runtime_error': return fp
    logger=str(e.get('logger') or '')
    msg=str(e.get('message') or '')
    # Only equivalent, tightly scoped automation error wrappers.
    if not logger.startswith('homeassistant.components.automation.'): return fp
    m=re.search(r'(Entity [\w.]+ does not support action [\w.]+|Unable to get snapshot: timed out after \d+ seconds)$',msg)
    if not m: return fp
    return 'ha_function:'+hashlib.sha256((logger+'\n'+m.group(1)).encode()).hexdigest()[:24]

def criterion(fp,e):
    c=e.get('resolution_criterion')
    if isinstance(c,dict) and c: return c
    if e.get('kind')=='ha_runtime_error':
        return {'type':'ha_runtime_function','problem_key':fp,'logger':e.get('logger'),'original_error':e.get('message'),
                'required':'Fresh positive execution of the affected function; absence of unrelated Repair or error alone is insufficient.'}
    return None

def quarantine_ids(db):
    """Explicit audit holds, not altered clinical results."""
    rows=db.execute("SELECT key FROM doctor_v2_meta WHERE key LIKE 'routing_review_case:%' AND value<>'CLEARED'")
    return {int(r[0].split(':',1)[1]) for r in rows}

def is_quarantined(db,case_id):
    return int(case_id) in quarantine_ids(db)

def linked_case_ids(value):
    if isinstance(value,list):
        return {i for x in value for i in linked_case_ids(x)}
    if isinstance(value,dict):
        return {i for k,v in value.items() if k in ('case_id','field_case_id','case_ref','case_ids','supporting_cases') for i in linked_case_ids(v)}
    if isinstance(value,int) and not isinstance(value,bool):return {value}
    if isinstance(value,str):
        m=re.fullmatch(r'(?:CASE #)?(\d+)',value.strip(),re.I)
        if m:return {int(m.group(1))}
    return set()

def validate_case_route(db,case_id):
    """Reject mixed source identities at the claim, action and completion boundary."""
    import json
    row=db.execute("SELECT client_id,source_key,problem_json FROM doctor_cases WHERE case_id=?",(int(case_id),)).fetchone()
    if not row:return False
    patient,source,praw=row
    p=json.loads(praw)
    if is_quarantined(db,case_id):return False
    if not p.get("house_decision_id"):return not str(source).startswith("v2-house-decision:")
    primary=db.execute("""SELECT h.patient_id,e.fingerprint,e.payload_json,h.trigger_event_id FROM doctor_v2_house_decisions d
        JOIN doctor_v2_house_jobs h USING(house_job_id) JOIN doctor_v2_patient_events e ON e.event_id=h.trigger_event_id
        WHERE d.decision_id=? AND d.house_job_id=?""",(p["house_decision_id"],p.get("house_job_id"))).fetchone()
    if not primary or primary[0]!=patient or primary[1]!=p.get("problem_key") or primary[3]!=p.get("trigger_event_id"):return False
    evidence=json.loads(primary[2]).get("evidence") or {}
    key=canonical_key(primary[1],evidence) if p.get("canonical_problem_key") else primary[1]
    if p.get("canonical_problem_key") and p["canonical_problem_key"]!=key:return False
    a=p.get("active_repair")
    if a and (evidence.get("kind")!="repair" or a.get("problem_key")!=primary[1]):return False
    for fp,raw,pid in db.execute("""SELECT e.fingerprint,e.payload_json,e.patient_id FROM doctor_v2_field_queue q
        JOIN doctor_v2_house_decisions d ON d.decision_id=q.source_house_decision_id
        JOIN doctor_v2_house_jobs h USING(house_job_id) JOIN doctor_v2_patient_events e ON e.event_id=h.trigger_event_id
        WHERE q.legacy_case_id=? AND q.status<>'CANCELLED'""",(int(case_id),)):
        other=canonical_key(fp,json.loads(raw).get("evidence") or {}) if p.get("canonical_problem_key") else fp
        if pid!=patient or other!=key:return False
    return True
