from __future__ import annotations
import json
import sqlite3
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from doctor_v2_store import DoctorV2Store
from protocol_factory import build_card as build_generated_protocol_card
from knowledge_library import DoctorKnowledgeLibrary
import wilson_contract as wc

MASTER_KB_PATH = Path("/var/lib/suzie-doctor-server/knowledge/forum_knowledge_base.json")
TERMINAL_CASE_STATES = {"RESOLVED","FAILED","HUMAN_REQUIRED","CANCELLED"}

from routing_identity import anchor, canonical_key

class DoctorV2Runtime:
    def __init__(self, db_path: str|Path, schema_path: str|Path, *, reuse_index=False) -> None:
        self.db_path=Path(db_path)
        self.store=DoctorV2Store(self.db_path, schema_path)
        self.store.install_schema()
        self.knowledge_library=DoctorKnowledgeLibrary(self.store.conn, MASTER_KB_PATH.parent)
        self.knowledge_library_error=""
        if reuse_index:
            count=self.conn.execute("SELECT count(*) FROM doctor_knowledge_items").fetchone()[0]
            if not count:
                raise RuntimeError("Expected existing Doctor knowledge index")
            self.knowledge_library_status={"ok": True, "existing_items": count}
            return
        try:
            self.knowledge_library_status=self.knowledge_library.rebuild()
        except Exception as exc:
            self.knowledge_library_status={"ok":False,"error":"KNOWLEDGE_UNAVAILABLE"}
            self.knowledge_library_error=f"{type(exc).__name__}: {exc}"[:500]

    @property
    def conn(self): return self.store.conn

    @staticmethod
    def _j(v: Any) -> str:
        return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",",":"))

    @staticmethod
    def _loads(v: Any) -> Any:
        if not v: return {}
        try: return json.loads(v)
        except Exception: return {}

    def rebuild_knowledge_library(self)->dict[str,Any]:
        try:
            self.knowledge_library_status=self.knowledge_library.rebuild()
            self.knowledge_library_error=""
            return dict(self.knowledge_library_status)
        except Exception as exc:
            self.knowledge_library_error=f"{type(exc).__name__}: {exc}"[:500]
            return {"ok":False,"error":"KNOWLEDGE_UNAVAILABLE"}

    def knowledge_search(self, context:dict[str,Any], limit_per_type:int=5)->dict[str,Any]:
        if self.knowledge_library_error:
            retry=self.rebuild_knowledge_library()
            if not retry.get("ok"):
                return {"ok":False,"error":"KNOWLEDGE_UNAVAILABLE","detail":self.knowledge_library_error}
        try:
            return self.knowledge_library.search(dict(context or {}),limit_per_type)
        except Exception as exc:
            self.knowledge_library_error=f"{type(exc).__name__}: {exc}"[:500]
            return {"ok":False,"error":"KNOWLEDGE_UNAVAILABLE","detail":self.knowledge_library_error}

    @staticmethod
    def _master_incident_present(incident_id:str, source_urls:list[str]) -> bool:
        incident_id=str(incident_id or "").strip()
        if not incident_id or not MASTER_KB_PATH.exists():
            return False
        try:
            master=json.loads(MASTER_KB_PATH.read_text(encoding="utf-8"))
        except Exception:
            return False
        allowed_sources={str(x).strip() for x in (source_urls or []) if str(x).strip()}
        for item in master.get("incidents") or []:
            if not isinstance(item,dict) or str(item.get("id") or "")!=incident_id:
                continue
            if allowed_sources and str(item.get("source") or "") not in allowed_sources:
                return False
            return True
        return False

    def snapshot(self) -> dict[str,Any]:
        c=self.conn
        try:
            from knowledge_audit import audit
            science=audit(c,MASTER_KB_PATH.parent)
            audit_summary={k:science[k] for k in ("status","counts","critical","note","scientific_evidence")}
        except Exception as exc:
            audit_summary={"status":"CRITICAL","critical":[{"kind":"SCIENCE_AUDIT_UNAVAILABLE","detail":type(exc).__name__}]}
        return {
            "knowledge_audit":audit_summary,
            "architecture_version": dict(c.execute("select key,value from doctor_v2_meta")).get("architecture_version"),
            "role_slots": {r[0]:r[1] for r in c.execute("select role,count(*) from doctor_v2_role_slots group by role")},
            "busy_slots": {r[0]:r[1] for r in c.execute("select role,count(*) from doctor_v2_role_slots where state='BUSY' group by role")},
            "waiting_house": c.execute("select count(*) from doctor_v2_house_jobs where status='WAITING'").fetchone()[0],
            "waiting_field": c.execute("select count(*) from doctor_v2_field_queue where status='WAITING'").fetchone()[0],
            "waiting_wilson": c.execute("select count(*) from doctor_v2_wilson_jobs where status='WAITING'").fetchone()[0],
            "open_dialogs": c.execute("select count(*) from doctor_v2_web_dialogs where state='OPEN'").fetchone()[0],
            "resolution_states": {str(r[0]):int(r[1]) for r in c.execute("select state,count(*) from doctor_v2_resolutions group by state")},
            "knowledge_library": dict(self.knowledge_library_status or {}),
            "quick_check": c.execute("pragma quick_check").fetchone()[0],
        }

    @staticmethod
    def house_priority_from_payload(payload: dict[str,Any], severity: str|None=None) -> int:
        evidence=payload.get("evidence") if isinstance(payload,dict) and isinstance(payload.get("evidence"),dict) else {}
        raw=str(
            severity
            or evidence.get("severity")
            or evidence.get("error_level")
            or (payload.get("severity") if isinstance(payload,dict) else "")
            or ""
        ).upper().strip()
        base={
            "CRITICAL":100, "EMERGENCY":100, "RED":100,
            "HIGH":80,
            "PROBLEM":70, "ERROR":70,
            "WARNING":60, "YELLOW":60, "MEDIUM":60,
            "LOW":50, "INFO":40,
        }.get(raw,50)
        if evidence.get("terminal_resolution_required") is True:
            base=max(base,85)
        return base

    @staticmethod
    def _repair_resolution_info(payload: dict[str,Any], fingerprint: str|None) -> dict[str,Any]|None:
        evidence=payload.get("evidence") if isinstance(payload,dict) and isinstance(payload.get("evidence"),dict) else {}
        if not (str(evidence.get("kind") or "")=="repair" and evidence.get("active") is True and evidence.get("terminal_resolution_required") is True):
            return None
        domain=str(evidence.get("domain") or "").strip()
        issue_id=str(evidence.get("issue_id") or "").strip()
        fp=str(fingerprint or evidence.get("problem_key") or "").strip()
        if not fp or not domain or not issue_id:
            return None
        caps=sorted({str(x) for x in (evidence.get("field_action_capabilities") or []) if str(x)})
        cap_hash=hashlib.sha256(json.dumps(caps,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
        material={k:evidence.get(k) for k in ("kind","problem_key","domain","issue_id","is_fixable","translation_key","translation_placeholders","resolution_criterion") if k in evidence}
        material_hash=hashlib.sha256(json.dumps(material,ensure_ascii=False,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
        return {"fingerprint":fp,"problem_key":str(evidence.get("problem_key") or fp),"domain":domain,"issue_id":issue_id,"capabilities":caps,"capabilities_hash":cap_hash,"material_hash":material_hash}

    def _resolution(self, patient_id:str, fingerprint:str) -> dict[str,Any]|None:
        row=self.conn.execute("select * from doctor_v2_resolutions where patient_id=? and fingerprint=?",(str(patient_id),str(fingerprint))).fetchone()
        if not row:return None
        out=dict(row); out["human_requirement"]=self._loads(out.pop("human_requirement_json",None)); return out

    def _resolution_open_task(self, patient_id:str, fingerprint:str) -> dict[str,Any]|None:
        row=self.conn.execute(
            """select e.event_id,h.house_job_id,h.status as house_status,q.status as field_status,q.legacy_case_id,d.decision
               from doctor_v2_patient_events e
               join doctor_v2_house_jobs h on h.trigger_event_id=e.event_id
               left join doctor_v2_house_decisions d on d.house_job_id=h.house_job_id
               left join doctor_v2_field_queue q on q.source_house_decision_id=d.decision_id
               where e.patient_id=? and e.fingerprint=?
                 and (h.status in ('WAITING','CLAIMED') or q.status in ('WAITING','ASSIGNED','CLAIMED'))
               order by e.event_id desc limit 1""",(str(patient_id),str(fingerprint))).fetchone()
        return dict(row) if row else None

    def _active_field_case_for_resolution(self, patient_id:str, fingerprint:str) -> dict[str,Any]|None:
        terminal=("RESOLVED","HUMAN_REQUIRED","FAILED","CANCELLED")
        res=self.conn.execute(
            "select current_field_case_id from doctor_v2_resolutions where patient_id=? and fingerprint=?",
            (str(patient_id),str(fingerprint)),
        ).fetchone()
        if res and res["current_field_case_id"] is not None:
            try:
                case=self.conn.execute(
                    "select case_id,state from doctor_cases where case_id=?",
                    (int(res["current_field_case_id"]),),
                ).fetchone()
            except sqlite3.OperationalError:
                case=None
            if case and str(case["state"]) not in terminal:
                exact=self.active_case_for_problem(patient_id,fingerprint)
                if exact and exact["case_id"]==int(case["case_id"]): return exact
        try:
            case=self.conn.execute(
                """select c.case_id,c.state
                   from doctor_v2_field_queue q
                   join doctor_v2_house_decisions d on d.decision_id=q.source_house_decision_id
                   join doctor_v2_house_jobs h on h.house_job_id=d.house_job_id
                   join doctor_v2_patient_events e on e.event_id=h.trigger_event_id
                   join doctor_cases c on c.case_id=q.legacy_case_id
                   where e.patient_id=? and e.fingerprint=?
                     and c.state not in ('RESOLVED','HUMAN_REQUIRED','FAILED','CANCELLED')
                   order by c.case_id desc limit 1""",
                (str(patient_id),str(fingerprint)),
            ).fetchone()
        except sqlite3.OperationalError:
            case=None
        if case:
            exact=self.active_case_for_problem(patient_id,fingerprint)
            if exact and exact["case_id"]==int(case["case_id"]): return exact
        return None

    def resolve_active_repair_context(
        self, patient_id:str, fingerprint:str|None, *, domain:str|None=None, issue_id:str|None=None
    ) -> dict[str,Any]|None:
        fp=str(fingerprint or "").strip()
        domain_s=str(domain or "").strip()
        issue_s=str(issue_id or "").strip()
        direct=self._resolution(str(patient_id),fp) if fp else None
        resolution=direct if direct and str(direct.get("state") or "")!="RESOLVED" else None
        if resolution is None:
            if (not domain_s or not issue_s) and fp.startswith("repair:"):
                parts=fp.split(":",2)
                if len(parts)==3 and ":semantic:" not in fp:
                    domain_s=domain_s or parts[1]
                    issue_s=issue_s or parts[2]
            if domain_s and issue_s:
                row=self.conn.execute(
                    """select * from doctor_v2_resolutions
                       where patient_id=? and domain=? and issue_id=? and state<>'RESOLVED'
                       order by case when fingerprint like 'repair:%:semantic:%' then 0 else 1 end, updated_at desc
                       limit 1""",
                    (str(patient_id),domain_s,issue_s),
                ).fetchone()
                if row:
                    resolution=dict(row)
        if resolution is None:
            return None
        canonical_fp=str(resolution.get("fingerprint") or "")
        evidence={}
        event=self.conn.execute(
            """select payload_json from doctor_v2_patient_events
               where patient_id=? and fingerprint=? order by event_id desc limit 1""",
            (str(patient_id),canonical_fp),
        ).fetchone()
        if event:
            payload=self._loads(event["payload_json"])
            if isinstance(payload,dict) and isinstance(payload.get("evidence"),dict):
                candidate=payload["evidence"]
                if str(candidate.get("kind") or "")=="repair":
                    evidence=dict(candidate)
        if not evidence:
            evidence={
                "kind":"repair",
                "problem_key":canonical_fp,
                "domain":str(resolution.get("domain") or domain_s),
                "issue_id":str(resolution.get("issue_id") or issue_s),
                "active":True,
                "terminal_resolution_required":True,
                "resolution_criterion":{
                    "type":"ha_repair_absent",
                    "domain":str(resolution.get("domain") or domain_s),
                    "issue_id":str(resolution.get("issue_id") or issue_s),
                },
            }
        evidence["problem_key"]=canonical_fp
        return {"fingerprint":canonical_fp,"resolution":resolution,"evidence":evidence}

    def active_case_for_problem(self,patient_id,key,experimental_id=None):
        if not key: return None
        for row in self.conn.execute("select case_id,state,problem_json from doctor_cases where client_id=? and state not in ('RESOLVED','HUMAN_REQUIRED','FAILED','CANCELLED') order by case_id desc",(patient_id,)):
            p=self._loads(row["problem_json"])
            if (p.get("canonical_problem_key") or p.get("problem_key"))==key:
                # Old mismatched cases are never valid merge targets.
                e=self.conn.execute("select fingerprint from doctor_v2_patient_events where event_id=? and patient_id=?",(p.get("trigger_event_id"),patient_id)).fetchone()
                if e and str(e[0])==str(p.get("problem_key")):
                    return {"case_id":int(row["case_id"]),"state":row["state"]}
        return None

    def active_field_case_for_house(self, job_id:int, resolution_fingerprint:str|None=None) -> dict[str,Any]|None:
        row=self.conn.execute(
            """select e.patient_id,e.fingerprint
               from doctor_v2_house_jobs h join doctor_v2_patient_events e on e.event_id=h.trigger_event_id
               where h.house_job_id=?""",
            (int(job_id),),
        ).fetchone()
        if not row:
            return None
        requested=str(resolution_fingerprint or row["fingerprint"] or "")
        if not requested:
            return None
        resolution=self.conn.execute(
            "select fingerprint,state from doctor_v2_resolutions where patient_id=? and fingerprint=?",
            (str(row["patient_id"]),requested),
        ).fetchone()
        if not resolution or str(resolution["state"])=="RESOLVED":
            return None
        fp=str(resolution["fingerprint"])
        found=self._active_field_case_for_resolution(str(row["patient_id"]),fp)
        if found:
            found.update({"patient_id":str(row["patient_id"]),"fingerprint":fp})
        return found

    def mark_resolution_house_decision(self, job_id:int, result:dict[str,Any]) -> None:
        row=self.conn.execute(
            """select e.patient_id,e.fingerprint,e.payload_json,h.card_version
               from doctor_v2_house_jobs h join doctor_v2_patient_events e on e.event_id=h.trigger_event_id
               where h.house_job_id=?""",(int(job_id),)).fetchone()
        if not row or not row["fingerprint"]:return
        payload=self._loads(row["payload_json"])
        resolution_fp=str(result.get("resolution_fingerprint") or row["fingerprint"] or "")
        if resolution_fp != str(row["fingerprint"]): return
        info=self._repair_resolution_info(payload,resolution_fp)
        if not info:return
        decision=str(result.get("decision") or "")
        state="DISPATCHED" if decision=="DISPATCH_SUZIE" else ("WAITING_HUMAN" if decision=="HUMAN_ACTION_REQUIRED" else "OPEN")
        human=result.get("human_requirement") if isinstance(result.get("human_requirement"),dict) else {}
        next_recheck=(datetime.now(UTC)+timedelta(minutes=15)).isoformat() if state=="WAITING_HUMAN" else None
        active_case=self._active_field_case_for_resolution(str(row["patient_id"]),str(info["fingerprint"])) if state=="DISPATCHED" else None
        active_case_id=int(active_case["case_id"]) if active_case else None
        with self.conn:
            self.conn.execute(
                """insert into doctor_v2_resolutions(patient_id,fingerprint,problem_key,domain,issue_id,state,current_house_job_id,current_field_case_id,last_card_version,human_requirement_json,capabilities_hash,material_hash,next_recheck_at,updated_at)
                   values(?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                   on conflict(patient_id,fingerprint) do update set state=excluded.state,current_house_job_id=excluded.current_house_job_id,current_field_case_id=excluded.current_field_case_id,last_card_version=excluded.last_card_version,human_requirement_json=excluded.human_requirement_json,capabilities_hash=excluded.capabilities_hash,material_hash=excluded.material_hash,next_recheck_at=excluded.next_recheck_at,updated_at=CURRENT_TIMESTAMP""",
                (str(row["patient_id"]),info["fingerprint"],info["problem_key"],info["domain"],info["issue_id"],state,int(job_id),active_case_id,int(row["card_version"]),self._j(human),info["capabilities_hash"],info["material_hash"],next_recheck),
            )

    def _resolution_target_for_case(self, case_id:int, fallback_patient:str|None=None, fallback_fingerprint:str|None=None) -> tuple[str,str]|None:
        try:
            row=self.conn.execute("select client_id,problem_json from doctor_cases where case_id=?",(int(case_id),)).fetchone()
        except sqlite3.OperationalError:
            row=None
        patient=str((row["client_id"] if row else None) or fallback_patient or "")
        problem=self._loads(row["problem_json"] if row else None)
        candidates=[]
        if isinstance(problem,dict):
            for value in (problem.get("canonical_resolution_fingerprint"),):
                if str(value or "").strip(): candidates.append(str(value).strip())
            active=problem.get("active_repair") if isinstance(problem.get("active_repair"),dict) else {}
            if str(active.get("problem_key") or "").strip(): candidates.append(str(active.get("problem_key")).strip())
            pk=str(problem.get("problem_key") or "").strip()
            if pk.startswith("repair:"): candidates.append(pk)
        if str(fallback_fingerprint or "").strip(): candidates.append(str(fallback_fingerprint).strip())
        if not patient:
            return None
        for fp in dict.fromkeys(candidates):
            exists=self.conn.execute("select 1 from doctor_v2_resolutions where patient_id=? and fingerprint=?",(patient,fp)).fetchone()
            if exists:return patient,fp
        return None

    def mark_resolution_field_case(self, queue_id:int, case_id:int) -> None:
        row=self.conn.execute(
            """select e.patient_id,e.fingerprint from doctor_v2_field_queue q
               join doctor_v2_house_decisions d on d.decision_id=q.source_house_decision_id
               join doctor_v2_house_jobs h on h.house_job_id=d.house_job_id
               join doctor_v2_patient_events e on e.event_id=h.trigger_event_id
               where q.queue_id=?""",(int(queue_id),)).fetchone()
        target=self._resolution_target_for_case(int(case_id),str(row["patient_id"]) if row else None,str(row["fingerprint"]) if row else None)
        if target:
            with self.conn:self.conn.execute("update doctor_v2_resolutions set state='DISPATCHED',current_field_case_id=?,updated_at=CURRENT_TIMESTAMP where patient_id=? and fingerprint=?",(int(case_id),target[0],target[1]))

    def mark_resolution_verifying(self, case_id:int) -> None:
        row=self.conn.execute(
            """select e.patient_id,e.fingerprint from doctor_v2_field_queue q
               join doctor_v2_house_decisions d on d.decision_id=q.source_house_decision_id
               join doctor_v2_house_jobs h on h.house_job_id=d.house_job_id
               join doctor_v2_patient_events e on e.event_id=h.trigger_event_id
               where q.legacy_case_id=? order by q.queue_id desc limit 1""",(int(case_id),)).fetchone()
        target=self._resolution_target_for_case(int(case_id),str(row["patient_id"]) if row else None,str(row["fingerprint"]) if row else None)
        if target:
            with self.conn:self.conn.execute("update doctor_v2_resolutions set state='VERIFYING',current_field_case_id=?,updated_at=CURRENT_TIMESTAMP where patient_id=? and fingerprint=?",(int(case_id),target[0],target[1]))

    def mark_resolution_field_finished(self, case_id:int, outcome:str, result:dict[str,Any]) -> None:
        row=self.conn.execute(
            """select e.patient_id,e.fingerprint from doctor_v2_field_queue q
               join doctor_v2_house_decisions d on d.decision_id=q.source_house_decision_id
               join doctor_v2_house_jobs h on h.house_job_id=d.house_job_id
               join doctor_v2_patient_events e on e.event_id=h.trigger_event_id
               where q.legacy_case_id=? order by q.queue_id desc limit 1""",(int(case_id),)).fetchone()
        target=self._resolution_target_for_case(int(case_id),str(row["patient_id"]) if row else None,str(row["fingerprint"]) if row else None)
        if not target:return
        normalized=str(outcome or "").upper()
        repair_verify=result.get("repair_verification") if isinstance(result,dict) and isinstance(result.get("repair_verification"),dict) else {}
        if normalized in {"SUCCESS","RESOLVED"} and repair_verify.get("active_after") is False:
            state="RESOLVED"; resolved=datetime.now(UTC).isoformat(); human={}; next_recheck=None
        elif normalized=="HUMAN_REQUIRED":
            state="WAITING_HUMAN"; resolved=None; human=result.get("human_requirement") if isinstance(result.get("human_requirement"),dict) else {}; next_recheck=(datetime.now(UTC)+timedelta(minutes=15)).isoformat()
        else:
            state="OPEN"; resolved=None; human={}; next_recheck=(datetime.now(UTC)+timedelta(minutes=5)).isoformat()
        with self.conn:
            self.conn.execute("update doctor_v2_resolutions set state=?,current_field_case_id=NULL,human_requirement_json=?,next_recheck_at=?,resolved_at=?,updated_at=CURRENT_TIMESTAMP where patient_id=? and fingerprint=?",(state,self._j(human),next_recheck,resolved,target[0],target[1]))

    def journal_to_house(self, patient_id: str, source: str, payload: dict[str,Any], *, event_type: str="OBSERVATION", severity: str|None=None, fingerprint: str|None=None, priority: int|None=None) -> dict[str,Any]:
        state={"latest_source":source,"latest":payload}
        version=self.store.ensure_patient(patient_id,state)
        repair=self._repair_resolution_info(payload,fingerprint)
        if repair:
            existing_resolution=self._resolution(str(patient_id),repair["fingerprint"])
            active_field=self._active_field_case_for_resolution(str(patient_id),repair["fingerprint"])
            if active_field:
                return {
                    "patient_id":patient_id,"card_version":version,
                    "event_id":existing_resolution.get("last_event_id") if existing_resolution else None,
                    "house_job_id":existing_resolution.get("current_house_job_id") if existing_resolution else None,
                    "house_status":"DONE","deduplicated":True,
                    "field_status":"ASSIGNED","legacy_case_id":int(active_field["case_id"]),
                    "resolution_state":"VERIFYING" if str(active_field.get("state") or "")=="VERIFYING" else "DISPATCHED",
                }
            open_task=self._resolution_open_task(str(patient_id),repair["fingerprint"])
            if open_task:
                return {"patient_id":patient_id,"card_version":version,"event_id":int(open_task["event_id"]),"house_job_id":int(open_task["house_job_id"]),"house_status":open_task["house_status"],"deduplicated":True,"field_status":open_task.get("field_status"),"decision":open_task.get("decision"),"resolution_state":"DISPATCHED"}
            if existing_resolution and str(existing_resolution.get("state") or "")=="WAITING_HUMAN":
                caps_same=str(existing_resolution.get("capabilities_hash") or "")==repair["capabilities_hash"]
                material_same=str(existing_resolution.get("material_hash") or "")==repair["material_hash"]
                next_recheck=str(existing_resolution.get("next_recheck_at") or "")
                not_due=False
                try:
                    parsed=datetime.fromisoformat(next_recheck) if next_recheck else None
                    if parsed is not None and parsed.tzinfo is None: parsed=parsed.replace(tzinfo=UTC)
                    not_due=bool(parsed and parsed>datetime.now(UTC))
                except Exception:not_due=False
                human=existing_resolution.get("human_requirement") if isinstance(existing_resolution.get("human_requirement"),dict) else {}
                valid_human=str(human.get("type") or "") in {"PHYSICAL_ACTION","CREDENTIAL","OAUTH","MISSING_CAPABILITY"}
                if caps_same and material_same and not_due and valid_human:
                    return {"patient_id":patient_id,"card_version":version,"event_id":existing_resolution.get("last_event_id"),"house_job_id":existing_resolution.get("current_house_job_id"),"house_status":"DONE","deduplicated":True,"field_status":None,"decision":"HUMAN_ACTION_REQUIRED","resolution_state":"WAITING_HUMAN"}
            if existing_resolution and str(existing_resolution.get("state") or "")=="OPEN":
                caps_same=str(existing_resolution.get("capabilities_hash") or "")==repair["capabilities_hash"]
                material_same=str(existing_resolution.get("material_hash") or "")==repair["material_hash"]
                next_recheck=str(existing_resolution.get("next_recheck_at") or "")
                try:
                    parsed=datetime.fromisoformat(next_recheck) if next_recheck else None
                    if parsed is not None and parsed.tzinfo is None: parsed=parsed.replace(tzinfo=UTC)
                    not_due=bool(parsed and parsed>datetime.now(UTC))
                except Exception:not_due=False
                if caps_same and material_same and not_due:
                    return {"patient_id":patient_id,"card_version":version,"event_id":existing_resolution.get("last_event_id"),"house_job_id":existing_resolution.get("current_house_job_id"),"house_status":"DONE","deduplicated":True,"resolution_state":"OPEN_COOLDOWN"}
            if existing_resolution and str(existing_resolution.get("state") or "")=="VERIFYING":
                return {"patient_id":patient_id,"card_version":version,"event_id":existing_resolution.get("last_event_id"),"house_job_id":existing_resolution.get("current_house_job_id"),"house_status":"DONE","deduplicated":True,"resolution_state":"VERIFYING"}
        elif fingerprint:
            existing=self.conn.execute(
                """select e.event_id,h.house_job_id,h.status as house_status,q.status as field_status,d.decision
                   from doctor_v2_patient_events e join doctor_v2_house_jobs h on h.trigger_event_id=e.event_id
                   left join doctor_v2_house_decisions d on d.house_job_id=h.house_job_id
                   left join doctor_v2_field_queue q on q.source_house_decision_id=d.decision_id
                   where e.patient_id=? and e.fingerprint=? and (h.status in ('WAITING','CLAIMED') or q.status in ('WAITING','ASSIGNED','CLAIMED'))
                   order by e.event_id desc limit 1""",(str(patient_id),str(fingerprint))).fetchone()
            if existing:
                return {"patient_id":patient_id,"card_version":version,"event_id":int(existing["event_id"]),"house_job_id":int(existing["house_job_id"]),"house_status":existing["house_status"],"deduplicated":True,"field_status":existing["field_status"],"decision":existing["decision"]}
        effective_priority=self.house_priority_from_payload(payload,severity) if priority is None else int(priority)
        event_id=self.store.append_event(patient_id=patient_id,event_type=event_type,source=source,payload=payload,severity=severity,fingerprint=fingerprint,create_house_job=True,priority=effective_priority)
        row=self.conn.execute("select house_job_id,status from doctor_v2_house_jobs where trigger_event_id=?",(event_id,)).fetchone()
        if repair and row:
            active_case=self._active_field_case_for_resolution(str(patient_id),repair["fingerprint"])
            active_case_id=int(active_case["case_id"]) if active_case else None
            with self.conn:
                self.conn.execute(
                    """insert into doctor_v2_resolutions(patient_id,fingerprint,problem_key,domain,issue_id,state,current_house_job_id,current_field_case_id,last_event_id,last_card_version,human_requirement_json,capabilities_hash,material_hash,updated_at)
                       values(?,?,?,?,?,'DISPATCHED',?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                       on conflict(patient_id,fingerprint) do update set problem_key=excluded.problem_key,domain=excluded.domain,issue_id=excluded.issue_id,state='DISPATCHED',current_house_job_id=excluded.current_house_job_id,current_field_case_id=excluded.current_field_case_id,last_event_id=excluded.last_event_id,last_card_version=excluded.last_card_version,human_requirement_json='{}',capabilities_hash=excluded.capabilities_hash,material_hash=excluded.material_hash,next_recheck_at=NULL,resolved_at=NULL,updated_at=CURRENT_TIMESTAMP""",
                    (str(patient_id),repair["fingerprint"],repair["problem_key"],repair["domain"],repair["issue_id"],int(row[0]),active_case_id,event_id,version,'{}',repair["capabilities_hash"],repair["material_hash"]))
        return {"patient_id":patient_id,"card_version":version,"event_id":event_id,"house_job_id":int(row[0]) if row else None,"house_status":row[1] if row else None,"deduplicated":False,"resolution_state":"DISPATCHED" if repair else None}

    def customer_feed(self, patient_id: str, limit: int=80) -> dict[str,Any]:
        rows=self.conn.execute(
            """select d.*,j.trigger_event_id,e.payload_json as event_payload_json,e.created_at as event_created_at,e.source as event_source,e.fingerprint as event_fingerprint,
                      q.status as field_status,c.outcome as case_outcome
               from doctor_v2_house_decisions d
               join doctor_v2_house_jobs j on j.house_job_id=d.house_job_id
               left join doctor_v2_patient_events e on e.event_id=j.trigger_event_id
               left join doctor_v2_field_queue q on q.source_house_decision_id=d.decision_id
               left join doctor_cases c on c.case_id=q.legacy_case_id
               where d.patient_id=? order by d.decision_id desc limit ?""",
            (str(patient_id),max(1,min(200,int(limit)))),
        ).fetchall()
        entries=[]
        for row in rows:
            x=dict(row); payload=self._loads(x.get("event_payload_json"))
            ev=payload.get("evidence") if isinstance(payload.get("evidence"),dict) else {}
            fp=str(ev.get("fingerprint") or x.get("event_fingerprint") or "")
            event_source=str(x.get("event_source") or "").upper()
            if fp.startswith("CONTROLLED_") or fp.startswith("migration-") or "CONTROLLED" in event_source or "SMOKE" in event_source or bool(payload.get("simulated")) or bool(payload.get("controlled")) or bool(payload.get("migration_smoke")): continue
            subject=("incident:"+str(ev.get("problem_key"))) if ev.get("problem_key") else ("fingerprint:"+fp if fp else f"house-event:{x.get('trigger_event_id')}")
            logger=str(ev.get("logger") or "").lower()
            raw_message=str(ev.get("message") or "").lower()
            if "gas-meter-cam" in raw_message or "192_168_0_120" in raw_message or "diagnostika_gaz" in logger:
                event_title="Камера счётчика газа временно недоступна"
            elif logger.startswith("homeassistant.components.broadlink"):
                event_title="Устройство Broadlink временно не ответило"
            elif "frontend" in logger or "button-card" in raw_message:
                event_title="Интерфейс Home Assistant сообщил техническое событие"
            elif "bluetooth" in logger:
                event_title="Bluetooth сообщил техническое событие"
            elif "scheduler" in logger or "scheduler" in raw_message:
                event_title="Расписание Home Assistant сообщило техническое событие"
            else:
                event_title="Home Assistant сообщил техническое событие"
            decision=str(x.get("decision") or "")
            outcome=str(x.get("case_outcome") or "")
            field=str(x.get("field_status") or "")
            status,title,message,verified,action=("OBSERVING",event_title,"House проверил данные: подтверждённой неисправности пока нет.",False,False)
            if decision=="IGNORE_AS_NOISE": status,message,verified=("NO_ACTION_NEEDED","House проверил событие и не подтвердил проблему, требующую действий.",True)
            elif decision=="RECHECK_LATER": message="House пока не подтверждает неисправность. Состояние будет проверено повторно."
            elif decision=="HUMAN_ACTION_REQUIRED": status,message,action=("ACTION_NEEDED","House подтвердил, что для безопасного продолжения требуется действие владельца.",True)
            elif decision=="DISPATCH_SUZIE":
                if field=="DONE" and outcome in {"SUCCESS","RESOLVED"}: status,message,verified=("REVIEW_COMPLETE","Углублённая проверка завершена; вмешательство владельца не требуется.",True)
                elif field=="DONE" and outcome=="HUMAN_REQUIRED": status,message,action=("ACTION_NEEDED","После дополнительной проверки требуется действие владельца.",True)
                else: status,message=("CHECKING","House передал случай на углублённую диагностику. Это ещё не подтверждённая неисправность.")
            created=str(x.get("created_at") or "").replace(" ","T",1)
            if created and not (created.endswith("Z") or "+" in created[10:]): created+="+00:00"
            state_at=str(x.get("event_created_at") or "").replace(" ","T",1)
            if state_at and not (state_at.endswith("Z") or "+" in state_at[10:]): state_at+="+00:00"
            entries.append({"id":f"house:{x['decision_id']}","subject_key":subject,"actor":"HOUSE","status_code":status,"title":title,"message":message,"verified":verified,"user_action_required":action,"significance":str(x.get("significance") or "LOW"),"created_at":created,"state_at":state_at or created,"technical_ref":f"house-decision:{x['decision_id']}","source":{"decision":decision,"finding_class":str(x.get("finding_class") or "")}})
        pending=int(self.conn.execute("select count(*) from doctor_v2_house_jobs where patient_id=? and status in ('WAITING','CLAIMED')",(str(patient_id),)).fetchone()[0])
        return {"entries":entries,"pending_count":pending}

    def next_house_waiting(self) -> dict[str,Any]|None:
        r=self.conn.execute(
            """select * from doctor_v2_house_jobs
               where status='WAITING'
                 and (scheduler_yield_until is null or datetime(scheduler_yield_until) <= datetime('now'))
               order by priority desc,house_job_id limit 1"""
        ).fetchone()
        return dict(r) if r else None

    def claim_house(self, job_id: int, dialog_id: str) -> dict[str,Any]|None:
        with self.conn:
            n=self.conn.execute("update doctor_v2_house_jobs set status='CLAIMED',claimed_dialog_id=?,claimed_at=CURRENT_TIMESTAMP,scheduler_yield_until=NULL where house_job_id=? and status='WAITING'",(dialog_id,int(job_id))).rowcount
            if n!=1: return None
            r=self.conn.execute("select * from doctor_v2_house_jobs where house_job_id=?",(int(job_id),)).fetchone()
            return dict(r) if r else None

    def yield_house_scheduler(
        self, job_id:int, dialog_id:str, *, cooldown_seconds:int=90, reason:str="HOUSE_QUANTUM"
    )->dict[str,Any]|None:
        current=self.conn.execute(
            "select house_job_id,priority,status,scheduler_yield_count from doctor_v2_house_jobs where house_job_id=?",
            (int(job_id),),
        ).fetchone()
        if not current or str(current["status"])!="CLAIMED":
            return None
        assignment=f"house:{int(job_id)}"
        seconds=max(10,min(int(cooldown_seconds),900))
        with self.conn:
            changed=self.conn.execute(
                """update doctor_v2_house_jobs
                   set status='WAITING',claimed_dialog_id=NULL,claimed_at=NULL,
                       scheduler_yield_until=datetime('now', ?),
                       scheduler_yield_count=coalesce(scheduler_yield_count,0)+1
                   where house_job_id=? and status='CLAIMED' and claimed_dialog_id=?""",
                (f"+{seconds} seconds",int(job_id),str(dialog_id)),
            ).rowcount
            if changed!=1:
                return None
            self.conn.execute(
                "update doctor_v2_web_dialogs set state='CLOSED_NATURAL',closed_at=CURRENT_TIMESTAMP where dialog_id=? and state='OPEN'",
                (str(dialog_id),),
            )
            self.conn.execute(
                "update doctor_v2_role_slots set state='FREE',assignment_id=NULL,updated_at=CURRENT_TIMESTAMP where role='HOUSE' and assignment_id=? and state='BUSY'",
                (assignment,),
            )
        return {
            "job_id":int(job_id),
            "priority":int(current["priority"]),
            "cooldown_seconds":seconds,
            "yield_count":int(current["scheduler_yield_count"] or 0)+1,
            "reason":str(reason),
        }

    def preempt_house_for_higher_priority(self, job_id:int, dialog_id:str)->dict[str,Any]|None:
        current=self.conn.execute(
            "select house_job_id,priority,status from doctor_v2_house_jobs where house_job_id=?",
            (int(job_id),),
        ).fetchone()
        if not current or str(current["status"])!="CLAIMED":
            return None
        higher=self.conn.execute(
            """select house_job_id,priority from doctor_v2_house_jobs
               where status='WAITING' and priority>?
                 and (scheduler_yield_until is null or datetime(scheduler_yield_until) <= datetime('now'))
               order by priority desc,house_job_id limit 1""",
            (int(current["priority"]),),
        ).fetchone()
        if not higher:
            return None
        yielded=self.yield_house_scheduler(job_id,dialog_id,cooldown_seconds=90,reason="HIGHER_PRIORITY_WAITING")
        if not yielded:
            return None
        yielded.update({
            "higher_job_id":int(higher["house_job_id"]),
            "higher_priority":int(higher["priority"]),
        })
        return yielded

    def house_quantum_exhausted(self, job_id:int, dialog_id:str, *, max_sessions:int=2)->dict[str,Any]|None:
        d=self.conn.execute(
            "select session_count,state from doctor_v2_web_dialogs where dialog_id=? and assignment_id=?",
            (str(dialog_id),f"house:{int(job_id)}"),
        ).fetchone()
        if not d or str(d["state"])!="OPEN" or int(d["session_count"] or 0)<max(1,int(max_sessions)):
            return None
        waiting=self.conn.execute(
            """select house_job_id,priority from doctor_v2_house_jobs
               where status='WAITING' and house_job_id<>?
                 and (scheduler_yield_until is null or datetime(scheduler_yield_until) <= datetime('now'))
               order by priority desc,house_job_id limit 1""",
            (int(job_id),),
        ).fetchone()
        if not waiting:
            return None
        yielded=self.yield_house_scheduler(job_id,dialog_id,cooldown_seconds=120,reason="HOUSE_QUANTUM_EXHAUSTED")
        if yielded:
            yielded.update({"next_job_id":int(waiting["house_job_id"]),"next_priority":int(waiting["priority"])})
        return yielded

    def recover_overbudget_house(self, *, max_sessions:int=2)->dict[str,Any]|None:
        row=self.conn.execute(
            """select d.dialog_id,d.assignment_id,d.session_count,s.ordinal
               from doctor_v2_web_dialogs d
               join doctor_v2_web_sessions s on s.dialog_id=d.dialog_id and s.ended_at is null
               where d.role='HOUSE' and d.state='OPEN' and d.session_count>?
               order by d.opened_at limit 1""",
            (max(1,int(max_sessions)),),
        ).fetchone()
        if not row:
            return None
        try:
            job_id=int(str(row["assignment_id"]).split(":",1)[1])
        except Exception:
            return None
        waiting=self.conn.execute(
            """select house_job_id from doctor_v2_house_jobs
               where status='WAITING' and house_job_id<>?
                 and (scheduler_yield_until is null or datetime(scheduler_yield_until) <= datetime('now'))
               order by priority desc,house_job_id limit 1""",
            (job_id,),
        ).fetchone()
        if not waiting:
            return None
        try:
            self.dialog_end(str(row["dialog_id"]),int(row["ordinal"]),"ERROR")
        except Exception:
            return None
        yielded=self.yield_house_scheduler(
            job_id,str(row["dialog_id"]),cooldown_seconds=120,reason="HOUSE_LEGACY_OVERBUDGET"
        )
        if yielded:
            yielded["next_job_id"]=int(waiting["house_job_id"])
        return yielded

    @staticmethod
    def _experimental_text(value: Any) -> str:
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True).lower()
        except Exception:
            return str(value or "").lower()

    @staticmethod
    def _experimental_tokens(value: Any) -> set[str]:
        import re
        stop={
            "this","that","with","from","have","has","been","were","will",
            "into","when","then","than","true","false","null","none",
            "error","problem","message","source","severity","evidence",
            "title","symptoms","checks","component","fingerprint",
            "request","routing","intent","result","kind","logger",
        }
        texts=[]
        def collect(item:Any)->None:
            if isinstance(item,dict):
                for child in item.values(): collect(child)
            elif isinstance(item,(list,tuple,set)):
                for child in item: collect(child)
            elif item is not None:
                texts.append(str(item).lower())
        collect(value)
        tokens=set()
        for text in texts:
            for token in re.findall(r"[\w.-]+",text,flags=re.UNICODE):
                token=token.strip("._-")
                if len(token)>=4 and token not in stop:
                    tokens.add(token)
        return tokens

    @staticmethod
    def _collect_disease_ids(value: Any) -> set[str]:
        found:set[str]=set()
        if isinstance(value,dict):
            for key,item in value.items():
                if str(key) in {"disease_id","confirmed_disease_id","candidate_disease_id","active_disease_id"} and item:
                    found.add(str(item))
                found.update(DoctorV2Runtime._collect_disease_ids(item))
        elif isinstance(value,list):
            for item in value:
                found.update(DoctorV2Runtime._collect_disease_ids(item))
        return found

    def experimental_candidates_for_patient(
        self, patient_id: str, trigger_event_id:int|None=None, limit:int=5
    ) -> list[dict[str,Any]]:
        card=self.conn.execute(
            "select * from doctor_v2_patient_cards where patient_id=?",
            (str(patient_id),),
        ).fetchone()
        state=self._loads(card["state_json"]) if card else {}
        current_state={
            key:state.get(key)
            for key in (
                "disease_id","confirmed_disease_id","active_disease_id",
                "symptoms","evidence","fingerprints","component",
            )
            if isinstance(state,dict) and state.get(key) is not None
        }
        trigger_payload={}
        if trigger_event_id is not None:
            row=self.conn.execute(
                "select payload_json from doctor_v2_patient_events where event_id=? and patient_id=?",
                (int(trigger_event_id),str(patient_id)),
            ).fetchone()
            if row:
                trigger_payload=self._loads(row[0])
        anchor_context=anchor(trigger_payload) if trigger_event_id is not None else {}
        anchor_disease_ids=self._collect_disease_ids(anchor_context)
        anchor_text=self._experimental_text(anchor_context)
        anchor_tokens=self._experimental_tokens(anchor_context)

        history_payloads=[]
        for row in self.conn.execute(
            "select event_id,payload_json from doctor_v2_patient_events where patient_id=? order by event_id desc limit 30",
            (str(patient_id),),
        ):
            if trigger_event_id is not None and int(row[0])==int(trigger_event_id):
                continue
            history_payloads.append(self._loads(row[1]))
        history_context={"events":history_payloads}
        history_disease_ids=self._collect_disease_ids(history_context)
        history_tokens=self._experimental_tokens(history_context)

        eligible={"CANDIDATE","FIELD_TESTING","VALIDATED_1_3","VALIDATED_2_3"}
        matched=[]
        rows=self.conn.execute(
            "select * from doctor_v2_protocol_candidates order by updated_at desc"
        ).fetchall()
        for row in rows:
            raw=dict(row)
            if str(raw.get("state")) not in eligible:
                continue
            classification=self.conn.execute(
                "select eligibility from doctor_v2_protocol_candidate_classification where protocol_id=?",
                (str(raw.get("protocol_id") or ""),),
            ).fetchone()
            if classification and str(classification["eligibility"])!="EXPERIMENTAL":
                continue
            try: candidate=json.loads(str(raw.get("candidate_json") or "{}"))
            except Exception: candidate={}
            disease_id=str(raw.get("disease_id") or candidate.get("disease_id") or "").strip()
            reasons=[]; score=0; anchor_score=0
            if disease_id and disease_id in anchor_disease_ids:
                anchor_score+=100; reasons.append("current_disease_id_exact")
            elif disease_id and disease_id.lower() in anchor_text:
                anchor_score+=80; reasons.append("current_disease_id_in_context")
            candidate_scope={
                "title":candidate.get("title"),
                "symptoms":candidate.get("symptoms"),
                "fingerprints":candidate.get("fingerprints"),
                "evidence":candidate.get("evidence"),
                "checks":candidate.get("checks"),
                "component":candidate.get("component"),
            }
            candidate_tokens=self._experimental_tokens(candidate_scope)
            overlap=(anchor_tokens & candidate_tokens)-{"home","assistant","homeassistant","system","active","current","after","before","state","failed","failure","integration","available","service","server","device","network","repair","warning","status","check","exact","required","restart","reload","timeout","timed","seconds","verify","confirmed","matching","functional"}
            if overlap:
                points=min(36,len(overlap)*4)
                anchor_score+=points
                reasons.append("current_symptom_evidence_overlap")
            # History may corroborate a current match, but it can never create one.
            if anchor_score < 8:
                continue
            score=anchor_score
            history_overlap=history_tokens & candidate_tokens
            if history_overlap:
                score+=min(12,len(history_overlap))
                reasons.append("recent_history_corroboration")
            if disease_id and disease_id in history_disease_ids:
                score+=10
                reasons.append("recent_history_same_disease")
            snap=self.store.protocol_candidate(str(raw["protocol_id"])) or {}
            matched.append({
                "protocol_id":str(raw["protocol_id"]),
                "origin":str(raw.get("origin") or ""),
                "state":str(snap.get("state") or raw.get("state") or ""),
                "disease_id":disease_id or None,
                "validation_stage":str(snap.get("validation_stage") or "0/3"),
                "verified_successes":int(snap.get("verified_successes") or 0),
                "negative_episodes":int(snap.get("negative_episodes") or 0),
                "raw_negative_episodes":int(snap.get("raw_negative_episodes") or 0),
                "quarantined_negative_episodes":int(snap.get("quarantined_negative_episodes") or 0),
                "excluded_episodes":int(snap.get("excluded_episodes") or 0),
                "match_score":score,
                "match_reasons":reasons,
                "candidate":{
                    "title":candidate.get("title"),
                    "component":candidate.get("component"),
                    "disease":candidate.get("disease"),
                    "symptoms":candidate.get("symptoms"),
                    "checks":candidate.get("checks"),
                    "action":candidate.get("action"),
                    "verify":candidate.get("verify"),
                    "risk":candidate.get("risk"),
                    "automation_class":candidate.get("automation_class"),
                    "execution_mapping":candidate.get("execution_mapping"),
                    "execution_mapping_reason":candidate.get("execution_mapping_reason"),
                },
            })
        matched.sort(key=lambda x:(int(x["match_score"]),-int(x["verified_successes"])),reverse=True)
        return matched[:max(1,min(20,int(limit)))]

    def house_knowledge_context(self,job:dict[str,Any])->dict[str,Any]:
        # Retrieval is read-only and based on CURRENT evidence. Recent history alone
        # must not create a treatment target. No automatic diagnosis or dispatch.
        card=job.get("patient_card") or {}
        state=card.get("state") or {}
        trigger={}
        if job.get("trigger_event_id") is not None:
            row=self.conn.execute("SELECT payload_json FROM doctor_v2_patient_events WHERE event_id=? AND patient_id=?",
                (int(job["trigger_event_id"]),str(job["patient_id"]))).fetchone()
            if row:trigger=self._loads(row[0]) or {}
        fields=("symptoms","fingerprints","versions","environment","evidence","current_evidence",
                "attempted_actions","failed_actions","problem_key","component","disease_id",
                "confirmed_disease_id","active_disease_id")
        current={k:v for k,v in state.items() if k in fields and v is not None} if isinstance(state,dict) else {}
        observed={k:v for k,v in trigger.items() if k in fields and v is not None} if isinstance(trigger,dict) else {}
        current={}
        observed=anchor(observed)
        anchor_context=observed
        ids=sorted(self._collect_disease_ids(anchor_context))
        component=observed.get("component") or current.get("component")
        tokens=self._experimental_tokens({k:v for x in (current,observed) for k,v in x.items() if k not in ("component","disease_id","confirmed_disease_id","active_disease_id")})
        if not ids and not tokens:
            return {"ok":True,"status":"NO_CURRENT_DIAGNOSTIC_ANCHOR","usage":"No disease or current symptom; knowledge is available when needed. Do not manufacture a disease."}
        ctx={"disease_ids":ids,"component":component,"current_evidence":anchor_context}
        result=self.knowledge_search(ctx,3)
        if not result.get("ok"):return result
        from knowledge_library import GROUPS
        groups={}
        for key in GROUPS.values():
            matches=[]
            for item in result.get(key,[]):
                if item.get("match_class")=="DISEASE_LINK" or any(x.startswith("token_overlap:") and int(x.split(":")[1])>=2 for x in item.get("why_matched",[])):
                    matches.append(item)
            groups[key]=matches
        return {"ok":True,"status":"AVAILABLE","usage":"Evidence only; independently confirm diagnosis and applicability. No treatment authorization. A discovery hint is not a confirmed Disease.",
                "query":result.get("query"),**groups}

    def house_get(self, job_id:int) -> dict[str,Any]|None:
        r=self.conn.execute("select * from doctor_v2_house_jobs where house_job_id=?",(int(job_id),)).fetchone()
        if not r: return None
        d=dict(r)
        card=self.conn.execute("select * from doctor_v2_patient_cards where patient_id=?",(d["patient_id"],)).fetchone()
        d["patient_card"]=dict(card) if card else None
        if d["patient_card"]: d["patient_card"]["state"]=self._loads(d["patient_card"].pop("state_json",None))
        event=self.conn.execute("select * from doctor_v2_patient_events where event_id=? and patient_id=?",(d["trigger_event_id"],d["patient_id"])).fetchone()
        d["trigger_event"]=dict(event) if event else None
        if event: d["trigger_event"]["payload"]=self._loads(d["trigger_event"].pop("payload_json"))
        d["experimental_protocol_candidates"]=self.experimental_candidates_for_patient(str(d["patient_id"]),int(d["trigger_event_id"]) if d.get("trigger_event_id") is not None else None)
        d["knowledge_context"]=self.house_knowledge_context(d)
        d["recent_events"]=[]
        for e in self.conn.execute("select * from doctor_v2_patient_events where patient_id=? order by event_id desc limit 30",(d["patient_id"],)):
            x=dict(e); x["payload"]=self._loads(x.pop("payload_json",None)); d["recent_events"].append(x)
        return d

    def house_decide(self, job_id:int, result:dict[str,Any]) -> dict[str,Any]:
        decision_id=self.store.submit_house_decision(int(job_id),result)
        q=self.conn.execute("select * from doctor_v2_field_queue where source_house_decision_id=?",(decision_id,)).fetchone()
        return {"decision_id":decision_id,"field_queue":dict(q) if q else None}

    def set_field_legacy_case(self, queue_id:int, case_id:int) -> None:
        with self.conn:
            self.conn.execute("update doctor_v2_field_queue set legacy_case_id=?,status='ASSIGNED',assignment_id=?,updated_at=CURRENT_TIMESTAMP where queue_id=?",(int(case_id),f"case:{int(case_id)}",int(queue_id)))
        self.mark_resolution_field_case(int(queue_id),int(case_id))

    def field_validation_requirement(self, case_id:int) -> dict[str,Any]|None:
        row=self.conn.execute(
            """select queue_id,patient_id,house_directive,experimental_protocol_id,validation_stage
               from doctor_v2_field_queue where legacy_case_id=? limit 1""",
            (int(case_id),),
        ).fetchone()
        if not row or str(row["house_directive"] or "")!="VALIDATE_FIRST":
            return None
        return dict(row)

    def normalize_field_validation_result(
        self, case_id:int, client_id:str, result:dict[str,Any]
    )->dict[str,Any]|None:
        req=self.field_validation_requirement(int(case_id))
        if not req:
            return None
        raw=result.get("experimental_validation")
        if not isinstance(raw,dict):
            raise ValueError("VALIDATE_FIRST Case requires experimental_validation result")
        expected=str(req.get("experimental_protocol_id") or "")
        if str(raw.get("protocol_id") or "") != expected:
            raise ValueError("experimental_validation protocol_id does not match House directive")
        if raw.get("independent_diagnosis_performed") is not True:
            raise ValueError("VALIDATE_FIRST requires independent_diagnosis_performed=true")
        disease_confirmed=raw.get("disease_confirmed")
        if not isinstance(disease_confirmed,bool):
            raise ValueError("experimental_validation disease_confirmed must be boolean")
        attempted=bool(raw.get("attempted"))
        applicable=raw.get("applicable")
        if not isinstance(applicable,bool):
            raise ValueError("experimental_validation applicable must be boolean")
        risk_decision=str(raw.get("risk_decision") or "NOT_ASSESSED").upper()
        if risk_decision not in {"PROCEED","AVOID","NOT_ASSESSED"}:
            raise ValueError("experimental_validation risk_decision invalid")
        treatment_result=str(raw.get("treatment_result") or "NOT_ATTEMPTED").upper()
        if treatment_result not in {"SUCCESS","FAILED","NOT_ATTEMPTED","UNAVAILABLE","BLOCKED"}:
            raise ValueError("experimental_validation treatment_result invalid")
        verify_result=str(raw.get("verify_result") or "NOT_RUN").upper()
        if verify_result not in {"PASS","FAIL","NOT_RUN","INCONCLUSIVE"}:
            raise ValueError("experimental_validation verify_result invalid")
        if treatment_result=="SUCCESS" and verify_result=="NOT_RUN":
            raise ValueError("successful Experimental treatment requires verify")
        if attempted and not disease_confirmed:
            raise ValueError("Experimental treatment cannot be attempted without independently confirmed Disease")
        if attempted and not applicable:
            raise ValueError("Experimental treatment cannot be attempted when candidate is not applicable")
        if attempted and risk_decision!="PROCEED":
            raise ValueError("Experimental treatment attempt requires risk_decision=PROCEED")
        if treatment_result in {"SUCCESS","FAILED"} and not attempted:
            raise ValueError("treatment result requires attempted=true")
        if disease_confirmed and applicable:
            if risk_decision=="NOT_ASSESSED":
                raise ValueError("confirmed applicable VALIDATE_FIRST candidate requires Field risk assessment")
            if risk_decision=="PROCEED" and not attempted:
                if treatment_result not in {"UNAVAILABLE","BLOCKED"}:
                    raise ValueError("safe applicable VALIDATE_FIRST candidate MUST be attempted before creative Field treatment")
                if not str(raw.get("reason") or "").strip():
                    raise ValueError("unavailable/blocked VALIDATE_FIRST candidate requires concrete reason")
        success=(treatment_result=="SUCCESS" and verify_result=="PASS")
        verified=verify_result in {"PASS","FAIL"}
        continued=raw.get("continued_case_diagnosis")
        if not success and continued is not True:
            raise ValueError("failed/inapplicable Experimental validation must continue Case diagnosis before completion")
        normalized={
            "protocol_id":expected,
            "episode_key":f"field:{int(case_id)}",
            "source":"FIELD_CASE",
            "internal_verified":verified,
            "patient_id":str(client_id),
            "field_case_id":str(int(case_id)),
            "success":success,
            "verified":verified,
            "independent_diagnosis_performed":True,
            "disease_confirmed":disease_confirmed,
            "attempted":attempted,
            "applicable":applicable,
            "continued_case_diagnosis":bool(continued),
            "risk_decision":risk_decision,
            "treatment_result":treatment_result,
            "verify_result":verify_result,
            "reason":str(raw.get("reason") or "")[:2000],
            "house_validation_stage":str(req.get("validation_stage") or "0/3"),
            "evidence":dict(raw.get("evidence") or {}),
        }
        return normalized

    def enqueue_field_validation_wilson(
        self, case_id:int, validation:dict[str,Any], case_result:dict[str,Any]
    )->int:
        cursor=f"FIELD_VALIDATION:{int(case_id)}"
        existing=self.conn.execute(
            "select wilson_job_id from doctor_v2_wilson_jobs where input_cursor=? order by wilson_job_id desc limit 1",
            (cursor,),
        ).fetchone()
        if existing:
            return int(existing[0])
        batch={
            "knowledge_loop_contract_version":3,
            "reason":"EXPERIMENTAL_FIELD_VALIDATION",
            "case_id":int(case_id),
            "required_validations":[dict(validation)],
            "case_result":dict(case_result or {}),
        }
        return self.enqueue_wilson("HOURLY_REVIEW",batch,cursor)

    def field_done_for_case(self, case_id:int) -> None:
        with self.conn:
            self.conn.execute("update doctor_v2_field_queue set status='DONE',updated_at=CURRENT_TIMESTAMP where legacy_case_id=? and status in ('ASSIGNED','CLAIMED')",(int(case_id),))

    def role_acquire(self, role:str, assignment_id:str)->str|None:
        return self.store.acquire_role_slot(role,assignment_id)
    def role_release(self, slot_id:str, assignment_id:str)->bool:
        return self.store.release_role_slot(slot_id,assignment_id)

    def dialog_open(self, dialog_id:str, role:str, assignment_id:str, project_id:str|None, generation:int=1)->dict[str,Any]:
        self.store.open_dialog(dialog_id=dialog_id,role=role,assignment_id=assignment_id,project_id=project_id,generation=generation)
        a=self.store.start_session(dialog_id,{"assignment_id":assignment_id,"role":role})
        return {"dialog_id":dialog_id,"ordinal":a.ordinal,"rotate_after":a.rotate_after}

    def dialog_end(self, dialog_id:str, ordinal:int, reason:str)->dict[str,Any]:
        return self.store.end_session(dialog_id,ordinal,reason)

    def dialog_checkpoint(self, dialog_id:str, assignment_id:str, checkpoint:dict[str,Any])->int:
        return self.store.save_checkpoint(dialog_id=dialog_id,assignment_id=assignment_id,checkpoint=checkpoint)

    def current_dialog(self, role:str, assignment_id:str)->dict[str,Any]|None:
        r=self.conn.execute("select * from doctor_v2_web_dialogs where role=? and assignment_id=? order by generation desc limit 1",(role,assignment_id)).fetchone()
        return dict(r) if r else None

    def open_session(self, dialog_id:str, payload:dict[str,Any]|None=None)->dict[str,Any]:
        a=self.store.start_session(dialog_id,payload or {})
        return {"dialog_id":dialog_id,"ordinal":a.ordinal,"rotate_after":a.rotate_after}

    def expired_sessions(self)->list[dict[str,Any]]:
        q="""select s.dialog_id,s.ordinal,d.role,d.assignment_id,d.project_id,d.generation
             from doctor_v2_web_sessions s join doctor_v2_web_dialogs d on d.dialog_id=s.dialog_id
             where s.ended_at is null and d.state='OPEN' and datetime(s.started_at) <= datetime('now','-10 minutes')
             order by s.session_id"""
        return [dict(r) for r in self.conn.execute(q)]

    def enqueue_wilson(self, mode:str, batch:dict[str,Any], input_cursor:str|None=None)->int:
        if mode not in {"HOURLY_REVIEW","NIGHTLY_RESEARCH"}: raise ValueError("bad Wilson mode")
        with self.conn:
            cur=self.conn.execute("insert into doctor_v2_wilson_jobs(mode,input_cursor,batch_json) values(?,?,?)",(mode,input_cursor,self._j(batch)))
            return int(cur.lastrowid)

    def next_wilson_waiting(self)->dict[str,Any]|None:
        r=self.conn.execute("select * from doctor_v2_wilson_jobs where status='WAITING' order by wilson_job_id limit 1").fetchone()
        return dict(r) if r else None

    def claim_wilson(self, job_id:int)->dict[str,Any]|None:
        with self.conn:
            n=self.conn.execute("update doctor_v2_wilson_jobs set status='CLAIMED' where wilson_job_id=? and status='WAITING'",(int(job_id),)).rowcount
            if n!=1:return None
            r=self.conn.execute("select * from doctor_v2_wilson_jobs where wilson_job_id=?",(int(job_id),)).fetchone()
            return dict(r) if r else None

    def wilson_get(self, job_id:int)->dict[str,Any]|None:
        r=self.conn.execute("select * from doctor_v2_wilson_jobs where wilson_job_id=?",(int(job_id),)).fetchone()
        if not r:return None
        d=dict(r); d["batch"]=self._loads(d.pop("batch_json",None)); d["result"]=self._loads(d.pop("result_json",None))
        d["result_contract"]=wc.contract(d["mode"],int(d["batch"].get("knowledge_loop_contract_version") or 1))
        from validation_evidence import assess_report
        # View-only scientific adjudication; the canonical batch and its
        # immutable required validation flags remain untouched.
        reports=list(d["batch"].get("required_validations") or [])
        for case_report in d["batch"].get("case_reports") or []:
            if isinstance(case_report,dict):
                result=case_report.get("result") or {}
                if isinstance(result,dict) and isinstance(result.get("experimental_validation"),dict):
                    reports.append(result["experimental_validation"])
        d["clinical_evidence_review"]={"episodes":[assess_report(self.conn,r) for r in reports],
            "usage":"Reported flags are historical facts, not efficacy credit. Only ELIGIBLE_SUCCESS / ELIGIBLE_NEGATIVE count. Other dispositions preserve operational observations, not proof of effective or ineffective treatment."}

        receipt=self.conn.execute("SELECT receipt_json FROM doctor_wilson_commit_receipts WHERE wilson_job_id=?",(int(job_id),)).fetchone()
        if receipt:d["durable_receipt"]=self._loads(receipt[0])
        draft=self.conn.execute("SELECT * FROM doctor_wilson_submission_drafts WHERE wilson_job_id=? ORDER BY updated_at DESC,draft_id DESC LIMIT 1",(int(job_id),)).fetchone()
        if draft:
            d["latest_draft"]=dict(draft)
            d["latest_draft"]["result"]=self._loads(d["latest_draft"].pop("result_json"))
        return d

    @staticmethod
    def _wilson_candidate_required_fields(item:dict[str,Any])->list[str]:
        missing=[]
        for key in ("protocol_id","disease_id","title","component","action"):
            if not str(item.get(key) or "").strip():
                missing.append(key)
        for key in ("symptoms","checks","verify"):
            value=item.get(key)
            if not isinstance(value,list) or not [x for x in value if str(x).strip()]:
                missing.append(key)
        risk=str(item.get("risk") or "").upper().strip()
        if risk not in {"LOW","MEDIUM","HIGH"}:
            missing.append("risk")
        auto=str(item.get("automation_class") or "").upper().strip()
        if auto not in {"AUTO_SAFE","CONFIRM_REQUIRED","DIAGNOSTIC_ONLY"}:
            missing.append("automation_class")
        return missing

    @staticmethod
    def _wilson_validate_disease_snapshot(item:dict[str,Any])->None:
        disease=item.get("disease")
        if not isinstance(disease,dict):
            raise RuntimeError("Experimental candidate requires embedded disease draft")
        disease_id=str(item.get("disease_id") or "").strip()
        if str(disease.get("disease_id") or "").strip()!=disease_id:
            raise RuntimeError("candidate disease.disease_id must equal disease_id")
        if not str(disease.get("title") or "").strip():
            raise RuntimeError("candidate disease draft requires title")
        if not str(disease.get("component") or item.get("component") or "").strip():
            raise RuntimeError("candidate disease draft requires component")
        criteria=disease.get("diagnostic_criteria")
        if not isinstance(criteria,dict):
            raise RuntimeError("candidate disease draft requires diagnostic_criteria")
        must=[x for x in (criteria.get("must") or []) if str(x).strip()]
        if not must:
            raise RuntimeError("candidate disease diagnostic_criteria.must cannot be empty")

    def _validate_wilson_knowledge_contract(
        self, *, mode:str, batch:dict[str,Any], result:dict[str,Any]
    )->None:
        version=int(batch.get("knowledge_loop_contract_version") or 1)
        if version<2:
            return
        seen_updates=set()
        if version>=3:
            updates=[x for x in (result.get("library_updates") or []) if isinstance(x,dict)]
            if not updates:
                raise RuntimeError("Wilson knowledge contract v3 requires non-empty library_updates")
            seen_updates=set()
            allowed_types={"DISEASE_KNOWLEDGE","EXPERIMENTAL_PROTOCOL","MANUAL_TREATMENT","REFERENCE_ONLY","NEGATIVE_EVIDENCE","UNRESOLVED_HYPOTHESIS","EXTERNAL_EVIDENCE"}
            for update in updates:
                key=str(update.get("update_key") or "").strip()
                ktype=str(update.get("knowledge_type") or "").upper().strip()
                title=str(update.get("title") or "").strip()
                scope=str(update.get("source_scope") or "").upper().strip()
                if not key or key in seen_updates or ktype not in allowed_types or not title or scope not in {"EXTERNAL","INTERNAL"}:
                    raise RuntimeError("Wilson library_update requires unique update_key, valid knowledge_type, title and EXTERNAL|INTERNAL source_scope")
                seen_updates.add(key)
        candidates=[x for x in (result.get("protocol_candidates") or []) if isinstance(x,dict)]
        candidate_ids=set()
        for item in candidates:
            missing=self._wilson_candidate_required_fields(item)
            if missing:
                raise RuntimeError("Wilson protocol_candidate missing/invalid: "+",".join(missing))
            pid=str(item.get("protocol_id") or "").strip()
            if pid in candidate_ids:
                raise RuntimeError(f"duplicate Wilson protocol_id in result: {pid}")
            candidate_ids.add(pid)
            self._wilson_validate_disease_snapshot(item)
            disease=dict(item.get("disease") or {})
            approval_key=f"{str(item.get('disease_id') or '')}|{pid}"
            try:
                generated=build_generated_protocol_card(
                    disease, item, approved_keys={approval_key}
                )
            except Exception as exc:
                raise RuntimeError(f"Wilson candidate {pid} cannot compile: {type(exc).__name__}: {exc}") from exc
            factory=generated.get("factory") if isinstance(generated.get("factory"),dict) else {}
            execution_available=(
                bool(factory.get("mapped"))
                and bool(factory.get("complete_mapping"))
                and bool(generated.get("treatment") or [])
            )
            item["execution_mapping"]="AVAILABLE" if execution_available else "UNAVAILABLE"
            if execution_available:
                item.pop("execution_mapping_reason",None)
            else:
                item["execution_mapping_reason"]=str(
                    factory.get("mapping_reason")
                    or factory.get("blocker_class")
                    or "no_complete_treatment_mapping"
                )[:300]
            origin=str(item.get("origin") or ("EXTERNAL_WILSON" if mode=="NIGHTLY_RESEARCH" else "INTERNAL_FIELD")).upper()
            if mode=="NIGHTLY_RESEARCH" and origin!="EXTERNAL_WILSON":
                raise RuntimeError("nightly research candidate origin must be EXTERNAL_WILSON")
            if origin=="EXTERNAL_WILSON":
                evidence=item.get("external_evidence")
                path=f"result.protocol_candidates[{candidates.index(item)}].external_evidence"
                if not isinstance(evidence,list) or not evidence:
                    wc.fail(path,"non-empty array of URL objects required")
                for i,x in enumerate(evidence):
                    wc.check(x,wc.EVIDENCE,f"{path}[{i}]")

        for action in [x for x in (result.get("candidate_actions") or []) if isinstance(x,dict)]:
            op=str(action.get("action") or "").upper().strip()
            if op=="SUSPEND":
                self.store.validate_protocol_suspension(
                    str(action.get("blocker_class") or ""),
                    str(action.get("reason") or ""),
                    action.get("evidence"),
                )
            elif op=="REVISE":
                replacement=action.get("replacement_candidate")
                if not isinstance(replacement,dict):
                    raise RuntimeError("REVISE requires replacement_candidate")
                old_pid=str(action.get("protocol_id") or "").strip()
                new_pid=str(replacement.get("protocol_id") or "").strip()
                if not old_pid or not new_pid or new_pid==old_pid:
                    raise RuntimeError("REVISE requires distinct protocol_id and replacement protocol_id")

        if mode=="NIGHTLY_RESEARCH":
            reviews=result.get("incident_reviews")
            if not isinstance(reviews,list) or not reviews:
                raise RuntimeError("NIGHTLY_RESEARCH must return non-empty incident_reviews; news summaries are not Wilson work")
            seen=set()
            for raw in reviews:
                if not isinstance(raw,dict):
                    raise RuntimeError("incident_reviews entries must be objects")
                key=str(raw.get("incident_key") or "").strip()
                if not key or key in seen:
                    raise RuntimeError("each incident_review needs unique incident_key")
                seen.add(key)
                if version>=3:
                    refs=[str(x).strip() for x in (raw.get("library_update_keys") or []) if str(x).strip()]
                    if not refs or any(x not in seen_updates for x in refs):
                        raise RuntimeError(f"incident_review {key} must reference persisted result.library_updates through library_update_keys")
                urls=[str(x) for x in (raw.get("source_urls") or []) if str(x).startswith(("https://","http://"))]
                if not urls:
                    raise RuntimeError(f"incident_review {key} requires source_urls")
                master_incident_id=str(raw.get("master_incident_id") or "").strip()
                ingest_result=str(raw.get("ingest_result") or "").upper().strip()
                if ingest_result not in {"ADDED","DUPLICATE"}:
                    raise RuntimeError(f"incident_review {key} must be persisted through doctor.ingest_incident dry_run=false")
                if not self._master_incident_present(master_incident_id,urls):
                    raise RuntimeError(f"incident_review {key} master_incident_id is not present in persistent Master KB")
                outcome=str(raw.get("treatment_outcome") or "").upper()
                if outcome not in {"SUCCESS","FAILED","MIXED","UNKNOWN","NOT_TREATED"}:
                    raise RuntimeError(f"incident_review {key} treatment_outcome invalid")
                applicability=str(raw.get("applicability") or "").upper()
                if applicability not in {"APPLICABLE","POSSIBLE","NOT_APPLICABLE","UNKNOWN"}:
                    raise RuntimeError(f"incident_review {key} applicability invalid")
                disposition=str(raw.get("disposition") or "").upper()
                if disposition not in {"CANDIDATE_CREATED","CANDIDATE_UPDATED","REJECTED"}:
                    raise RuntimeError(f"incident_review {key} requires candidate/rejected disposition")
                if disposition.startswith("CANDIDATE_"):
                    pid=str(raw.get("protocol_id") or "").strip()
                    if not pid or pid not in candidate_ids:
                        raise RuntimeError(f"incident_review {key} candidate disposition must reference result.protocol_candidates")
                    if outcome!="SUCCESS":
                        raise RuntimeError(f"incident_review {key} Experimental candidate requires observed successful functional recovery")
                    if applicability not in {"APPLICABLE","POSSIBLE"}:
                        raise RuntimeError(f"incident_review {key} Experimental candidate requires applicable/possible environment")
                else:
                    reason=str(raw.get("rejection_reason") or "").strip()
                    klass=str(raw.get("rejection_class") or "").upper().strip()
                    allowed={"INSUFFICIENT_EVIDENCE","NO_SUCCESSFUL_TREATMENT","NOT_APPLICABLE","UNSAFE","NOT_MACHINE_ACTIONABLE","NO_DIAGNOSTIC_CRITERIA","NO_VERIFY_CRITERION","DUPLICATE"}
                    if klass=="UNSUPPORTED_CAPABILITY":
                        raise RuntimeError(
                            f"incident_review {key} cannot reject solely for unsupported capability; "
                            "create the 0/3 candidate and mark execution_mapping=UNAVAILABLE when evidence is otherwise sufficient"
                        )
                    if not reason or klass not in allowed:
                        raise RuntimeError(f"incident_review {key} REJECTED requires rejection_class/rejection_reason")
                if outcome=="SUCCESS" and applicability in {"APPLICABLE","POSSIBLE"} and disposition=="REJECTED":
                    # Rejection is allowed, but Wilson must explicitly explain why a
                    # successful external treatment cannot safely become an experiment.
                    if len(str(raw.get("rejection_reason") or "").strip())<12:
                        raise RuntimeError(f"incident_review {key} rejected successful treatment needs concrete reason")
            if not isinstance(result.get("search_coverage"),list) or not result.get("search_coverage"):
                raise RuntimeError("NIGHTLY_RESEARCH requires search_coverage")

        if mode=="HOURLY_REVIEW":
            if version>=3:
                for review in [x for x in (result.get("case_reviews") or []) if isinstance(x,dict)]:
                    cid=str(review.get("case_id") or "").strip()
                    refs=[str(x).strip() for x in (review.get("library_update_keys") or []) if str(x).strip()]
                    if not refs or any(x not in seen_updates for x in refs):
                        raise RuntimeError(f"case_review {cid or 'unknown'} must reference persisted result.library_updates through library_update_keys")
            reports=[]
            if isinstance(batch.get("case_reports"),list):
                reports.extend(x for x in batch.get("case_reports") if isinstance(x,dict))
            if isinstance(batch.get("case_report"),dict):
                reports.append({"case_id":batch.get("case_id"),"result":batch.get("case_report")})
            evidence_cases=[]
            for report in reports:
                rr=report.get("result") if isinstance(report.get("result"),dict) else report
                if isinstance(rr,dict) and rr.get("new_protocol_evidence") is True:
                    evidence_cases.append(str(report.get("case_id") or batch.get("case_id") or ""))
            if evidence_cases:
                reviews=[x for x in (result.get("case_reviews") or []) if isinstance(x,dict)]
                by_case={str(x.get("case_id") or ""):x for x in reviews}
                for cid in evidence_cases:
                    review=by_case.get(cid)
                    if not review:
                        raise RuntimeError(f"Wilson must review new_protocol_evidence Case {cid}")
                    disposition=str(review.get("disposition") or "").upper()
                    if disposition not in {"CANDIDATE_CREATED","CANDIDATE_UPDATED","REJECTED"}:
                        raise RuntimeError(f"Case {cid} protocol evidence requires candidate/rejected disposition")
                    if disposition.startswith("CANDIDATE_"):
                        pid=str(review.get("protocol_id") or "").strip()
                        if not pid or pid not in candidate_ids:
                            raise RuntimeError(f"Case {cid} candidate disposition must reference result.protocol_candidates")
                    elif not str(review.get("rejection_reason") or "").strip():
                        raise RuntimeError(f"Case {cid} rejected protocol evidence requires rejection_reason")

    def _wilson_draft(self, job_id, digest, result, output_cursor, failed, state, error=None):
        with self.conn:
            self.conn.execute("""INSERT INTO doctor_wilson_submission_drafts
                (wilson_job_id,submission_sha256,result_json,requested_cursor,failed,state,error,updated_at)
                VALUES(?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now')) ON CONFLICT(wilson_job_id,submission_sha256)
                DO UPDATE SET state=excluded.state,error=excluded.error,updated_at=excluded.updated_at""",
                (int(job_id),digest,self._j(result),output_cursor,int(failed),state,error))
        return int(self.conn.execute("SELECT draft_id FROM doctor_wilson_submission_drafts WHERE wilson_job_id=? AND submission_sha256=?",(int(job_id),digest)).fetchone()[0])

    def _wilson_cursor(self, job, output_cursor, failed):
        if failed:return None
        batch=job["batch"]
        expected=(str(batch["cursor_to"]) if batch.get("cursor_to") is not None else None) if job["mode"]=="HOURLY_REVIEW" else str(batch.get("research_date") or job.get("input_cursor") or "") or None
        if output_cursor and output_cursor!=expected:wc.fail("output_cursor",f"server-owned cursor must be {expected!r}")
        return expected

    def _wilson_prepare(self, job, result):
        from routing_identity import quarantine_ids
        batch=job["batch"]
        ids={int(x["case_id"]) for x in batch.get("case_reports",[]) if isinstance(x,dict) and x.get("case_id") is not None}
        if batch.get("case_id") is not None:ids.add(int(batch["case_id"]))
        from routing_identity import linked_case_ids
        for v in batch.get("required_validations") or []:
            if isinstance(v,dict):ids.update(linked_case_ids(v.get("field_case_id")))
        if ids & quarantine_ids(self.conn):
            wc.fail("job_id","ROUTING_REVIEW_REQUIRED: quarantined clinical evidence requires separate review")
        result=wc.validate(job["mode"],batch,result)
        # Validate candidate revisions through the same candidate compiler/validator.
        replacements=[a["replacement_candidate"] for a in result.get("candidate_actions",[]) if a.get("action")=="REVISE"]
        combined={**result,"protocol_candidates":list(result.get("protocol_candidates",[]))+replacements}
        try:
            self._validate_wilson_knowledge_contract(mode=job["mode"],batch=job["batch"],result=combined)
        except wc.ContractError:raise
        except RuntimeError as exc:
            detail=str(exc);path="result"
            for i,review in enumerate(result.get("incident_reviews",[])):
                if "incident_review "+review["incident_key"] in detail:
                    path=f"result.incident_reviews[{i}]"
                    for k in ("master_incident_id","source_urls","ingest_result","treatment_outcome","applicability","library_update_keys","protocol_id","disposition","rejection_class"):
                        if k in detail:path+="."+k;break
                    break
            if path=="result":
                for i,review in enumerate(result.get("case_reviews",[])):
                    if "Case "+str(review["case_id"]) in detail or "case_review "+str(review["case_id"]) in detail:
                        path=f"result.case_reviews[{i}]";break
            raise wc.ContractError(path,detail) from exc
        # Protect existing credited treatment semantics and stable update keys.
        for i,p in enumerate(result.get("protocol_candidates",[])):
            existing=self.store.protocol_candidate(p["protocol_id"])
            if not existing:
                for other in self.conn.execute("SELECT protocol_id,candidate_json FROM doctor_v2_protocol_candidates WHERE disease_id=?",(p["disease_id"],)):
                    old=self._loads(other["candidate_json"])
                    if isinstance(old,dict) and all(old.get(k)==p.get(k) for k in ("action","checks","verify","symptoms")):
                        wc.fail(f"result.protocol_candidates[{i}].protocol_id","duplicate treatment; use existing "+other["protocol_id"])
            if existing:
                if existing.get("state")=="APPROVED_ACTIVE" or existing.get("origin")=="LEGACY":
                    wc.fail(f"result.protocol_candidates[{i}].protocol_id","published/legacy candidate cannot be overwritten")
                old=existing.get("candidate") or {}
                positive=self.conn.execute("SELECT 1 FROM doctor_v2_protocol_validation_episodes WHERE protocol_id=? AND success=1 AND verified=1 LIMIT 1",(p["protocol_id"],)).fetchone()
                if positive and any(old.get(k)!=p.get(k) for k in ("disease_id","action","checks","verify","symptoms","risk","automation_class","disease")):
                    wc.fail(f"result.protocol_candidates[{i}]","credited treatment change requires REVISE with a new protocol_id")
        for i,a in enumerate(result.get("candidate_actions",[])):
            if not self.store.protocol_candidate(a["protocol_id"]):wc.fail(f"result.candidate_actions[{i}].protocol_id","unknown candidate")
            if a["action"]=="REVISE" and self.store.protocol_candidate(a["replacement_candidate"]["protocol_id"]):
                wc.fail(f"result.candidate_actions[{i}].replacement_candidate.protocol_id","replacement already exists")
        for i,v in enumerate(result.get("validations",[])):
            if not self.store.protocol_candidate(v["protocol_id"]):wc.fail(f"result.validations[{i}].protocol_id","unknown candidate")
        for i,u in enumerate(result.get("library_updates",[])):
            row=self.conn.execute("SELECT payload_json,provenance_json,knowledge_type,title,source_scope,disease_id,component FROM doctor_wilson_knowledge_updates WHERE update_key=? AND wilson_job_id<>? ORDER BY wilson_job_id DESC LIMIT 1",(u["update_key"],job["wilson_job_id"])).fetchone()
            if row and (self._loads(row["payload_json"])!={**u["payload"],**({"claim_class":u["claim_class"]} if u.get("claim_class") else {})} or self._loads(row["provenance_json"])!=u["provenance"] or any((row[k] or "")!=(u.get(k) or "") for k in ("knowledge_type","title","source_scope","disease_id","component"))):
                wc.fail(f"result.library_updates[{i}].update_key","stable key already used for different knowledge; use a distinct revision key")
        return result

    def wilson_submit(self, job_id:int, result:dict[str,Any], output_cursor:str|None=None, *, failed:bool=False)->dict[str,Any]:
        job=self.wilson_get(job_id)
        if not job:wc.fail("job_id","Wilson job not found")
        if not isinstance(result,dict):wc.fail("result","expected object")
        result=dict(result)
        control=result.pop("_wilson_control","COMMIT")
        if control not in ("COMMIT","PREFLIGHT","CHECKPOINT"):wc.fail("result._wilson_control","unknown operation")
        if failed and control!="COMMIT":wc.fail("failed","not permitted for preflight/checkpoint")
        # Hash the original submitted body, not the server-enriched result.
        digest=wc.digest(result,output_cursor,failed)
        if job["status"] in ("DONE","FAILED"):
            receipt=job.get("durable_receipt")
            if control=="COMMIT" and receipt and receipt["submission_sha256"]==digest:
                return {**receipt,"idempotent_replay":True}
            wc.fail("job_id","terminal job; retrieve durable receipt; different result requires a separate recovery job")
        if job["status"] not in ("WAITING","CLAIMED"):wc.fail("job_id","job is not open")
        if control=="PREFLIGHT":
            self._wilson_cursor(job,output_cursor,False)
            try:prepared=self._wilson_prepare(job,result)
            except wc.ContractError:raise
            except Exception as exc:raise wc.ContractError("result",str(exc)) from exc
            return {"wilson_job_id":int(job_id),"status":job["status"],"preflight":True,"completed":False,"normalized_result":prepared,"submission_sha256":digest}
        if control=="CHECKPOINT":
            draft=self._wilson_draft(job_id,digest,result,output_cursor,False,"CHECKPOINT")
            return {"wilson_job_id":int(job_id),"status":job["status"],"completed":False,"draft_id":draft,"submission_sha256":digest}
        if job["status"]!="CLAIMED":wc.fail("job_id","Wilson job is not claimed")
        draft=self._wilson_draft(job_id,digest,result,output_cursor,failed,"RECEIVED")
        try:
            cursor=self._wilson_cursor(job,output_cursor,failed)
            if failed:
                if result.get("terminal_failure_class") not in ("OWNER_CANCELLED","IRRECOVERABLE_SOURCE_UNAVAILABLE","UNRECOVERABLE_RESEARCH_FAILURE") or not str(result.get("terminal_failure_reason") or "").strip():
                    wc.fail("result.terminal_failure_class","terminal failure requires classified irrecoverable reason; correct/retry or checkpoint instead")
                prepared=result
            else:
                prepared=self._wilson_prepare(job,result)
            return self.wilson_complete(job_id,prepared,cursor,failed=failed,submission_sha256=digest,draft_id=draft)
        except Exception as exc:
            self._wilson_draft(job_id,digest,result,output_cursor,failed,"REJECTED",str(exc)[:2000])
            if isinstance(exc,wc.ContractError):raise
            raise wc.ContractError("result",str(exc)) from exc

    def enqueue_wilson_recovery(self, original_job_id:int)->int:
        original=self.wilson_get(original_job_id)
        if not original or original["status"]!="FAILED":raise RuntimeError("recovery requires historical FAILED job")
        existing=self.conn.execute("SELECT wilson_job_id FROM doctor_v2_wilson_jobs WHERE json_extract(batch_json,'$.recovery_of_job_id')=? ORDER BY wilson_job_id DESC LIMIT 1",(int(original_job_id),)).fetchone()
        if existing:return int(existing[0])
        batch={**original["batch"],"recovery_of_job_id":int(original_job_id),"knowledge_loop_contract_version":3}
        return self.enqueue_wilson(original["mode"],batch,original.get("input_cursor"))

    def wilson_complete(self, job_id:int, result:dict[str,Any], output_cursor:str|None=None, *, failed:bool=False, submission_sha256:str, draft_id:int)->dict[str,Any]:
        r=self.conn.execute("select * from doctor_v2_wilson_jobs where wilson_job_id=?",(int(job_id),)).fetchone()
        if not r or r["status"]!="CLAIMED": raise RuntimeError("Wilson job is not claimed")
        batch=self._loads(r["batch_json"])
        required=[x for x in (batch.get("required_validations") or []) if isinstance(x,dict)]
        validations=[x for x in (result.get("validations") or []) if isinstance(x,dict)]
        if required and not failed:
            for req in required:
                pid=str(req.get("protocol_id") or "")
                episode=str(req.get("episode_key") or "")
                got=next((x for x in validations if str(x.get("protocol_id") or "")==pid and str(x.get("episode_key") or "")==episode),None)
                if got is None:
                    raise RuntimeError(f"Wilson must return required Field validation {pid}/{episode}")
                if bool(got.get("success")) != bool(req.get("success")) or bool(got.get("verified")) != bool(req.get("verified")):
                    raise RuntimeError("Wilson cannot rewrite Field success/verify facts")
                if str(got.get("source") or "").upper() not in {"INTERNAL","INTERNAL_FIELD","FIELD_CASE"}:
                    raise RuntimeError("required Field validation must remain internal evidence")
                got.setdefault("patient_id",req.get("patient_id"))
                got.setdefault("field_case_id",req.get("field_case_id"))
                got.setdefault("evidence",req.get("evidence") or {})

        validation_results=[]
        governance_results=[]
        publication_queue=[]
        persisted_cursor=None

        # All knowledge mutations and Wilson job/cursor completion are one SQLite
        # transaction. A late failure must leave both knowledge and job state unchanged.
        wilson_library_updates=0
        with self.conn:
            if not failed:
                wilson_library_updates=self.knowledge_library.persist_wilson_updates(
                    int(job_id), [x for x in (result.get("library_updates") or []) if isinstance(x,dict)]
                )
                candidates=result.get("protocol_candidates")
                if isinstance(candidates,list):
                    for item in candidates:
                        if not isinstance(item,dict):continue
                        pid=str(item.get("protocol_id") or "").strip()
                        if not pid:continue
                        origin=str(item.get("origin") or ("EXTERNAL_WILSON" if r["mode"]=="NIGHTLY_RESEARCH" else "INTERNAL_FIELD")).upper()
                        if origin not in {"INTERNAL_FIELD","EXTERNAL_WILSON"}:
                            origin="INTERNAL_FIELD"
                        self.store.upsert_protocol_candidate(
                            protocol_id=pid,
                            origin=origin,
                            disease_id=str(item.get("disease_id") or "") or None,
                            candidate=item,
                            manage_transaction=False,
                        )
                for item in validations:
                    source=str(item.get("source") or "").upper()
                    internal=bool(item.get("internal_verified")) or source in {"INTERNAL","INTERNAL_FIELD","FIELD_CASE"}
                    if not internal:
                        continue
                    pid=str(item.get("protocol_id") or "").strip()
                    episode=str(item.get("episode_key") or "").strip()
                    if not pid or not episode:continue
                    exists=self.conn.execute("select 1 from doctor_v2_protocol_candidates where protocol_id=?",(pid,)).fetchone()
                    if not exists:continue
                    vr=self.store.record_protocol_validation(
                        protocol_id=pid,
                        episode_key=episode,
                        success=bool(item.get("success")),
                        verified=bool(item.get("verified")),
                        evidence=dict(item.get("evidence") or {}),
                        installation_id_hash=item.get("installation_id_hash"),
                        patient_id=item.get("patient_id"),
                        field_case_id=item.get("field_case_id"),
                        manage_transaction=False,
                    )
                    validation_results.append({"protocol_id":pid,"episode_key":episode,**vr})
                actions=[x for x in (result.get("candidate_actions") or []) if isinstance(x,dict)]
                governed:set[str]=set()
                for action in actions:
                    pid=str(action.get("protocol_id") or "").strip()
                    op=str(action.get("action") or "").upper()
                    if not pid or op not in {"SUSPEND","REVISE"}:
                        continue
                    current=self.store.protocol_candidate(pid)
                    if not current:
                        continue
                    governed.add(pid)
                    if op=="SUSPEND":
                        blocker_class=str(action.get("blocker_class") or "").upper().strip()
                        reason=str(action.get("reason") or "").strip()
                        self.store.suspend_protocol_candidate(
                            protocol_id=pid, blocker_class=blocker_class, reason=reason,
                            evidence=action.get("evidence"), manage_transaction=False,
                        )
                        governance_results.append({
                            "protocol_id":pid,"action":"SUSPEND",
                            "blocker_class":blocker_class,"reason":reason[:1000],
                        })
                    else:
                        replacement=action.get("replacement_candidate")
                        if not isinstance(replacement,dict):
                            raise RuntimeError("REVISE requires replacement_candidate")
                        new_pid=str(replacement.get("protocol_id") or "").strip()
                        if not new_pid or new_pid==pid:
                            raise RuntimeError("REVISE requires a new protocol_id")
                        disease_id=str(replacement.get("disease_id") or current.get("disease_id") or "") or None
                        revise_reason=str(action.get("reason") or "").strip() or f"Superseded by Wilson revision {new_pid}"
                        self.store.suspend_protocol_candidate(
                            protocol_id=pid,
                            blocker_class="SUPERSEDED_BY_REVISION",
                            reason=revise_reason,
                            evidence={
                                "replacement_protocol_id":new_pid,
                                "wilson_job_id":int(job_id),
                                "source_evidence":action.get("evidence") if isinstance(action.get("evidence"),(dict,list)) else {},
                            },
                            manage_transaction=False,
                        )
                        self.conn.execute(
                            """insert into doctor_v2_protocol_candidates(protocol_id,origin,state,disease_id,candidate_json)
                               values(?, ?, 'CANDIDATE', ?, ?)""",
                            (new_pid,str(replacement.get("origin") or current.get("origin") or "INTERNAL_FIELD"),disease_id,self._j(replacement)),
                        )
                        governance_results.append({"protocol_id":pid,"action":"REVISE","replacement_protocol_id":new_pid})
                for vr in validation_results:
                    pid=str(vr.get("protocol_id") or "")
                    if bool(vr.get("publication_ready")) and pid not in governed:
                        publication_queue.append(self.store.enqueue_publication_review(
                            pid,int(job_id),{"validation":vr,"wilson_result":dict(result or {})},
                            manage_transaction=False,
                        ))

            status="FAILED" if failed else "DONE"
            # Visible to the derived index inside this SAME transaction only.
            # Any rebuild/receipt failure rolls back job state, science and cursor.
            self.conn.execute("update doctor_v2_wilson_jobs set status=?,result_json=?,output_cursor=?,completed_at=CURRENT_TIMESTAMP where wilson_job_id=?",(status,self._j(result),output_cursor,int(job_id)))
            library_rebuild={"ok":True,"skipped":True}
            if not failed:
                library_rebuild=self.knowledge_library.rebuild(manage_transaction=False)
                if not library_rebuild.get("ok"):raise RuntimeError("Knowledge Library rebuild failed")
            cursor_to=batch.get("cursor_to") if isinstance(batch,dict) else None
            if not failed and cursor_to is not None:
                try:
                    persisted_cursor=str(int(cursor_to))
                except Exception:
                    persisted_cursor=None
                if persisted_cursor is not None:
                    self.conn.execute("insert into doctor_v2_wilson_cursors(stream,cursor_value) values('FIELD_CASE_REPORTS',?) on conflict(stream) do update set cursor_value=CASE WHEN CAST(excluded.cursor_value AS INTEGER)>CAST(cursor_value AS INTEGER) THEN excluded.cursor_value ELSE cursor_value END,updated_at=CURRENT_TIMESTAMP",(persisted_cursor,))
            if not failed and r["mode"]=="NIGHTLY_RESEARCH" and output_cursor:
                self.conn.execute("insert into doctor_v2_wilson_cursors(stream,cursor_value) values('EXTERNAL_RESEARCH',?) on conflict(stream) do update set cursor_value=MAX(cursor_value,excluded.cursor_value),updated_at=CURRENT_TIMESTAMP",(output_cursor,))
            receipt={
                "wilson_job_id":int(job_id),"status":status,"completed":True,
                "submission_sha256":submission_sha256,"draft_id":draft_id,
                "wilson_library_updates":int(wilson_library_updates),
                "knowledge_library":library_rebuild,"output_cursor":output_cursor,
                "persisted_field_case_cursor":persisted_cursor,
                "validation_results":validation_results,"governance_results":governance_results,
                "publication_queue":publication_queue,
                "protocol_ids":[p["protocol_id"] for p in result.get("protocol_candidates",[]) if isinstance(p,dict)],
                "recovery_of_job_id":batch.get("recovery_of_job_id"),
            }
            self.conn.execute("INSERT INTO doctor_wilson_commit_receipts(wilson_job_id,submission_sha256,receipt_json) VALUES(?,?,?)",(int(job_id),submission_sha256,self._j(receipt)))
            self.conn.execute("UPDATE doctor_wilson_submission_drafts SET state='COMMITTED',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE draft_id=?",(int(draft_id),))
        if not failed:
            self.knowledge_library_status=library_rebuild
            self.knowledge_library_error=""
        return receipt

    @staticmethod
    def _normalize_field_case_cursor(value:Any)->int:
        text=str(value or "").strip()
        if text.isdigit():
            return int(text)
        tail=text.rsplit(":",1)[-1].strip() if text else ""
        if tail.isdigit():
            return int(tail)
        return 0

    def ensure_wilson_baseline(self)->str:
        r=self.conn.execute("select cursor_value from doctor_v2_wilson_cursors where stream='FIELD_CASE_REPORTS'").fetchone()
        if r:
            raw=str(r[0])
            normalized=str(self._normalize_field_case_cursor(raw))
            if raw != normalized:
                with self.conn:
                    self.conn.execute("update doctor_v2_wilson_cursors set cursor_value=?,updated_at=CURRENT_TIMESTAMP where stream='FIELD_CASE_REPORTS'",(normalized,))
            return normalized
        max_case=self.conn.execute("select coalesce(max(case_id),0) from doctor_cases where outcome is not null").fetchone()[0]
        with self.conn:
            self.conn.execute("insert into doctor_v2_wilson_cursors(stream,cursor_value) values('FIELD_CASE_REPORTS',?)",(str(max_case),))
        return str(max_case)

    def build_hourly_wilson_batch(self)->dict[str,Any]|None:
        cursor=self._normalize_field_case_cursor(self.ensure_wilson_baseline())
        rows=[dict(r) for r in self.conn.execute("select case_id,client_id,source_key,summary,disease_id,state,outcome,result_json,updated_at from doctor_cases where outcome is not null and case_id>? order by case_id",(cursor,))]
        from routing_identity import quarantine_ids
        held=quarantine_ids(self.conn)
        rows=[r for r in rows if int(r["case_id"]) not in held]
        if not rows:return None
        for r in rows:r["result"]=self._loads(r.pop("result_json",None))
        return {
            "knowledge_loop_contract_version":3,
            "reason":"FIELD_CASE_REPORT_REVIEW",
            "cursor_from":cursor,
            "cursor_to":max(r["case_id"] for r in rows),
            "case_reports":rows,
        }

    def recover_stale_compat_dialogs(self)->list[dict[str,Any]]:
        retired=[]
        rows=[dict(r) for r in self.conn.execute(
            "select dialog_id,role,assignment_id,generation from doctor_v2_web_dialogs where state='OPEN' and role in ('HOUSE','WILSON') order by role,assignment_id,generation desc"
        )]
        latest_by_assignment={}
        for row in rows:
            key=(str(row.get("role") or ""),str(row.get("assignment_id") or ""))
            latest_by_assignment.setdefault(key,row)
        for row in rows:
            role=str(row.get("role") or "")
            assignment=str(row.get("assignment_id") or "")
            dialog_id=str(row.get("dialog_id") or "")
            try: job_id=int(assignment.split(":",1)[1])
            except Exception: job_id=0
            status="MISSING"
            if role=="WILSON" and job_id:
                j=self.conn.execute("select status from doctor_v2_wilson_jobs where wilson_job_id=?",(job_id,)).fetchone()
                status=str(j[0]) if j else "MISSING"
                terminal=status in {"DONE","FAILED","MISSING"}
            elif role=="HOUSE" and job_id:
                j=self.conn.execute("select status from doctor_v2_house_jobs where house_job_id=?",(job_id,)).fetchone()
                status=str(j[0]) if j else "MISSING"
                terminal=status in {"DONE","CANCELLED","MISSING"}
            else:
                terminal=False
            latest=latest_by_assignment.get((role,assignment)) or {}
            duplicate=(not terminal and str(latest.get("dialog_id") or "")!=dialog_id)
            if not terminal and not duplicate:
                continue
            with self.conn:
                self.conn.execute(
                    "update doctor_v2_web_sessions set ended_at=CURRENT_TIMESTAMP,end_reason=? where dialog_id=? and ended_at is null",
                    ("NATURAL" if terminal else "ERROR",dialog_id),
                )
                self.conn.execute(
                    "update doctor_v2_web_dialogs set state=?,closed_at=CURRENT_TIMESTAMP where dialog_id=? and state='OPEN'",
                    ("CLOSED_NATURAL" if terminal else "CLOSED_LIMIT",dialog_id),
                )
            retired.append({
                "role":role,"assignment_id":assignment,"dialog_id":dialog_id,
                "generation":int(row.get("generation") or 0),"job_status":status,
                "reason":"TERMINAL_JOB" if terminal else "DUPLICATE_OPEN_DIALOG",
            })
        return retired

    def recover_stranded_house_wilson(self)->list[dict[str,Any]]:
        recovered=[]
        for role,prefix,table,idcol in (
            ("HOUSE","house:","doctor_v2_house_jobs","house_job_id"),
            ("WILSON","wilson:","doctor_v2_wilson_jobs","wilson_job_id"),
        ):
            slots=list(self.conn.execute(
                "select slot_id,assignment_id,updated_at from doctor_v2_role_slots where role=? and state='BUSY'",
                (role,),
            ))
            for slot in slots:
                assignment=str(slot["assignment_id"] or "")
                if not assignment.startswith(prefix):
                    continue
                try: job_id=int(assignment.split(":",1)[1])
                except Exception: continue
                job=self.conn.execute(f"select status from {table} where {idcol}=?",(job_id,)).fetchone()
                job_status=str(job["status"]) if job else "MISSING"
                if job_status=="CLAIMED":
                    dialog=self.current_dialog(role,assignment)
                    if dialog and str(dialog.get("state") or "")=="OPEN":
                        continue
                elif job_status=="WAITING":
                    # WAITING+BUSY is normal while _dispatch_new is still creating
                    # the Web dialog.  Treat it as stranded only after the normal
                    # Call Lab dispatch window has elapsed.  This prevents the
                    # recovery loop from spawning duplicate pre-claim dispatches.
                    try:
                        slot_updated=datetime.fromisoformat(str(slot["updated_at"] or "").replace(" ","T",1))
                        if slot_updated.tzinfo is None:
                            slot_updated=slot_updated.replace(tzinfo=UTC)
                        stale=(datetime.now(UTC)-slot_updated).total_seconds() >= 130
                    except Exception:
                        stale=True
                    if not stale:
                        continue
                # A stale BUSY/WAITING slot, or BUSY slot whose job is already
                # terminal/missing, is stranded and can be released safely.
                with self.conn:
                    if job_status=="CLAIMED":
                        if role=="HOUSE":
                            self.conn.execute(
                                "update doctor_v2_house_jobs set status='WAITING',claimed_dialog_id=NULL,claimed_at=NULL where house_job_id=? and status='CLAIMED'",
                                (job_id,),
                            )
                        else:
                            self.conn.execute(
                                "update doctor_v2_wilson_jobs set status='WAITING' where wilson_job_id=? and status='CLAIMED'",
                                (job_id,),
                            )
                    self.conn.execute(
                        "update doctor_v2_role_slots set state='FREE',assignment_id=NULL,updated_at=CURRENT_TIMESTAMP where slot_id=? and assignment_id=?",
                        (str(slot["slot_id"]),assignment),
                    )
                recovered.append({"role":role,"assignment_id":assignment,"job_id":job_id,"job_status":job_status})
        return recovered

    def has_open_wilson_mode(self,mode:str)->bool:
        return self.conn.execute("select 1 from doctor_v2_wilson_jobs where mode=? and status in ('WAITING','CLAIMED') limit 1",(mode,)).fetchone() is not None
