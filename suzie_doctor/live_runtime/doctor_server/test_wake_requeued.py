"""Read-only recovery proofs: synthetic journal and ledger, no device calls."""
import json,sqlite3,unittest
from datetime import datetime,timezone,timedelta
from wake_recovery import assess

class TestRequeued(unittest.TestCase):
    def setUp(self):
        self.s=sqlite3.connect(":memory:");self.l=sqlite3.connect(":memory:")
        self.addCleanup(self.s.close);self.addCleanup(self.l.close)
        self.l.row_factory=sqlite3.Row
        self.now=datetime.now(timezone.utc)
        self.s.executescript("""
        CREATE TABLE doctor_cases(case_id,state,dialog_id,lease_expires,doctor_session_id,closed_at,outcome,claim_token_hash,dispatch_token);
        CREATE TABLE doctor_sessions(session_id,status,current_case_id,closed_at,dialog_id,dispatch_job_id);
        CREATE TABLE doctor_journal_events(seq INTEGER PRIMARY KEY,case_id,session_id,action,detail_json);
        CREATE TABLE doctor_client_commands(case_id,tool_name,status,execution_state,arguments_json);
        INSERT INTO doctor_cases VALUES(42,'FOR_SUZIE',NULL,NULL,NULL,NULL,NULL,NULL,NULL);
        INSERT INTO doctor_journal_events VALUES(1,42,NULL,'CASE_ESCALATED_TO_SUZIE','{}');
        """)
        self.l.executescript("CREATE TABLE delivery(request_key,role,state,call_id); CREATE TABLE assigned(request_key,role,job_id,deadline); INSERT INTO delivery VALUES('synthetic','red','EXEC_TIMEOUT','synthetic-call');")
        self.l.execute("INSERT INTO assigned VALUES('synthetic','red',42,?)",(self.now.timestamp()-1,))
        self.row={"id":"synthetic-call","request_key":"synthetic","explicit_waiting":True,"delivery_reconciled":True}
    def release(self):
        self.s.execute("INSERT INTO doctor_sessions VALUES('sid','EXPIRED',NULL,'closed','wake:synthetic-call','synthetic-call')")
        for n,action,details in [(2,"WEB_DIALOG_ASSIGNED",{"dialog_id":"wake:synthetic-call","dispatch_job_id":"synthetic-call"}),(3,"CASE_CLAIMED",{}),(4,"DOCTOR_SESSION_EXPIRED",{"reason":"claim_lease_expired"}),(5,"CASE_REQUEUED_STALE_SESSION",{"reason":"claim_lease_expired"})]:
            self.s.execute("INSERT INTO doctor_journal_events VALUES(?,42,'sid',?,?)",(n,action,json.dumps(details)))
    def result(self):return assess(self.s,self.l,self.row,self.now)[2]
    def test_never_assigned(self):self.assertIsNone(self.result())
    def test_exact_released(self):self.release();self.assertIsNone(self.result())
    def test_wrong_dialog(self):
        self.release();self.s.execute("UPDATE doctor_sessions SET dialog_id='wake:other'");self.assertIsNotNone(self.result())
    def test_missing_claim(self):
        self.release();self.s.execute("DELETE FROM doctor_journal_events WHERE action='CASE_CLAIMED'");self.assertIsNotNone(self.result())
    def test_live_owner(self):
        self.release();self.s.execute("UPDATE doctor_cases SET claim_token_hash='held'");self.assertIsNotNone(self.result())
    def test_mutating_command(self):
        self.release();self.s.execute("INSERT INTO doctor_client_commands VALUES(42,'doctor.action.request','COMPLETED','REQUESTED','{}')");self.assertIsNotNone(self.result())
    def test_read_only_command(self):
        self.release();self.s.execute("INSERT INTO doctor_client_commands VALUES(42,'doctor.diagnose','COMPLETED','REQUESTED',?)",(json.dumps({"execute":False,"evidence":{"routing_intent":"FIELD_CASE_DIAGNOSTIC","field_case_id":42}}),));self.assertIsNone(self.result())
    def test_never_claimed_with_command(self):
        self.s.execute("INSERT INTO doctor_client_commands VALUES(42,'doctor.suite','COMPLETED','REQUESTED','{}')");self.assertIsNotNone(self.result())
    def test_unreconciled(self):self.row["delivery_reconciled"]=False;self.assertIsNotNone(self.result())
    def test_other_assignment(self):
        self.l.execute("INSERT INTO delivery VALUES('other','red','ACCEPTED','other-call')");self.l.execute("INSERT INTO assigned VALUES('other','red',42,0)");self.assertIsNotNone(self.result())
if __name__=="__main__":unittest.main()
