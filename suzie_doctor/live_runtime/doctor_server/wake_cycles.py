"""Local producer for scheduled Doctor jobs. No physical device operations."""
import json
import sqlite3
import sys
from datetime import datetime,timezone
from pathlib import Path

from wake_binding import Bindings
from wake_recovery import recover, excluded_field, setup as setup_recovery
from wake_envelope import DB
from wake_job_access import LEDGER
sys.path.append('/opt/suzie-wake')
from dispatcher import rpc

def setup(b):
    b.db.executescript("""
      CREATE TABLE IF NOT EXISTS assigned(request_key TEXT,role TEXT,job_id INTEGER,deadline REAL DEFAULT 0,PRIMARY KEY(request_key,role,job_id));
      CREATE TABLE IF NOT EXISTS activation(role TEXT PRIMARY KEY,after_stamp TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS reviewed_cycle(role TEXT PRIMARY KEY,stamp TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS failed_house_review(request_key TEXT PRIMARY KEY REFERENCES delivery(request_key),reviewed_at TEXT NOT NULL,evidence TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS wilson_preopen_review(request_key TEXT PRIMARY KEY REFERENCES delivery(request_key),call_id TEXT NOT NULL,job_id INTEGER NOT NULL,reviewed_at TEXT NOT NULL);
    """)

def initialize(b,at):
    with b.db:
        for role in ('house','wilson'):
            b.db.execute('INSERT OR IGNORE INTO activation VALUES (?,?)',(role,at.isoformat()))

def due(b,source,role,at,directory=Path("/var/lib/suzie-doctor-cycles")):
    initial=b.db.execute('SELECT after_stamp FROM activation WHERE role=?',(role,)).fetchone()
    if not initial:
        return
    path=directory/(role+'.json')
    summary=json.loads(path.read_text())
    stamp=summary['at']
    done=b.db.execute('SELECT stamp FROM reviewed_cycle WHERE role=?',(role,)).fetchone()
    if stamp <= initial[0] or (done and stamp<=done[0]):
        return
    schedule=datetime.fromisoformat(stamp)
    if schedule>at:
        return
    # A previous assignment must have both a terminal receipt and its canonical results.
    mode=None
    wilson_resume=None
    if role=='wilson':
        mode=summary.get('mode')
        if mode not in ('HOURLY_REVIEW','NIGHTLY_RESEARCH'):
            return
        old=None
        for past in b.db.execute("SELECT d.request_key,d.state,a.job_id FROM delivery d JOIN assigned a USING(request_key) WHERE d.role='wilson' ORDER BY d.created DESC"):
            previous=source.execute('SELECT mode,status FROM doctor_v2_wilson_jobs WHERE wilson_job_id=?',(past['job_id'],)).fetchone()
            if previous and previous[0]==mode and past['state'] in ('FAILED','COMPLETED'):
                # A verified server commit (including a separately linked recovery) is
                # canonical knowledge completion even if the historical Wake call failed.
                receipt=source.execute("""SELECT 1 FROM doctor_wilson_commit_receipts r
                  JOIN doctor_v2_wilson_jobs j USING(wilson_job_id)
                  WHERE j.status='DONE' AND (j.wilson_job_id=? OR json_extract(j.batch_json,'$.recovery_of_job_id')=?)
                  LIMIT 1""",(past['job_id'],past['job_id'])).fetchone()
                if receipt:
                    old=None
                    break
                if previous[1] in ('WAITING','CLAIMED') and source.execute(
                    "SELECT 1 FROM doctor_wilson_submission_drafts WHERE wilson_job_id=? LIMIT 1",(past['job_id'],)).fetchone():
                    # Resume the same scientific job in a NEW call, not a replay of the
                    # retired assignment. No automatic duplicate calls while one is live.
                    attempts=b.db.execute("SELECT count(*) FROM assigned WHERE role='wilson' AND job_id=?",(past['job_id'],)).fetchone()[0]
                    active=b.db.execute("""SELECT 1 FROM assigned a JOIN delivery d USING(request_key)
                      WHERE a.role='wilson' AND a.job_id=? AND d.state NOT IN ('FAILED','COMPLETED','CANCELLED') LIMIT 1""",(past['job_id'],)).fetchone()
                    retired=source.execute("SELECT 1 FROM doctor_v2_meta WHERE key=? AND value='no-replay'",('reviewed_wilson_timeout:'+str(past['job_id']),)).fetchone()
                    if 0<attempts<10 and not active and not retired:
                        wilson_resume=(past['job_id'],attempts+1)
                        old=None
                        break
            if past['state']=='FAILED' and source.execute("SELECT 1 FROM doctor_v2_meta WHERE key=? AND value='no-replay'",('reviewed_wilson_timeout:'+str(past['job_id']),)).fetchone():
                if mode=='NIGHTLY_RESEARCH' or (previous and previous[0]=='HOURLY_REVIEW' and source.execute("SELECT 1 FROM doctor_v2_wilson_jobs WHERE wilson_job_id=? AND status='FAILED' AND output_cursor IS NULL", (past['job_id'],)).fetchone()):
                    continue
            if previous and previous[0]==mode:
                old=past
                break
    else:
        old=b.db.execute("SELECT request_key,state FROM delivery WHERE role=? ORDER BY created DESC LIMIT 1",(role,)).fetchone()
    if old:
        if old['state']=='FAILED' and role=='house':
            # A positively reviewed failure is not completion. Permit new work
            # only on a subsequent regular cycle and never replay its jobs.
            review=b.db.execute("SELECT reviewed_at FROM failed_house_review WHERE request_key=?",(old['request_key'],)).fetchone()
            if not review or schedule<=datetime.fromisoformat(review[0]):
                return
        elif old['state']!='COMPLETED':
            return
        else:
            table,id_col=('doctor_v2_house_jobs','house_job_id') if role=='house' else ('doctor_v2_wilson_jobs','wilson_job_id')
            for (j,) in b.db.execute('SELECT job_id FROM assigned WHERE request_key=?',(old['request_key'],)):
                result=source.execute(f'SELECT status FROM {table} WHERE {id_col}=?',(j,)).fetchone()
                if not result or result[0]!='DONE':
                    return
    excluded=()
    if role=='house':
        excluded=tuple(r[0] for r in b.db.execute("""SELECT a.job_id FROM assigned a
          JOIN failed_house_review f USING(request_key) JOIN delivery d USING(request_key)
          WHERE a.role='house' AND d.role='house' AND d.state='FAILED'"""))
    payload=b.prepare(source,role,schedule,wilson_mode=mode,exclude_house_ids=excluded,wilson_resume=wilson_resume)
    if payload:
        key=payload['request_key']
        if role=='house':
            ids=list(map(int,payload['task'].rsplit(': ',1)[1].split(',')))
        else:
            ids=[int(key.rsplit('-',1)[1])]
        with b.db:
            b.db.executemany('INSERT OR IGNORE INTO assigned(request_key,role,job_id) VALUES (?,?,?)',[(key,role,j) for j in ids])
    with b.db:
        b.db.execute('INSERT OR REPLACE INTO reviewed_cycle VALUES (?,?)',(role,stamp))

def field_after_house(b,source,at):
    # A reviewed terminal partial failure does not erase already committed House
    # decisions. Only dispatch their still-unassigned canonical Field cases.
    for parent,parent_state in b.db.execute("""SELECT d.request_key,d.state FROM delivery d
        WHERE d.role='house' AND (d.state='COMPLETED' OR (d.state='FAILED' AND
        EXISTS (SELECT 1 FROM failed_house_review r WHERE r.request_key=d.request_key)))"""):
        flag='field-after:'+parent
        if b.db.execute('SELECT 1 FROM reviewed_cycle WHERE role=?',(flag,)).fetchone():
            continue
        jobs=[r[0] for r in b.db.execute('SELECT job_id FROM assigned WHERE request_key=?',(parent,))]
        if not jobs:
            continue
        ids=set()
        closed=True
        for j in jobs:
            if not source.execute("SELECT 1 FROM doctor_v2_house_jobs WHERE house_job_id=? AND status='DONE'",(j,)).fetchone():
                if parent_state=='FAILED':
                    continue
                closed=False
                break
            if source.execute("""SELECT 1 FROM doctor_v2_field_queue q JOIN doctor_v2_house_decisions d
                ON d.decision_id=q.source_house_decision_id WHERE d.house_job_id=? AND q.status='WAITING' AND q.legacy_case_id IS NULL""",(j,)).fetchone():
                closed=False
                break
            rows=source.execute("""SELECT c.case_id FROM doctor_v2_house_decisions d
               JOIN doctor_v2_field_queue q ON q.source_house_decision_id=d.decision_id
               JOIN doctor_cases c ON c.case_id=q.legacy_case_id
               WHERE d.house_job_id=? AND c.state='FOR_SUZIE'""",(j,))
            ids.update(r[0] for r in rows)
        if not closed:
            continue
        from routing_identity import quarantine_ids
        ids.difference_update(quarantine_ids(source))
        ids.difference_update(excluded_field(b.db))
        # No implicit replay of a previously assigned case, even if the House
        # job is encountered under another batch. A new case has its own ID.
        ids={i for i in ids if not b.db.execute(
            "SELECT 1 FROM assigned WHERE role IN ('field','red') AND job_id=?",(i,)).fetchone()}
        if ids:
            packet=b.prepare(source,'field',at,sorted(ids))
            with b.db:
                b.db.executemany("INSERT OR IGNORE INTO assigned(request_key,role,job_id) VALUES (?,'field',?)",[(packet['request_key'],i) for i in ids])
        with b.db:
            b.db.execute('INSERT OR REPLACE INTO reviewed_cycle VALUES (?,?)',(flag,at.isoformat()))

def recovered_field(b,source,at):
    # Only explicitly audited replacement cases, never replay a previous assignment.
    from routing_identity import validate_case_route
    ids=[]
    for (cid,) in source.execute("""SELECT c.case_id FROM doctor_cases c JOIN doctor_v2_meta m
        ON m.key='routing_recovered_case:'||c.case_id WHERE c.state='FOR_SUZIE' ORDER BY c.priority DESC,c.case_id"""):
        if not validate_case_route(source,cid):continue
        if b.db.execute("SELECT 1 FROM assigned WHERE role IN ('field','red') AND job_id=?",(cid,)).fetchone():continue
        if cid not in excluded_field(b.db):ids.append(cid)
    if ids:
        packet=b.prepare(source,'field',at,ids)
        with b.db:
            b.db.executemany("INSERT OR IGNORE INTO assigned(request_key,role,job_id) VALUES (?,'field',?)",[(packet['request_key'],i) for i in ids])

NORMAL_HOLD = Path("/var/lib/suzie-doctor-delivery/normal-dispatch.hold")

def transfer(b):
    rows=b.db.execute("SELECT * FROM delivery WHERE state IN ('PREPARED','QUEUED','SENDING','SENT','ACCEPTED','WAITING') ORDER BY CASE role WHEN 'red' THEN 0 ELSE 1 END,created").fetchall()
    for row in rows:
        payload=json.loads(row['envelope'])
        # A manifest must exist before an external message may be sent.
        if not b.db.execute('SELECT 1 FROM assigned WHERE request_key=?',(row['request_key'],)).fetchone():
            continue
        call=b.reconcile(payload,rpc)
        if call['state']=='ACCEPTED' and call.get('deadline'):
            expiry=datetime.fromisoformat(call['deadline']).timestamp()
            with b.db:
                b.db.execute('UPDATE assigned SET deadline=? WHERE request_key=?',(expiry,row['request_key']))
        if call['state']=='QUEUED':
            if row['role'] in ('field','red'):
                jobs={r[0] for r in b.db.execute('SELECT job_id FROM assigned WHERE request_key=?',(row['request_key'],))}
                if jobs & excluded_field(b.db):
                    continue
            if NORMAL_HOLD.is_file() and row['role'] != 'red':
                continue
            r=rpc(dict(op='dispatch',expected_key=row['request_key']))
            if not r.get('ok') and r.get('error') not in ('different call is next','active call or unresolved failure','SMTP disabled; no attempt'):
                print('Wake returned',r.get('error','unknown'),flush=True)

def reconcile_preopen(b):
    reply = rpc({"op":"recovery_candidates"})
    if not reply.get("ok"):
        raise RuntimeError("Wake preopen reconciliation unavailable")
    for call in reply.get("preopen_undelivered", []):
        key, cid = call["request_key"], call["id"]
        row = b.db.execute("SELECT role,state,call_id FROM delivery WHERE request_key=?", (key,)).fetchone()
        if not row or row["call_id"] != cid or row["state"] not in ("SENT", "TIMEOUT", "FAILED"):
            continue
        if row["role"] == "house":
            with b.db:
                b.db.execute("INSERT OR IGNORE INTO failed_house_review VALUES(?,?,?)",
                             (key, call["updated"], call["result"]))
        elif row["role"] == "wilson":
            assigned = b.db.execute("SELECT job_id FROM assigned WHERE request_key=? AND role='wilson'", (key,)).fetchall()
            if len(assigned) != 1:
                continue
            job_id = assigned[0][0]
            with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=10) as source:
                job = source.execute("SELECT mode,status FROM doctor_v2_wilson_jobs WHERE wilson_job_id=?", (job_id,)).fetchone()
                if job != ("NIGHTLY_RESEARCH", "WAITING"):
                    continue
            # This service owns the delivery ledger only. The scheduled Wilson
            # preparation service owns the canonical Doctor DB and imports this receipt.
            with b.db:
                b.db.execute("INSERT OR IGNORE INTO wilson_preopen_review VALUES(?,?,?,?)",
                             (key,cid,job_id,call["updated"]))
                b.db.execute("UPDATE delivery SET state='FAILED',updated=?,result=? WHERE request_key=? AND call_id=? AND state IN ('SENT','TIMEOUT','FAILED')",
                             (call["updated"],call["result"],key,cid))
            continue
        else:
            continue
        with b.db:
            b.db.execute("UPDATE delivery SET state='FAILED',updated=?,result=? WHERE request_key=? AND call_id=? AND state IN ('SENT','TIMEOUT','FAILED')",
                         (call["updated"],call["result"],key,cid))

def main():
    b=Bindings(LEDGER);setup(b)
    at=datetime.now(timezone.utc)
    if sys.argv[1:]==['init']:
        initialize(b,at)
        return
    setup_recovery(b.db)
    reconcile_preopen(b)
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as source:
        source.execute('BEGIN')
        recover(b,source,rpc,at)
        from wake_terminal_review import review_last_house
        review_last_house(source,b.db,at)
        if sys.argv[1:]==['--recover-only']:
            return
        for (case_id,) in source.execute("""SELECT c.case_id FROM doctor_cases c JOIN doctor_v2_meta m
          ON m.key='wake_red_case:'||c.case_id AND m.value='verified-local-episode'
          WHERE c.client_id='orangepi4pro' AND c.state='FOR_SUZIE' ORDER BY c.case_id"""):
            if b.db.execute("SELECT 1 FROM assigned WHERE role='red' AND job_id=?",(case_id,)).fetchone():
                continue
            packet=b.prepare(source,'red',at,[case_id])
            with b.db:
                b.db.execute("INSERT OR IGNORE INTO assigned(request_key,role,job_id) VALUES (?,'red',?)",(packet['request_key'],case_id))
        for role in ('house','wilson'):
            due(b,source,role,at)
        field_after_house(b,source,at)
        recovered_field(b,source,at)
    transfer(b)

if __name__=='__main__':
    main()
