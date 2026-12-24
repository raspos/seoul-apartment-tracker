"""Fetch only approved public MOLIT trade fields. Never store raw XML, keys or request URLs."""
import argparse, gzip, hashlib, json, os, re, sys, time, urllib.request, urllib.error, urllib.parse
from collections import Counter, defaultdict
from http.client import IncompleteRead
from ssl import SSLCertVerificationError
from datetime import date,datetime,timedelta
from pathlib import Path
from xml.etree import ElementTree as ET
from rules import DISTRICTS, HISTORY_START, ENDPOINT, now, months, parse_xml, diff_rows, snapshot_hash

ROOT=Path(__file__).resolve().parents[2]
FIELDS="district dong name jibun area price floor day cancelled cancelDay buildYear aptSeq umdCd tradeType".split()
RUN=os.getenv('GITHUB_RUN_ID','local')
def require(x,why):
    if not x: raise ValueError(why)
def sha(b):
    return hashlib.sha256(b).hexdigest()
def compact(x):
    return json.dumps(x,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
def raw(r):
    return {k:r[k] for k in FIELDS if k in r}
def validated(r,d,m):
    require(r['district']==d and d in DISTRICTS and date.fromisoformat(r['day']).strftime('%Y%m')==m,'partition')
    require(r['day']<=now()[:10] and type(r['cancelled'])==bool and type(r['price'])==int and r['price']>0,'trade')
    require(all(isinstance(v,str) and len(v)<240 and not any(c in v for c in '<>\x00') for k,v in r.items() if k not in ['cancelled','price']),'text')
    require(0<float(r['area'])<100000 and r['name'] and r['dong'],'missing or invalid field')
    return r

def ledger_meta(meta,root):
    require(meta['districts']==DISTRICTS and meta['readOnly'] is True and meta['running'] is False,'districts or readiness')
    parts={(x['district'],x['month']):x for x in meta['coverage']}
    days=months(HISTORY_START,meta['snapshotDate'][:7].replace('-',''))
    require(len(parts)==len(meta['coverage']) and set(parts)=={(d,m) for d in DISTRICTS for m in days},'coverage')
    require(max(x['fetched'] for x in parts.values())==meta['asOf'] and meta['asOf'][:10]==meta['snapshotDate'],'clock')
    manifest={}
    for m in days:
        key=m[:4]+'-'+m[4:]+'.json.gz'
        path=root/'months'/key
        require(path.is_file() and not path.is_symlink(),'monthly file')
        manifest[key]=sha(path.read_bytes())
    signed=meta.get('ledger')
    if signed: require(signed['version']==1 and signed['sha256']==sha(compact(manifest)) and manifest==signed['files'],'ledger digest')
    return parts,manifest

def readmonth(folder,m,parts):
    with gzip.open(folder/'months'/(m[:4]+'-'+m[4:]+'.json.gz')) as f: rows=json.load(f)
    by_d=defaultdict(list)
    for x in rows:
        d=x['district']
        by_d[d].append(validated(raw(x),d,m))
    for d in DISTRICTS:
        require(len(by_d[d])==parts[d,m]['count'],'incorrect partition size')
    return by_d

class Stop(Exception): pass
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a):return None

class Source:
    def __init__(self,cache):
        self.key=os.environ.get('MOLIT_API_KEY')
        if not self.key:raise Stop('AUTH')
        self.count=0
        self.opener=urllib.request.build_opener(NoRedirect())
        self.cache=cache
    def page(self,d,m,page):
        url=ENDPOINT+'?'+urllib.parse.urlencode(dict(serviceKey=urllib.parse.unquote(self.key),LAWD_CD=d,DEAL_YMD=m,pageNo=page,numOfRows=1000))
        # Keep three attempts and the overall request cap. A bad certificate,
        # provider refusal or Retry-After must not be retried.
        for attempt,delay in enumerate((1, 5, 30), start=1):
            if self.count>=250:raise Stop('BUDGET')
            time.sleep(delay)
            self.count+=1
            try:
                with self.opener.open(url,timeout=30) as response:
                    b=response.read(20_000_000)
            except urllib.error.HTTPError as e:
                if e.code in (401,403,429,404) or e.headers.get('Retry-After'):raise Stop('HTTP_'+str(e.code)) from None
                if e.code not in (408,500,502,503,504):raise Stop('HTTP_'+str(e.code)) from None
                print('MOLIT transient HTTP',e.code,'attempt',attempt,'page',page,m,d,flush=True)
                continue
            except (urllib.error.URLError,TimeoutError,ConnectionError,IncompleteRead) as e:
                cause = getattr(e,'reason',e)
                if isinstance(cause,SSLCertVerificationError):raise Stop('TLS') from None
                # Log only the exception class, never a potentially signed URL.
                print('MOLIT transient',type(cause).__name__,'attempt',attempt,'page',page,m,d,flush=True)
                continue
            doc=ET.fromstring(b)
            for node in doc.iter():node.tag=node.tag.split('}')[-1]
            code=(doc.findtext('.//resultCode') or doc.findtext('.//returnReasonCode') or '').strip()
            if code not in ('0','00','000'):raise Stop('AUTH_OR_LIMIT' if code.lstrip('0') in {'20','21','22','23','30','31'} else 'PROVIDER')
            rows,total=parse_xml(b,d,m,page)
            size=int(doc.findtext('.//numOfRows'))
            require(1<=size<=1000 and 0<=total<=50000 and len(rows)==min(size,total-(page-1)*size),'truncated page')
            return [validated(r,d,m) for r in rows],total
        raise Stop('NETWORK')
    def partition(self,d,m):
        out=[];seen=set();expected=None
        for page in range(1,51):
            batch,total=self.page(d,m,page)
            check=snapshot_hash(batch)
            require(expected in (None,total) and check not in seen,'repeated page or moving count')
            expected=total;seen.add(check);out.extend(batch)
            require(len(out)<=total,'overflow')
            if len(out)==total:return out
        raise Stop('PAGING')
    def collect(self,d,m,base,previous=None):
        path=self.cache/(d+'-'+m+'.json.gz')
        if path.exists():
            c=json.loads(gzip.decompress(path.read_bytes()))
            age=(datetime.fromisoformat(now())-datetime.fromisoformat(c['at'])).total_seconds()
            if 0<=age<5400 and c['at'][:10]==now()[:10] and c['before']==base and c['sha']==snapshot_hash(c['rows']):
                for x in c['rows']:validated(x,d,m)
                return c
        rows=self.partition(d,m)
        if previous is not None:reconcile(previous,rows)
        c=dict(rows=rows,at=now(),sha=snapshot_hash(rows),before=base,run=RUN)
        tmp=path.with_suffix('.tmp')
        tmp.write_bytes(gzip.compress(compact(c),mtime=0))
        tmp.replace(path)
        return c

# 2026-12-15: MOLIT 15126468, 11545 / 202612. Pages of 200 and 1000
# both returned 138 rows (73 distinct public tuples). No contract id:
# retain the provider's multiplicity. Never approve a different multiset.
def reviewed_batch(before,after,stats):
    # 2026-12-24 KST: operator-approved MOLIT 15126468, 11230 / 202612.
    # Page sizes 1000 (one page) and 68 (two pages) independently matched
    # all 136 occurrences, 127 distinct public tuples, 74 dated Dec 18.
    # Only this addition-only transition, never a district-wide exemption.
    if len(before)==39 and len(after)==136 and stats['added']==97:
        return (not any(stats[k] for k in ('removed','changed','ambiguous','cancelled'))
                and snapshot_hash(before)=='5d8af2209a18a9b4c7bc878d76cbd999b91928e332cbe0f1547f345272ed0490'
                and snapshot_hash(after)=='3301bc5ebbda3d0acb7dca387db51032244f45304dffbed344c10fc7466fce3d')
    # 2026-12-21 KST: MOLIT 15126468, 11650 / 202612. Page sizes 1000 and
    # 200 (two pages) returned the identical multiset. Of 210 rows, 200
    # are dated Dec 15; 53 distinct public tuples. No contract ID is supplied.
    # Keep all occurrences. The exact before/after pair is required.
    if len(before)==7 and len(after)==210 and stats['added']==203:
        return (not any(stats[k] for k in ('removed','changed','ambiguous','cancelled'))
                and snapshot_hash(before)=='bfb79082d5db4181d4ef3e3a026428b842db9fd4a0463eab40dd21bfe9229405'
                and snapshot_hash(after)=='36e0741cacc26daddadf0e82f088721c734b38b86813d2f002807794d3e7b505')
    return (len(before)==7 and len(after)==138 and stats['added']==131
            and not any(stats[k] for k in ('removed','changed','ambiguous','cancelled'))
            and snapshot_hash(before)=='d7fc927547b37f7dd9c5018db9140932781fe59b8f1678537e3c17224398ba2c'
            and snapshot_hash(after)=='440dad402932d44d9000f7a9648a92fbae00d07067443e5a4b307f3d3d39ad21')

def reconcile(before,after):
    stats,_=diff_rows(before,after)
    require(len(before)+stats['added']-stats['removed']==len(after),'multiset')
    require(not (len(before)>0 and not after),'source unexpectedly empty')
    require(stats['removed']+stats['changed']<=max(8,len(before)*.20),'review removals or corrections')
    require(not before or len(after)<=max(40,len(before)*3) or reviewed_batch(before,after,stats),'review spike')
    return stats

def collect(cache):
    cache.mkdir(exist_ok=True,parents=True)
    folder=ROOT/'data'
    meta=json.loads((folder/'meta.json').read_bytes())
    parts,manifest=ledger_meta(meta,folder)
    stamp=now()
    targets=months(HISTORY_START,stamp[:7].replace('-',''))
    require(set(m for d,m in parts)>=set(targets[:-4]),'archive gap')
    source=Source(cache)
    stats=Counter()
    proofs=[]
    # Check the most volatile month first so a review hold does not waste
    # three months of calls. The builder still reconciles all 100 partitions.
    for m in reversed(targets[-4:]):
        previous=readmonth(folder,m,parts) if ('11110',m) in parts else defaultdict(list)
        for d in DISTRICTS:
            old=previous[d]
            try:
                c=source.collect(d,m,snapshot_hash(old),old)
                delta=reconcile(old,c['rows'])
            except Exception as e:
                # Never log a URL, payload, key, or provider error body.
                reason=str(e) if isinstance(e,ValueError) and str(e) in {
                    'partition','trade','text','missing or invalid field','truncated page',
                    'repeated page or moving count','overflow','multiset','source unexpectedly empty',
                    'review removals or corrections','review spike'} else 'response or schema'
                print('MOLIT validation stopped',m,d,reason,'calls',source.count,flush=True)
                raise
            stats.update(delta)
            proofs.append(dict(district=d,month=m,fetched=c['at'],before=c['before'],sha=c['sha'],run=c['run'],count=len(c['rows'])))
        print(m,'verified',len(proofs),'partitions',source.count,'calls',flush=True)
    require(len(proofs)==100 and now()[:10]==stamp[:10],'window')
    receipt=dict(version=1,run=RUN,base=os.environ['GITHUB_SHA'],source='MOLIT-15126468',started=stamp,checked=now(),
                 calls=source.count,prior=sha(compact(manifest)),changes=dict(stats),parts=proofs)
    (cache/'result.json').write_bytes(compact(receipt))
    print('MOLIT',source.count,'requests',dict(stats),flush=True)

if __name__=='__main__':
    try:collect(Path(sys.argv[1]))
    except Exception as e:
        code=str(e) if isinstance(e,Stop) else 'SCHEMA_OR_REVIEW'
        print('::error::MOLIT '+code)
        if code!='NETWORK' and os.getenv('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'],'a') as f:print('hold=true',file=f)
        sys.exit(1)
