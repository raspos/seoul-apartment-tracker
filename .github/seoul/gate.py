"""No dispatch, retries or credential access. Check approved default-branch runs."""
import json,subprocess,os
from datetime import datetime
from source import ROOT,now,RUN,require
from build import online

def emit(**flags):
    with open(os.environ['GITHUB_OUTPUT'],'a') as f:
        for k,v in flags.items():print(k+'='+str(v).lower(),file=f)

def api(path):
    return json.loads(subprocess.check_output(['gh','api','repos/raspos/seoul-apartment-tracker/actions/'+path]))

def gate():
    mode=os.environ['MODE']
    require(mode in ('audit','refresh','recover','resume'),'mode')
    if mode=='audit':emit(go=True);return
    meta=json.loads((ROOT/'data/meta.json').read_bytes())
    public=online()
    if mode=='recover' or public!=meta:
        require(meta['asOf']>public['asOf'] and meta.get('ledger'),'upstream publication mismatch')
        return emit(go=True,recover=True)
    previous=api('workflows/refresh-seoul.yml/runs?branch=main&per_page=15')['workflow_runs']
    runs=[r for r in previous if r['status']=='completed' and str(r['id'])!=RUN][:5]
    if mode!='resume':
        rejected=0
        for r in runs:
            steps=[s for j in api('runs/'+str(r['id'])+'/jobs')['jobs'] for s in j['steps'] if s['conclusion']=='success']
            names={s['name'] for s in steps}
            if {'HOLD_SOURCE','HOLD_VALIDATION','HOLD_INHERITED'}&names:
                print('::warning::Persistent source hold. Explicit review and resume required')
                return emit(hold=True)
            if 'Collect 25 districts from MOLIT' in names:
                if 'NO_NEW_RELEASE' in names or 'Verify public receipt and frontend' in names:
                    if (datetime.fromisoformat(now())-datetime.fromisoformat(r['updated_at'])).total_seconds()<10800:
                        print('Recent collection already confirmed');return emit(duplicate=True)
                break
            if r['conclusion']=='failure':rejected+=1
            if rejected>=2:return emit(hold=True)
    emit(go=True,fetch=True)
if __name__=='__main__':gate()
