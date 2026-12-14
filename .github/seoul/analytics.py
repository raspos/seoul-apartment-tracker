"""Versioned in-memory analysis of existing snapshots. No upstream requests or secrets."""
import bisect
import hashlib
import json
import math
import threading
from collections import defaultdict, OrderedDict
from datetime import date, timedelta

START = '2019-01-01'
WINDOWS = {30, 90, 180, 365}
MIN_DISTRICT_SAMPLE = 10
BUCKETS = [('peak', '고점 도달', 0), ('near', '고점 근접', 5),
           ('recovering', '회복 구간', 10), ('delayed', '회복 지연', 20),
           ('wide', '고점과 큰 격차', math.inf)]


def group_key(r):
    return (r['district'], r['dong'], r.get('jibun', ''), r['name'], int(float(r['areaGroup'])))


def group_id(key):
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:32]


def quantile(values, p):
    if not values: return None
    a = sorted(values)
    k = (len(a)-1)*p
    low = int(k)
    return a[low] + (a[min(low+1, len(a)-1)]-a[low])*(k-low)


def statistics(values):
    return dict(count=len(values), median=quantile(values, .5), mean=sum(values)/len(values) if values else None,
                p25=quantile(values, .25), p75=quantile(values, .75))


def distribution(rows):
    total = len(rows)
    counts = {key: 0 for key, _, _ in BUCKETS}
    for r in rows:
        for key, _, limit in BUCKETS:
            if r['gapPct'] <= limit:
                counts[key] += 1
                break
    return [dict(key=key, label=label, count=counts[key], share=counts[key]/total*100 if total else 0)
            for key, label, _ in BUCKETS]


class Dataset:
    def __getstate__(self):
        state=self.__dict__.copy();state.pop('_lock',None)
        state['_cache']=OrderedDict()
        return state

    def __setstate__(self,state):
        self.__dict__.update(state);self._lock=threading.RLock()

    def __init__(self, rows, coverage, history, districts, revision):
        self.rows, self.coverage, self.history, self.districts = rows, coverage, history, districts
        self.revision = revision
        self.groups = {}
        self.by_id = {}
        self.by_month = defaultdict(list)
        grouped = defaultdict(list)
        for r in rows:
            r['groupId'] = group_id(group_key(r))
            grouped[r['groupId']].append(r)
            self.by_month[r['day'][:7].replace('-', '')].append(r)
        for gid, group in grouped.items():
            chronological = sorted((r for r in group if not r['cancelled']), key=lambda r: (r['day'], r['price']))
            days = defaultdict(list)
            for r in chronological: days[r['day']].append(r)
            timeline = []
            peak, peak_first, peak_last, peak_floor, count = 0, None, None, '', 0
            for day, batch in days.items():
                # Pick one actual transaction: maximum price on latest contract day, flag ambiguity.
                latest = max(batch, key=lambda r: (r['price'], str(r.get('floor', '')), r['area']))
                previous_peak, previous_floor, past_count = peak, peak_floor, count
                if latest['price'] > peak:
                    peak, peak_first, peak_last, peak_floor = latest['price'], day, day, latest.get('floor','')
                elif latest['price'] == peak:
                    peak_last,peak_floor = day,latest.get('floor','')
                count += len(batch)
                timeline.append(dict(day=day, latest=latest, peak=peak, peakFirstDay=peak_first,
                    peakDay=peak_last, count=count, pastCount=past_count, sameDayCount=len(batch),
                    peakFloor=peak_floor,previousPeak=previous_peak,previousPeakFloor=previous_floor,
                    sameDayMin=min(r['price'] for r in batch), newHigh=bool(past_count and latest['price']>previous_peak)))
            meta = group[0]
            self.groups[gid] = dict(groupId=gid, district=meta['district'], dong=meta['dong'],
                jibun=meta.get('jibun',''), name=meta['name'], areaGroup=meta['areaGroup'],
                firstDay=chronological[0]['day'] if chronological else None,
                timeline=timeline, days=[t['day'] for t in timeline], trades=group,valid=chronological)
        self.sample_sufficient=max(3,int(quantile([len(g['valid']) for g in self.groups.values() if g['valid']],.5) or 3))
        self._cache = OrderedDict()
        self._lock = threading.RLock()

    def snapshot(self, group, as_of, days):
        i = bisect.bisect_right(group['days'], as_of)-1
        if i < 0: return None
        t = group['timeline'][i]
        latest = t['latest']
        complete = self.history['through'].get(group['district'], '') >= as_of[:7].replace('-', '')
        age = (date.fromisoformat(as_of)-date.fromisoformat(t['day'])).days
        gap = (t['peak']-latest['price'])/t['peak']*100
        first = t['pastCount'] == 0
        no_followup = t['day'] == t['peakFirstDay']
        valid=group['valid'][:t['count']]
        cutoff=(date.fromisoformat(as_of)-timedelta(days=89)).isoformat()
        recent_prices=[r['price'] for r in valid if r['day']>=cutoff]
        price_median=quantile(recent_prices,.5) if len(recent_prices)>=3 else None
        q1,q3=quantile([r['price'] for r in valid],.25),quantile([r['price'] for r in valid],.75)
        outlier=len(valid)>=8 and t['peak']>q3+1.5*(q3-q1)
        try: floor_difference=int(latest.get('floor',''))-int(t['peakFloor'])
        except (ValueError,TypeError): floor_difference=None
        status = 'first' if first else 'new_high' if t['newHigh'] else 'peak_repeat' if gap == 0 else 'below_peak'
        if not complete: status = 'incomplete'
        return dict(groupId=group['groupId'], district=group['district'], dong=group['dong'],
            jibun=group['jibun'], name=group['name'], areaGroup=group['areaGroup'], firstDay=group['firstDay'],
            peak=t['peak'] if complete else None, latest=latest['price'],
            gapAmount=t['peak']-latest['price'] if complete else None, gapPct=gap if complete else None,
            peakDay=t['peakDay'] if complete else None, peakFirstDay=t['peakFirstDay'] if complete else None,
            latestDay=t['day'], latestArea=latest['area'], latestFloor=latest.get('floor',''),
            tradeType=latest.get('tradeType',''), tradeCount=t['count'], pastTradeCount=t['pastCount'],
            sameDayCount=t['sameDayCount'], sameDayMin=t['sameDayMin'], sparse=t['count']<3,
            peakFloor=t['peakFloor'],floorDifference=floor_difference,previousPeakFloor=t['previousPeakFloor'],
            reliability='비교 이력 부족' if first else '과거 거래 충분' if t['count']>=self.sample_sufficient else '과거 거래 제한적',
            recent90Count=len(recent_prices),recent90Median=price_median,
            medianGapPct=(t['peak']-price_median)/t['peak']*100 if price_median is not None and complete else None,
            peakOutlier=outlier,identity='지번·단지명 기준 (aptSeq 연속성 미검증)',
            firstObservation=first, noFollowupAfterPeak=no_followup, newHigh=t['newHigh'] and complete,
            coverageComplete=complete, ageDays=age, recent=age<days, status=status,
            eligible=complete and age<days and not first)

    def distance(self, as_of, days=90):
        with self._lock: return self._distance(as_of,days)

    def _distance(self, as_of, days=90):
        key = (as_of, days)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        all_groups = [r for g in self.groups.values() if (r := self.snapshot(g, as_of, days))]
        eligible = [r for r in all_groups if r['eligible']]
        values = [r['gapPct'] for r in eligible]
        summary = statistics(values)
        summary.update(asOf=as_of, days=days, allGroups=len(all_groups),
            staleGroups=sum(not r['recent'] for r in all_groups),
            noTrade90Groups=sum(r['ageDays']>=90 for r in all_groups),
            firstGroups=sum(r['firstObservation'] for r in all_groups),
            incompleteGroups=sum(not r['coverageComplete'] for r in all_groups),
            sparseGroups=sum(r['sparse'] for r in eligible),
            atPeakCount=sum(r['gapPct']==0 for r in eligible),
            peakNoFollowupCount=sum(r['gapPct']==0 and r['noFollowupAfterPeak'] for r in eligible),
            newHighCount=sum(r['newHigh'] for r in eligible),
            atPeakShare=sum(r['gapPct']==0 for r in eligible)/len(eligible)*100 if eligible else None,
            representative='최신 계약일의 최고금액 1건; 같은 날 복수 거래 표시',
            minimumDistrictSample=MIN_DISTRICT_SAMPLE)
        summary.update(sampleSufficientCount=self.sample_sufficient,
            medianPriceComparisonCount=sum(r['medianGapPct'] is not None for r in eligible),
            medianPriceGapMedian=quantile([r['medianGapPct'] for r in eligible if r['medianGapPct'] is not None],.5))
        district_rows = []
        for code, name in self.districts.items():
            subset = [r for r in eligible if r['district']==code]
            stat = statistics([r['gapPct'] for r in subset])
            stat.update(district=code, name=name, ranked=len(subset)>=MIN_DISTRICT_SAMPLE,
                coverageComplete=self.history['through'].get(code,'')>=as_of[:7].replace('-',''),
                distribution=distribution(subset), noFollowupCount=sum(r['noFollowupAfterPeak'] for r in subset if r['gapPct']==0))
            district_rows.append(stat)
        ranked = sorted((r for r in district_rows if r['ranked']), key=lambda r:(r['median'], -r['count'],r['district']))
        ranks = {r['district']:i+1 for i,r in enumerate(ranked)}
        for r in district_rows: r['rank']=ranks.get(r['district'])
        candidates = [r for r in eligible if r['pastTradeCount']>=3 and r['gapPct']>0]
        near = sorted(candidates,key=lambda r:(r['gapPct'],-date.fromisoformat(r['latestDay']).toordinal(),r['groupId']))[:20]
        far = sorted(candidates,key=lambda r:(-r['gapPct'],-date.fromisoformat(r['latestDay']).toordinal(),r['groupId']))[:20]
        result = dict(summary=summary, districts=district_rows, distribution=distribution(eligible),
            rankings=dict(near=near,far=far,atPeakCount=summary['atPeakCount']), groups=all_groups)
        with self._lock:
            self._cache[key]=result
            while len(self._cache)>24: self._cache.popitem(last=False)
        return result

    def history_series(self, as_of, days=90):
        key = ('history',as_of,days)
        with self._lock:
            if key in self._cache: return self._cache[key]
        result=[];previous={}
        year, month = 2019,1
        while f'{year:04d}-{month:02d}-01' <= as_of:
            next_first = date(year+(month==12),month%12+1,1)
            end = min((next_first-timedelta(days=1)).isoformat(),as_of)
            cutoff=(date.fromisoformat(end)-timedelta(days=days-1)).isoformat()
            values=[];current={}
            for g in self.groups.values():
                i=bisect.bisect_right(g['days'],end)-1
                if i<0 or self.history['through'].get(g['district'],'')<end[:7].replace('-',''): continue
                t=g['timeline'][i]
                if t['day']<cutoff or not t['pastCount']: continue
                gap=(t['peak']-t['latest']['price'])/t['peak']*100
                values.append(gap);current[g['groupId']]=gap
            common=set(previous)&set(current)
            result.append(dict(month=end[:7],asOf=end,median=quantile(values,.5),count=len(values),
                shortHistory=end<'2019-04-01',partialMonth=end!=(next_first-timedelta(days=1)).isoformat(),
                commonCount=len(common),commonChangePp=quantile([previous[k]-current[k] for k in common],.5),
                commonPreviousMedian=quantile([previous[k] for k in common],.5),commonCurrentMedian=quantile([current[k] for k in common],.5)))
            previous=current
            year,month=year+(month==12),month%12+1
        with self._lock: self._cache[key]=result
        return result

    def speed(self,as_of):
        key=('speed',as_of)
        with self._lock:
            if key in self._cache:return self._cache[key]
        end=date.fromisoformat(as_of);recent=(end-timedelta(days=89)).isoformat()
        prior=(end-timedelta(days=179)).isoformat();out=[];crossed=0
        for g in self.groups.values():
            if self.history['through'].get(g['district'],'')<as_of[:7].replace('-',''):continue
            base_index=bisect.bisect_left(g['days'],prior)-1
            if base_index<0:continue
            baseline=g['timeline'][base_index]['peak']
            before=[r['price'] for r in g['valid'] if prior<=r['day']<recent]
            after=[r['price'] for r in g['valid'] if recent<=r['day']<=as_of]
            if len(before)<3 or len(after)<3:continue
            a,b=quantile(before,.5),quantile(after,.5)
            renewed=max(before+after)>baseline
            if renewed:crossed+=1;continue
            if b>=baseline:continue
            speed=(b-a)/baseline*100
            if speed<=0:continue
            out.append(dict(groupId=g['groupId'],district=g['district'],dong=g['dong'],name=g['name'],areaGroup=g['areaGroup'],
                baseline=baseline,baselineAsOf=(date.fromisoformat(prior)-timedelta(days=1)).isoformat(),previousMedian=a,recentMedian=b,
                previousCount=len(before),recentCount=len(after),speedPp=speed,previousGapPct=(baseline-a)/baseline*100,recentGapPct=(baseline-b)/baseline*100))
        out.sort(key=lambda r:(-r['speedPp'],r['groupId']))
        result=dict(items=out[:20],eligibleCount=len(out),crossedPeakExcluded=crossed,asOf=as_of,
            previousStart=prior,recentStart=recent,minimumTradesPerPeriod=3)
        with self._lock:self._cache[key]=result
        return result

    def search(self, as_of, days, query='', district='', area=None, page=1, per_page=20):
        candidates=[g for g in self.groups.values() if (not district or g['district']==district)
                    and query.casefold() in g['name'].casefold() and (area is None or g['areaGroup']==area)]
        candidates.sort(key=lambda g:(g['name'],g['district'],g['dong'],g['jibun'],g['areaGroup']))
        candidates=[g for g in candidates if g['days'] and g['days'][0]<=as_of]
        result=paginate(candidates,page,per_page)
        result['items']=[self.snapshot(g,as_of,days) for g in result['items']]
        result['areaGroups']=sorted({g['areaGroup'] for g in self.groups.values() if g['days'] and g['days'][0]<=as_of and (not district or g['district']==district) and query.casefold() in g['name'].casefold()})
        return result

    def detail(self, gid, as_of, days=90, page=1, per_page=100):
        g=self.groups.get(gid)
        if not g: raise ValueError('해당 단지·면적 그룹을 찾을 수 없습니다.')
        snapshot=self.snapshot(g,as_of,days)
        if snapshot is None: raise ValueError('기준일 이전 거래가 없습니다.')
        trades=[r for r in g['trades'] if r['day']<=as_of]
        points=[dict(day=r['day'],price=r['price'],area=r['area'],floor=r.get('floor',''),
            tradeType=r.get('tradeType',''),peak=r['price']==snapshot['peak'],latest=r['day']==snapshot['latestDay'])
            for r in sorted(trades,key=lambda r:(r['day'],r['price'])) if not r['cancelled']]
        return dict(snapshot=snapshot,points=points,trades=paginate(trades,page,per_page),
            coverage=[c for c in self.coverage if c['district']==g['district']],asOf=as_of)

    def trades(self, args, paginate_result=True):
        start,end=args.get('start',START),args.get('end','9999-12-31')
        def keep(r):
            if not start<=r['day']<=end: return False
            if args.get('district') and r['district']!=args['district']: return False
            if args.get('dong') and r['dong']!=args['dong']: return False
            if args.get('name','').casefold() not in r['name'].casefold(): return False
            if args.get('groupId') and r['groupId']!=args['groupId']: return False
            if args.get('kind')=='record' and r['kind'] not in ('loaded','alltime'): return False
            if args.get('kind') and args['kind']!='record' and r['kind']!=args['kind']: return False
            if r['cancelled'] and args.get('cancelled')!='1': return False
            for field,key,scale in [('area','area',1),('price','price',10000)]:
                if args.get(key+'Min') and float(r[field])<float(args[key+'Min'])*scale: return False
                if args.get(key+'Max') and float(r[field])>float(args[key+'Max'])*scale: return False
            return True
        rows=[r for r in self.rows if keep(r)]
        return paginate(rows,int(args.get('page',1)),int(args.get('perPage',50))) if paginate_result else rows

    def overview(self,start,end):
        rows=self.trades(dict(start=start,end=end),False)
        counts=defaultdict(int)
        records=defaultdict(list)
        for r in rows:
            if r['kind']=='loaded': counts[r['day']]+=1;records[r['district']].append(r)
        result=[]
        a,b=date.fromisoformat(start),date.fromisoformat(end)
        while a<=b:
            day=a.isoformat(); covered=sum(self.history['through'].get(d,'')>=day[:7].replace('-','') for d in self.districts)
            result.append(dict(day=day,count=counts[day],loaded=counts[day],alltime=0,covered=covered,complete=covered==len(self.districts)))
            a+=timedelta(days=1)
        return dict(count=len(rows),latest=rows[0]['day'] if rows else None,recordCount=sum(counts.values()),
            daily=result,recordDistricts=list(records),regionCounts={d:len(records[d]) for d in self.districts})


def paginate(rows,page=1,per_page=50):
    if page<1 or not 1<=per_page<=500: raise ValueError('페이지 범위를 확인하세요.')
    total=len(rows)
    return dict(items=rows[(page-1)*per_page:page*per_page],total=total,page=page,perPage=per_page,pages=math.ceil(total/per_page))
