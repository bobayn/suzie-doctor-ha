import unittest,sqlite3,json,copy,os
from unittest.mock import patch
from datetime import datetime,timezone,timedelta
from functional_contract import attach_contract,attest_observation,digest,derive
now=datetime(2026,12,9,20,tzinfo=timezone.utc)
def ts(x):return (now+timedelta(seconds=x)).isoformat()
class Tests(unittest.TestCase):
 def setUp(self):
    self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
    self.db.execute('create table doctor_client_commands(command_id,case_id,client_id,tool_name,arguments_json,result_json,status,created_at,completed_at,trusted_context_json)')
    self.case={'case_id':42,'client_id':'expected-client','problem':{'problem_key':'original','trigger_evidence':{'kind':'ha_runtime_error','logger':'homeassistant.components.automation.test','message':'Entity media_player.test does not support action media_player.turn_on','event_timestamp':(now-timedelta(hours=1)).timestamp()}}}
    self.a=attach_contract(self.db,self.case,{'execute':False,'evidence':{'routing_intent':'FIELD_CASE_DIAGNOSTIC','field_case_id':42}})
    self.c=self.a['evidence']['server_functional_probe']
    self.p={'status':'PASS','contract_sha256':digest(self.c),'case_id':42,'command_id':'CMD-1','scope':'EXACT_AUTOMATION_ACTION','observed_at':ts(-30),'passes':[{'run_id':'exact-run','action_at':ts(-120)}]}
 def insert(self,p=None,a=None,client='expected-client',case_id=42,status='COMPLETED',source='doctor_ai'):
    self.db.execute('insert into doctor_client_commands values (?,?,?,?,?,?,?,?,?,?)',('CMD-1',case_id,client,'doctor.diagnose',json.dumps(a or self.a),json.dumps({'functional_verification':p or self.p}),status,ts(-45),ts(-20),json.dumps({'source':source,'case_id':42})))
 def reject(self):self.assertRaises(ValueError,attest_observation,self.db,self.case,now)
 def test_pass(self):
    self.insert();x=attest_observation(self.db,self.case,now);self.assertFalse(x['treatment_credit'])
 def test_wrong_case(self):self.insert(case_id=99);self.reject()
 def test_wrong_client(self):self.insert(client='other');self.reject()
 def test_unfinished(self):self.insert(status='CLAIMED');self.reject()
 def test_forged_command(self):self.insert(p={**self.p,'command_id':'fake'});self.reject()
 def test_wrong_contract(self):self.insert(p={**self.p,'contract_sha256':'fake'});self.reject()
 def test_stale_action(self):self.insert(p={**self.p,'passes':[{'run_id':'stale','action_at':ts(-7200)}]});self.reject()
 def test_model_supplied(self):self.assertRaises(ValueError,attach_contract,self.db,self.case,self.a)
 def test_old_probe_after_action(self):
    self.insert()
    self.db.execute('insert into doctor_client_commands values (?,?,?,?,?,?,?,?,?,?)',('CMD-A',42,'expected-client','doctor.action.request','{}','{}','COMPLETED',ts(-25),ts(-10),'{}'))
    self.reject()
 def test_snapshot_requires_operator_binding(self):
    p=copy.deepcopy(self.case["problem"]);p["trigger_evidence"]["message"]="Unable to get snapshot: timed out after 10 seconds"
    with patch.dict(os.environ,{"SUZIE_DOCTOR_SNAPSHOT_VERIFICATION_TARGETS":"{}"}):
        self.assertIsNone(derive(p))
    with patch.dict(os.environ,{"SUZIE_DOCTOR_SNAPSHOT_VERIFICATION_TARGETS":json.dumps({"automation.test":{"target":"camera.example","trigger_entity":"switch.example"}})}):
        c=derive(p);self.assertEqual(c["target"],"camera.example");self.assertEqual(c["min_passes"],2)
        self.assertEqual(c["scope"],"HTTP_FALLBACK_SNAPSHOT_ONLY")
 def test_invalid_snapshot_binding(self):
    p=copy.deepcopy(self.case["problem"]);p["trigger_evidence"]["message"]="Unable to get snapshot: timed out after 10 seconds"
    with patch.dict(os.environ,{"SUZIE_DOCTOR_SNAPSHOT_VERIFICATION_TARGETS":json.dumps({"automation.test":{"target":"switch.example","trigger_entity":"switch.example"}})}):
        self.assertIsNone(derive(p))
if __name__=='__main__':unittest.main()
