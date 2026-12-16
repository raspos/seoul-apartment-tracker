"""Build against a complete partition ledger. Nothing is published by this module."""
from pathlib import Path
import datetime as dt, os, re, sys, time, json, gzip, shutil, urllib.request
from collections import Counter,defaultdict
from source import ROOT,RUN,ledger_meta,readmonth,compact,sha,require,snapshot_hash,validated,reconcile
from rules import analyze, DISTRICTS, months, now, HISTORY_START, history_status
from analytics import Dataset
from quality import report

ASSETS='index.html robots.txt sitemap.xml app.js core.js api_client.js distance.js style.css og-image.png .nojekyll CNAME databrew-analytics.js databrew-analytics.css'.split()
LINK='https://records.databrew.co.kr/'
PUBLIC=ROOT/'publish'
base=ROOT/'data'

def write(path,value):
    target=PUBLIC/path
    target.parent.mkdir(parents=True,exist_ok=True)
    data=json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    if path.endswith('.gz'):
        old=ROOT/path
        if old.is_file() and json.loads(gzip.decompress(old.read_bytes()))==json.loads(data):
            shutil.copyfile(old,target)
            return
        data=gzip.compress(data,compresslevel=6,mtime=0)
    target.write_bytes(data)

def check_catalog(groups,catalog,asof):
    # A group can have only withdrawn trades. It remains in the ledger,
    # but Dataset.snapshot emits no market observation for it.
    expected={gid for gid,g in groups.items() if g['days'] and g['days'][0]<=asof}
    require(bool(expected) and len(catalog)==len(expected) and {r[0] for r in catalog}==expected,'catalog')
    print('catalog',len(expected),'of',len(groups),flush=True)

def export(ds,asof):
    daily=defaultdict(lambda:dict(count=0,records=0,districts=defaultdict(int)))
    for r in ds.rows:
        if not r['cancelled']:
            daily[r['day']]['count']+=1
            if r['kind']=='loaded':daily[r['day']]['records']+=1;daily[r['day']]['districts'][r['district']]+=1
    write('data/daily.json.gz',daily)
    by_month=defaultdict(list);snapshots=defaultdict(dict);groups=defaultdict(dict)
    for r in ds.rows:by_month[r['day'][:7]].append(r)
    for month,rows in by_month.items():write('data/months/'+month+'.json.gz',rows)
    base=ds.distance(asof,90)
    catalog=[]
    for s in base['groups']:
        gid=s['groupId'];snapshots[gid[:2]][gid]=s
        catalog.append([s[k] for k in ['groupId','name','district','dong','areaGroup','firstDay','latestDay','gapPct','coverageComplete','firstObservation']])
    for gid,g in ds.groups.items():groups[gid[:2]][gid]=g['trades']
    for prefix in groups:write('data/groups/'+prefix+'.json.gz',groups[prefix])
    for prefix in snapshots:write('data/snapshots/'+prefix+'.json.gz',snapshots[prefix])
    write('data/catalog.json.gz',catalog)
    for days in [30,90,180,365]:
        d=ds.distance(asof,days)
        write(f'data/distance/{days}.json.gz',{k:v for k,v in d.items() if k!='groups'})
        write(f'data/history/{days}.json.gz',dict(items=ds.history_series(asof,days),asOf=asof,days=days))
    write('data/speed.json.gz',ds.speed(asof));write('data/quality.json.gz',report(ds))
    check_catalog(ds.groups,catalog,asof)
    for (name,variable),new in {( 'app.js','today'):asof[:7],('app.js','currentDate'):asof,('distance.js','today'):asof}.items():
        path=PUBLIC/name
        before=path.read_text(encoding='utf-8')
        after,n=re.subn(r'const '+variable+r'="\d{4}-\d\d(?:-\d\d)?";','const '+variable+'="'+new+'";',before)
        require(n==1,'date marker')
        path.write_text(after,encoding='utf8')

def output(status):
    print(status,flush=True)
    if os.getenv('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as f:print('status='+status,file=f)

def materialize():
    PUBLIC.mkdir(exist_ok=False)
    for name in ASSETS:
        require(not (ROOT/name).is_symlink(),'link')
        shutil.copyfile(ROOT/name,PUBLIC/name)
    require((PUBLIC/'CNAME').read_text().strip()=='records.databrew.co.kr' and (PUBLIC/'index.html').read_text().count('databrew-analytics.js')==1,'SDK or domain changed')

def online():
    with urllib.request.urlopen(LINK+'data/meta.json?verify='+RUN, timeout=35) as f:
        require(f.status==200 and f.url.startswith(LINK),'public response')
        return json.load(f)

def check_metadata(bundle, root, approved):
    # Read bytes without extracting archive paths. Only the canonical tag and
    # the exact root discovery documents are allowed to differ.
    seen=set()
    tag=b'<link rel="canonical" href="'+LINK.encode()+b'" />'
    for member in bundle:
        if member.isdir():continue
        name=Path(member.name).as_posix()
        require(member.isfile() and name in approved and name not in seen,'unexpected artifact file')
        seen.add(name)
        candidate=(root/name).read_bytes()
        original=bundle.extractfile(member).read()
        if name=='index.html':
            require(candidate.count(tag)==1 and candidate.count(b'rel="canonical"')==1,'canonical')
            if candidate!=original:
                candidate=candidate.replace(tag,b'')
        require(original==candidate,'release would change '+name)
    require(approved-seen <= {'sitemap.xml','robots.txt'},'missing original file')
    require((root/'robots.txt').read_text().strip()=='Sitemap: '+LINK+'sitemap.xml','robots changed')
    import xml.etree.ElementTree as ET
    pages=ET.fromstring((root/'sitemap.xml').read_bytes()).findall('{*}url')
    require(len(pages)==1 and pages[0].findtext('{*}loc')==LINK,'unexpected sitemap')

def metadata_only(archive):
    import tarfile
    meta=json.loads((base/'meta.json').read_bytes())
    require(meta.get('ledger') and meta['ledger']['daily']==sha((base/'daily.json.gz').read_bytes()),'daily')
    ledger_meta(meta,base)
    require(online()==meta,'publication moved')
    materialize()
    shutil.copytree(base,PUBLIC/'data')
    approved={p.relative_to(PUBLIC).as_posix() for p in PUBLIC.rglob('*') if p.is_file()}
    with tarfile.open(archive) as bundle:
        check_metadata(bundle,PUBLIC,approved)
    print('METADATA_ONLY',len(approved),'files checked; data and ledger preserved',meta['asOf'])
    output('METADATA')

def verify(meta):
    for delay in [0,15,35,60,100]:
        time.sleep(delay)
        live=online()
        if live!=meta:continue
        if os.environ.get('MODE')=='metadata':
            # meta.json remains unchanged. Wait for the new HTML to propagate first.
            with urllib.request.urlopen(LINK+'?verify='+RUN,timeout=30) as response:
                require(response.status==200 and response.url.startswith(LINK),'routing')
                if response.read()!=(PUBLIC/'index.html').read_bytes():continue
        for path in ['data/daily.json.gz','app.js','distance.js','index.html','robots.txt','sitemap.xml','databrew-analytics.js','data/months/'+meta['snapshotDate'][:7]+'.json.gz']:
            with urllib.request.urlopen(LINK+path+'?verify='+RUN,timeout=30) as response:
                b=response.read()
                require(response.status==200 and response.url.startswith(LINK),'routing')
                if path.endswith('.gz') and b[:2]!=b'\x1f\x8b':
                    require(b==gzip.decompress((PUBLIC/path).read_bytes()),'decoded content mismatch')
                else:require(sha(b)==sha((PUBLIC/path).read_bytes()),'public file digest '+path)
        print('PUBLIC_VERIFIED',meta['asOf'],meta['ledger']['sha256'])
        return
    raise ValueError('deploy verification timeout')

def build(cache):
    previous=json.loads((base/'meta.json').read_bytes())
    parts,manifest=ledger_meta(previous,base)
    live=online()
    require(live==previous,'public mismatch - verify last release before continuing')
    rec=json.loads((cache/'result.json').read_bytes())
    require(rec['run']==RUN and rec['base']==os.environ['GITHUB_SHA'] and rec['prior']==sha(compact(manifest)),'source lineage')
    targets=months(HISTORY_START,rec['checked'][:7].replace('-',''))
    items={(x['district'],x['month']):x for x in rec['parts']}
    require(len(rec['parts'])==100 and set(items)=={(d,m) for m in targets[-4:] for d in DISTRICTS},'incomplete')
    rows=[];diff=Counter();revisions=0
    for m in targets:
        group=readmonth(base,m,parts) if ('11110',m) in parts else defaultdict(list)
        if m not in targets[-4:]:
            for values in group.values():rows.extend(values)
            continue
        for d in DISTRICTS:
            entry=items[d,m]
            block=json.loads(gzip.decompress((cache/(d+'-'+m+'.json.gz')).read_bytes()))
            old=group[d]
            fresh=block['rows']
            require(snapshot_hash(old)==entry['before'] and snapshot_hash(fresh)==entry['sha'] and len(fresh)==entry['count'],'checkpoint hash')
            require(entry['fetched']>=previous['asOf'] and entry['fetched']<=rec['checked'],'source clock')
            for row in fresh:validated(row,d,m)
            diff.update(reconcile(old,fresh))
            revised=entry['before']!=entry['sha']
            revisions+=int(revised)
            rows.extend(fresh if revised else old)
            parts[d,m]={k:entry[k] for k in ('district','month','count','fetched')}
    require(dict(diff)==rec['changes'] and sum(x['count'] for x in parts.values())==len(rows),'recheck failed')
    print('ledger',len(rows),'rows',len(parts),'slots',revisions,'changed',dict(diff),flush=True)
    if not revisions and previous.get('ledger') and len(parts)==len(previous['coverage']):
        output('NO_NEW_RELEASE')
        return
    materialize()
    coverage=[parts[k] for k in sorted(parts)]
    stamp=max(x['fetched'] for x in coverage)
    require(stamp>previous['asOf'],'stale source')
    history=history_status(coverage)
    require(history['done']==history['total']==len(parts),'partial coverage')
    revision=int(previous['revision'])+revisions
    tagged=analyze(rows,coverage)
    require(len(rows)==len(tagged),'model inputs')
    del rows
    ds=Dataset(tagged,coverage,history,DISTRICTS,revision)
    export(ds,stamp[:10])
    require(report(ds)['total']==len(tagged),'analysis count')
    metadata=dict(configured=True,readOnly=True,districts=DISTRICTS,coverage=coverage,history=history,tasks=[],running=False,
                  asOf=stamp,snapshotDate=stamp[:10],revision=revision)
    root=PUBLIC/'data'
    # A migration without any business change preserves every original monthly byte.
    if not revisions and len(parts)==len(previous['coverage']):
        for name in manifest:
            shutil.copyfile(base/'months'/name,root/'months'/name)
    _,hashes=ledger_meta(metadata,root)
    for m in targets:
        current=readmonth(root,m,parts)
        prior=readmonth(base,m,parts) if m not in targets[-4:] else None
        for d in DISTRICTS:
            wanted=snapshot_hash(prior[d]) if prior is not None else items[d,m]['sha']
            require(snapshot_hash(current[d])==wanted,'export trade multiset')
    meta=dict(version=1,sha256=sha(compact(hashes)),files=hashes,previous=rec['prior'],source=rec['source'],
        run=RUN,base=rec['base'],checked=rec['checked'],validated=now(),count=len(tagged),calls=rec['calls'],
        status='CHANGED' if revisions else 'BASELINE',changes=dict(diff),slots=len(items),changedSlots=revisions,
        sourceDigest=sha(compact(rec['parts'])),daily=sha((root/'daily.json.gz').read_bytes()))
    metadata['ledger']=meta
    write('data/meta.json',metadata)
    require(all(p.is_file() and p.stat().st_size>0 for p in root.rglob('*.gz')),'empty file')
    print('LEDGER',meta['sha256'],len(tagged),meta['status'],flush=True)
    output(meta['status'])

if __name__=='__main__':
    if sys.argv[1]=='verify':verify(json.loads((PUBLIC/'data/meta.json').read_bytes()))
    elif sys.argv[1]=='metadata':metadata_only(Path(sys.argv[2]))
    elif sys.argv[1]=='recover':
        meta=json.loads((base/'meta.json').read_bytes())
        require(meta.get('ledger') and meta['ledger']['daily']==sha((base/'daily.json.gz').read_bytes()),'no valid recovery')
        ledger_meta(meta,base)
        live=online()
        require(meta['asOf']>live['asOf'] and (not live.get('ledger') or meta['ledger']['previous']==live['ledger']['sha256']),'no pending release')
        materialize();shutil.copytree(base,PUBLIC/'data')
        output('RECOVERY')
    else:build(Path(sys.argv[1]))
