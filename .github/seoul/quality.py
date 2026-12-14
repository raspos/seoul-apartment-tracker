"""Stored-data diagnostics. Anomalies are review flags, never automatic deletions."""
from collections import Counter, defaultdict
from analytics import quantile


def report(ds):
    key=('quality',)
    with ds._lock:
        if key in ds._cache:return ds._cache[key]
    rows=ds.rows;total=len(rows)
    fields=['day','price','area','floor','name','dong','jibun','aptSeq','tradeType']
    missing={f:sum(r.get(f) in (None,'') for r in rows) for f in fields}
    annual=defaultdict(lambda:dict(raw=0,valid=0,cancelled=0))
    monthly=defaultdict(lambda:dict(raw=0,valid=0,cancelled=0))
    duplicate=Counter();seq_names=defaultdict(set);address_ids=defaultdict(set)
    month_counts=defaultdict(list)
    for c in ds.coverage:month_counts[c['district']].append((c['month'],c['count']))
    for r in rows:
        a=annual[r['day'][:4]];a['raw']+=1;a['cancelled' if r['cancelled'] else 'valid']+=1
        m=monthly[r['day'][:7]];m['raw']+=1;m['cancelled' if r['cancelled'] else 'valid']+=1
        duplicate[tuple(r.get(k,'') for k in ('district','dong','jibun','name','area','day','floor','price'))]+=1
        if r.get('aptSeq'):
            seq_names[(r['district'],r['aptSeq'])].add((r['name'],r.get('jibun','')))
            address_ids[(r['district'],r['dong'],r.get('jibun',''),r['name'])].add(r['aptSeq'])
    anomalies=[]
    latest_month=max((c['month'] for c in ds.coverage),default='')
    for d,series in month_counts.items():
        series.sort()
        for i,(month,n) in enumerate(series):
            if month==latest_month:continue
            neighbors=[v for j,(_,v) in enumerate(series) if 0<abs(i-j)<=2]
            median=quantile(neighbors,.5)
            if median is not None and median>=20 and (n<median*.1 or n>median*5):
                anomalies.append(dict(district=d,month=month,count=n,neighborMedian=median,reason='인접 4개월 중앙값 대비 0.1배 미만 또는 5배 초과; 원천 확인 필요'))
    counts=[len(g['valid']) for g in ds.groups.values() if g['valid']]
    result=dict(total=total,valid=sum(not r['cancelled'] for r in rows),cancelled=sum(r['cancelled'] for r in rows),
        annual=[dict(year=y,**v) for y,v in sorted(annual.items())],
        monthly=[dict(month=m,**v) for m,v in sorted(monthly.items())],
        missing=[dict(field=f,count=n,share=n/total*100 if total else 0,scope='저장본 기준; 원천 API 결측률 아님') for f,n in missing.items()],
        duplicateClusters=sum(n>1 for n in duplicate.values()),duplicateExtraRows=sum(n-1 for n in duplicate.values() if n>1),
        duplicateInterpretation='동일 조건 별개 계약과 원천 중복을 고유 계약번호 없이 구분 불가. occurrence 보존, 임의 삭제 없음.',
        anomalies=anomalies,groups=len(ds.groups),sampleDistribution=dict(p25=quantile(counts,.25),median=quantile(counts,.5),p75=quantile(counts,.75),
            sufficientThreshold=ds.sample_sufficient,rankingMinimumPastTrades=3),
        identity=dict(withAptSeq=total-missing['aptSeq'],sameSeqMultipleNames=sum(len(v)>1 for v in seq_names.values()),
            sameAddressMultipleIds=sum(len(v)>1 for v in address_ids.values()),groupKeyChanged=False,
            conclusion='기존 저장본의 aptSeq가 없으면 연속성 검증 불가. 기본 지번·단지명 키 유지, 신규 수집분에 식별번호 보존.'),
        officialComparison=dict(status='기준 차이로 직접 누락률 산출 보류',
            source='https://eiec.kdi.re.kr/policy/materialView.do?num=276460',
            title='국토교통부 2025년 12월 주택통계 (2026-01-30)',
            basis='공식 주택 매매거래량은 신고일 기준; 이 앱은 계약일 기준·최신 해제 상태 반영. 동일 기준 원문 대조 없이는 누락률 계산 불가.'))
    with ds._lock:ds._cache[key]=result
    return result
