import unittest
from native_patient import allowed,execute
class TestNative(unittest.TestCase):
    def setUp(self):
        self.c={"client_id":"native-example","case_id":42,"tool_name":"doctor.diagnose","arguments":{"execute":False,"evidence":{"routing_intent":"FIELD_CASE_DIAGNOSTIC","field_case_id":42}},"trusted_context":{"source":"doctor_ai","case_id":42,"wake_read_call":"synthetic-call","native_readonly":True}}
    def test_observation(self):
        r=execute(self.c,"native-example",lambda:{"cpu":14,"temp":42,"ram":50})
        self.assertEqual(r["result"],"HOST_OBSERVATION");self.assertFalse(r["treatment_credit"])
    def test_wrong_client(self):self.assertRaises(ValueError,execute,self.c,"other")
    def test_missing_binding(self):
        self.c["trusted_context"].pop("wake_read_call");self.assertRaises(ValueError,execute,self.c,"native-example")
    def test_execute(self):
        self.c["arguments"]["execute"]=True;self.assertRaises(ValueError,execute,self.c,"native-example")
    def test_ha_command(self):
        self.c["tool_name"]="ha.config.read";self.assertRaises(ValueError,execute,self.c,"native-example")
    def test_model_probe(self):
        self.c["arguments"]["evidence"]["server_functional_probe"]={};self.assertRaises(ValueError,execute,self.c,"native-example")
    def test_wrong_case(self):
        self.c["arguments"]["evidence"]["field_case_id"]=43;self.assertRaises(ValueError,execute,self.c,"native-example")
    def test_capabilities(self):
        self.c["tool_name"]="doctor.capabilities";self.c["arguments"]={}
        self.assertFalse(execute(self.c,"native-example")["treatment_allowed"])
if __name__=="__main__":unittest.main()
