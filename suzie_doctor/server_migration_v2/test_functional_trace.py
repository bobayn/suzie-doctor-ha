import unittest,asyncio
from datetime import datetime,timezone,timedelta
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"rootfs/app/suzie_doctor"))
from functional_trace import probe,digest
NOW=datetime(2026,12,9,18,tzinfo=timezone.utc)
def ts(delta):return (NOW+timedelta(seconds=delta)).isoformat()
def contract(service="media_player.turn_on"):
    gas=service=="camera.snapshot"
    return dict(version=1,automation="automation.test",problem_key="original",case_id=123,not_before=ts(-900),max_age_seconds=86400,
        service=service,target="camera.test" if gas else "media_player.test",min_passes=2 if gas else 1,require_state_transition=not gas,
        **({"trigger_entity":"switch.test","trigger_to":"unavailable"} if gas else {}))
def run(i=-60,status="finished"):
    return dict(run_id=str(i),item_id="1",state="stopped",script_execution=status,timestamp={"start":ts(i),"finish":ts(i+5)})
def detail(r,c,target=None,trigger=True,action=True):
    d=dict(r);service=c["service"].split(".")
    d["trace"]={}
    if action:d["trace"]["action/0"]=[dict(timestamp=r["timestamp"]["start"],result={"params":{"domain":service[0],"service":service[1],"target":{"entity_id":[target or c["target"]]}}})]
    if trigger and c.get("trigger_entity"):
        d["trace"]["trigger/0"]=[{"changed_variables":{"trigger":{"entity_id":c["trigger_entity"],"to_state":{"state":"unavailable"}}}}]
    return d
class Fake:
    def __init__(self,c,runs,details,history=True):self.c=c;self.runs=runs;self.details=details;self.h=history
    async def get_states(self):return [{"entity_id":self.c["automation"],"attributes":{"id":"1"}}]
    async def ws_command(self,t,**a):return self.runs if t=="trace/list" else self.details[a["run_id"]]
    async def history(self,*a):return [[{"state":"off","last_changed":ts(-61)},{"state":"on","last_changed":ts(-58)}]] if self.h else [[]]
class Tests(unittest.TestCase):
    def status(self,c,runs,ds,h=True):return asyncio.run(probe(Fake(c,runs,ds,h),c,NOW))["status"]
    def test_tv(self):
        c=contract();r=run();self.assertEqual(self.status(c,[r],{r["run_id"]:detail(r,c)}),"PASS")
    def test_wrong_target(self):
        c=contract();r=run();self.assertEqual(self.status(c,[r],{r["run_id"]:detail(r,c,"media_player.other")}),"INCONCLUSIVE")
    def test_branch_skipped(self):
        c=contract();r=run();self.assertEqual(self.status(c,[r],{r["run_id"]:detail(r,c,action=False)}),"INCONCLUSIVE")
    def test_no_actual_state_transition(self):
        c=contract();r=run();self.assertEqual(self.status(c,[r],{r["run_id"]:detail(r,c)},False),"INCONCLUSIVE")
    def test_stale(self):
        c=contract();r=run(-999);self.assertEqual(self.status(c,[r],{}),"INCONCLUSIVE")
    def test_later_failure(self):
        c=contract();r=run();self.assertEqual(self.status(c,[r,run(-20,"error")],{r["run_id"]:detail(r,c)}),"FAIL")
    def test_gas_two_exact_runs(self):
        c=contract("camera.snapshot");runs=[run(-60),run(-120)];self.assertEqual(self.status(c,runs,{r["run_id"]:detail(r,c) for r in runs}),"PASS")
    def test_gas_wrong_trigger(self):
        c=contract("camera.snapshot");runs=[run(-60),run(-120)];self.assertEqual(self.status(c,runs,{r["run_id"]:detail(r,c,trigger=False) for r in runs}),"INCONCLUSIVE")
    def test_gas_one_success_insufficient(self):
        c=contract("camera.snapshot");r=run();self.assertEqual(self.status(c,[r],{r["run_id"]:detail(r,c)}),"INCONCLUSIVE")
    def test_duplicate_runs_cannot_count_twice(self):
        c=contract("camera.snapshot");r=run();self.assertEqual(self.status(c,[r,r],{r["run_id"]:detail(r,c)}),"INCONCLUSIVE")
    def test_newer_aborted_is_inconclusive(self):
        c=contract();r=run();self.assertEqual(self.status(c,[r,run(-20,"aborted")],{r["run_id"]:detail(r,c)}),"INCONCLUSIVE")
if __name__=="__main__":unittest.main()
