"""Local preparation for Doctor. Never claims cases or delivers commands."""
import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB = Path('/var/lib/suzie-doctor-server/server.sqlite3')
STATE = Path('/var/lib/suzie-doctor-cycles')

def reconcile_wilson_preopen(db, ledger=None):
    # Owner-side import of terminal, locally reviewed transport receipts.
    # No status change to canonical jobs and no replay of old assignments.
    if ledger is None:
        from wake_job_access import LEDGER
        ledger = LEDGER
    if not ledger.exists():
        return 0
    with sqlite3.connect(ledger.as_uri()+'?mode=ro',uri=True,timeout=10) as source:
        if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wilson_preopen_review'").fetchone():
            return 0
        rows = source.execute("""SELECT r.job_id,r.request_key,r.call_id
          FROM wilson_preopen_review r JOIN delivery d USING(request_key)
          JOIN assigned a ON a.request_key=r.request_key AND a.job_id=r.job_id
          WHERE d.role='wilson' AND a.role='wilson' AND d.state='FAILED'
          AND d.call_id=r.call_id
          AND (SELECT count(*) FROM assigned x WHERE x.request_key=r.request_key AND x.role='wilson')=1""").fetchall()
    count=0
    for job_id,key,cid in rows:
        if key != 'doctor-wilson-'+str(job_id) or len(cid)!=32 or any(c not in '0123456789abcdef' for c in cid):
            continue
        job = db.execute("SELECT mode,status FROM doctor_v2_wilson_jobs WHERE wilson_job_id=?", (job_id,)).fetchone()
        if job is None or tuple(job)!=("NIGHTLY_RESEARCH","WAITING"):
            continue
        count+=db.execute("INSERT OR IGNORE INTO doctor_v2_meta(key,value) VALUES(?,?)",
                          ("reviewed_wilson_timeout:"+str(job_id),"no-replay")).rowcount
    return count

def wilson(db, now):
    # Fixed UTC anchor gives eight elapsed hours across DST.
    slot = (int(now.timestamp()) - 4*3600) // (8*3600)
    start = datetime.fromtimestamp(slot*8*3600+4*3600, timezone.utc)
    mode = 'NIGHTLY_RESEARCH' if start.hour == 12 else 'HOURLY_REVIEW'
    key = 'local_cycles_wilson_slot'
    db.execute('BEGIN IMMEDIATE')
    reconcile_wilson_preopen(db)
    last = db.execute('SELECT value FROM doctor_v2_meta WHERE key=?',(key,)).fetchone()
    if last and int(last[0]) >= slot:
        return {'result':'already prepared'}
    pending = db.execute("SELECT 1 FROM doctor_v2_wilson_jobs WHERE mode=? AND status IN ('CLAIMED','WAITING') AND NOT (mode='NIGHTLY_RESEARCH' AND status='WAITING' AND EXISTS (SELECT 1 FROM doctor_v2_meta WHERE key='reviewed_wilson_timeout:'||wilson_job_id AND value='no-replay'))",(mode,)).fetchone()
    batch = None
    cursor = None
    if not pending and mode == 'HOURLY_REVIEW':
        row = db.execute("SELECT cursor_value FROM doctor_v2_wilson_cursors WHERE stream='FIELD_CASE_REPORTS'").fetchone()
        if not row:
            raise ValueError('missing Wilson cursor')
        cursor = int(row[0])
        from wilson_progress import changed
        rows = changed(db,cursor)
        if rows:
            batch = dict(knowledge_loop_contract_version=3,reason='FIELD_CASE_REPORT_REVIEW',cursor_from=cursor,cursor_to=max(cursor,rows[-1]['case_id']),case_reports=rows)
    elif not pending:
        cursor = start.date().isoformat()
        seen = db.execute("SELECT 1 FROM doctor_v2_wilson_jobs WHERE mode=? AND input_cursor=?",(mode,cursor)).fetchone()
        if not seen:
            batch = dict(knowledge_loop_contract_version=3,research_date=cursor,purpose='TREATMENT_INCIDENT_MINING',scope='external technical incidents/issues/discussions/forums with observed treatment outcomes; not general news',required_output='search_coverage + incident_reviews + protocol_candidates + library_updates',external_evidence_internal_confirmations=0)
    if batch:
        db.execute('INSERT INTO doctor_v2_wilson_jobs(mode,input_cursor,batch_json) VALUES (?,?,?)',(mode,str(cursor),json.dumps(batch,ensure_ascii=False)))
    db.execute('INSERT INTO doctor_v2_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP',(key,str(slot)))
    return dict(mode=mode,slot=start.isoformat(),queued=bool(batch),previous_open=bool(pending))

def observe(db, mode):
    db.execute('BEGIN')
    if mode == 'house':
        return dict(preparation_only=True, waiting_jobs=[dict(x) for x in db.execute("SELECT house_job_id,patient_id,card_version,trigger_event_id FROM doctor_v2_house_jobs WHERE status='WAITING' ORDER BY priority DESC,house_job_id")], pending_cases=[x[0] for x in db.execute("SELECT case_id FROM doctor_cases WHERE state='FOR_SUZIE' ORDER BY case_id")])
    report = dict(case_count=db.execute("SELECT COUNT(*) FROM doctor_cases").fetchone()[0],waiting_house=db.execute("SELECT COUNT(*) FROM doctor_v2_house_jobs WHERE status='WAITING'").fetchone()[0],knowledge_items=db.execute("SELECT COUNT(*) FROM doctor_knowledge_items").fetchone()[0])
    if mode == 'audit':
        if db.execute('PRAGMA integrity_check').fetchall()[0][0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('Doctor database integrity failure')
        report['integrity']='ok'
    from knowledge_audit import audit
    science=audit(db,DB.parent/'knowledge')
    report['science_audit']=science if mode=='audit' else {k:science[k] for k in ('status','counts','critical','note')}
    return report

def main():
    p=argparse.ArgumentParser()
    p.add_argument('mode',choices=['check','audit','house','wilson'])
    args=p.parse_args()
    access='rw' if args.mode=='wilson' else 'ro'
    now=datetime.now(timezone.utc)
    with sqlite3.connect(DB.as_uri()+'?mode='+access,uri=True,timeout=15) as db:
        db.row_factory=sqlite3.Row
        result=wilson(db,now) if args.mode=='wilson' else observe(db,args.mode)
    dest=STATE/(args.mode+'.json')
    tmp=dest.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(at=now.isoformat(),**result),ensure_ascii=False))
    os.replace(tmp,dest)
    if args.mode in ('check','audit') and result.get('science_audit',{}).get('status')=='CRITICAL':
        raise RuntimeError('Doctor science integrity failure; see '+str(dest))

if __name__=='__main__':
    main()
