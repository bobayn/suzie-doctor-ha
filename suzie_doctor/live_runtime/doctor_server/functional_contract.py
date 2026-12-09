from datetime import datetime, timezone, timedelta
import hashlib,json,re,os
def stamp(value):
    if isinstance(value,(int,float)) and not isinstance(value,bool):
        return datetime.fromtimestamp(value,timezone.utc)
    t=datetime.fromisoformat(str(value).replace("Z","+00:00"))
    if t.tzinfo is None:raise ValueError("timestamp requires timezone")
    return t.astimezone(timezone.utc)

def digest(contract):
    return hashlib.sha256(json.dumps(contract,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()

def derive(problem):
    e=problem.get("trigger_evidence") or {}
    logger=str(e.get("logger") or "")
    if e.get("kind")!="ha_runtime_error" or not logger.startswith("homeassistant.components.automation."):
        return None
    entity="automation."+logger.rsplit(".",1)[1]
    msg=str(e.get("message") or "")
    cutoff=e.get("event_timestamp")
    if not isinstance(cutoff,(int,float)):return None
    result={"version":1,"automation":entity,"not_before":stamp(cutoff).isoformat(),"max_age_seconds":86400,
            "problem_key":problem["problem_key"],"case_id":None}
    m=re.search(r"Entity (media_player\.[a-z0-9_]+) does not support action media_player\.turn_on$",msg)
    if m:
        result.update(service="media_player.turn_on",target=m.group(1),min_passes=1,require_state_transition=True)
        return result
    # Installation-specific snapshot targets must be explicitly configured by
    # the server operator, never inferred from the model or a generic error.
    if "Unable to get snapshot" in msg:
        try:
            targets=json.loads(os.environ.get("SUZIE_DOCTOR_SNAPSHOT_VERIFICATION_TARGETS","{}"))
            binding=targets.get(entity) if isinstance(targets,dict) else None
        except (ValueError,TypeError):
            return None
        if not isinstance(binding,dict) or set(binding)!={"target","trigger_entity"}:
            return None
        target=binding["target"];trigger=binding["trigger_entity"]
        if not isinstance(target,str) or not re.fullmatch(r"camera\.[a-z0-9_]+",target):
            return None
        if not isinstance(trigger,str) or not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+",trigger):
            return None
        result.update(service="camera.snapshot",target=target,min_passes=2,
            trigger_entity=trigger,trigger_to="unavailable",
            require_state_transition=False,scope="HTTP_FALLBACK_SNAPSHOT_ONLY")
        return result
    return None


PROBE_VERSION=1

def reject_model_contract(arguments):
    ev=arguments.get("evidence")
    if isinstance(ev,dict) and "server_functional_probe" in ev:
        raise ValueError("functional probe contract is server owned")

def prepare_poll_contract(db,command,case,request_body,enabled,now=None):
    """Only the authenticated poll can commission an exact, current CASE probe."""
    now=now or datetime.now(timezone.utc)
    if not enabled or type(request_body.get("functional_probe_version")) is not int or request_body["functional_probe_version"]!=PROBE_VERSION:
        return None
    if command.get("tool_name")!="doctor.diagnose" or command.get("status")!="QUEUED":
        return None
    ctx=command.get("trusted_context") or {}
    if ctx.get("source")!="doctor_ai" or ctx.get("case_id")!=case.get("case_id"):
        return None
    if command.get("case_id")!=case.get("case_id") or command.get("client_id")!=case.get("client_id"):
        return None
    if case.get("state") not in ("CLAIMED","VERIFYING") or not case.get("doctor_session_id") or not case.get("dialog_id"):
        return None
    if not case.get("lease_expires") or stamp(case["lease_expires"])<=now:
        return None
    if ctx.get("wake_read_call") and case["dialog_id"]!="wake:"+ctx["wake_read_call"]:
        return None
    args=attach_contract(db,case,command["arguments"])
    if not (args.get("evidence") or {}).get("server_functional_probe"):
        return None
    return args,{**ctx,"functional_probe_version":PROBE_VERSION,"functional_session_id":case["doctor_session_id"],"functional_dialog_id":case["dialog_id"]}

def attach_contract(db,case,arguments):
    from copy import deepcopy
    args=deepcopy(arguments)
    reject_model_contract(args)
    ev=args.get("evidence")
    if args.get("execute") is not False or not isinstance(ev,dict) or ev.get("routing_intent")!="FIELD_CASE_DIAGNOSTIC" or ev.get("field_case_id")!=case["case_id"]:
        return args
    c=derive(case.get("problem") or {})
    if not c:return args
    c["case_id"]=case["case_id"]
    c["not_before"]=effective_cutoff(db,case,c).isoformat()
    ev["server_functional_probe"]=c
    return args

def effective_cutoff(db,case,c):
    cutoff=stamp(c["not_before"])
    for raw in db.execute("""SELECT tool_name,arguments_json,status,created_at,completed_at FROM doctor_client_commands
        WHERE case_id=? AND client_id=?""",(case["case_id"],case["client_id"])):
        tool,args,status,created,completed=raw
        a=json.loads(args)
        if tool=="doctor.action.request" or (tool=="doctor.diagnose" and a.get("execute") is True):
            if status not in ("COMPLETED","FAILED","CANCELLED") or not completed:
                raise ValueError("functional verification blocked by unfinished treatment")
            cutoff=max(cutoff,stamp(completed))
    return cutoff

def attest_observation(db,case,now=None):
    now=now or datetime.now(timezone.utc)
    expected=derive(case.get("problem") or {})
    if not expected:raise ValueError("exact functional probe unsupported")
    expected["case_id"]=case["case_id"]
    expected["not_before"]=effective_cutoff(db,case,expected).isoformat()
    rows=db.execute("""SELECT command_id,arguments_json,result_json,created_at,completed_at,trusted_context_json,status
        FROM doctor_client_commands WHERE case_id=? AND client_id=? AND tool_name='doctor.diagnose'
        ORDER BY created_at DESC,command_id DESC""",(case["case_id"],case["client_id"])).fetchall()
    for cid,raw,rr,created,completed,ctx,status in rows:
        a=json.loads(raw);r=json.loads(rr);t=json.loads(ctx)
        if t.get("source")!="doctor_ai" or t.get("case_id")!=case["case_id"] or a.get("execute") is not False:continue
        ev=a.get("evidence") or {}
        if not isinstance(ev,dict) or ev.get("routing_intent")!="FIELD_CASE_DIAGNOSTIC" or ev.get("field_case_id")!=case["case_id"]:continue
        if t.get("functional_probe_version")!=PROBE_VERSION or t.get("functional_session_id")!=case.get("doctor_session_id") or t.get("functional_dialog_id")!=case.get("dialog_id"):break
        # The newest commissioned probe is authoritative. An unfinished, failed,
        # invalid or outdated result cannot be hidden by an older passing result.
        c=(a.get("evidence") or {}).get("server_functional_probe")
        p=r.get("functional_verification") or {}
        if status!="COMPLETED" or c!=expected:break
        if p.get("status")!="PASS" or p.get("contract_sha256")!=digest(c):break
        if p.get("case_id")!=case["case_id"] or p.get("command_id")!=cid:break
        if p.get("scope")!=expected.get("scope","EXACT_AUTOMATION_ACTION"):break
        try:
            observed=stamp(p["observed_at"]);done=stamp(completed)
            if not (stamp(created)<=observed<=done<=now and now-observed<=timedelta(minutes=10)):break
            passes=p["passes"]
            if not isinstance(passes,list) or len(passes)!=expected["min_passes"] or len({x["run_id"] for x in passes})!=len(passes):break
            cutoff=max(stamp(expected["not_before"]),observed-timedelta(seconds=expected["max_age_seconds"]))
            if not all(isinstance(x["run_id"],str) and x["run_id"] and cutoff<=stamp(x["action_at"])<=observed for x in passes):break
        except (KeyError,TypeError,ValueError,OverflowError):break
        return {"verified_by":"authenticated_exact_client_read_only_probe","command_id":cid,"problem_key":expected["problem_key"],"scope":p["scope"],"observed_at":p["observed_at"],"passes":passes,"treatment_credit":False}
    raise ValueError("FUNCTIONAL_VERIFY_UNAVAILABLE: no fresh exact-client functional evidence")

def sanitize_client_result(command,result):
    """Never keep unsolicited or mismatched functional proof in the ledger."""
    r=dict(result)
    p=r.pop("functional_verification",None)
    ctx=command.get("trusted_context") or {}
    evidence=(command.get("arguments") or {}).get("evidence")
    contract=evidence.get("server_functional_probe") if isinstance(evidence,dict) else None
    if (command.get("tool_name")=="doctor.diagnose" and (command.get("arguments") or {}).get("execute") is False and ctx.get("functional_probe_version")==PROBE_VERSION and isinstance(contract,dict) and isinstance(p,dict)
            and p.get("command_id")==command["command_id"] and p.get("case_id")==command["case_id"]
            and p.get("contract_sha256")==digest(contract) and p.get("status") in ("PASS","FAIL","INCONCLUSIVE")):
        r["functional_verification"]=p
    return r
