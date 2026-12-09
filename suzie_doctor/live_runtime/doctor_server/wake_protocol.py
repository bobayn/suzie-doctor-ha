"""Bounded Wake protocol treatment: approved canonical cards, one delivery, no arbitrary targets."""
from copy import deepcopy
import re

PLATFORM_UPDATES={
    "core":"update.home_assistant_core_update",
    "supervisor":"update.home_assistant_supervisor_update",
    "os":"update.home_assistant_operating_system_update",
    "haos":"update.home_assistant_operating_system_update",
}
DIAGNOSTICS=frozenset({"confirmed_disease","ha_repair_absent","update_state","addon_info",
    "config_entry_info","config_entry_state","core_memory_stability","mqtt_probe",
    "network_primary_info","read_host_metrics","verify_recorder_write"})
# Deliberately restricted first commissioning scope. No DNS/config-entry/entity mutation,
# dynamic addon selection, shell, download/install scripts or multi-action cards.
SIMPLE_ACTIONS={"restart_addon":{"slug"},"reload_mount":{"name"},
                "restart_core":set(),"install_update":{"entity_id"}}

def has_dynamic(value):
    if isinstance(value,str):return "$" in value
    if isinstance(value,list):return any(has_dynamic(v) for v in value)
    if isinstance(value,dict):return any(has_dynamic(v) for v in value.values())
    return False

def repair_criterion(problem):
    original=problem.get("original_functional_criterion")
    if not isinstance(original,dict):
        repair=problem.get("active_repair") or {}
        original=repair.get("resolution_criterion") if isinstance(repair,dict) else None
    if not isinstance(original,dict) or original.get("type")!="ha_repair_absent":
        return None
    a={k:original[k] for k in ("domain","issue_id","identity_mode","translation_key","identity_placeholders") if original.get(k) not in (None,"",{})}
    if not a.get("domain") or not a.get("issue_id") or has_dynamic(a):
        return None
    if a.get("identity_mode")=="semantic" and (not a.get("translation_key") or not a.get("identity_placeholders")):
        return None
    return a

def prepare(card,problem,body,experimental,prohibited):
    if not isinstance(card,dict) or not isinstance(problem,dict):
        return None,"invalid canonical card"
    c=deepcopy(card)
    proto=c.get("protocol") or {}
    expected={"EXPERIMENTAL"} if experimental else {"ACTIVE","APPROVED_ACTIVE"}
    if proto.get("status") not in expected or c.get("automation_class") not in ("AUTO_SAFE","CONFIRM_REQUIRED"):
        return None,"protocol not commissioned"
    if not proto.get("id") or not c.get("disease_id") or c["disease_id"]!=body.get("confirmed_disease_id"):
        return None,"missing or mismatched confirmed protocol identity"
    if prohibited({"case":problem,"evidence":body,"card":c}):
        return None,"owner prohibition"
    steps=c.get("treatment")
    if not isinstance(steps,list) or len(steps)!=1 or c.get("rollback") or c.get("fallback"):
        return None,"multi-step, rollback or fallback requires separate target review"
    step=steps[0]
    if not isinstance(step,dict) or step.get("max_attempts",1)!=1:
        return None,"one treatment attempt required"
    primitive=step.get("primitive")
    required=SIMPLE_ACTIONS.get(primitive)
    a=step.get("args") or {}
    if required is None or not isinstance(a,dict) or not required<=set(a) or set(a)-required-{"timeout_seconds"}:
        return None,"primitive or arguments outside commissioned subset"
    if "timeout_seconds" in a and (type(a["timeout_seconds"]) is not int or not 1<=a["timeout_seconds"]<=900):
        return None,"invalid timeout"
    diagnostics=c.get("diagnostics")
    if not isinstance(diagnostics,list) or not diagnostics:
        return None,"missing diagnostic criteria"
    fixed_updates={}
    for d in diagnostics:
        if not isinstance(d,dict) or d.get("primitive") not in DIAGNOSTICS or not isinstance(d.get("args",{}),dict):
            return None,"diagnostic outside commissioned subset"
        if d.get("primitive")=="update_state":
            da=d.get("args",{})
            exact=PLATFORM_UPDATES.get(da.get("target"))
            if not exact or da.get("entity_id") not in (None,"",exact):
                return None,"update target is not an exact platform entity"
            # Narrow, never expand, canonical update selection.
            da["entity_id"]=exact
            d["args"]=da
            if d.get("save_as"):
                fixed_updates["$"+d["save_as"]+".entity_id"]=exact
        if has_dynamic(d.get("args",{})):
            return None,"unresolved diagnostic target"
    if primitive=="install_update":
        exact=fixed_updates.get(a["entity_id"],a["entity_id"])
        if exact not in PLATFORM_UPDATES.values() or exact not in fixed_updates.values():
            return None,"update requires matching fixed platform diagnostic"
        step["args"]={**a,"entity_id":exact}
    elif has_dynamic(a):
        return None,"unresolved treatment target"
    elif any(not isinstance(a[k],str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}",a[k]) for k in required):
        return None,"invalid exact treatment target"
    if has_dynamic(step["args"]):
        return None,"unresolved treatment arguments"
    checkpoint=c.get("checkpoint") or {}
    if not isinstance(checkpoint,dict) or (checkpoint.get("required") and
            (checkpoint.get("primitive")!="create_backup" or has_dynamic(checkpoint.get("args",{})))):
        return None,"unreviewed checkpoint"
    # Existing primitive_self_verified does not attest original symptom disappearance.
    # Use the original structured criterion stored by the server; never invent one from model text.
    criterion=repair_criterion(problem)
    verify=c.get("verify") or {}
    if criterion:
        ident="wake_original_functional"
        if any(d.get("id")==ident or d.get("save_as")==ident for d in diagnostics):
            return None,"functional criterion collision"
        diagnostics.append({"id":ident,"primitive":"ha_repair_absent","args":criterion,"save_as":ident})
        confirm=c.get("confirm")
        if not isinstance(confirm,dict) or set(confirm)!={"all"} or not isinstance(confirm["all"],list) or not confirm["all"]:
            return None,"cannot preserve original diagnostic confirmation"
        c["confirm"]={"all":[*confirm["all"],{"expr":ident+" == false"}]}
        if verify.get("rerun_diagnostics") and verify.get("success_when")=="conditions":
            old=verify.get("conditions")
            if not isinstance(old,dict) or set(old)!={"all"} or not isinstance(old["all"],list) or not old["all"]:
                return None,"cannot preserve existing verify conditions"
            conditions={"all":[*old["all"],{"expr":ident+" == true"}]}
        elif verify.get("success_when")=="primitive_self_verified" and not verify.get("rerun_diagnostics"):
            conditions={"all":[{"expr":ident+" == true"}]}
        else:
            return None,"cannot preserve original verify semantics"
        c["verify"]={"rerun_diagnostics":True,"success_when":"conditions","conditions":conditions}
    else:
        return None,"original structured functional criterion missing"
    if prohibited({"case":problem,"evidence":body,"card":c}):
        return None,"owner prohibition"
    return c,None
