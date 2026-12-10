import json,sqlite3,unittest
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from case_journal import CaseJournal
from command_bridge import ClientCommandBridge
from doctor_v2_store import DoctorV2Store
from validation_evidence import assess,rows,statistics,library_disposition

def fixture(db,cid,patient,pid,success,verified=True,performed=True,simulated=False,attempted=True):
    """Populate isolated ledger with a synthetic completed exact-case receipt."""
    ts=datetime.now(timezone.utc).isoformat()
    eid=f"field:{cid}";cmd=f"synthetic-command-{cid}"
    evidence={"signed_command_id":cmd}
    report={"protocol_id":pid,"episode_key":eid,"patient_id":patient,"field_case_id":str(cid),"success":success,"verified":verified,
      "attempted":attempted,"independent_diagnosis_performed":True,"disease_confirmed":True,"applicable":True,"risk_decision":"PROCEED",
      "treatment_result":"SUCCESS" if success else "FAILED","verify_result":"PASS" if success else "FAIL","continued_case_diagnosis":not success,"evidence":evidence}
    p={"house_directive":"VALIDATE_FIRST","experimental_protocol_id":pid}
    db.execute("INSERT INTO doctor_cases(case_id,client_id,source_key,state,problem_json,created_at,updated_at,closed_at,outcome,result_json) VALUES(?,?,?,'RESOLVED',?,?,?,?,?,?)",
       (cid,patient,f"synthetic-{cid}",json.dumps(p),ts,ts,ts,"RESOLVED",json.dumps({"experimental_validation":report})))
    args={"execute":True,"evidence":{"field_case_id":cid,"experimental_protocol_id":pid,"routing_intent":"FIELD_EXPERIMENTAL_VALIDATION"}}
    ctx={"source":"doctor_ai","case_id":cid}
    execution={"protocol_id":pid,"protocol_run_id":f"synthetic-run-{cid}","execution_actor":"field_suzie","simulated":simulated,
        "result":"SUCCESS" if success else "FAILED","verify_performed":performed,"verify_passed":success if performed else None,
        "verify":[{"ok":success}] if performed else [],"treatment":[{"ok":True}]}
    db.execute("INSERT INTO doctor_client_commands(command_id,client_id,case_id,tool_name,arguments_json,trusted_context_json,status,created_at,completed_at,result_json) VALUES(?,?,?,'doctor.diagnose',?,?,'COMPLETED',?,?,?)",
       (cmd,patient,cid,json.dumps(args),json.dumps(ctx),ts,ts,json.dumps({"execution_results":[execution]})))
    db.commit()
    return report

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        path=Path(self.tmp.name)/"fixture.sqlite3";CaseJournal(path).conn.close();ClientCommandBridge(path).conn.close()
        self.store=DoctorV2Store(path,Path(__file__).with_name("doctor_v2_schema.sql"));self.store.install_schema();self.addCleanup(self.store.close)
        self.db=self.store.conn
        self.store.upsert_protocol_candidate(protocol_id="synthetic-protocol",origin="INTERNAL_FIELD",disease_id="synthetic-disease",candidate={"protocol_id":"synthetic-protocol","disease_id":"synthetic-disease"})
    def add(self,cid,success,**kw):
        p=kw.pop("patient","patient-"+str(cid))
        v=fixture(self.db,cid,p,"synthetic-protocol",success,**kw)
        return self.store.record_protocol_validation(protocol_id=v["protocol_id"],episode_key=v["episode_key"],success=v["success"],verified=v["verified"],evidence=v["evidence"],patient_id=p,field_case_id=str(cid))
    def test_three_independent(self):
        for n in range(1,4):self.assertEqual(self.add(n,True)["verified_successes"],n)
        self.assertEqual(self.store.protocol_candidate("synthetic-protocol")["state"],"VALIDATED_3_3")
        self.store.enqueue_publication_review("synthetic-protocol",99,{})
    def test_same_patient_not_independent(self):
        self.add(1,True,patient="same");self.assertEqual(self.add(2,True,patient="same")["verified_successes"],1)
    def test_verified_failure(self):self.assertEqual(self.add(1,False)["eligible_negative_episodes"],1)
    def test_blocked_not_negative(self):
        s=self.add(1,False,performed=False);self.assertEqual(s["raw_negative_episodes"],1);self.assertEqual(s["negative_episodes"],0);self.assertEqual(s["evidence_dispositions"],{"EXECUTION_OR_PRECONDITION_BLOCKED":1})
    def test_simulated(self):self.assertEqual(self.add(1,True,simulated=True)["verified_successes"],0)
    def test_unverified(self):self.assertEqual(self.add(1,False,verified=False)["negative_episodes"],0)
    def test_observation(self):self.assertEqual(self.add(1,False,attempted=False)["negative_episodes"],0)
    def test_quarantine(self):
        self.add(1,False);self.db.execute("INSERT INTO doctor_v2_meta(key,value) VALUES('routing_review_case:1','REVIEW')")
        s=statistics(self.db,"synthetic-protocol");self.assertEqual(s["quarantined_negative_episodes"],1);self.assertEqual(s["negative_episodes"],0)
    def test_quarantine_revokes_derived_stage(self):
        for n in range(1,4):self.add(n,True)
        self.db.execute("INSERT INTO doctor_v2_meta(key,value) VALUES('routing_review_case:1','REVIEW')")
        self.assertEqual(self.store.protocol_candidate("synthetic-protocol")["state"],"VALIDATED_2_3")
        with self.assertRaises(Exception):self.store.enqueue_publication_review("synthetic-protocol",99,{})
    def test_wrong_patient(self):
        self.add(1,True);self.db.execute("UPDATE doctor_client_commands SET client_id='other'");self.assertEqual(statistics(self.db,"synthetic-protocol")["verified_successes"],0)
    def test_no_ledger(self):
        self.add(1,True);self.db.execute("DELETE FROM doctor_client_commands");self.assertEqual(statistics(self.db,"synthetic-protocol")["verified_successes"],0)
    def test_no_anonymous_credit(self):
        s=self.store.record_protocol_validation(protocol_id="synthetic-protocol",episode_key="anonymous",success=True,verified=True,evidence={})
        self.assertEqual(s["verified_successes"],0);self.assertFalse(s["publication_ready"])
    def test_library(self):
        self.assertEqual(library_disposition(self.db,{"source_kind":"VALIDATION_EPISODE","source_ref":"1"},{"1":"OBSERVATION_ONLY"},set()),"OBSERVATION_ONLY")
        self.assertEqual(library_disposition(self.db,{"source_kind":"WILSON_SCIENCE","knowledge_type":"NEGATIVE_EVIDENCE","provenance_json":json.dumps({"internal_case_ids":[42],"source_scope":"INTERNAL"})},{},{42}),"ROUTING_QUARANTINE")
        self.assertEqual(library_disposition(self.db,{"source_kind":"WILSON_SCIENCE","knowledge_type":"NEGATIVE_EVIDENCE","provenance_json":json.dumps({"source_scope":"INTERNAL"})},{},set()),"OPERATIONAL_REFERENCE")
if __name__=="__main__":unittest.main()
