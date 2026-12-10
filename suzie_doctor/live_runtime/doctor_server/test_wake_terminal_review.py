import json,sqlite3,unittest
from datetime import datetime,timezone,timedelta
from wake_terminal_review import expired_readonly_case,house_terminal_proof,review_last_house

class TestTerminal(unittest.TestCase):
    def setUp(self):
        self.s=sqlite3.connect(':memory:');self.l=sqlite3.connect(':memory:')
        self.addCleanup(self.s.close);self.addCleanup(self.l.close)
        self.now=datetime.now(timezone.utc)
        self.s.executescript("""
        CREATE TABLE doctor_sessions(session_id,status,current_case_id,dialog_id,dispatch_job_id);
        CREATE TABLE doctor_client_commands(case_id,tool_name,status,execution_state,arguments_json,client_id);
        CREATE TABLE doctor_v2_role_slots(role,state);
        CREATE TABLE doctor_v2_web_dialogs(role,state);
        CREATE TABLE doctor_v2_house_jobs(house_job_id,status,patient_id,card_version,completed_at);
        CREATE TABLE doctor_v2_house_decisions(decision_id,house_job_id,patient_id,card_version,decision);
        CREATE TABLE doctor_v2_field_queue(source_house_decision_id,patient_id,legacy_case_id);
        INSERT INTO doctor_sessions VALUES('s','BUSY',42,'wake:call','call');
        INSERT INTO doctor_v2_house_jobs VALUES(11,'DONE','p',1,'completed');
        INSERT INTO doctor_v2_house_decisions VALUES(12,11,'p',1,'OBSERVE');
        """)
        self.l.executescript("""
        CREATE TABLE delivery(request_key,role,state,call_id,created);
        CREATE TABLE assigned(request_key,role,job_id,deadline);
        CREATE TABLE failed_house_review(request_key PRIMARY KEY,reviewed_at,evidence);
        INSERT INTO delivery VALUES('red','red','FAILED','call','first');
        INSERT INTO delivery VALUES('house','house','FAILED','house-call','second');
        """)
        self.l.executemany('INSERT INTO assigned VALUES(?,?,?,?)', [('red','red',42,self.now.timestamp()-60),('house','house',11,self.now.timestamp()-60)])
        self.c={'case_id':42,'client_id':'p','dialog_id':'wake:call','doctor_session_id':'s','state':'VERIFYING','lease_expires':(self.now-timedelta(seconds=30)).isoformat()}
        self.s.execute('INSERT INTO doctor_client_commands VALUES(42,?,?,?,?,?)',('doctor.diagnose','COMPLETED','REQUESTED',json.dumps({'execute':False,'evidence':{'routing_intent':'FIELD_CASE_DIAGNOSTIC','field_case_id':42}}),'p'))
    def red(self):return expired_readonly_case(self.s,self.l,self.c,self.now)
    def house(self):return house_terminal_proof(self.s,self.l,'house',self.now)
    def test_verifying_read_only(self):self.assertTrue(self.red())
    def test_claimed_read_only(self):
        self.c['state']='CLAIMED';self.assertTrue(self.red())
    def test_treating_not_eligible(self):
        self.c['state']='TREATING';self.assertFalse(self.red())
    def test_fresh_lease(self):
        self.c['lease_expires']=(self.now+timedelta(seconds=30)).isoformat();self.assertFalse(self.red())
    def test_wrong_client(self):
        self.s.execute("UPDATE doctor_client_commands SET client_id='other'");self.assertFalse(self.red())
    def test_wrong_case(self):
        self.s.execute("UPDATE doctor_client_commands SET arguments_json=?",(json.dumps({'execute':False,'evidence':{'routing_intent':'FIELD_CASE_DIAGNOSTIC','field_case_id':43}}),));self.assertFalse(self.red())
    def test_uncertain_execution(self):
        self.s.execute("UPDATE doctor_client_commands SET execution_state='EXECUTED'");self.assertFalse(self.red())
    def test_pending_command(self):
        self.s.execute("UPDATE doctor_client_commands SET status='CLAIMED'");self.assertFalse(self.red())
    def test_other_call(self):
        self.l.execute("INSERT INTO delivery VALUES('other','red','ACCEPTED','other-call','third')")
        self.l.execute("INSERT INTO assigned VALUES('other','red',42,0)");self.assertFalse(self.red())
    def test_wrong_session(self):
        self.s.execute("UPDATE doctor_sessions SET dispatch_job_id='other'");self.assertFalse(self.red())
    def test_house_review_preserves_transport(self):
        self.assertEqual(self.house()['decisions'],[{'house_job_id':11,'decision_id':12}])
        self.assertTrue(review_last_house(self.s,self.l,self.now))
        self.assertFalse(review_last_house(self.s,self.l,self.now))
        self.assertEqual(self.l.execute("SELECT state FROM delivery WHERE request_key='house'").fetchone()[0],'FAILED')
    def test_house_incomplete(self):
        self.s.execute("UPDATE doctor_v2_house_jobs SET status='WAITING'");self.assertIsNone(self.house())
    def test_house_wrong_patient(self):
        self.s.execute("UPDATE doctor_v2_house_decisions SET patient_id='other'");self.assertIsNone(self.house())
    def test_house_duplicate_decision(self):
        self.s.execute("INSERT INTO doctor_v2_house_decisions VALUES(13,11,'p',1,'OBSERVE')");self.assertIsNone(self.house())
    def test_house_missing_dispatch(self):
        self.s.execute("UPDATE doctor_v2_house_decisions SET decision='DISPATCH_SUZIE'");self.assertIsNone(self.house())
    def test_house_active_dialog(self):
        self.s.execute("INSERT INTO doctor_v2_web_dialogs VALUES('HOUSE','OPEN')");self.assertIsNone(self.house())
    def test_house_deadline(self):
        self.l.execute("UPDATE assigned SET deadline=? WHERE role='house'",(self.now.timestamp()+60,));self.assertIsNone(self.house())
if __name__=='__main__':unittest.main()
