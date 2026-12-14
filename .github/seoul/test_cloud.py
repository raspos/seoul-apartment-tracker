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
if __name__=='__main__':unittest.main()
