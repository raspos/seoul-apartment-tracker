import os,unittest,tempfile,json,gzip
from pathlib import Path
from unittest.mock import Mock,patch
from urllib.error import HTTPError
from source import Source, Stop, reconcile, validated, ledger_meta, ROOT, snapshot_hash,readmonth
import build
class Tests(unittest.TestCase):
    def setUp(self):
        self.row=dict(district='11110',dong='가',jibun='',name='건물',floor='3',day='2025-01-01',price=12000,cancelled=False,area='42')
    def test_multiplicity(self):
        x=self.row
        self.assertEqual(reconcile([x,x],[x])['removed'],1)
        self.assertEqual(reconcile([x],[x,x])['added'],1)
        self.assertEqual(reconcile([x],[dict(x,cancelled=True)])['cancelled'],1)
        self.assertEqual(reconcile([x],[dict(x,price=13000)])['changed'],1)
        with self.assertRaises(ValueError):reconcile([x]*15,[x])
        with self.assertRaises(ValueError):validated(x,'11140','202501')
    @patch.dict(os.environ,MOLIT_API_KEY='unit-only')
    def test_repeated_page(self):
        s=Source(None)
        s.page=Mock(return_value=([self.row],2))
        with self.assertRaises(ValueError):s.partition('11110','202501')
    @patch.dict(os.environ,MOLIT_API_KEY='unit-only')
    @patch('source.time.sleep')
    def test_hold(self,_):
        for code in (401,403,404,429,503):
            s=Source(None)
            s.opener.open=Mock(side_effect=HTTPError('',code,'',{},None))
            with self.assertRaises(Stop):s.page('11110','202501',1)
            self.assertEqual(s.opener.open.call_count,3 if code==503 else 1)
    @patch.dict(os.environ,MOLIT_API_KEY='unit-only')
    def test_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            s=Source(Path(folder))
            s.partition=Mock(return_value=[self.row])
            for _ in range(2):s.collect('11110','202501','initial')
            self.assertEqual(s.partition.call_count,1)
            s.collect('11110','202501','different')
            self.assertEqual(s.partition.call_count,2)
    def test_cancelled_catalog(self):
        groups={'a':{'days':['2026-12-03']},'b':{'days':[]},'c':{'days':['2026-12-20']}}
        build.check_catalog(groups,[['a']],'2026-12-14')
        for bad in ([],[['b']],[['a'],['a']],[['a'],['b']]):
            with self.assertRaises(ValueError):build.check_catalog(groups,bad,'2026-12-14')
    @patch.dict(os.environ,MOLIT_API_KEY='unit-only')
    def test_spike_keeps_prior_partition_and_hold(self):
        with tempfile.TemporaryDirectory() as folder:
            s=Source(Path(folder))
            prior=[self.row]*7
            s.partition=Mock(return_value=[self.row]*138)
            with self.assertRaisesRegex(ValueError,'review spike'):
                s.collect('11110','202501',snapshot_hash(prior),prior)
            self.assertEqual(list(Path(folder).iterdir()),[])
    def test_seocho_count_alone_does_not_clear_spike(self):
        row=dict(self.row,district='11650',day='2026-12-15')
        with self.assertRaisesRegex(ValueError,'review spike'):
            reconcile([row]*7,[row]*210)

    def test_dongdaemun_requires_both_digests_and_no_other_changes(self):
        from source import reviewed_batch
        a='5d8af2209a18a9b4c7bc878d76cbd999b91928e332cbe0f1547f345272ed0490'
        b='3301bc5ebbda3d0acb7dca387db51032244f45304dffbed344c10fc7466fce3d'
        stats=dict(added=97,removed=0,changed=0,ambiguous=0,cancelled=0)
        def check(x,y,**changes):
            with patch('source.snapshot_hash',side_effect=[x,y]):
                return reviewed_batch([self.row]*39,[self.row]*136,{**stats,**changes})
        self.assertTrue(check(a,b))
        self.assertFalse(check(a,'0'*64))
        self.assertFalse(check('0'*64,b))
        for key in stats:
            self.assertFalse(check(a,b,**{key:1}))

    def test_dongdaemun_count_and_different_tuples_remain_on_hold(self):
        row=dict(self.row,district='11230',day='2026-12-18')
        with self.assertRaisesRegex(ValueError,'review spike'):
            reconcile([row]*39,[row]*136)

    @patch.dict(os.environ,MOLIT_API_KEY='unit-only')
    @patch('source.time.sleep')
    def test_transport_budget_and_no_retry_on_access_limits(self,sleep):
        from http.client import IncompleteRead
        from ssl import SSLCertVerificationError
        from urllib.error import URLError
        s=Source(None)
        s.opener.open=Mock(side_effect=[TimeoutError(),IncompleteRead(b''),ConnectionResetError()])
        with self.assertRaisesRegex(Stop,'NETWORK'):
            s.page('11110','202501',1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list],[1,5,30])
        for error,code in [(HTTPError('',503,'',{'Retry-After':'600'},None),'HTTP_503'),
                           (URLError(SSLCertVerificationError()),'TLS')]:
            s.opener.open=Mock(side_effect=error)
            with self.assertRaisesRegex(Stop,code):
                s.page('11110','202501',1)
            self.assertEqual(s.opener.open.call_count,1)

    def test_existing(self):
        data=ROOT/'data'
        old=json.loads((data/'meta.json').read_bytes())
        parts,files=ledger_meta(old,data)
        total=0
        for m in sorted(set(m for d,m in parts)):
            total+=sum(map(len,readmonth(data,m,parts).values()))
        self.assertEqual(sum(x['count'] for x in parts.values()),total)
        print(len(files),len(parts),total,flush=True)
        old['coverage'].pop()
        with self.assertRaises(ValueError):ledger_meta(old,data)
class ScheduleGateTests(unittest.TestCase):
    def check(self,runs,event='schedule',mode='refresh'):
        import gate
        history=[dict(id=i+101,status='completed',updated_at=time,conclusion=result)
                 for i,(time,result,steps) in enumerate(runs)]
        def github(path):
            if path.startswith('workflows/'):return {'workflow_runs':history}
            steps=runs[int(path.split('/')[1])-101][2]
            return {'jobs':[{'steps':[{'name':name,'conclusion':'success'} for name in steps]}]}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'data').mkdir()
            (root/'data/meta.json').write_text('{}')
            with patch.dict(os.environ,GITHUB_EVENT_NAME=event,MODE=mode),patch.object(gate,'ROOT',root), \
                    patch.object(gate,'online',return_value={}),patch.object(gate,'api',side_effect=github), \
                    patch.object(gate,'RUN','999'),patch.object(gate,'emit') as emit, \
                    patch.object(gate,'now',return_value='2026-12-15T13:00:00+09:00'):
                with patch('builtins.print'):gate.gate()
                self.assertEqual(emit.call_count,1)
                return emit.call_args.kwargs

    def test_same_kst_day_late_schedule_only(self):
        for confirmed in ('NO_NEW_RELEASE','Verify public receipt and frontend'):
            rows=[('2026-12-14T22:17:00Z','success',['Collect 25 districts from MOLIT',confirmed])]
            self.assertEqual(self.check(rows),dict(duplicate=True))
            self.assertEqual(self.check(rows,'workflow_dispatch'),dict(go=True,fetch=True))

    def test_same_day_failure_no_automatic_retry_and_explicit_resume(self):
        for result in ('failure','cancelled','timed_out'):
            rows=[('2026-12-14T15:00:00Z',result,[])]
            self.assertEqual(self.check(rows),dict(duplicate=True))
            self.assertEqual(self.check(rows,'workflow_dispatch','resume'),dict(go=True,fetch=True))
        self.assertEqual(self.check([('2026-12-14T22:00:00Z','failure',['HOLD_SOURCE'])]),dict(hold=True))

    def test_prior_day_audit_and_recent_manual_window(self):
        self.assertEqual(self.check([('2026-12-14T14:59:59Z','failure',[])]),dict(go=True,fetch=True))
        audit=('2026-12-14T22:00:00Z','success',['Verify history and isolated failure tests'])
        self.assertEqual(self.check([audit]),dict(go=True,fetch=True))
        self.assertEqual(self.check([audit]*5+[('2026-12-14T19:05:00Z','failure',[])]),dict(duplicate=True))
        recent=[('2026-12-15T03:00:00Z','success',['Collect 25 districts from MOLIT','NO_NEW_RELEASE'])]
        self.assertEqual(self.check(recent,'workflow_dispatch'),dict(duplicate=True))

if __name__=='__main__':unittest.main()
