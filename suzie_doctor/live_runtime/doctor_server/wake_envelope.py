"""Build a bounded Doctor Wake request from canonical job identifiers."""
from datetime import datetime,timezone
from pathlib import Path
import json
import sqlite3
import sys

DB=Path('/var/lib/suzie-doctor-server/server.sqlite3')
PROJECTS={'house':'Доктор Хаус','wilson':'Доктор Вилсон','field':'Доктор Сьюзи','red':'Доктор Сьюзи'}
PRIORITY={'house':'YELLOW','wilson':'NORMAL','field':'YELLOW','red':'RED'}

def build(db,role,now,case_ids=(),*,wilson_mode=None,exclude_house_ids=(),wilson_resume=None):
    if role=='house':
        excluded=set(exclude_house_ids)
        ids=[r[0] for r in db.execute("SELECT house_job_id FROM doctor_v2_house_jobs WHERE status='WAITING' ORDER BY house_job_id") if r[0] not in excluded]
        if not ids:
            return None
        slot=int(now.timestamp())//14400
        key=f'house-{slot}'
        task='Плановый осмотр House. Прочитай через Suzie Home каждое задание по его ID, сверь с актуальной карточкой пациента, обработай одним сеансом. При наличии экспериментальных кандидатов соблюдай VALIDATE_FIRST либо передай experimental_candidate_disposition и experimental_decline_reason. ok=false не является завершением. ID заданий: '+','.join(map(str,ids))
    elif role=='wilson':
        if wilson_resume:
            job,attempt=wilson_resume
            row=db.execute("SELECT wilson_job_id,mode FROM doctor_v2_wilson_jobs WHERE wilson_job_id=? AND mode=? AND status IN ('WAITING','CLAIMED') AND EXISTS (SELECT 1 FROM doctor_wilson_submission_drafts WHERE wilson_job_id=?)",(job,wilson_mode,job)).fetchone()
            if not row:return None
            key=f'wilson-resume-{attempt}-{row[0]}'
        else:
            row=db.execute("SELECT wilson_job_id,mode FROM doctor_v2_wilson_jobs WHERE status='WAITING' AND (? IS NULL OR mode=?) AND NOT EXISTS (SELECT 1 FROM doctor_v2_meta WHERE key='reviewed_wilson_timeout:'||wilson_job_id AND value='no-replay') ORDER BY wilson_job_id LIMIT 1",(wilson_mode,wilson_mode)).fetchone()
            if not row:return None
            key=f'wilson-{row[0]}'
        task=f'WILSON #{row[0]}. Прочитай doctor.wilson.job.get через Suzie Home, режим {row[1]}. Следуй result_contract; восстанови latest_draft, не повторяй сохранённые инциденты. PREFLIGHT без записи, CHECKPOINT для промежуточного результата. Ошибки структуры исправляй и повторяй отправку; не завершай FAILED из-за схемы/транспорта. Успех только после durable_receipt DONE; при потере ответа перечитай job. External evidence не даёт 3/3. Каждому review — свой Library finding с provenance и claim_class.'
    else:
        ids=sorted(set(case_ids))
        if not ids or any(type(i)!=int or i<=0 for i in ids):
            raise ValueError('Invalid case ids')
        if role=='red' and len(ids)!=1:
            raise ValueError('Expected one emergency case')
        for i in ids:
            row=db.execute('SELECT state,problem_json FROM doctor_cases WHERE case_id=?',(i,)).fetchone()
            if not row or row[0]!='FOR_SUZIE':
                raise ValueError('Case is not waiting for Field')
            if role=='red':
                # Caller must bind the CASE to an independently authenticated local incident.
                # The free-text problem or severity alone never grants this route.
                bound=db.execute("SELECT 1 FROM doctor_v2_meta WHERE key=? AND value='verified-local-episode'",(f'wake_red_case:{i}',)).fetchone()
                if not bound:
                    raise ValueError('Missing verified RED provenance')
            else:
                p=json.loads(row[1])
                if not db.execute("SELECT 1 FROM doctor_v2_house_decisions WHERE decision_id=? AND house_job_id=?",(p.get('house_decision_id'),p.get('house_job_id'))).fetchone():
                    raise ValueError('Missing House decision')
        key=role+'-'+'-'.join(map(str,ids))
        task=('Экстренный вызов напрямую к ДС. ' if role=='red' else 'Единый плановый пакет ДС. ')+'Актуализируй состояние и работай через штатный CASE-контракт. ID CASE: '+','.join(map(str,ids))
        if role=='red':task+=' Нативный пациент: точечные наблюдения не доказывают устойчивое восстановление. При отсутствии такой проверки заверши HUMAN_REQUIRED с типом MISSING_CAPABILITY, capability=native.sustained_recovery и конкретной причиной; не оставляй VERIFYING и не заявляй успешное лечение.'
    return dict(op='submit',project=PROJECTS[role],priority=PRIORITY[role],request_key='doctor-'+key,task=task)

if __name__=='__main__':
    role=sys.argv[1]
    if role not in PROJECTS:
        raise SystemExit('Unknown role')
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as db:
        envelope=build(db,role,datetime.now(timezone.utc),list(map(int,sys.argv[2:])))
    print(json.dumps(envelope,ensure_ascii=False))
