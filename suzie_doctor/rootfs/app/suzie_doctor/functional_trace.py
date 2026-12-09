"""Read-only functional evidence. No service calls or control of devices."""
from datetime import datetime, timezone, timedelta
import hashlib,json,re

def stamp(value):
    if isinstance(value,(int,float)) and not isinstance(value,bool):
        return datetime.fromtimestamp(value,timezone.utc)
    t=datetime.fromisoformat(str(value).replace("Z","+00:00"))
    if t.tzinfo is None:raise ValueError("timestamp requires timezone")
    return t.astimezone(timezone.utc)

def digest(contract):
    return hashlib.sha256(json.dumps(contract,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()

def detail_parts(detail):
    # HA trace/get may return the trace object directly or in an outer trace key.
    if isinstance(detail,dict) and isinstance(detail.get("trace"),dict) and "run_id" in detail["trace"]:
        return detail["trace"]
    return detail

def exact_action(detail,c):
    for path,steps in (detail.get("trace") or {}).items():
        if not path.startswith("action/") or not isinstance(steps,list):continue
        for step in steps:
            if not isinstance(step,dict):continue
            r=step.get("result") or {};p=r.get("params") or {}
            targets=(p.get("target") or {}).get("entity_id") or (p.get("service_data") or {}).get("entity_id")
            if isinstance(targets,str):targets=[targets]
            if (p.get("domain","")+"."+p.get("service",""))==c["service"] and targets==[c["target"]] and not step.get("error") and not r.get("error"):
                return step.get("timestamp")
    return None

def trigger_matches(detail,c):
    if not c.get("trigger_entity"):return True
    for path,steps in (detail.get("trace") or {}).items():
        if not path.startswith("trigger/"):continue
        for step in steps or []:
            t=(step.get("changed_variables") or {}).get("trigger") or {}
            if t.get("entity_id")==c["trigger_entity"] and (t.get("to_state") or {}).get("state")==c["trigger_to"]:
                return True
    return False

def actual_transition(history,when):
    if not isinstance(history,list):return False
    t=stamp(when);records=[]
    for s in history:
        if not isinstance(s,dict):continue
        try: ts=stamp(s.get("last_changed") or s.get("last_updated"))
        except (ValueError,TypeError,OverflowError):continue
        if ts<t-timedelta(seconds=10) or ts>t+timedelta(seconds=60):continue
        records.append((ts,s.get("state")))
    records.sort(key=lambda r:r[0])
    before=[state for ts,state in records if ts<=t]
    after=[state for ts,state in records if ts>t]
    if not before or before[-1]!="off":return False
    for state in after:
        if state=="off":continue
        # Unknown/unavailable breaks evidence of the exact transition.
        return state in {"on","idle","playing","paused"}
    return False

async def probe(ha,c,now=None):
    now=now or datetime.now(timezone.utc)
    report={"contract_sha256":digest(c),"observed_at":now.isoformat(),"status":"INCONCLUSIVE","passes":[],"scope":c.get("scope","EXACT_AUTOMATION_ACTION")}
    try:
        if c["version"]!=1 or not re.fullmatch(r"automation\.[a-z0-9_]+",c["automation"]):return report
        if c["service"] not in {"media_player.turn_on","camera.snapshot"}:return report
        states=await ha.get_states()
        auto=next((s for s in states if s.get("entity_id")==c["automation"]),None)
        item_id=(auto.get("attributes") or {}).get("id") if auto else None
        if not item_id:return report
        runs=await ha.ws_command("trace/list",domain="automation",item_id=str(item_id))
        if isinstance(runs,dict):runs=runs.get("traces")
        if not isinstance(runs,list):return report
        cutoff=max(stamp(c["not_before"]),now-timedelta(seconds=c["max_age_seconds"]))
        ordered=sorted(runs,key=lambda x:stamp((x.get("timestamp") or {}).get("start")),reverse=True)[:20]
        seen=set()
        for run in ordered:
            start=stamp((run.get("timestamp") or {}).get("start"))
            if start<cutoff:break
            if start>now:continue
            if not isinstance(run.get("run_id"),str) or not run["run_id"] or run["run_id"] in seen:continue
            seen.add(run["run_id"])
            status=run.get("script_execution")
            if status=="failed_conditions":continue
            if status=="aborted":return report
            if status=="error" or run.get("error"):
                report["status"]="FAIL";report["failed_run_id"]=run.get("run_id");return report
            if status!="finished" or run.get("state")!="stopped":continue
            detail=detail_parts(await ha.ws_command("trace/get",domain="automation",item_id=str(item_id),run_id=str(run["run_id"])))
            if not isinstance(detail,dict) or detail.get("run_id")!=run["run_id"] or str(detail.get("item_id"))!=str(item_id):continue
            if detail.get("error") or detail.get("script_execution")!="finished" or not trigger_matches(detail,c):continue
            when=exact_action(detail,c)
            if not when:continue # a branch that was not executed is not proof
            if not (start<=stamp(when)<=now):continue
            if c.get("require_state_transition"):
                t=stamp(when)
                raw=await ha.history(c["target"],t-timedelta(seconds=10),min(now,t+timedelta(seconds=60)))
                records=raw[0] if raw and isinstance(raw[0],list) else []
                if not actual_transition(records,when):continue
            report["passes"].append({"run_id":str(run["run_id"]),"action_at":when})
            if len(report["passes"])>=c["min_passes"]:
                report["status"]="PASS";return report
        return report
    except Exception as exc:
        report["error_class"]=type(exc).__name__
        return report
