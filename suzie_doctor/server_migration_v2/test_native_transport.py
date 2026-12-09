"""Actual HTTPS/Ed25519 protocol, isolated database, no real devices."""
from test_functional_transport import *
from native_patient import Client,init_key,execute
class NativeTransport(unittest.IsolatedAsyncioTestCase):
    async def test_native_red(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);pem,tls=tls_fixture(root);key=ed25519.Ed25519PrivateKey.generate()
            pub=root/'server.pub';pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
            db=root/'fixture.sqlite3';token=root/'operator';token.write_text('synthetic-test-operator')
            cid='native-example'
            srv=DoctorServer.__new__(DoctorServer);srv.config={'max_clock_skew_seconds':120,'wake_transport':True,'doctor_operator_token_path':str(token),'native_readonly_clients':[cid]}
            srv.signing_key=key;srv.db=ServerDB(db);srv.db.initialize()
            srv.journal=CaseJournal(db);srv.command_bridge=ClientCommandBridge(db);srv.journal_gate=asyncio.Lock()
            store=DoctorV2Store(db,LIVE/'doctor_v2_schema.sql');store.install_schema();srv.v2_ext=SimpleNamespace(runtime=SimpleNamespace(conn=store.conn))
            app=web.Application();app.router.add_post('/v1/client/commands/poll',srv.client_command_poll);app.router.add_post('/v1/client/commands/result',srv.client_command_result);app.router.add_post('/v1/license',srv.license_status);app.router.add_post('/v1/diagnose',srv.diagnose);app.router.add_post('/doctor/case/{case_id}/tool',srv.doctor_case_tool)
            server=TestServer(app,scheme='https',host='127.0.0.1');await server.start_server(ssl=tls)
            from wake_job_access import accepted_job
            ledger_path=root/'ledger.sqlite3';ledger=sqlite3.connect(ledger_path)
            ledger.executescript("CREATE TABLE delivery(request_key,state,call_id); CREATE TABLE assigned(request_key,role,job_id,deadline);")
            try:
                with patch('wake_job_access.accepted_job',side_effect=lambda role,job_id:accepted_job(role,job_id,path=ledger_path)):
                    nk=init_key(root/'patient.pem')
                    srv.db.enroll(client_id=cid,public_key_b64=b64e(nk.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)),label='synthetic native',metadata={},trial_days=1,auto_trial=False)
                    c=Client({"client_id":cid,"server_url":str(server.make_url('/')).rstrip('/'),"private_key":str(root/'patient.pem'),"server_public_key":str(pub),"tls_certificate":str(pem)})
                    license=await asyncio.to_thread(c.post,"/v1/license",{});self.assertFalse(license["license"]["active"])
                    case,_=srv.journal.escalate(client_id=cid,source_key='synthetic-red',source_request_id=None,summary='Synthetic threshold',problem={'severity':'RED'})
                    case_id=case['case_id'];r=srv.journal.reserve_web_dispatch(max_doctors=4,target_case_id=case_id)
                    srv.journal.finish_dispatch(case_id=case_id,session_id=r['session_id'],dispatch_job_id='synthetic-call',dialog_id='wake:synthetic-call',conversation_url='')
                    case=srv.journal.claim(case_id=case_id)
                    with store.conn:store.conn.execute("INSERT INTO doctor_v2_meta(key,value) VALUES (?,?)",('wake_red_case:'+str(case_id),'verified-local-episode'))
                    ledger.execute("INSERT INTO delivery VALUES('synthetic','ACCEPTED','synthetic-call')");ledger.execute("INSERT INTO assigned VALUES('synthetic','red',?,unixepoch()+600)",(case_id,));ledger.commit()
                    args={'execute':False,'evidence':{'routing_intent':'FIELD_CASE_DIAGNOSTIC','field_case_id':case_id}}
                    async def queue(tool,args,expected):
                        async with ClientSession() as session:
                            async with session.post(str(server.make_url(f'/doctor/case/{case_id}/tool')),ssl=ssl.create_default_context(cafile=str(pem)),headers={'Authorization':'Bearer '+token.read_text()},json={'claim_token':case['claim_token'],'tool_name':tool,'arguments':args}) as response:
                                self.assertEqual(response.status,expected,await response.text())
                    await queue('ha.config.read',{},409)
                    await queue('doctor.diagnose',args,202)
                    old=await asyncio.to_thread(c.post,'/v1/client/commands/poll',{})
                    self.assertEqual(old['result'],'NO_COMMAND')
                    cmd=(await asyncio.to_thread(c.post,'/v1/client/commands/poll',{'native_readonly_version':1}))['command']
                    result=execute(cmd,cid,lambda:{'cpu':10,'ram':20,'temp':40})
                    receipt=await asyncio.to_thread(c.post,'/v1/client/commands/result',{'command_id':cmd['command_id'],'result':{**result,'new_protocol_evidence':True,'treatment_credit':True}})
                    self.assertEqual(receipt['status'],'COMPLETED')
                    saved=srv.command_bridge.get(cmd['command_id'])['result']
                    self.assertEqual(saved['metrics']['temp'],40);self.assertFalse(saved['treatment_credit']);self.assertNotIn('new_protocol_evidence',saved)
                    with self.assertRaises(ValueError):srv.attest_repair_resolution(case_id=case_id,case=case,outcome='RESOLVED',result=saved)
                    with self.assertRaises(ValueError):c.post('/v1/field-action',{})
            finally:
                await server.close();ledger.close()
                for conn in [srv.db.conn,srv.journal.conn,srv.command_bridge.conn,store.conn]:conn.close()
if __name__=='__main__':unittest.main()
