"""Conservative evidence links. Links are provenance, not diagnoses or treatment authority."""
from collections import defaultdict
import json
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

def canonical_url(s):
    if not isinstance(s,str):return ""
    try:
        p=urlsplit(s.strip())
        if p.scheme not in ("http","https") or not p.hostname:return ""
        return urlunsplit((p.scheme.lower(),p.netloc.lower(),p.path.rstrip("/"),p.query,""))
    except ValueError:return ""

def strings(v):
    if isinstance(v,str):yield v
    elif isinstance(v,dict):
        for a in v.values():yield from strings(a)
    elif isinstance(v,(list,tuple)):
        for a in v:yield from strings(a)

def urls(v):return {u for x in strings(v) if (u:=canonical_url(x))}
def load_json(path):
    # A missing or corrupt canonical input must never be interpreted as an empty KB.
    v=json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(v,dict):raise ValueError("canonical input must be object: "+str(path))
    return v

class KnowledgeLinks:
    def __init__(self, conn, master, normalized):
        self.aliases=normalized.get("disease_aliases") or {}
        self.incidents={str(x["id"]):x for x in master["incidents"] if isinstance(x,dict) and x.get("id")}
        self.diseases={str(x["disease_id"]):x for x in normalized["diseases"] if isinstance(x,dict) and x.get("disease_id")}
        self.incident_links=defaultdict(set);self.incident_sources=defaultdict(set)
        self.update_incidents=defaultdict(set);self.update_diseases=defaultdict(set)
        self.protocol_diseases={};self.protocol_drafts={}
        for did,d in self.diseases.items():
            for iid in d.get("incident_refs") or []:
                if iid in self.incidents:self.incident_links[str(iid)].add(self.resolve(did))
        for iid,x in self.incidents.items():
            for u in urls(x.get("source")):self.incident_sources[u].add(iid)
        for pid,did,raw in conn.execute("SELECT protocol_id,disease_id,candidate_json FROM doctor_v2_protocol_candidates"):
            d=json.loads(raw or "{}")
            did=self.resolve(did or d.get("disease_id"))
            if did:self.protocol_diseases[pid]=did
            draft=d.get("disease")
            if did and isinstance(draft,dict) and str(draft.get("disease_id") or "")==str(d.get("disease_id") or ""):
                self.protocol_drafts.setdefault(did,draft)
            # A thread can describe several different failures. Do not infer a
            # Disease from URL equality alone; require reviewed incident ID.
        for jid,raw in conn.execute("SELECT wilson_job_id,result_json FROM doctor_v2_wilson_jobs WHERE status='DONE'"):
            d=json.loads(raw or "{}")
            if not isinstance(d,dict):continue
            for r in d.get("incident_reviews") or []:
                if not isinstance(r,dict):continue
                iid=str(r.get("master_incident_id") or "")
                if iid not in self.incidents:continue
                for key in r.get("library_update_keys") or []:
                    self.update_incidents[jid,str(key)].add(iid)
                    pid=str(r.get("protocol_id") or "")
                    if pid in self.protocol_diseases:
                        did=self.protocol_diseases[pid]
                        self.update_diseases[jid,str(key)].add(did)
                        self.incident_links[iid].add(did)
        # Explicit update provenance also supplies durable links.
        for jid,key,did,scope,payload,prov in conn.execute("SELECT wilson_job_id,update_key,disease_id,source_scope,payload_json,provenance_json FROM doctor_wilson_knowledge_updates"):
            if scope!="EXTERNAL":continue
            p=json.loads(prov or "{}")
            ids={x for x in strings(p) if x in self.incidents}
            self.update_incidents[jid,key].update(ids)
            if did:
                did=self.resolve(did);self.update_diseases[jid,key].add(did)
                for iid in ids:self.incident_links[iid].add(did)

    def resolve(self,did):
        did=str(did or "");seen=set()
        while did and did in self.aliases and did not in seen:
            seen.add(did);did=str(self.aliases[did])
        return did

    def incident(self,iid):
        return sorted(self.incident_links.get(iid,set()))

    def update(self,jid,key,did,scope,payload,prov):
        ds=set(self.update_diseases.get((jid,key),set()))
        if did:ds.add(self.resolve(did))
        if scope!="EXTERNAL":return sorted(ds),[]
        ids=set(self.update_incidents.get((jid,key),set()))
        ids.update(x for x in strings(prov) if x in self.incidents)
        for iid in ids:ds.update(self.incident_links.get(iid,set()))
        return sorted(ds),sorted(ids)

def primary(dids):return dids[0] if len(dids)==1 else None
