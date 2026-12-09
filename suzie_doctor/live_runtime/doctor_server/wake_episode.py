"""Persist Orange Pro RED episodes independently of cloud and Doctor availability."""
import json,sqlite3
from uuid import uuid4

class Episodes:
    def __init__(self,path):
        self.db=sqlite3.connect(path)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS episodes(
              id TEXT PRIMARY KEY, started TEXT NOT NULL, evidence TEXT NOT NULL,
              triggers TEXT NOT NULL, recovered TEXT)""")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active ON episodes((1)) WHERE recovered IS NULL")

    def observe(self,at,data,active):
        from threshold_monitor import COMPARE
        red=[r for r in active if r[1]=='RED']
        old=self.db.execute('SELECT id,triggers FROM episodes WHERE recovered IS NULL').fetchone()
        if red:
            if old:
                old_rules=json.loads(old[1])
                combined=list(old_rules)
                for r in red:
                    if list(r) not in combined: combined.append(list(r))
                if combined!=old_rules:
                    with self.db:self.db.execute('UPDATE episodes SET triggers=? WHERE id=?',(json.dumps(combined),old[0]))
                return old[0]
            incident=uuid4().hex
            with self.db:
                self.db.execute('INSERT INTO episodes VALUES (?,?,?,?,NULL)',(incident,at,json.dumps(data),json.dumps(red)))
            return incident
        if old:
            rules=json.loads(old[1])
            # Unknown values or a duration reset after restart do not end an episode.
            if all(m in data and not COMPARE[op](data[m],limit) for m,_,op,limit,_,_ in rules):
                with self.db:self.db.execute('UPDATE episodes SET recovered=? WHERE id=?',(at,old[0]))
        return None
