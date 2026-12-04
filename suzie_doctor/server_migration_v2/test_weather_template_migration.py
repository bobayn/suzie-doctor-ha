import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"rootfs/app"))
from suzie_doctor.weather_template_migration import plan,repair_weather,OPTIONS
ISSUE="deprecated_weather_template_options_0123456789abcdef"
SOURCE='homeassistant: !include other.yaml\ntemplate:\n  - weather:\n      - name: "Demo weather"\n        unique_id: weather_test_unique\n'+''.join(f'        {k}: "{{{{ 1 }}}}" # preserved\n' for k in OPTIONS)+'  - sensor:\n      - name: Unrelated\n        state: "{{ 1 }}"\n'
REPAIR={"domain":"template","issue_id":ISSUE,"translation_key":"deprecated_weather_template_options","translation_placeholders":{"identifier":"name: Demo weather","options":"\n".join(f"- `configuration.yaml:{i+6}`: `{k}` → `{v}`" for i,(k,v) in enumerate(OPTIONS.items()))}}
class HA:
    def __init__(self,p,fail=False):
        self.path=p;self.fail=fail;self.reloads=0
    async def list_repairs(self):
        return [REPAIR] if "condition_template:" in self.path.read_text() else []
    async def get_states(self):
        return [{"entity_id":"weather.demo","state":"sunny","attributes":{"friendly_name":"Renamed weather","temperature":10,"humidity":72}}]
    async def get_entity_registry_entry(self, entity_id):
        return {"platform":"template","unique_id":"weather_test_unique"}
    async def _request(self,*a,**kw):
        return {"result":"invalid","errors":"mock invalid"} if self.fail and "condition_template:" not in self.path.read_text() else {"result":"valid","errors":None}
    async def call_service(self,*a):
        assert a==("template","reload",{})
        self.reloads+=1
class Test(unittest.IsolatedAsyncioTestCase):
    def test_plan(self):
        n,uid,new,keys=plan(SOURCE,REPAIR)
        self.assertEqual(uid,"weather_test_unique")
        expected=SOURCE
        for k,v in OPTIONS.items(): expected=expected.replace(k+":",v+":")
        self.assertEqual(new,expected);self.assertEqual(len(keys),8)
        _,_,crlf,_=plan(SOURCE.replace("\n","\r\n"),REPAIR)
        self.assertEqual(crlf,expected.replace("\n","\r\n"))
        with self.assertRaises(ValueError): plan("\n"+SOURCE,REPAIR)
        with self.assertRaises(ValueError): plan(SOURCE.replace("condition_template:","condition:"),REPAIR)
    async def test_success_and_backup(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"configuration.yaml";p.write_text(SOURCE);b=Path(d)/"backup"
            ha=HA(p)
            out=await repair_weather(ha,"template",ISSUE,path=p,backups=b)
            self.assertTrue(out["ok"]);self.assertEqual(ha.reloads,1)
            self.assertEqual(next(b.glob("*.yaml")).read_text(),SOURCE)
            with self.assertRaises(ValueError): await repair_weather(ha,"template",ISSUE,path=p,backups=b)
    async def test_rollback_and_wrong_identity(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"configuration.yaml";p.write_text(SOURCE);b=Path(d)/"backup"
            ha=HA(p,True)
            with self.assertRaises(ValueError): await repair_weather(ha,"http",ISSUE,path=p,backups=b)
            with self.assertRaises(RuntimeError): await repair_weather(ha,"template",ISSUE,path=p,backups=b)
            self.assertEqual(p.read_text(),SOURCE);self.assertEqual(ha.reloads,1)
if __name__=="__main__": unittest.main()
