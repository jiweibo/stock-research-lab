import csv
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import paper_ledger as p
import stocklab as s

DAY = '2026-09-30'


class CostTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.db = self.root / 'old paper #2.sqlite3'
        p.initialize(self.db)
        self.conn = p.connect(self.db, True)
        self.addCleanup(self.conn.close)

    def add(self, key, op, **event):
        return p.record(self.conn,key,op,event,calendar=lambda *_: None)

    def money(self, x):
        return p.amount(str(x),'test')

    def trade(self, key, side, shares, price, fee):
        self.add(key,'order',order_id=key,symbol='US:IBM',side=side,day=DAY,quantity=shares,
                 limit=self.money(price),fee_cap=self.money(fee))
        return self.add(key+'-fill','fill',order_id=key,day=DAY,quantity=shares,
                        price=self.money(price),fee=self.money(fee))

    def seed(self):
        self.add('seed','fund',currency='USD',amount=self.money(1000))

    def state(self):
        with closing(p.connect(self.db)) as conn:
            conn.execute('BEGIN')
            return p.replay(conn)[0]

    def cli(self, *args):
        return subprocess.run([sys.executable,str(s.ROOT/'stocklab.py'),'paper','--paper-db',str(self.db),*args],
                              capture_output=True,text=True)

    def test_fifo_across_two_lots_with_both_fees_and_position_close(self):
        self.seed()
        a,_=self.trade('b1','buy',5,10,'1')
        b,_=self.trade('b2','buy',4,12,'0.8')
        sell,_=self.trade('s1','sell',7,11,'0.7')
        state=self.state()
        eu=state.status()['economics']
        self.assertEqual(eu['positions']['US:IBM'],dict(currency='USD',quantity=2,cost_basis='24.4000',
                                                       average_cost='12.2000',realized_pnl='0.9000'))
        self.assertEqual([(r['sell_seq'],r['buy_seq'],r['quantity'],r['allocated_cost'])
                          for r in state.costs.matches],[(sell,a,5,'51.0000'),(sell,b,2,'24.4000')])
        self.trade('s2','sell',2,10,'0.1')
        state=self.state()
        self.assertNotIn('US:IBM',state.status()['positions'])
        self.assertEqual(state.status()['economics']['positions']['US:IBM']['quantity'],0)
        self.assertEqual(state.status()['economics']['realized_by_currency'],{'USD':'-3.6000','CNY':'0.0000'})
        self.assertEqual(state.snapshot()['cash']['USD'],'996.4000')
        self.assertEqual(state.costs.lots_view(p.CURRENCIES),[])

    def test_partial_sales_conserve_smallest_unit_and_retry_no_double_basis(self):
        self.seed()
        self.trade('b','buy',3,'1','0.0001')
        for i in range(3):
            self.trade('s'+str(i),'sell',1,'1','0')
        n, duplicate=self.add('s2-fill','fill',order_id='s2',day=DAY,quantity=1,price=self.money(1),fee=0)
        self.assertTrue(duplicate)
        state=self.state()
        self.assertEqual([r['allocated_cost'] for r in state.costs.matches],['1.0000','1.0000','1.0001'])
        self.assertEqual(state.costs.fills[-1]['seq'],n)
        self.assertEqual(state.economics_snapshot()['realized_pnl']['USD'],'-0.0001')
        self.assertEqual(state.snapshot()['cash']['USD'],'999.9999')

    def test_partially_filled_buy_then_cancel_does_not_create_cost_for_open_quantity(self):
        self.seed()
        self.add('o','order',order_id='o',symbol='US:IBM',side='buy',day=DAY,quantity=10,
                 limit=self.money(10),fee_cap=self.money(2))
        self.add('fill','fill',order_id='o',day=DAY,quantity=4,price=self.money('9.5'),fee=self.money(1))
        self.add('c','cancel',order_id='o',day=DAY)
        self.assertEqual(self.state().economics_snapshot()['cost_basis'],{'US:IBM':'39.0000'})
        self.assertEqual(self.state().status()['cash']['USD']['reserved'],'0.0000')

    def test_exports_for_one_table_or_audit_bundle_are_readonly_no_overwrite(self):
        self.seed()
        self.trade('b','buy',5,10,'0.9')
        self.trade('s','sell',2,12,'0.5')
        before=self.db.read_bytes()
        archive=self.root/'audit.zip'
        first=self.cli('export','--output',str(archive))
        self.assertEqual(first.returncode,0,first.stderr)
        archive_bytes=archive.read_bytes()
        with ZipFile(archive) as z:
            self.assertIsNone(z.testzip())
            manifest=json.loads(z.read('manifest.json'))
            self.assertEqual(manifest['ledger_seq'],5)
            self.assertEqual(manifest['tables']['fills'],2)
            self.assertEqual(manifest['tables']['matches'],1)
            def read(tab):
                return list(csv.DictReader(io.StringIO(z.read(tab+'.csv').decode())))
            fills=read('fills')
            self.assertEqual(fills[1]['realized_pnl'],'3.1400')
            self.assertEqual(fills[0]['cash_change'],'-50.9000')
            self.assertEqual(read('cash')[1]['holding_cost'],'30.5400')
            self.assertEqual(read('positions')[0]['total'],'3')
            self.assertEqual(read('lots')[0]['remaining_quantity'],'3')
            self.assertEqual(read('matches')[0]['allocated_cost'],'20.3600')
        direct=self.root/'fills.csv'
        self.assertEqual(self.cli('export','--table','fills','--output',str(direct)).returncode,0)
        with ZipFile(archive) as z:
            self.assertEqual(direct.read_bytes(),z.read('fills.csv'))
        second=self.cli('export','--output',str(archive))
        self.assertIn('不覆盖',second.stderr)
        self.assertEqual(archive.read_bytes(),archive_bytes)
        self.assertEqual(self.db.read_bytes(),before)

    def test_expected_cost_and_signed_pnl_reports_mismatch_but_old_snapshot_works(self):
        self.seed()
        self.trade('b','buy',5,10,'0.9')
        self.trade('s','sell',2,7,'0.5')
        view=json.loads(self.cli('status','--json').stdout)
        expected=self.root/'expected.json'
        expected.write_text(json.dumps(view['reconciliation_snapshot']))
        self.assertIn('预期快照一致',self.cli('reconcile','--expect',str(expected)).stdout)
        expected.write_text(json.dumps(view))
        self.assertIn('预期快照一致',self.cli('reconcile','--expect',str(expected)).stdout)
        view['economics_snapshot']['realized_pnl']['USD']='0'
        expected.write_text(json.dumps(view))
        result=self.cli('reconcile','--expect',str(expected))
        self.assertEqual(result.returncode,1)
        self.assertIn('realized_pnl.USD 预期 0.0000，实际 -6.8600',result.stderr)
        self.assertIn('-6.8600',self.cli('pnl').stdout)
        self.assertEqual(json.loads(self.cli('pnl','--json').stdout)['method'],'FIFO')

    def test_fails_export_if_ledger_integrity_is_broken(self):
        self.seed()
        self.conn.execute('DELETE FROM events')
        self.conn.commit()
        out=self.root/'never.csv'
        result=self.cli('export','--table','cash','--output',str(out))
        self.assertEqual(result.returncode,1)
        self.assertIn('检查点不符',result.stderr)
        self.assertFalse(out.exists())
