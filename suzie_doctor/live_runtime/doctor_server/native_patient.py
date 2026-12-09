"""Dedicated, signed, read-only Linux patient. No shell, HA actions or repair."""
import argparse
import base64
import hashlib
import json
import os
import secrets
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, build_opener, HTTPSHandler, ProxyHandler, HTTPRedirectHandler
from urllib.parse import urlsplit
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from threshold_monitor import sample_pro, read_cpu

VERSION=1
TOOLS=("doctor.capabilities","doctor.suite","doctor.diagnose")
PATHS=frozenset(("/v1/license","/v1/client/commands/poll","/v1/client/commands/result"))

def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()

def b64(value):
    return base64.b64encode(value).decode()

def allowed(tool,args,case_id):
    if type(case_id) is not int or case_id<=0 or not isinstance(args,dict):return False
    if tool in TOOLS[:2]:return not args
    if tool!="doctor.diagnose" or args.get("execute") is not False or set(args)-{"evidence","execute","risk_assessment"}:return False
    e=args.get("evidence")
    return isinstance(e,dict) and e.get("routing_intent")=="FIELD_CASE_DIAGNOSTIC" and type(e.get("field_case_id")) is int and e["field_case_id"]==case_id and not any(k in e for k in ("experimental_protocol_id","field_action","field_action_request","execute","explicit_confirmation","server_functional_probe"))

def execute(command,client_id,observe=None):
    cid=command.get("case_id");ctx=command.get("trusted_context") or {}
    if command.get("client_id")!=client_id or ctx.get("source")!="doctor_ai" or ctx.get("case_id")!=cid or not ctx.get("wake_read_call") or ctx.get("native_readonly")!=True:
        raise ValueError("invalid exact-client command context")
    tool=command.get("tool_name");args=command.get("arguments")
    if not allowed(tool,args,cid):raise ValueError("unsupported native command")
    if tool in TOOLS[:2]:
        return {"result":"CAPABILITIES","native_readonly":True,"version":VERSION,"compatible":True,"diagnosis_allowed":True,"treatment_allowed":False,"tools":list(TOOLS),"metrics":["cpu","ram","temp"],"verification":"point observation only; no recovery or treatment credit"}
    values=(observe or snapshot)()
    return {"result":"HOST_OBSERVATION","native_readonly":True,"case_id":cid,"observed_at":datetime.now(timezone.utc).isoformat(),"metrics":values,"units":{"cpu":"percent","ram":"percent","temp":"C"},"treatment_credit":False,"verification":"point observation only; sustained recovery not verified"}

def snapshot():
    prev=read_cpu()
    time.sleep(1)
    values,_=sample_pro(prev)
    return {k:round(v,3) for k,v in values.items() if k in ("cpu","ram","temp")}

def init_key(path):
    path=Path(path)
    if not path.exists():
        key=Ed25519PrivateKey.generate()
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    return load_key(path)

def load_key(path):
    key=serialization.load_pem_private_key(Path(path).read_bytes(),password=None)
    if not isinstance(key,Ed25519PrivateKey):raise ValueError("wrong patient key type")
    return key

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise ValueError("redirect refused")

class Client:
    def __init__(self,config):
        self.id=config["client_id"]
        self.base=config["server_url"].rstrip("/")
        u=urlsplit(self.base)
        if u.scheme!="https" or not u.hostname or u.username or u.password or u.path or u.query or u.fragment:raise ValueError("fixed HTTPS origin required")
        self.key=load_key(config["private_key"])
        self.server=serialization.load_pem_public_key(Path(config["server_public_key"]).read_bytes())
        if not isinstance(self.server,Ed25519PublicKey):raise ValueError("wrong server key type")
        self.opener=build_opener(ProxyHandler({}),NoRedirect(),HTTPSHandler(context=ssl.create_default_context(cafile=config["tls_certificate"])))
    def post(self,path,body):
        if path not in PATHS:raise ValueError("native path not permitted")
        raw=canonical(body);stamp=int(time.time());nonce=secrets.token_urlsafe(24)
        signature=self.key.sign(f"{stamp}\n{nonce}\n{hashlib.sha256(raw).hexdigest()}".encode())
        req=Request(self.base+path,data=raw,headers={"Content-Type":"application/json","X-Suzie-Client-ID":self.id,"X-Suzie-Timestamp":str(stamp),"X-Suzie-Nonce":nonce,"X-Suzie-Signature":b64(signature)})
        with self.opener.open(req,timeout=10) as response:
            # No redirects to another origin, or to an unapproved path.
            if response.geturl()!=self.base+path:raise ValueError("redirect refused")
            envelope=json.loads(response.read(1048576))
        if envelope.get("algorithm")!="ed25519":raise ValueError("invalid envelope")
        payload=envelope["payload"]
        self.server.verify(base64.b64decode(envelope["signature"],validate=True),canonical(payload))
        if payload.get("client_id")!=self.id:raise ValueError("wrong client in envelope")
        return payload

def run(config):
    client=Client(config)
    print("Native read-only patient started",flush=True)
    last=None
    while True:
        try:
            response=client.post("/v1/client/commands/poll",{"native_readonly_version":VERSION})
            state="connected"
            command=response.get("command")
            if command:
                if command.get("client_id")!=client.id:raise ValueError("wrong command client")
                try:result=execute(command,client.id);error=None
                except Exception as exc:result={};error=type(exc).__name__
                client.post("/v1/client/commands/result",{"command_id":command["command_id"],"result":result,"error":error})
                print("Native read-only command recorded",command["command_id"],error or "OK",flush=True)
        except Exception as exc:state=type(exc).__name__
        if state!=last:print("Native patient connection",state,flush=True);last=state
        time.sleep(3)

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--config",required=True)
    parser.add_argument("--init-key",action="store_true")
    parser.add_argument("--check",action="store_true")
    args=parser.parse_args()
    config=json.loads(Path(args.config).read_text())
    if args.init_key:
        key=init_key(config["private_key"])
        print(b64(key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)))
    elif args.check:
        client=Client(config)
        print(json.dumps({"signed_license":client.post("/v1/license",{})["license"],"metrics":snapshot()}))
    else:run(config)
