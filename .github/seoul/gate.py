"""No dispatch, retries or credential access. Check approved default-branch runs."""
import json,subprocess,os
from datetime import datetime,timezone,timedelta
from source import ROOT,now,RUN,require
from build import online

def emit(**flags):
    with open(os.environ['GITHUB_OUTPUT'],'a') as f:
        for k,v in flags.items():print(k+'='+str(v).lower(),file=f)

def api(path):
    return json.loads(subprocess.check_output(['gh','api','repos/raspos/seoul-apartment-tracker/actions/'+path]))

def gate():
    mode=os.environ['MODE']
    require(mode in ('audit','refresh','recover','resume','metadata'),'mode')
    if mode=='audit':emit(go=True);return
    meta=json.loads((ROOT/'data/meta.json').read_bytes())
    public=online()
    if mode=='metadata':
        receipt=str((meta.get('ledger') or {}).get('run',''))
        require(os.getenv('GITHUB_EVENT_NAME')=='workflow_dispatch' and public==meta and
                receipt.isascii() and receipt.isdigit(),'unverified metadata request')
        return emit(go=True,metadata=True,receipt=receipt)
    if mode=='recover' or public!=meta:
        require(meta['asOf']>public['asOf'] and meta.get('ledger'),'upstream publication mismatch')
        return emit(go=True,recover=True)
    previous=api('workflows/refresh-seoul.yml/runs?branch=main&per_page=15')['workflow_runs']
    scheduled=os.getenv('GITHUB_EVENT_NAME')=='schedule'
    runs=[r for r in previous if r['status']=='completed' and str(r['id'])!=RUN
          and r.get('display_title')!='Seoul metadata only (no collection)']
    if not scheduled:runs=runs[:5]
    kst=timezone(timedelta(hours=9))
    today=datetime.fromisoformat(now()).astimezone(kst).date() if scheduled else None
    skip_today=False
    if mode!='resume':
        rejected=0
        for r in runs:
            steps=[s for j in api('runs/'+str(r['id'])+'/jobs')['jobs'] for s in j.get('steps') or [] if s['conclusion']=='success']
            names={s['name'] for s in steps}
            if {'HOLD_SOURCE','HOLD_VALIDATION','HOLD_INHERITED'}&names:
                print('::warning::Persistent source hold. Explicit review and resume required')
                return emit(hold=True)
            # A late cron must not repeat a manual or fallback collection.
            # A single transient failure suppresses this KST day only, unlike HOLD.
            collected='Collect 25 districts from MOLIT' in names
            if scheduled and datetime.fromisoformat(r['updated_at']).astimezone(kst).date()==today:
                if collected or r['conclusion'] in ('failure','cancelled','timed_out','action_required','startup_failure'):
                    skip_today=True
            if collected:
                if 'NO_NEW_RELEASE' in names or 'Verify public receipt and frontend' in names:
                    if (datetime.fromisoformat(now())-datetime.fromisoformat(r['updated_at'])).total_seconds()<10800:
                        print('Recent collection already confirmed');return emit(duplicate=True)
                break
            if r['conclusion']=='failure':rejected+=1
            if rejected>=2:return emit(hold=True)
    if skip_today:
        print('::warning::KST collection or interruption already recorded. Scheduled fetch skipped.')
        return emit(duplicate=True)
    emit(go=True,fetch=True)
if __name__=='__main__':gate()
