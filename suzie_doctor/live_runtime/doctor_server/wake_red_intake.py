"""Import verified local Pro threshold episodes into the original CASE journal."""
import json,math,re,sqlite3,os
from pathlib import Path
from case_journal import CaseJournal
from threshold_monitor import SERVER,COMPARE
from wake_envelope import DB

def ingest(episodes,doctor,client_id=None):
    client_id=client_id or os.environ.get("SUZIE_DOCTOR_LOCAL_THRESHOLD_CLIENT_ID")
    if not client_id: raise ValueError("local threshold client ID not configured")
    if not episodes.is_file():
        return
    source=sqlite3.connect(episodes.as_uri()+'?mode=ro',uri=True)
    source.row_factory=sqlite3.Row
    c=sqlite3.connect(doctor.as_uri()+'?mode=rw',uri=True,timeout=10)
    journal=None
    try:
        for r in source.execute('SELECT * FROM episodes ORDER BY started'):
            episode=r['id']; key='pro-threshold:'+episode
            if not re.fullmatch('[a-f0-9]{32}',episode):
                raise ValueError('invalid episode ID')
            row=c.execute("SELECT case_id FROM doctor_cases WHERE client_id=? AND source_key=?",(client_id,key)).fetchone()
            if not row:
                data=json.loads(r['evidence'])
                rules=[tuple(x) for x in json.loads(r['triggers'])]
                if not rules or any(x not in SERVER or x[1]!='RED' for x in rules):
                    raise ValueError('unrecognized local threshold')
                if not any(type(data.get(m)) in (float,int) and math.isfinite(data[m]) and COMPARE[op](data[m],limit) for m,_,op,limit,_,_ in rules):
                    raise ValueError('missing threshold evidence')
                if journal is None:
                    journal=CaseJournal(doctor)
                case,_=journal.escalate(client_id=client_id,source_key=key,source_request_id=episode,summary='RED local CPU/RAM/temperature threshold',problem=dict(severity='RED',patient=client_id,source='suzie-doctor-threshold-observer.service',episode=episode,first_seen=r['started'],observed=data,trigger_rules=rules,protection='automatic reboot not commissioned; verify local measurements and report'),priority=100,actor='local_threshold_intake')
                row=(case['case_id'],)
            marker='wake_red_case:'+str(row[0])
            if not c.execute("SELECT 1 FROM doctor_v2_meta WHERE key=?",(marker,)).fetchone():
                with c:
                    c.execute("INSERT INTO doctor_v2_meta(key,value) VALUES (?,'verified-local-episode')",(marker,))
    finally:
        if journal: journal.conn.close()
        c.close();source.close()

if __name__=='__main__':
    ingest(Path('/var/lib/suzie-doctor-observations/episodes.sqlite3'),DB)
