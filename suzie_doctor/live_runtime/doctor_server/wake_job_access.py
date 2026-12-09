"""Look up a locally issued, presently accepted House or Wilson assignment."""
import sqlite3
from pathlib import Path

LEDGER=Path('/var/lib/suzie-doctor-delivery/ledger.sqlite3')

def accepted_job(role,job_id,path=LEDGER):
    if not path.exists():
        return None
    try:
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2) as db:
            row=db.execute("""SELECT d.call_id FROM delivery d JOIN assigned a USING(request_key)
              WHERE a.role=? AND a.job_id=? AND d.state='ACCEPTED'
              AND a.deadline > unixepoch() ORDER BY a.deadline DESC LIMIT 1""",(role,job_id)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
