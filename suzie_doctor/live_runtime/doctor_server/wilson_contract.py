"""Versioned Wilson result wire contract, shared by validation and job discovery."""
import copy, hashlib, json
from urllib.parse import urlsplit

REVISION = "3.1"
KNOWLEDGE_TYPES = ["DISEASE_KNOWLEDGE","EXPERIMENTAL_PROTOCOL","MANUAL_TREATMENT","REFERENCE_ONLY","NEGATIVE_EVIDENCE","UNRESOLVED_HYPOTHESIS","EXTERNAL_EVIDENCE"]
DISPOSITIONS = ["CANDIDATE_CREATED","CANDIDATE_UPDATED","REJECTED"]
REJECTIONS = ["INSUFFICIENT_EVIDENCE","NO_SUCCESSFUL_TREATMENT","NOT_APPLICABLE","UNSAFE","NOT_MACHINE_ACTIONABLE","NO_DIAGNOSTIC_CRITERIA","NO_VERIFY_CRITERION","DUPLICATE"]
BLOCKERS = REJECTIONS + ["AWAITING_PROTOCOL_REVIEW","UNSUPPORTED_CAPABILITY","SUPERSEDED_BY_REVISION"]
CLAIMS = ["CONFIRMED_ROOT_CAUSE","PROBABLE_ROOT_CAUSE","TEMPORARY_RECOVERY","WORKAROUND","ROOT_CAUSE_TREATMENT","NEGATIVE_RESULT","INSUFFICIENT_EVIDENCE"]
S = {"type":"string","minLength":1}
B = {"type":"boolean"}
O = {"type":"object","minProperties":1}
U = {"type":"string","format":"http-url"}
def enum(values): return {"type":"string","enum":values}
def arr(items,minimum=0): return {"type":"array","items":items,"minItems":minimum}
def obj(props,required=()): return {"type":"object","properties":props,"required":list(required)}
def ident(): return {"type":["integer","string"]}
EVIDENCE=obj({"url":U,"outcome":S,"detail":S},["url"])
DISEASE=obj({"disease_id":S,"title":S,"component":S,"diagnostic_criteria":obj({"must":arr(S,1)},["must"])},["disease_id","title","component","diagnostic_criteria"])
CANDIDATE=obj({"protocol_id":S,"disease_id":S,"title":S,"component":S,"action":S,"symptoms":arr(S,1),"checks":arr(S,1),"verify":arr(S,1),"risk":enum(["LOW","MEDIUM","HIGH"]),"automation_class":enum(["AUTO_SAFE","CONFIRM_REQUIRED","DIAGNOSTIC_ONLY"]),"origin":enum(["EXTERNAL_WILSON","INTERNAL_FIELD"]),"disease":DISEASE,"external_evidence":arr(EVIDENCE,1),"execution_mapping":enum(["AVAILABLE","UNAVAILABLE"]),"execution_mapping_reason":S},["protocol_id","disease_id","title","component","action","symptoms","checks","verify","risk","automation_class","disease"])
UPDATE=obj({"update_key":S,"knowledge_type":enum(KNOWLEDGE_TYPES),"title":S,"source_scope":enum(["EXTERNAL","INTERNAL"]),"payload":O,"provenance":O,"claim_class":enum(CLAIMS),"disease_id":S,"component":S},["update_key","knowledge_type","title","source_scope","payload","provenance","claim_class"])
REVIEW_FIELDS={"disposition":enum(DISPOSITIONS),"protocol_id":S,"rejection_class":enum(REJECTIONS),"rejection_reason":S,"library_update_keys":arr(S,1)}
INCIDENT=obj({**REVIEW_FIELDS,"incident_key":S,"source_urls":arr(U,1),"master_incident_id":S,"ingest_result":enum(["ADDED","DUPLICATE"]),"treatment_outcome":enum(["SUCCESS","FAILED","MIXED","UNKNOWN","NOT_TREATED"]),"applicability":enum(["APPLICABLE","POSSIBLE","NOT_APPLICABLE","UNKNOWN"])},["incident_key","source_urls","master_incident_id","ingest_result","treatment_outcome","applicability","disposition","library_update_keys"])
CASE=obj({**REVIEW_FIELDS,"case_id":ident()},["case_id","disposition","library_update_keys"])
VALIDATION=obj({"protocol_id":S,"episode_key":S,"source":enum(["FIELD_CASE","INTERNAL","INTERNAL_FIELD"]),"success":B,"verified":B,"patient_id":S,"field_case_id":ident(),"evidence":{"type":"object"}},["protocol_id","episode_key","source","success","verified"])
ACTION=obj({"protocol_id":S,"action":enum(["SUSPEND","REVISE"]),"reason":S,"blocker_class":enum(BLOCKERS),"evidence":{"type":"object"},"replacement_candidate":CANDIDATE},["protocol_id","action","reason"])
COVERAGE=obj({"query":S,"sources":arr(U),"component":S,"status":S,"results":{"type":"integer","minimum":0}},[])
def schema(mode,version=3):
    props={"library_updates":arr(UPDATE,1),"incident_reviews":arr(INCIDENT,1),"case_reviews":arr(CASE),"protocol_candidates":arr(CANDIDATE),"candidate_actions":arr(ACTION),"validations":arr(VALIDATION),"search_coverage":arr(COVERAGE,1),"summary":S}
    required=(["library_updates"] if version>=3 else [])
    if mode=="NIGHTLY_RESEARCH":
        props["protocol_candidates"]=arr(obj(CANDIDATE["properties"],CANDIDATE["required"]+["external_evidence"]))
        required+=["incident_reviews","search_coverage","protocol_candidates"]
        if version<3:
            props["incident_reviews"]=arr(obj(INCIDENT["properties"],[k for k in INCIDENT["required"] if k!="library_update_keys"]),1)
    return {"$schema":"https://json-schema.org/draft/2020-12/schema",**obj(props,required)}
class ContractError(RuntimeError):
    def __init__(self,path,message):
        self.path=path;self.message=message
        super().__init__(f"{path}: {message}")
def fail(path,message): raise ContractError(path,message)
def is_url(v):
    try:
        u=urlsplit(v);return u.scheme in ("https","http") and bool(u.hostname) and not u.username and not u.password and not any(c.isspace() for c in v)
    except Exception:return False
def check(v,s,path):
    types=s.get("type",[]);types=[types] if isinstance(types,str) else types
    matches={"string":lambda: isinstance(v,str),"integer":lambda: type(v) is int,"boolean":lambda: type(v) is bool,"object":lambda: isinstance(v,dict),"array":lambda:isinstance(v,list)}
    if types and not any(matches[t]() for t in types):fail(path,"expected "+" or ".join(types))
    if "enum" in s and v not in s["enum"]:fail(path,"expected one of "+", ".join(s["enum"]))
    if isinstance(v,str):
        if s.get("minLength") and not v.strip():fail(path,"non-empty string required")
        if s.get("format")=="http-url" and not is_url(v):fail(path,"expected HTTP(S) URL")
    if isinstance(v,list):
        if len(v)<s.get("minItems",0):fail(path,"requires at least "+str(s["minItems"])+" items")
        for i,x in enumerate(v):check(x,s.get("items",{}),f"{path}[{i}]")
    if isinstance(v,dict):
        if len(v)<s.get("minProperties",0):fail(path,"non-empty object required")
        for k in s.get("required",[]):
            if k not in v:fail(path+"."+k,"required")
        for k,x in s.get("properties",{}).items():
            if k in v:check(v[k],x,path+"."+k)
    if type(v) is int and "minimum" in s and v<s["minimum"]:fail(path,"below minimum")
def normalize(result):
    d=copy.deepcopy(result)
    for p in list(d.get("protocol_candidates") or []) + [a.get("replacement_candidate") for a in (d.get("candidate_actions") or []) if isinstance(a,dict)]:
        if isinstance(p,dict) and isinstance(p.get("external_evidence"),list):
            p["external_evidence"]=[{"url":x} if isinstance(x,str) else x for x in p["external_evidence"]]
    for group in ("incident_reviews","case_reviews"):
        for x in d.get(group) or []:
            if isinstance(x,dict):
                if "disposition" not in x and "protocol_disposition" in x:x["disposition"]=x["protocol_disposition"]
                if "rejection_reason" not in x and x.get("disposition")=="REJECTED" and "reason" in x:x["rejection_reason"]=x["reason"]
    return d
def validate(mode,batch,result):
    if not isinstance(result,dict):fail("result","expected object")
    # Check container types before normalizing compatibility aliases.
    for k in ("protocol_candidates","candidate_actions","incident_reviews","case_reviews","validations","library_updates","search_coverage"):
        if k in result and not isinstance(result[k],list):fail("result."+k,"expected array")
    d=normalize(result);version=int(batch.get("knowledge_loop_contract_version") or 1)
    if version>=3:
        check(d,schema(mode,version),"result")
        for group in ("protocol_candidates","candidate_actions"):
            for i,x in enumerate(d.get(group,[])):
                p=x if group=="protocol_candidates" else x.get("replacement_candidate")
                path=f"result.{group}[{i}]"+(".replacement_candidate" if group=="candidate_actions" else "")
                if group=="candidate_actions":
                    if x["action"]=="REVISE" and p is None:fail(path,"required")
                    if x["action"]=="SUSPEND" and "blocker_class" not in x:fail(f"result.{group}[{i}].blocker_class","required")
                if not p:continue
                if mode=="NIGHTLY_RESEARCH" or p.get("origin")=="EXTERNAL_WILSON":
                    if "external_evidence" not in p:fail(path+".external_evidence","required for external candidate")
                    check(p["external_evidence"],arr(EVIDENCE,1),path+".external_evidence")
                for k in ("disease_id","component"):
                    if p[k]!=p["disease"][k]:fail(path+".disease."+k,"must match candidate "+k)
        for group in ("incident_reviews","case_reviews"):
            for i,x in enumerate(d.get(group,[])):
                path=f"result.{group}[{i}]"
                if x["disposition"].startswith("CANDIDATE_") and "protocol_id" not in x:fail(path+".protocol_id","required")
                if x["disposition"]=="REJECTED":
                    if "rejection_reason" not in x:fail(path+".rejection_reason","required")
                    if group=="incident_reviews" and "rejection_class" not in x:fail(path+".rejection_class","required")
    if version>=3:
        updates={u["update_key"]:u for u in d.get("library_updates",[])}
        def values(x):
            if isinstance(x,dict):
                for v in x.values():yield from values(v)
            elif isinstance(x,list):
                for v in x:yield from values(v)
            else:yield str(x)
        def base_url(v):return v.split("#",1)[0].rstrip("/")
        def source_urls(x):return {base_url(v) for v in values(x) if is_url(v)}
        assigned=set()
        for group,scope in (("incident_reviews","EXTERNAL"),("case_reviews","INTERNAL")):
            for i,review in enumerate(d.get(group,[])):
                path=f"result.{group}[{i}].library_update_keys"
                refs=review["library_update_keys"]
                matched=[]
                for key in refs:
                    u=updates.get(key)
                    if not u:fail(path,"unknown library update "+key)
                    if u["source_scope"]!=scope:continue
                    if scope=="EXTERNAL" and not source_urls(u["provenance"]).intersection(source_urls(review["source_urls"])):continue
                    if scope=="INTERNAL" and str(review["case_id"]) not in set(values(u["provenance"])):continue
                    matched.append(key)
                unused=set(matched)-assigned
                if not unused:fail(path,"requires its own source-matched Library finding with provenance")
                assigned.update(unused)
        if mode=="HOURLY_REVIEW":
            expected={str(x["case_id"]) for x in batch.get("case_reports",[]) if isinstance(x,dict) and x.get("case_id") is not None}
            if batch.get("case_id") is not None:expected.add(str(batch["case_id"]))
            actual=[str(x["case_id"]) for x in d.get("case_reviews",[])]
            if len(actual)!=len(set(actual)):fail("result.case_reviews","duplicate case_id")
            if expected and set(actual)!=expected:fail("result.case_reviews","must cover each server-supplied Case exactly once")
        if mode=="NIGHTLY_RESEARCH":
            for i,p in enumerate(d.get("protocol_candidates",[])):
                matched=[r for r in d.get("incident_reviews",[]) if r.get("protocol_id")==p["protocol_id"] and r["disposition"].startswith("CANDIDATE_")]
                if not matched or not any(source_urls(p["external_evidence"]) & source_urls(r["source_urls"]) for r in matched):
                    fail(f"result.protocol_candidates[{i}].external_evidence","candidate must reference its reviewed primary source")
    # Validation credit comes exclusively from the server-attested batch, never caller assertions.
    required={(str(x["protocol_id"]),str(x["episode_key"])):x for x in batch.get("required_validations",[]) if isinstance(x,dict)}
    seen=set();canonical=[]
    for i,x in enumerate(d.get("validations",[])):
        path=f"result.validations[{i}]"
        if not isinstance(x,dict):fail(path,"expected object")
        key=(str(x.get("protocol_id") or ""),str(x.get("episode_key") or ""))
        if key in seen:fail(path+".episode_key","duplicate validation episode")
        seen.add(key)
        if key not in required:fail(path,"not a server-attested required Field validation")
        req=required[key]
        for k in ("success","verified"):
            if type(x.get(k)) is not bool or x[k] is not req[k]:fail(path+"."+k,"must exactly match server-attested Field fact")
        if str(x.get("source") or "").upper() not in ("FIELD_CASE","INTERNAL","INTERNAL_FIELD"):fail(path+".source","must be internal Field source")
        canonical.append(copy.deepcopy(req))
    if seen!=set(required):fail("result.validations","missing required server-attested Field episodes")
    if "validations" in d or required:d["validations"]=canonical
    return d
def digest(result,cursor,failed):
    return hashlib.sha256(json.dumps({"result":result,"output_cursor":cursor,"failed":failed},ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
def example(mode):
    if mode=="NIGHTLY_RESEARCH":
        url="https://example.invalid/issues/1"
        update={"update_key":"example-1","knowledge_type":"EXTERNAL_EVIDENCE","title":"Observed recovery after upgrade","source_scope":"EXTERNAL","claim_class":"ROOT_CAUSE_TREATMENT","payload":{"finding":"Illustrative fixed version restored functional reading; no internal credit","verify":"Reading becomes available"},"provenance":{"source_urls":[url],"master_incident_id":"EXAMPLE-INCIDENT"}}
        candidate={"protocol_id":"EXAMPLE-EXP-1","disease_id":"EXAMPLE-DISEASE","title":"Example fixed-version treatment","component":"example","action":"Upgrade to verified fixed version","symptoms":["Functional read fails"],"checks":["Affected version and matching failure signature"],"verify":["Original functional reading works after upgrade"],"risk":"MEDIUM","automation_class":"DIAGNOSTIC_ONLY","origin":"EXTERNAL_WILSON","disease":{"disease_id":"EXAMPLE-DISEASE","title":"Example version regression","component":"example","diagnostic_criteria":{"must":["Affected version and failure signature"]}},"external_evidence":[{"url":url,"outcome":"RECOVERED"}]}
        return {"search_coverage":[{"query":"example component regression","sources":[url],"results":1}],"incident_reviews":[{"incident_key":"example-1","source_urls":[url],"master_incident_id":"EXAMPLE-INCIDENT","ingest_result":"ADDED","treatment_outcome":"SUCCESS","applicability":"POSSIBLE","disposition":"CANDIDATE_CREATED","protocol_id":"EXAMPLE-EXP-1","library_update_keys":["example-1"]}],"protocol_candidates":[candidate],"library_updates":[update],"candidate_actions":[],"validations":[]}
    return {"case_reviews":[{"case_id":123,"disposition":"REJECTED","rejection_reason":"No verified recovery; cause unresolved","library_update_keys":["example-case-123"]}],"protocol_candidates":[],"candidate_actions":[],"validations":[],"library_updates":[{"update_key":"example-case-123","knowledge_type":"NEGATIVE_EVIDENCE","title":"Targeted reload did not restore function","source_scope":"INTERNAL","claim_class":"NEGATIVE_RESULT","payload":{"action":"reload","verify":"FAIL","root_cause":"UNKNOWN"},"provenance":{"case_ids":[123]}}]}
def contract(mode,version):
    return {"knowledge_loop_contract_version":version,"schema_revision":REVISION,"result_schema":schema(mode,version),"example_notice":"Synthetic schema example only. Replace every example ID/source with confirmed job evidence; never ingest these examples.","example_result":example(mode),"compatibility":{"external_evidence":"Canonical array of objects with url; array of strings normalized before validation","protocol_disposition":"accepted alias of disposition","reason":"accepted alias of rejection_reason for REJECTED"},"conditional_rules":["Every incident_review and explicit case_review references result.library_updates via library_update_keys","External candidates require observed functional recovery and POSSIBLE/APPLICABLE, independently persisted Master incident, source URL, and zero internal credit","REJECTED incident requires rejection_class and rejection_reason; candidate disposition requires protocol_id","REVISE requires distinct replacement protocol_id, SUSPEND requires blocker_class; external evidence never validates Field","validations must exactly match required_validations in batch; no caller-supplied new episode","Missing execution mapping is UNAVAILABLE, not grounds for rejection","Required claim_class distinguishes root cause, recovery, workaround and uncertainty; provenance must contain source URL (external) or case ID (internal), linked to its review"],"output_cursor":{"type":["string","null"],"rule":"HOURLY cursor_to is server-owned; failed never advances; NIGHTLY research_date is server-owned"},"control":{"PREFLIGHT":"result._wilson_control=PREFLIGHT validates without knowledge writes","CHECKPOINT":"result._wilson_control=CHECKPOINT saves partial draft without completing","COMMIT":"omit _wilson_control; validation errors preserve draft; retry same job","FAILED":"failed=true only with terminal_failure_class and terminal_failure_reason; schema/transport correction is not terminal"}}
