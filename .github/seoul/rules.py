"""Existing Seoul application parsing, matching and classification rules."""
import json
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_FLOOR
from zoneinfo import ZoneInfo
import hashlib

HISTORY_START = '201901'
ENDPOINT = 'https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev'
DISTRICTS = dict(zip('11110 11140 11170 11200 11215 11230 11260 11290 11305 11320 11350 11380 11410 11440 11470 11500 11530 11545 11560 11590 11620 11650 11680 11710 11740'.split(), '종로구 중구 용산구 성동구 광진구 동대문구 중랑구 성북구 강북구 도봉구 노원구 은평구 서대문구 마포구 양천구 강서구 구로구 금천구 영등포구 동작구 관악구 서초구 강남구 송파구 강동구'.split()))
ERRORS = {'20': 'API 활용신청·접근 권한을 확인하세요.', '21': '인증키가 일시 중지되었습니다.', '22': '일일 API 호출량을 초과했습니다. 다음 날 재개하세요.', '23': '초당 호출량 초과입니다. 잠시 후 재개하세요.', '30': '인증키가 올바르지 않거나 아직 승인되지 않았습니다.', '31': '인증키 사용 기간이 만료되었습니다.', '12': 'API 경로가 변경되었거나 제공이 중단되었습니다.'}

def now():
    return datetime.now(ZoneInfo('Asia/Seoul')).isoformat(timespec='seconds')

def area_group(area):
    return int(Decimal(str(area)).to_integral_value(rounding=ROUND_FLOOR))

def months(start, end):
    def valid(s):
        if len(s) != 6 or not s.isdigit(): raise ValueError('계약월은 YYYYMM 형식이어야 합니다.')
        return date(int(s[:4]), int(s[4:]), 1)
    a, b = valid(start), valid(end)
    if a > b or a.year < 2006 or end > now()[:7].replace('-', ''):
        raise ValueError('200601부터 현재 월까지 올바른 기간을 선택하세요.')
    result = []
    while a <= b:
        result.append(a.strftime('%Y%m'))
        a = date(a.year + (a.month == 12), a.month % 12 + 1, 1)
    return result

def parse_xml(content, district, month, expected_page=None):
    try:
        root = ET.fromstring(content)
        # Accept namespace-qualified XML without guessing alternative field names.
        for n in root.iter(): n.tag = n.tag.split('}')[-1]
        code = root.findtext('.//resultCode') or root.findtext('.//returnReasonCode')
        if code not in ('000', '00', '0'):
            raise ValueError(ERRORS.get((code or '').lstrip('0') or '0', 'API 오류 또는 응답 명세 변경입니다. 원문 기술문서를 확인하세요.'))
        total = int(root.findtext('.//totalCount'))
        if expected_page is not None:
            if int(root.findtext('.//pageNo')) != expected_page or int(root.findtext('.//numOfRows')) <= 0:
                raise ValueError('응답 페이지가 요청과 다릅니다. 기존 자료를 유지합니다.')
        rows = []
        for item in root.findall('.//item'):
            r = {x.tag: (x.text or '').strip() for x in item}
            for field in ('aptNm', 'umdNm', 'excluUseAr', 'dealAmount', 'dealYear', 'dealMonth', 'dealDay'):
                if not r.get(field): raise ValueError('거래 필수 필드가 없습니다. 해당 월을 저장하지 않습니다.')
            day = date(int(r['dealYear']), int(r['dealMonth']), int(r['dealDay'])).isoformat()
            if day[:7].replace('-', '') != month or r.get('sggCd', district) != district:
                raise ValueError('요청 지역·월과 응답이 일치하지 않습니다.')
            area = str(Decimal(r['excluUseAr']).normalize())
            price = int(r['dealAmount'].replace(',', ''))
            if Decimal(area) <= 0 or price <= 0: raise ValueError('가격·면적 값이 잘못되었습니다.')
            rows.append(dict(district=district, dong=r['umdNm'], name=r['aptNm'], jibun=r.get('jibun', ''), area=area, price=price, floor=r.get('floor', ''), day=day, cancelled=bool(r.get('cdealDay')) or r.get('cdealType', '') not in ('', 'N'), cancelDay=r.get('cdealDay', ''), buildYear=r.get('buildYear', ''), aptSeq=r.get('aptSeq',''), umdCd=r.get('umdCd',''), tradeType=r.get('dealingGbn','')))
        if total < 0: raise ValueError('잘못된 전체 건수입니다.')
        return rows, total
    except (ET.ParseError, TypeError, KeyError, ArithmeticError):
        raise ValueError('API XML 형식·필드가 명세와 다릅니다. 해당 월을 저장하지 않습니다.') from None

def history_status(coverage):
    required = months(HISTORY_START, now()[:7].replace('-', ''))
    completed = {(c['district'], c['month']) for c in coverage}
    through = {}
    for district in DISTRICTS:
        through[district] = ''
        for month in required:
            if (district, month) not in completed: break
            through[district] = month
    return dict(start=HISTORY_START, through=through,
                done=sum((d,m) in completed for d in DISTRICTS for m in required),
                total=len(DISTRICTS)*len(required))

def analyze(rows, coverage):
    history = history_status(coverage)
    groups = defaultdict(list)
    for r in rows:
        if r['day'] < '2019-01-01': continue
        item = dict(r, areaGroup=area_group(r['area']))
        groups[tuple(item[k] for k in ('district','dong','jibun','name','areaGroup'))].append(item)
    output=[]
    for group in groups.values():
        group.sort(key=lambda r:r['day'])
        days=defaultdict(list)
        for r in group: days[r['day']].append(r)
        high=None; high_day=None; count=0
        d=group[0]['district']
        covered=sorted(x['month'] for x in coverage if x['district']==d)
        start=HISTORY_START
        group_count=sum(not x['cancelled'] for x in group)
        for day,batch in days.items():
            active=[r['price'] for r in batch if not r['cancelled']]
            day_high=max(active,default=0)
            for r in batch:
                complete = history['through'].get(d, '') >= day[:7].replace('-', '')
                gap=(date.fromisoformat(day)-date.fromisoformat(high_day)).days if complete and high_day else None
                r.update(previous=high if complete else None, previousDay=high_day if complete else None, recordGapDays=gap, comparisonStart=start, historyComplete=complete, groupStart=group[0]['day'], previousCount=count, groupCount=group_count)
                # Same-day ordering is unavailable: only the day's maximum can qualify.
                r['kind']='cancelled' if r['cancelled'] else ('baseline' if high is None else ('tie' if r['price']==high else ('loaded' if r['price']>high and r['price']==day_high else 'normal')))
                if not complete and not r['cancelled']: r['kind']='pending'
                r['delta']=r['price']-high if high and complete else None
                r['rate']=round((r['price']/high-1)*100,2) if high and complete else None
                r['sameDayAmbiguous']=len(active)>1
                output.append(r)
            if active:
                if high is None or day_high>high: high_day=day
                high=max(high or 0,day_high); count+=len(active)
    return sorted(output,key=lambda r:(r['day'],r['price']),reverse=True)

def canonical(row):
    return json.dumps(row,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def snapshot_hash(rows):
    return hashlib.sha256('\n'.join(sorted(canonical(r) for r in rows)).encode()).hexdigest()


def base_key(r):
    return canonical([r.get(k,'') for k in ('district','dong','jibun','name','area','day','floor')])


def diff_rows(old,new):
    a,b=Counter(map(canonical,old)),Counter(map(canonical,new))
    common=a&b;a-=common;b-=common
    before,after=defaultdict(list),defaultdict(list)
    for raw,n in a.items(): before[base_key(json.loads(raw))].extend([raw]*n)
    for raw,n in b.items(): after[base_key(json.loads(raw))].extend([raw]*n)
    events=[];stats=dict(added=0,removed=0,cancelled=0,changed=0,ambiguous=0)
    for key in set(before)|set(after):
        left,right=before[key],after[key]
        if len(left)==len(right)==1:
            stats['changed']+=1
            if not json.loads(left[0]).get('cancelled') and json.loads(right[0]).get('cancelled'): stats['cancelled']+=1
            events.append(('changed',key,left[0],right[0],'추정 변경: 고유 계약번호 없음'))
        else:
            uncertain=bool(left and right)
            if uncertain: stats['ambiguous']+=len(left)+len(right)
            for raw in left:
                stats['removed']+=1;events.append(('removed',key,raw,None,'식별 불가' if uncertain else '스냅샷에서 사라진 행'))
            for raw in right:
                stats['added']+=1;events.append(('added',key,None,raw,'식별 불가' if uncertain else '스냅샷에 추가된 행'))
    return stats,events
