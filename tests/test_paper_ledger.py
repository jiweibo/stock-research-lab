import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import paper_ledger as p
import stocklab as s

DAY = '2025-07-01'
TOMORROW = '2025-07-02'


class PaperTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.db = self.root / 'paper #1.sqlite3'
        p.initialize(self.db)

    def send(self, req, kind, calendar=lambda *_: None, **payload):
        with closing(p.connect(self.db,write=True)) as c:
            return p.record(c,req,kind,payload,calendar=calendar)

    def fund(self, cur='USD', value='1000'):
        return self.send('fund-'+cur, 'fund', currency=cur, amount=p.amount(value,'fund',True))

    def order(self, req='buy-request', oid='demo', symbol='US:IBM', side='buy', qty=10, lim='10',
              fees='2', day=DAY):
        return self.send(req,'order',order_id=oid,symbol=symbol,side=side,quantity=qty,limit=p.amount(lim,'lim',True),
                         fee_cap=p.amount(fees,'cap'),day=day)

    def fill(self, req='fill-1', oid='demo', qty=4, price='9.5', fee='1', day=DAY):
        return self.send(req,'fill',order_id=oid,quantity=qty,price=p.amount(price,'px',True),
                         fee=p.amount(fee,'fee'),day=day)

    def state(self):
        with closing(p.connect(self.db)) as c:
            return p.replay(c)[0].status()

    def test_partial_cancel_and_replay_same_key_after_terminal(self):
        self.fund()
        self.order()
        self.assertEqual(self.state()['cash']['USD'],dict(balance='1000.0000',reserved='102.0000',available='898.0000'))
        self.assertEqual(self.fill(),(3,False))
        v = self.state()
        self.assertEqual(v['orders'][0]['status'],'PARTIAL')
        self.assertEqual(v['cash']['USD'],dict(balance='961.0000',reserved='61.0000',available='900.0000'))
        self.send('cancel-1','cancel',order_id='demo',day=DAY)
        self.assertEqual(self.fill(),(3,True))
        self.assertEqual(self.send('cancel-1','cancel',order_id='demo',day=DAY),(4,True))
        self.assertEqual(self.order(),(2,True))
        v = self.state()
        self.assertEqual(v['orders'][0]['open_remaining'],0)
        self.assertEqual(v['orders'][0]['unfilled'],6)
        self.assertEqual(v['cash']['USD']['reserved'],'0.0000')
        self.assertEqual(v['positions']['US:IBM']['total'],4)

    def test_conflicting_retry_and_invalid_fill_leave_state_unchanged(self):
        self.fund()
        self.order()
        self.fill()
        before = self.state()
        for args, msg in [({'fee':'0'},'其他参数'), ({'req':'new','qty':8},'超过未成交'),
                          ({'req':'new','qty':1,'price':'10.01'},'限价'),
                          ({'req':'new','qty':1,'fee':'1.01'},'费用预算')]:
            with self.assertRaisesRegex(ValueError,msg):
                self.fill(**args)
            self.assertEqual(before,self.state())

    def test_buy_balance_reservation_prevents_overcommit(self):
        self.fund(value='102')
        self.order()
        with self.assertRaisesRegex(ValueError,'资金不足'):
            self.order(req='buy-2',oid='other',qty=1)
        self.fill(qty=10)
        v = self.state()
        self.assertEqual(v['orders'][0]['status'],'FILLED')
        self.assertEqual(v['cash']['USD']['reserved'],'0.0000')
        self.assertEqual(v['cash']['USD']['balance'],'6.0000')
        self.assertEqual(v['positions']['US:IBM']['available'],10)

    def test_cn_lock_and_currency_separation_sell_limits(self):
        self.fund('USD','1000')
        with self.assertRaisesRegex(ValueError,'CNY'):
            self.order(symbol='CN:600519')
        self.fund('CNY','1000')
        self.order(symbol='CN:600519')
        self.fill(qty=10)
        with self.assertRaisesRegex(ValueError,'当日买入'):
            self.order('same-day', 'sell', 'CN:600519','sell',qty=4)
        self.order('next-day', 'sell', 'CN:600519','sell',qty=6,day=TOMORROW)
        with self.assertRaisesRegex(ValueError,'股数不足'):
            self.order('oversell', 'sell-2', 'CN:600519','sell',qty=5,day=TOMORROW)
        with self.assertRaisesRegex(ValueError,'早于'):
            self.fill('backdated','sell',price='11',day=DAY)
        with self.assertRaisesRegex(ValueError,'限价'):
            self.fill('less','sell',price='9',day=TOMORROW)
        self.fill('sell-fill','sell',price='11',day=TOMORROW)
        v=self.state()
        self.assertEqual(v['cash']['CNY']['balance'],'947.0000')
        self.assertEqual(v['cash']['USD']['balance'],'1000.0000')
        self.assertEqual(v['positions']['CN:600519'],dict(total=6,reserved=2,locked=0,available=4))

    def test_competing_writes_do_not_double_reserve(self):
        self.fund(value='100')
        start = Barrier(2)
        def task(i):
            start.wait()
            try:
                return self.order(req=f'place-{i}',oid=f'demo-{i}',qty=8)
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(task,range(2)))
        self.assertEqual(sum(isinstance(x,tuple) for x in result),1)
        self.assertTrue(any('资金不足' in x for x in result if isinstance(x,str)))
        self.assertEqual(len(self.state()['orders']),1)

    def test_concurrent_retry_is_exactly_once(self):
        start = Barrier(2)
        def task(_):
            start.wait()
            return self.fund()
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(task,range(2)))
        self.assertCountEqual(result,[(1,False),(1,True)])
        self.assertEqual(self.state()['cash']['USD']['balance'],'1000.0000')

    def test_reconciliation_detects_modified_and_deleted_events(self):
        self.fund()
        self.order()
        for mutation,msg in [('DELETE FROM events WHERE seq=2','检查点'),
                             ("UPDATE events SET payload='{}' WHERE seq=1",'校验值')]:
            with closing(p.connect(self.db,True)) as c:
                c.execute(mutation)
                with self.assertRaisesRegex(ValueError,msg):
                    p.replay(c)
                c.rollback()

    def test_isolation_both_ways_and_init_no_overwrite(self):
        with self.assertRaisesRegex(ValueError,'已存在'):
            p.initialize(self.db)
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError,'不作行情数据库写入'):
            s.connect(self.db)
        self.assertEqual(self.db.read_bytes(),before)
        research = self.root/'research.sqlite3'
        with closing(s.connect(research)):
            pass
        before = research.read_bytes()
        with self.assertRaisesRegex(ValueError,'不是 Stock Research Lab'):
            p.connect(research,True)
        self.assertEqual(research.read_bytes(),before)

    def test_cn_national_day_old_shares_stay_sellable_and_new_unlock_after_holiday(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('optional exchange-calendars is not installed')
        self.fund('CNY','10000')
        first, purchase, next_trading = '2026-09-29', '2026-09-30', '2026-10-08'
        def market_record(req, kind, **kw):
            return self.send(req,kind,calendar=p.check_session,**kw)
        for oid, when, qty in (('old',first,100),('new',purchase,200)):
            market_record(oid,'order',order_id=oid,symbol='CN:600519',side='buy',
                          quantity=qty,limit=p.amount('10','limit'),fee_cap=0,day=when)
            market_record(oid+'-fill','fill',order_id=oid,quantity=100,price=p.amount('9','price'),fee=0,day=when)
        self.assertEqual(self.state()['cash']['CNY']['reserved'],'1000.0000')
        market_record('c','cancel',order_id='new',day=purchase)
        snap = self.state()
        self.assertEqual(snap['positions']['CN:600519'],dict(total=200,reserved=0,locked=100,available=100))
        self.assertEqual(snap['cash']['CNY']['reserved'],'0.0000')
        for holiday in ('2026-10-01','2026-10-07'):
            with self.assertRaisesRegex(ValueError,'不是 .* 交易日'):
                market_record('advance','advance',market='CN',day=holiday)
            self.assertEqual(self.state(),snap)
        market_record('advance','advance',market='CN',day=next_trading)
        self.assertEqual(self.state()['positions']['CN:600519']['available'],200)

    def test_us_same_day_sale_of_cash_funded_simulated_position(self):
        self.fund()
        self.order()
        self.fill()
        self.order('us-sell','sell','US:IBM','sell',qty=4)
        self.fill('us-fill','sell',qty=4,price='11')
        self.assertNotIn('US:IBM',self.state()['positions'])
        self.assertEqual(self.state()['cash']['USD']['balance'],'1004.0000')

    def test_cli_reconcile_expected_and_events_without_write(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('optional exchange-calendars is not installed')
        def run(*args):
            return subprocess.run([sys.executable,str(s.ROOT/'stocklab.py'),'paper','--paper-db',str(self.db),*args],
                                  capture_output=True,text=True)
        self.assertEqual(run('fund','USD','1000','--request-id','a').returncode,0)
        self.assertEqual(run('order','o','US:IBM','buy','10','--limit','10','--request-id','b','--day',DAY).returncode,0)
        self.assertEqual(run('fill','o','5','--price','9','--request-id','c','--day',DAY).returncode,0)
        before = self.db.read_bytes()
        v = run('status','--json')
        self.assertEqual(v.returncode,0,v.stderr)
        self.assertEqual(json.loads(v.stdout)['reconciliation_snapshot']['cash']['USD'],'955.0000')
        expect = self.root/'expected.json'
        expect.write_text(json.dumps({'cash':{'CNY':'0','USD':'955'},'positions':{'US:IBM':5}}))
        self.assertIn('预期快照一致',run('reconcile','--expect',str(expect)).stdout)
        expect.write_text(json.dumps({'cash':{'CNY':'0','USD':'955'},'positions':{'US:IBM':4}}))
        mismatch=run('reconcile','--expect',str(expect))
        self.assertEqual(mismatch.returncode,1)
        self.assertIn('positions.US:IBM 预期 4，实际 5',mismatch.stderr)
        events=run('events','--limit','1')
        self.assertEqual(json.loads(events.stdout)['events'][0]['request_id'],'c')
        self.assertEqual(self.db.read_bytes(),before)

    def test_negative_or_malformed_mutation_fails_without_persisting(self):
        for invalid in (-1,0,True,1.25):
            with self.assertRaisesRegex(ValueError,'流水金额错误'):
                self.send('a','fund',currency='USD',amount=invalid)
        self.assertEqual(self.fund(),(1,False))

    def test_exact_integer_amount_parser(self):
        self.assertEqual(p.amount('9.5000','price'),95000)
        self.assertEqual(p.money(1),'0.0001')
        for number in ('-1','0.00001','NaN','1e4','1000000000000','1.'):
            with self.assertRaises(ValueError):
                p.amount(number,'test')
