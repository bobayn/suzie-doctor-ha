from pathlib import Path
from datetime import datetime, timezone
import math
import operator
import time
import json

# metric, level, comparison, threshold, seconds, strict duration
TEMP=[('temp','YELLOW','>',75,0,False),('temp','RED','>',85,300,False),('temp','RED','>',90,0,False)]
SERVER=TEMP+[('cpu','YELLOW','>',80,1800,True),('cpu','RED','>=',95,1200,False),('cpu','RED','==',100,180,False),('ram','YELLOW','>',80,1800,True),('ram','RED','>',90,600,True),('ram','RED','>',95,60,True)]
AI=TEMP+[('available','YELLOW','<',2*1024**3,600,True),('confirmed_available','RED','<',500*1024**2,60,True)]
BATTERY=[('max_cell','RED','>',3.55,30,True)]
COMPARE={'>':operator.gt,'>=':operator.ge,'==':operator.eq,'<':operator.lt}

class Monitor:
    def __init__(self,rules,gap):
        self.rules=rules
        self.gap=gap
        self.since={}
        self.last=None

    def sample(self,now,values):
        if self.last is None or not 0 < now-self.last <= self.gap:
            self.since.clear()
        self.last=now
        active=[]
        for rule in self.rules:
            metric,level,op,limit,seconds,strict=rule
            v=values.get(metric)
            if type(v) not in (int,float) or not math.isfinite(v) or not COMPARE[op](v,limit):
                self.since.pop(rule,None)
                continue
            elapsed=now-self.since.setdefault(rule,now)
            if elapsed>seconds or (elapsed==seconds and not strict):
                active.append(rule)
        return active

def read_cpu():
    fields=list(map(int,Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    return sum(fields),fields[3]+fields[4]

def sample_pro(previous):
    current=read_cpu()
    mem={line.split(':')[0]:int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemAvailable:', 'MemTotal:'))}
    values={'ram':100*(1-mem['MemAvailable']/mem['MemTotal'])}
    if previous:
        total=current[0]-previous[0]
        idle=current[1]-previous[1]
        if total>0 and 0<=idle<=total:
            values['cpu']=100*(1-idle/total)
    temps=[]
    for zone in Path('/sys/class/thermal').glob('thermal_zone*'):
        if (zone/'type').read_text().strip() in ('cpub_thermal_zone','cpul_thermal_zone'):
            temps.append(int((zone/'temp').read_text())/1000)
    if len(temps)==2:
        values['temp']=max(temps)
    return values,current

def run():
    from wake_episode import Episodes
    episodes=Episodes("/var/lib/suzie-doctor-observations/episodes.sqlite3")
    monitor=Monitor(SERVER,8)
    prev=None
    last_state=None
    while True:
        try:
            data,prev=sample_pro(prev)
        except (ValueError,OSError,KeyError):
            data,prev={},None
        active=monitor.sample(time.monotonic(),data)
        episodes.observe(datetime.now(timezone.utc).isoformat(),data,active)
        state=tuple(active),tuple(sorted(data))
        if state!=last_state:
            print(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(),patient='orangepi4pro',observed=data,active=active,delivery='observation_only')),flush=True)
            last_state=state
        time.sleep(5)

if __name__=='__main__':
    run()
