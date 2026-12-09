"""Keep the canonical Wilson cursor and detect late or revised clinical outcomes."""
import hashlib,json
from routing_identity import quarantine_ids
FIELDS='case_id,client_id,source_key,summary,disease_id,state,outcome,result_json,updated_at'
def reports(db):
    for row in db.execute('SELECT '+FIELDS+' FROM doctor_cases WHERE outcome IS NOT NULL ORDER BY case_id'):
        item=dict(row)
        item['result']=json.loads(item.pop('result_json') or '{}')
        yield item

def digest(item):
    clinical={k:item.get(k) for k in ('client_id','source_key','summary','disease_id','state','outcome','result')}
    return hashlib.sha256(json.dumps(clinical,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def install(db,cursor):
    db.execute('CREATE TABLE IF NOT EXISTS doctor_wilson_review_version(case_id INTEGER PRIMARY KEY, digest TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS doctor_wilson_applied_job(job_id INTEGER PRIMARY KEY)')
    key='wilson_review_version_baseline'
    if not db.execute('SELECT 1 FROM doctor_v2_meta WHERE key=?',(key,)).fetchone():
        db.executemany('INSERT INTO doctor_wilson_review_version VALUES (?,?)',[(r['case_id'],digest(r)) for r in reports(db) if r['case_id']<=cursor])
        latest=db.execute('SELECT coalesce(max(wilson_job_id),0) FROM doctor_v2_wilson_jobs').fetchone()[0]
        db.execute('INSERT INTO doctor_v2_meta(key,value) VALUES (?,?)',(key,str(latest)))

def changed(db,cursor):
    cutoff=int(db.execute("SELECT value FROM doctor_v2_meta WHERE key='wilson_review_version_baseline'").fetchone()[0])
    jobs=db.execute("""SELECT wilson_job_id,batch_json FROM doctor_v2_wilson_jobs
     WHERE wilson_job_id>? AND mode='HOURLY_REVIEW' AND status='DONE'
     AND wilson_job_id NOT IN (SELECT job_id FROM doctor_wilson_applied_job) ORDER BY wilson_job_id""",(cutoff,)).fetchall()
    for jid,raw in jobs:
        for case in json.loads(raw).get('case_reports',[]):
            db.execute('INSERT OR REPLACE INTO doctor_wilson_review_version VALUES (?,?)',(case['case_id'],digest(case)))
        db.execute('INSERT INTO doctor_wilson_applied_job VALUES (?)',(jid,))
    prior=dict(db.execute('SELECT case_id,digest FROM doctor_wilson_review_version'))
    held=quarantine_ids(db)
    return [r for r in reports(db) if r['case_id'] not in held and prior.get(r['case_id'])!=digest(r)]
