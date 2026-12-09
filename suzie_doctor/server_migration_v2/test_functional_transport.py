"""Loopback HTTPS + real Ed25519 client/server envelopes; synthetic CASE and HA."""
import asyncio
import ipaddress
import json
import ssl
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from aiohttp import web, ClientSession
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, ed25519
from cryptography.x509.oid import NameOID

ROOT=Path(__file__).resolve().parents[1]
APP=ROOT/'rootfs/app'
LIVE=ROOT/'live_runtime/doctor_server'
sys.path.insert(0,str(APP));sys.path.insert(0,str(LIVE))
from server import DoctorServer, ServerDB, b64e
from case_journal import CaseJournal
from command_bridge import ClientCommandBridge
from doctor_v2_store import DoctorV2Store
from suzie_doctor import APP_VERSION
from suzie_doctor import server_client as sc
from suzie_doctor.connector import ConnectorCore, ConnectorError
from suzie_doctor.suite import SuiteRuntime
from functional_contract import attest_observation

def tls_fixture(root):
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'synthetic-loopback')])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
          .not_valid_after(now+timedelta(hours=1))
          .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),False)
          .add_extension(x509.BasicConstraints(ca=True,path_length=None),True)
          .sign(key,hashes.SHA256()))
    pem=root/'ca.pem';pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private=root/'tls.pem';private.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(pem,private)
    return pem,context

class FakeHA:
    def __init__(self):
        self.when=datetime.now(timezone.utc)-timedelta(minutes=1)
        self.fail=False
    async def get_states(self):
        return [{'entity_id':'automation.synthetic','attributes':{'id':'synthetic-id'}}]
    async def ws_command(self,kind,**kwargs):
        assert kwargs['domain']=='automation' and kwargs['item_id']=='synthetic-id'
        r={'run_id':'synthetic-run','item_id':'synthetic-id','state':'stopped','script_execution':'error' if self.fail else 'finished',
           'timestamp':{'start':(self.when-timedelta(seconds=1)).isoformat(),'finish':(self.when+timedelta(seconds=4)).isoformat()}}
        if kind=='trace/list':return [r]
        assert kind=='trace/get' and kwargs['run_id']=='synthetic-run'
        return {'trace':{**r,'trace':{'action/0':[{'timestamp':self.when.isoformat(),'result':{'params':{'domain':'media_player','service':'turn_on','target':{'entity_id':['media_player.synthetic']}}}}]}}}
    async def history(self,entity,start,end):
        assert entity=='media_player.synthetic'
        return [[{'state':'off','last_changed':(self.when-timedelta(seconds=1)).isoformat()},{'state':'on','last_changed':(self.when+timedelta(seconds=2)).isoformat()}]]

class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_transport_and_compatibility(self):
        await self.exercise(False)
    async def test_signed_wake_transport(self):
        await self.exercise(True)
    async def exercise(self,wake):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);pem,tls=tls_fixture(root)
            key=ed25519.Ed25519PrivateKey.generate()
            pub=root/'server.pub';pub.write_text(b64e(key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)))
            db=root/'fixture.sqlite3';token=root/'operator';token.write_text('synthetic-test-operator')
            srv=DoctorServer.__new__(DoctorServer)
            srv.config={'functional_verification_enabled':True,'max_clock_skew_seconds':120,'wake_transport':wake,'doctor_operator_token_path':str(token)}
            srv.signing_key=key;srv.db=ServerDB(db);srv.db.initialize()
            srv.journal=CaseJournal(db);srv.command_bridge=ClientCommandBridge(db);srv.journal_gate=asyncio.Lock()
            store=DoctorV2Store(db,LIVE/'doctor_v2_schema.sql');store.install_schema()
            srv.v2_ext=SimpleNamespace(runtime=SimpleNamespace(conn=store.conn))
            app=web.Application();app.router.add_post('/v1/client/commands/poll',srv.client_command_poll)
            app.router.add_post('/v1/client/commands/result',srv.client_command_result)
            app.router.add_post('/doctor/case/{case_id}/tool',srv.doctor_case_tool)
            server=TestServer(app,scheme='https',host='127.0.0.1');await server.start_server(ssl=tls)
            from wake_job_access import accepted_job
            ledger_path=root/'wake-ledger.sqlite3'
            ledger=sqlite3.connect(ledger_path)
            ledger.executescript("CREATE TABLE delivery(request_key,state,call_id); CREATE TABLE assigned(request_key,role,job_id,deadline);")
            patched=patch('wake_job_access.accepted_job',side_effect=lambda role,job_id:accepted_job(role,job_id,path=ledger_path))
            patched.start()
            try:
                with patch.multiple(sc,DATA_DIR=root/'client',IDENTITY_PATH=root/'client/id.json',PRIVATE_KEY_PATH=root/'client/private.pem'):
                    client=sc.DoctorServerClient(base_url=str(server.make_url('/')).rstrip('/'),tls_cert_path=pem,server_key_path=pub,app_version=APP_VERSION)
                    cid=client.client_id
                    srv.db.enroll(client_id=cid,public_key_b64=b64e(client._private().public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)),label='synthetic client',metadata={},trial_days=1,auto_trial=True)
                    case,_=srv.journal.escalate(client_id=cid,source_key='synthetic',source_request_id=None,summary='Synthetic original function',problem={'problem_key':'synthetic-problem','original_functional_criterion':{'type':'ha_runtime_function'},'trigger_evidence':{'kind':'ha_runtime_error','logger':'homeassistant.components.automation.synthetic','message':'Entity media_player.synthetic does not support action media_player.turn_on','event_timestamp':(datetime.now(timezone.utc)-timedelta(hours=1)).timestamp()}})
                    case_id=case['case_id'];r=srv.journal.reserve_web_dispatch(max_doctors=4,target_case_id=case_id)
                    srv.journal.finish_dispatch(case_id=case_id,session_id=r['session_id'],dispatch_job_id='synthetic-job',dialog_id=('wake:synthetic-call' if wake else 'synthetic-dialog'),conversation_url='https://example.invalid/synthetic')
                    case=srv.journal.claim(case_id=case_id)
                    if wake:
                        ledger.execute("INSERT INTO delivery VALUES ('synthetic','ACCEPTED','synthetic-call')")
                        ledger.execute("INSERT INTO assigned VALUES ('synthetic','field',?,unixepoch()+600)",(case_id,))
                        ledger.commit()
                    args={'execute':False,'evidence':{'routing_intent':'FIELD_CASE_DIAGNOSTIC','field_case_id':case_id}}
                    async def queue(arguments,expected=202):
                        async with ClientSession() as session:
                            async with session.post(str(server.make_url(f'/doctor/case/{case_id}/tool')),ssl=ssl.create_default_context(cafile=str(pem)),headers={'Authorization':'Bearer '+token.read_text()},json={'claim_token':case['claim_token'],'tool_name':'doctor.diagnose','arguments':arguments}) as response:
                                self.assertEqual(response.status,expected,await response.text())
                                if expected==202:return (await response.json())['command']
                    if wake:
                        ledger.execute("UPDATE delivery SET state='QUEUED'");ledger.commit()
                        await queue(args,409)
                        ledger.execute("UPDATE delivery SET state='ACCEPTED'");ledger.commit()
                    await queue({**args,'evidence':{**args['evidence'],'server_functional_probe':{'version':1}}},409)
                    await queue(args)
                    old=(await client._signed_post('/v1/client/commands/poll',{}))['command']
                    self.assertNotIn('server_functional_probe',old['arguments']['evidence'])
                    await client.submit_command_result(command_id=old['command_id'],result={'functional_verification':{'status':'PASS'}})
                    self.assertNotIn('functional_verification',srv.command_bridge.get(old['command_id'])['result'])
                    suite=SuiteRuntime(APP/'suite/manifest.json',APP/'suzie_doctor_skill')
                    self.assertTrue(suite.compatible,suite.errors)
                    ha=FakeHA()
                    async def diagnose(evidence,**kwargs):
                        self.assertNotIn('server_functional_probe',evidence)
                        self.assertFalse(kwargs['execute'])
                        return {'result':'NO_MATCH'}
                    connector=ConnectorCore(suite=suite,skill=suite.skill,ha=ha,supervisor=None,protocol_engine=SimpleNamespace(SUPPORTED_PRIMITIVES=[]),diagnose_callback=diagnose,contract_path=APP/'suite/connector_contract.json')
                    async def execute_probe():
                        await queue(args)
                        command=(await client.poll_command())['command']
                        self.assertIn('server_functional_probe',command['arguments']['evidence'])
                        self.assertEqual(command['trusted_context']['functional_session_id'],case['doctor_session_id'])
                        with self.assertRaises(ConnectorError):
                            await connector.invoke(command['tool_name'],command['arguments'])
                        result=await connector.invoke(command['tool_name'],command['arguments'],trusted_context={'source':'doctor_server_command_bridge','case_id':case_id,'command_id':command['command_id'],'execution_actor':'field_suzie'})
                        receipt=await client.submit_command_result(command_id=command['command_id'],result=result)
                        self.assertEqual(receipt['status'],'COMPLETED')
                        return result
                    result=await execute_probe()
                    self.assertEqual(result['functional_verification']['status'],'PASS')
                    proof=attest_observation(srv.command_bridge.conn,case)
                    self.assertFalse(proof['treatment_credit'])
                    self.assertEqual(srv.attest_repair_resolution(case_id=case_id,case=case,outcome='RESOLVED',result={})['functional_verification']['command_id'],proof['command_id'])
                    with self.assertRaises(ValueError):
                        srv.attest_repair_resolution(case_id=case_id,case=case,outcome='SUCCESS',result={})
                    ha.fail=True
                    result=await execute_probe()
                    self.assertEqual(result['functional_verification']['status'],'FAIL')
                    with self.assertRaises(ValueError):attest_observation(srv.command_bridge.conn,case)
                    srv.config['functional_verification_enabled']=False
                    await queue(args)
                    disabled=(await client.poll_command())['command']
                    self.assertNotIn('server_functional_probe',disabled['arguments']['evidence'])
                    await client.submit_command_result(command_id=disabled['command_id'],result={'result':'NO_MATCH'})
            finally:
                patched.stop();ledger.close()
                await server.close()
                for conn in [srv.db.conn,srv.journal.conn,srv.command_bridge.conn,store.conn]:conn.close()
if __name__=='__main__':unittest.main()
