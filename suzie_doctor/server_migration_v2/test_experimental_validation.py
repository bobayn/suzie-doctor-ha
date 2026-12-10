from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import json

ROOT=Path(__file__).resolve().parents[2]
LIVE=ROOT/'suzie_doctor/live_runtime/doctor_server'
sys.path.insert(0,str(LIVE))
import doctor_v2_live
from doctor_v2_live import DoctorV2Runtime
from protocol_factory import build_card
from case_journal import CaseJournal
from command_bridge import ClientCommandBridge
from test_validation_evidence import fixture as attested_fixture


def main():
    with TemporaryDirectory() as td:
        db=Path(td)/'server.sqlite3'
        CaseJournal(db).conn.close()
        ClientCommandBridge(db).conn.close()
        doctor_v2_live.MASTER_KB_PATH=Path(td)/"forum_knowledge_base.json"
        for name,doc in {"forum_knowledge_base.json":{"incidents":[{"id":"INC-EXAMPLE-123","source":"https://github.com/example/project/issues/123"}]},"normalized_knowledge.json":{"diseases":[{"disease_id":"DISEASE-FIXTURE","title":"Synthetic disease","component":"test"}]},"generated_protocols.json":{"protocols":[{"protocol_id":"PROTOCOL-FIXTURE","disease_id":"DISEASE-FIXTURE","title":"Synthetic protocol"}]}}.items():
            (Path(td)/name).write_text(json.dumps(doc))
        rt=DoctorV2Runtime(db,LIVE/'doctor_v2_schema.sql')
        try:
            assert rt._normalize_field_case_cursor('60') == 60
            assert rt._normalize_field_case_cursor('E2E:60') == 60
            assert rt._normalize_field_case_cursor('broken') == 0
            with rt.conn:
                rt.conn.execute(
                    "insert into doctor_v2_wilson_cursors(stream,cursor_value) values('FIELD_CASE_REPORTS','E2E:60')"
                )
            assert rt.ensure_wilson_baseline() == '60'
            cur=rt.conn.execute(
                "select cursor_value from doctor_v2_wilson_cursors where stream='FIELD_CASE_REPORTS'"
            ).fetchone()
            assert cur and cur[0] == '60'

            assert rt.house_priority_from_payload({'evidence':{'severity':'CRITICAL'}}) == 100
            assert rt.house_priority_from_payload({'evidence':{'severity':'PROBLEM'}}) == 70
            assert rt.house_priority_from_payload({'evidence':{'severity':'LOW'}}) == 50
            assert rt.house_priority_from_payload({'evidence':{}}) == 50

            legacy_state=rt.store.upsert_protocol_candidate(
                protocol_id='EXP-LEGACY-STATE-001',origin='LEGACY',disease_id='DISEASE-LEGACY-STATE-001',
                candidate={'protocol_id':'EXP-LEGACY-STATE-001','disease_id':'DISEASE-LEGACY-STATE-001','title':'legacy state test'}
            )
            assert legacy_state['state']=='CANDIDATE' and legacy_state['validation_stage']=='0/3'

            # A v2 Experimental descendant keeps a new protocol_id, but may
            # inherit only the explicitly curated machine mapping from its
            # legacy source candidate. This is required for safe KB backfill.
            gd={'disease_id':'DISEASE-KB-GOOGLE-979ECD6316','title':'Google sync poisoned by one exposed entity','component':'google'}
            gc={
                'protocol_id':'EXP-KB-LINEAGE-TEST','factory_source_candidate_id':'PROTOCOL-KB-CANDIDATE-A8B3968C87',
                'disease_id':gd['disease_id'],'title':'Unexpose exact offending entity','component':'google',
                'symptoms':['Google sync fails'],'checks':['identify exact offending entity'],
                'action':'Binary-search exposed domains/entities, exclude the offending legacy entity, then resync.',
                'verify':['Google sync succeeds after exact entity is unexposed'],'rollback':'re-expose exact entity',
                'risk':'LOW','automation_class':'CONFIRM_REQUIRED',
            }
            gcard=build_card(gd,gc,approved_keys={gd['disease_id']+'|'+gc['protocol_id']})
            assert gcard['factory']['mapping_kind']=='google_assistant_unexpose_context'
            assert gcard['factory']['mapping_source_candidate_id']=='PROTOCOL-KB-CANDIDATE-A8B3968C87'
            assert gcard['protocol']['status']=='ACTIVE' and gcard['treatment'][0]['primitive']=='google_assistant_set_exposed'

            # Wilson knowledge-loop contract v2: Nightly research cannot finish
            # with prose/news only; relevant successful incidents must be turned
            # into Experimental 0/3 candidates or explicitly rejected.
            ext_pid='EXP-EXT-001'; ext_disease='DISEASE-EXT-001'
            nightly=rt.enqueue_wilson('NIGHTLY_RESEARCH',{
                'knowledge_loop_contract_version':3,
                'purpose':'TREATMENT_INCIDENT_MINING',
                'research_date':'2026-09-25',
            },'2026-09-25-contract-test')
            assert rt.claim_wilson(nightly)
            try:
                rt.wilson_submit(nightly,{'summary':'news-like prose only'})
                raise AssertionError('Nightly contract accepted prose-only result')
            except RuntimeError as exc:
                assert 'library_updates' in str(exc) or 'incident_reviews' in str(exc)
                assert rt.wilson_get(nightly)['status']=='CLAIMED'
            ext_candidate={
                'protocol_id':ext_pid,'origin':'EXTERNAL_WILSON','disease_id':ext_disease,
                'title':'External controlled recovery','component':'mqtt',
                'symptoms':['subscriber stops receiving messages'],
                'checks':['confirm broker reachable but target subscription stale'],
                'action':'restart addon mosquitto after confirming the broker failure',
                'verify':['original MQTT subscription receives a fresh message'],
                'rollback':'none; restart is reversible runtime recovery',
                'risk':'LOW','automation_class':'AUTO_SAFE',
                'disease':{
                    'disease_id':ext_disease,'title':'Stale MQTT broker runtime','component':'mqtt',
                    'symptoms':['subscriber stops receiving messages'],
                    'diagnostic_criteria':{'must':['broker path is the failed function','fresh MQTT message is not delivered']},
                },
                'external_evidence':[{'url':'https://github.com/example/project/issues/123','treatment_outcome':'SUCCESS'}],
            }
            # Represent the durable result of a successful doctor.ingest_incident
            # on an isolated Master KB test fixture, never on the production KB.
            master_incident_id='INC-EXAMPLE-123'
            test_master=Path(td)/'master_knowledge_fixture.json'
            test_master.write_text(json.dumps({'incidents':[{'id':master_incident_id,'source':'https://github.com/example/project/issues/123'}]}),encoding='utf-8')
            doctor_v2_live.MASTER_KB_PATH=test_master
            ext_result={
                'search_coverage':[{'source_type':'issue_tracker','queries':['mqtt restart recovery'],'sources_reviewed':1}],
                'incident_reviews':[{
                    'incident_key':'github-example-123','source_urls':['https://github.com/example/project/issues/123'],
                    'master_incident_id':master_incident_id,'ingest_result':'ADDED',
                    'treatment_outcome':'SUCCESS','applicability':'POSSIBLE',
                    'disposition':'CANDIDATE_CREATED','protocol_id':ext_pid,'library_update_keys':['external-example-123'],
                }],
                'protocol_candidates':[ext_candidate],
                'library_updates':[{'update_key':'external-example-123','knowledge_type':'EXTERNAL_EVIDENCE','title':'Synthetic MQTT recovery','source_scope':'EXTERNAL','claim_class':'TEMPORARY_RECOVERY','payload':{'observation':'fresh MQTT message received'},'provenance':{'source_urls':['https://github.com/example/project/issues/123']}}],
            }
            preflight=rt.wilson_submit(nightly,{**ext_result,'_wilson_control':'PREFLIGHT'},output_cursor='2026-09-25')
            assert preflight['preflight'] and not preflight['completed']
            assert rt.store.protocol_candidate(ext_pid) is None
            checkpoint=rt.wilson_submit(nightly,{**ext_result,'_wilson_control':'CHECKPOINT'},output_cursor='2026-09-25')
            assert checkpoint['draft_id'] and not checkpoint['completed']
            assert rt.store.protocol_candidate(ext_pid) is None
            try:
                rt.wilson_submit(nightly,ext_result,output_cursor='WRONG-CURSOR')
                raise AssertionError('caller changed server-owned cursor')
            except RuntimeError as exc:
                assert 'server-owned cursor' in str(exc)
            assert rt.wilson_get(nightly)['status']=='CLAIMED'
            out=rt.wilson_submit(nightly,ext_result,output_cursor='2026-09-25')
            assert out['status']=='DONE'
            receipt=rt.wilson_get(nightly)['durable_receipt']
            assert receipt['submission_sha256']==preflight['submission_sha256']
            assert rt.wilson_submit(nightly,ext_result,output_cursor='2026-09-25')['idempotent_replay']
            try:
                rt.wilson_submit(nightly,{**ext_result,'summary':'changed'},output_cursor='2026-09-25')
                raise AssertionError('terminal job accepted changed result')
            except RuntimeError as exc:
                assert 'terminal job' in str(exc)
            ext_snap=rt.store.protocol_candidate(ext_pid)
            assert ext_snap and ext_snap['state']=='CANDIDATE' and ext_snap['validation_stage']=='0/3'
            assert rt.conn.execute('select count(*) from doctor_v2_protocol_validation_episodes where protocol_id=?',(ext_pid,)).fetchone()[0]==0
            pid='EXP-TEST-001'; disease='DISEASE-TEST-001'; patient='patient-exp'
            rt.store.upsert_protocol_candidate(
                protocol_id=pid,origin='INTERNAL_FIELD',disease_id=disease,
                candidate={
                    'protocol_id':pid,'disease_id':disease,
                    'title':'Controlled test protocol',
                    'symptoms':['controlled functional failure'],
                    'checks':['confirm controlled functional failure'],
                    'action':'controlled validation action',
                    'verify':['controlled functional criterion restored'],
                    'risk':'LOW','automation_class':'AUTO_SAFE',
                },
            )
            rt.store.ensure_patient(patient,{'disease_id':disease,'symptom':'controlled functional failure'})
            event=rt.store.append_event(
                patient_id=patient,event_type='OBSERVATION',source='test',
                payload={'disease_id':disease,'symptom':'controlled functional failure'},
                create_house_job=True,
            )
            job=rt.store.claim_house_job('house-dialog')
            house=rt.house_get(int(job['house_job_id']))
            matches=house['experimental_protocol_candidates']
            assert matches and matches[0]['protocol_id']==pid, matches
            assert matches[0]['validation_stage']=='0/3'
            rt.store.ensure_patient(patient,{'health':'normal'})
            unrelated_event=rt.store.append_event(
                patient_id=patient,event_type='OBSERVATION',source='test-unrelated',
                payload={
                    'diagnosis_result':'NO_MATCH',
                    'evidence':{
                        'kind':'ha_runtime_error',
                        'logger':'frontend.js.modern',
                        'message':"Error: this registry already contains the name button-card-action-handler",
                        'severity':'PROBLEM',
                    },
                },create_house_job=True,
            )
            unrelated_job=rt.conn.execute(
                'select house_job_id from doctor_v2_house_jobs where trigger_event_id=?',(unrelated_event,)
            ).fetchone()
            unrelated=rt.house_get(int(unrelated_job['house_job_id']))
            assert unrelated['experimental_protocol_candidates']==[], unrelated['experimental_protocol_candidates']
            decided=rt.house_decide(int(job['house_job_id']),{
                'finding_class':'CASE','significance':'MEDIUM','decision':'DISPATCH_SUZIE','field_priority':'NORMAL',
                'house_directive':'VALIDATE_FIRST','experimental_protocol_id':pid,'validation_stage':'0/3',
            })
            q=decided['field_queue']; assert q['house_directive']=='VALIDATE_FIRST'
            rt.set_field_legacy_case(int(q['queue_id']),101)
            skipped={'experimental_validation':{
                'protocol_id':pid,'independent_diagnosis_performed':True,'disease_confirmed':True,
                'applicable':True,'attempted':False,'risk_decision':'PROCEED','treatment_result':'NOT_ATTEMPTED',
                'verify_result':'NOT_RUN','continued_case_diagnosis':True,'reason':'wanted to improvise first','evidence':{},
            }}
            try:
                rt.normalize_field_validation_result(101,patient,skipped)
                raise AssertionError('VALIDATE_FIRST was allowed to skip a safe applicable candidate')
            except ValueError as exc:
                assert 'MUST be attempted' in str(exc)
            result={'experimental_validation':{
                'protocol_id':pid,'independent_diagnosis_performed':True,'disease_confirmed':True,
                'applicable':True,'attempted':True,'risk_decision':'PROCEED','treatment_result':'FAILED',
                'verify_result':'FAIL','continued_case_diagnosis':True,'reason':'controlled negative','evidence':{},
            }}
            neg=rt.normalize_field_validation_result(101,patient,result)
            assert neg and not neg['success'] and neg['verified']
            # The canonical receipt is deliberately synthetic, but complete;
            # a bare model assertion can no longer earn clinical credit.
            recorded=attested_fixture(rt.conn,101,patient,pid,False)
            neg["evidence"]=recorded["evidence"]
            result["experimental_validation"]=neg
            w1=rt.enqueue_field_validation_wilson(101,neg,result)
            assert rt.claim_wilson(w1)
            negative_result={
                'validations':[dict(neg)],
                'case_reviews':[{'case_id':101,'disposition':'REJECTED','rejection_reason':'Functional verification failed','library_update_keys':['field-negative-101']}],
                'library_updates':[{
                    'update_key':'field-negative-101',
                    'knowledge_type':'NEGATIVE_EVIDENCE',
                    'title':'Controlled Field validation failed its functional criterion',
                    'source_scope':'INTERNAL','claim_class':'NEGATIVE_RESULT',
                    'disease_id':disease,
                    'component':'test',
                    'payload':{'case_id':101,'protocol_id':pid,'treatment_result':'FAILED'},
                    'provenance':{'field_case_id':101},
                }],
            }
            try:
                rt.wilson_submit(w1,{**negative_result,'validations':[dict(neg,success=True)]})
                raise AssertionError('forged validation accepted')
            except RuntimeError as exc:
                assert 'server-attested Field fact' in str(exc)
            assert rt.wilson_get(w1)['status']=='CLAIMED'
            out=rt.wilson_submit(w1,negative_result)
            assert out['validation_results'][0]['validation_stage']=='0/3'
            assert out['validation_results'][0]['negative_episodes']==1
            cur=rt.conn.execute(
                "select cursor_value from doctor_v2_wilson_cursors where stream='FIELD_CASE_REPORTS'"
            ).fetchone()
            assert cur and cur[0] == '60', 'validation Wilson output_cursor must not move FIELD_CASE_REPORTS cursor'
            for n in range(1,4):
                val=attested_fixture(rt.conn,101+n,f'{patient}-independent-{n}',pid,True)
                val.update(source='FIELD_CASE',internal_verified=True)
                wid=rt.enqueue_wilson('HOURLY_REVIEW',{'required_validations':[val]},f'FIELD_VALIDATION:{101+n}')
                assert rt.claim_wilson(wid)
                out=rt.wilson_submit(wid,{'validations':[dict(val)]},output_cursor=None)
                assert out['validation_results'][0]['validation_stage']==f'{n}/3'
            snap=rt.store.protocol_candidate(pid)
            assert snap['state']=='VALIDATED_3_3' and snap['validation_stage']=='3/3'
            pub=rt.conn.execute('select status from doctor_v2_protocol_publication_queue where protocol_id=?',(pid,)).fetchone()
            assert pub and pub['status']=='WAITING'
            assert snap['state']!='APPROVED_ACTIVE'

            # A claimed House job with no OPEN dialog must self-heal instead of
            # holding the only reserved House slot forever.
            rt.store.append_event(
                patient_id=patient,event_type='OBSERVATION',source='stuck-test',
                payload={'disease_id':disease,'symptom':'stuck house'},
                priority=77,create_house_job=True,
            )
            stuck=rt.next_house_waiting(); assert stuck
            assignment=f"house:{int(stuck['house_job_id'])}"
            slot=rt.role_acquire('HOUSE',assignment); assert slot == 'house-1'
            claimed=rt.claim_house(int(stuck['house_job_id']),'dlg-stuck'); assert claimed
            rt.dialog_open('dlg-stuck','HOUSE',assignment,'house-project',1)
            ses=rt.open_session('dlg-stuck',{})
            rt.store.end_session('dlg-stuck',int(ses['ordinal']),'NATURAL')
            recovered=rt.recover_stranded_house_wilson()
            assert recovered and recovered[0]['assignment_id']==assignment
            jobrow=rt.conn.execute(
                'select status,claimed_dialog_id from doctor_v2_house_jobs where house_job_id=?',
                (int(stuck['house_job_id']),),
            ).fetchone()
            assert jobrow['status']=='WAITING' and jobrow['claimed_dialog_id'] is None
            slotrow=rt.conn.execute(
                "select state,assignment_id from doctor_v2_role_slots where slot_id='house-1'"
            ).fetchone()
            assert slotrow['state']=='FREE' and slotrow['assignment_id'] is None

            # A server restart can leave the reserved slot BUSY before the job
            # itself reached CLAIMED. That stale BUSY/WAITING pair must also heal.
            rt.store.append_event(
                patient_id=patient,event_type='OBSERVATION',source='stuck-waiting-test',
                payload={'disease_id':disease,'symptom':'stuck waiting house'},
                priority=78,create_house_job=True,
            )
            waiting=rt.next_house_waiting(); assert waiting
            wait_assignment=f"house:{int(waiting['house_job_id'])}"
            wait_slot=rt.role_acquire('HOUSE',wait_assignment); assert wait_slot == 'house-1'
            # Fresh BUSY+WAITING is an in-flight pre-claim dispatch and must not
            # be recovered, otherwise multiple Call Lab jobs can be spawned.
            assert rt.recover_stranded_house_wilson()==[]
            rt.conn.execute("update doctor_v2_role_slots set updated_at=datetime('now','-3 minutes') where slot_id='house-1'")
            rt.conn.commit()
            wait_recovered=rt.recover_stranded_house_wilson()
            assert wait_recovered and wait_recovered[0]['assignment_id']==wait_assignment
            assert wait_recovered[0]['job_status']=='WAITING'
            wait_job=rt.conn.execute('select status from doctor_v2_house_jobs where house_job_id=?',(int(waiting['house_job_id']),)).fetchone()
            assert wait_job['status']=='WAITING'
            wait_slotrow=rt.conn.execute("select state,assignment_id from doctor_v2_role_slots where slot_id='house-1'").fetchone()
            assert wait_slotrow['state']=='FREE' and wait_slotrow['assignment_id'] is None
            print('EXPERIMENTAL_VALIDATION_CHAIN_TEST_PASS')
        finally:
            rt.store.close()

if __name__=='__main__': main()
