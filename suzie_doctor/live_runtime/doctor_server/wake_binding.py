"""Freeze one transport payload per role slot and reconcile durable Wake receipts."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from wake_envelope import build

class Bindings:
    def __init__(self,path):
        self.db=sqlite3.connect(path,timeout=15)
        self.db.row_factory=sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS delivery(
          request_key TEXT PRIMARY KEY, role TEXT NOT NULL, envelope TEXT NOT NULL,
          call_id TEXT UNIQUE, state TEXT NOT NULL DEFAULT 'PREPARED',
          created TEXT NOT NULL, updated TEXT NOT NULL, result TEXT)""")

    def prepare(self,source,role,at,case_ids=(),wilson_mode=None,exclude_house_ids=(),wilson_resume=None):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            if role=='house':
                key='doctor-house-'+str(int(at.timestamp())//14400)
                old=self.db.execute('SELECT envelope FROM delivery WHERE request_key=?',(key,)).fetchone()
                if old:
                    self.db.commit()
                    return json.loads(old[0])
            payload=build(source,role,at,case_ids,wilson_mode=wilson_mode,exclude_house_ids=exclude_house_ids,wilson_resume=wilson_resume)
            if payload:
                key=payload['request_key']
                self.db.execute("INSERT OR IGNORE INTO delivery(request_key,role,envelope,created,updated) VALUES (?,?,?,?,?)",(key,role,json.dumps(payload,ensure_ascii=False),at.isoformat(),at.isoformat()))
                payload=json.loads(self.db.execute('SELECT envelope FROM delivery WHERE request_key=?',(key,)).fetchone()[0])
            self.db.commit()
            return payload
        except BaseException:
            self.db.rollback()
            raise

    def reconcile(self,payload,rpc):
        # Submit is idempotent and can recover a lost local write after a remote commit.
        response=rpc(payload)
        if not response.get('ok'):
            raise RuntimeError(response.get('error','Wake submit failed'))
        call=response['call']
        if any(call[k]!=payload[k] for k in ('request_key','project','priority')):
            raise ValueError('Wake response does not match the frozen envelope')
        with self.db:
            changed=self.db.execute("""UPDATE delivery SET call_id=?,state=?,updated=?,result=?
             WHERE request_key=? AND (call_id IS NULL OR call_id=?)""",
             (call['id'],call['state'],call['updated'],call.get('result'),call['request_key'],call['id']))
            if changed.rowcount!=1:
                raise ValueError('Wake call binding changed')
        return call
