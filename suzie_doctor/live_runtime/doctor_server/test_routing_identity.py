"""Synthetic regression checks; no real patient data or service calls."""
import json
import sqlite3
import unittest
from datetime import datetime, timezone, timedelta
from routing_identity import anchor, canonical_key, criterion, validate_case_route, quarantine_ids
from wake_recovery import assess

def dump(x):
    return json.dumps(x)

class RouteTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        self.db.executescript("""
        CREATE TABLE doctor_v2_meta(key,value);
        CREATE TABLE doctor_cases(case_id,client_id,source_key,problem_json);
        CREATE TABLE doctor_v2_house_decisions(decision_id,house_job_id);
        CREATE TABLE doctor_v2_house_jobs(house_job_id,patient_id,trigger_event_id);
        CREATE TABLE doctor_v2_patient_events(event_id,patient_id,fingerprint,payload_json);
        CREATE TABLE doctor_v2_field_queue(legacy_case_id,source_house_decision_id,status);
        """)
        self.e={'kind':'ha_runtime_error','logger':'homeassistant.components.automation.example',
                'message':'Entity media_player.example does not support action media_player.turn_on'}
        self.key=canonical_key('raw-a',self.e)
        self.p={'house_decision_id':1,'house_job_id':1,'trigger_event_id':1,'problem_key':'raw-a','canonical_problem_key':self.key}
        self.db.execute('INSERT INTO doctor_cases VALUES (1,?,?,?)',('synthetic-client','v2-house-decision:1',dump(self.p)))
        self.add_event(1,'raw-a',self.e)
    def add_event(self,i,fp,e,patient='synthetic-client'):
        self.db.execute('INSERT INTO doctor_v2_patient_events VALUES (?,?,?,?)',(i,patient,fp,dump({'evidence':e})))
        self.db.execute('INSERT INTO doctor_v2_house_jobs VALUES (?,?,?)',(i,patient,i))
        self.db.execute('INSERT INTO doctor_v2_house_decisions VALUES (?,?)',(i,i))
        self.db.execute("INSERT INTO doctor_v2_field_queue VALUES (1,?,'ASSIGNED')",(i,))
    def test_primary(self):
        self.assertTrue(validate_case_route(self.db,1))
    def test_equivalent_wrapper(self):
        self.add_event(2,'raw-b',{**self.e,'message':'Automation wrapper: '+self.e['message']})
        self.assertTrue(validate_case_route(self.db,1))
    def test_unrelated_problem(self):
        self.add_event(2,'raw-b',{**self.e,'logger':'homeassistant.components.automation.other'})
        self.assertFalse(validate_case_route(self.db,1))
    def test_cross_client(self):
        self.add_event(2,'raw-b',self.e,'other-client')
        self.assertFalse(validate_case_route(self.db,1))
    def test_wrong_repair(self):
        p={**self.p,'active_repair':{'problem_key':'repair:unrelated'}}
        self.db.execute('UPDATE doctor_cases SET problem_json=?',(dump(p),))
        self.assertFalse(validate_case_route(self.db,1))
    def test_quarantine(self):
        self.db.execute("INSERT INTO doctor_v2_meta VALUES ('routing_review_case:1','pending')")
        self.assertEqual(quarantine_ids(self.db),{1})
        self.assertFalse(validate_case_route(self.db,1))
    def test_anchor_and_criterion(self):
        self.assertEqual(anchor({'evidence':{'message':'original','related_findings':[{'repair':'unrelated'}]}}),{'evidence':{'message':'original'}})
        self.assertEqual(criterion('raw-a',self.e)['type'],'ha_runtime_function')

class WakeTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.source=sqlite3.connect(':memory:');self.addCleanup(self.source.close)
        self.ledger=sqlite3.connect(':memory:');self.addCleanup(self.ledger.close);self.ledger.row_factory=sqlite3.Row
        self.ledger.executescript("""
        CREATE TABLE delivery(request_key,role,state,call_id);
        CREATE TABLE assigned(request_key,role,job_id,deadline);
        INSERT INTO delivery VALUES ('synthetic-request','field','EXEC_TIMEOUT','synthetic-call');
        """)
        self.ledger.execute("INSERT INTO assigned VALUES ('synthetic-request','field',1,?)",(self.now.timestamp()-60,))
        self.source.executescript("""
        CREATE TABLE doctor_cases(case_id,state,dialog_id,lease_expires,doctor_session_id,closed_at,outcome);
        CREATE TABLE doctor_sessions(session_id,status,current_case_id,closed_at,dialog_id);
        CREATE TABLE doctor_journal_events(case_id,session_id,action);
        CREATE TABLE doctor_client_commands(case_id,tool_name,status,execution_state,arguments_json);
        INSERT INTO doctor_cases VALUES (1,'HUMAN_REQUIRED','wake:synthetic-call',NULL,'session','closed','HUMAN_REQUIRED');
        INSERT INTO doctor_sessions VALUES ('session','CLOSED',NULL,'closed','wake:synthetic-call');
        INSERT INTO doctor_journal_events VALUES (1,'session','CASE_FINISHED');
        INSERT INTO doctor_client_commands VALUES (1,'ha.repairs.list','COMPLETED','REQUESTED','{}');
        """)
        self.row={'request_key':'synthetic-request','id':'synthetic-call','explicit_waiting':True,'delivery_reconciled':True}
    def reason(self):
        return assess(self.source,self.ledger,self.row,self.now)[2]
    def test_terminal_case_retirement(self):
        self.assertIsNone(self.reason())
    def test_no_terminal_provenance(self):
        self.source.execute('DELETE FROM doctor_journal_events')
        self.assertIsNotNone(self.reason())
    def test_open_session(self):
        self.source.execute("UPDATE doctor_sessions SET status='OPEN'")
        self.assertIsNotNone(self.reason())
    def test_non_read_only_command(self):
        self.source.execute("UPDATE doctor_client_commands SET tool_name='doctor.action.request'")
        self.assertIsNotNone(self.reason())
    def test_uncertain_delivery(self):
        self.row['delivery_reconciled']=False
        self.assertIsNotNone(self.reason())

if __name__=='__main__':
    unittest.main()
