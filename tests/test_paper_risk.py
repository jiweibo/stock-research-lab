import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import paper_ledger as p
import paper_value as v
import paper_risk as r
import stocklab as s

DAY='2026-11-25'
PRICE_DAY='2026-11-27'
NOW=datetime(2026,11,27,19,31,tzinfo=timezone.utc)
SOURCES=v.sources('fixture','fixture')


def calendar(*_):
    return [DAY,PRICE_DAY],PRICE_DAY,'2026-11-27T19:30:00Z','fixture'


class RiskTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root=Path(td.name)
        self.pdb=root/'paper #1.sqlite3'
        self.qdb=root/'quotes #2.sqlite3'
        p.initialize(self.pdb)
        self.paper=p.connect(self.pdb,True)
        self.quotes=s.connect(self.qdb)
        self.addCleanup(self.paper.close)
        self.addCleanup(self.quotes.close)

    def event(self, req, op, **args):
        return p.record(self.paper,req,op,args,calendar=lambda *_:None)

    def fund(self, currency, amount):
        self.event('cash-'+currency,'fund',currency=currency,amount=amount*10000)

    def order(self, code, qty, price, oid=None):
        name=oid or code.replace(':','-')
        self.event(name+'-o','order',order_id=name,symbol=code,side='buy',day=DAY,quantity=qty,
                   limit=price*10000,fee_cap=0)
        return name

    def buy(self, code, qty, price, close=None):
        name=self.order(code,qty,price)
        self.event(name+'-f','fill',order_id=name,day=DAY,quantity=qty,price=price*10000,fee=0)
        if close is not None:
            ccy=p.CURRENCIES[code[:2]]
            s.write_bars(self.quotes,[s.bar(code,PRICE_DAY,close,ccy)],'fixture','raw')

    def current(self, top=3):
        with closing(p.connect(self.pdb)) as reader:
            reader.execute('BEGIN')
            account,seq,head,_=p.replay(reader)
        marks=v.build(account,self.quotes,SOURCES,seq,head,NOW,calendar)
        return r.build(marks,account,top)

    def test_distinct_denominators_and_reserved_cash(self):
        self.fund('USD',1000)
        self.buy('US:AAA',10,30,30)
        self.buy('US:BBB',10,20,20)
        self.order('US:AAA',2,25,oid='pending')
        g=self.current(top=1)['groups']['USD']
        self.assertEqual(g['estimated_account_value'],'1000.0000')
        self.assertEqual(g['cash_pct_of_account'],'50.00')
        self.assertEqual(g['available_cash_pct_of_account'],'45.00')
        self.assertEqual(g['reserved_cash'],'50.0000')
        self.assertEqual(g['top_positions_pct_of_stock_value'],'60.00')
        self.assertEqual(g['top_positions'][0]['share_of_stock_value_pct'],'60.00')
        self.assertEqual(g['top_positions'][0]['share_of_account_value_pct'],'30.00')

    def test_partial_currency_excludes_rank_and_unpriced_by_count_differs_from_book(self):
        self.fund('CNY',1000)
        self.fund('USD',1000)
        self.buy('CN:600519',10,10,12)
        self.buy('US:AAA',20,10,10)
        self.buy('US:MISSING',5,10)
        g=self.current()['groups']
        self.assertEqual(g['CNY']['cash_pct_of_account'],'88.24')
        self.assertEqual(g['CNY']['top_positions'][0]['symbol'],'CN:600519')
        us=g['USD']
        self.assertEqual(us['coverage'],'PARTIAL')
        self.assertEqual(us['unpriced_count_pct'],'50.00')
        self.assertEqual(us['unpriced_book_cost_pct'],'20.00')
        self.assertEqual(us['market_value_subtotal'],'200.0000')
        self.assertEqual(us['quote_status_counts'],{'FRESH':1,'MISSING_QUOTE':1})
        self.assertEqual(us['unpriced_details'][0]['symbol'],'US:MISSING')
        for key in ('stock_market_value','cash_pct_of_account','estimated_account_value',
                    'available_cash_pct_of_account','top_positions_pct_of_stock_value'):
            self.assertIsNone(us[key])
        self.assertEqual(us['top_positions'],[])

    def test_no_valuation_empty_cash_only_and_rounding(self):
        self.fund('CNY',100)
        g=self.current()['groups']
        self.assertIsNone(g['USD']['cash_pct_of_account'])
        self.assertEqual(g['CNY']['cash_pct_of_account'],'100.00')
        self.assertEqual(g['CNY']['estimated_account_value'],'100.0000')
        self.assertIsNone(g['CNY']['unpriced_count_pct'])
        self.assertEqual(r.percent(1,32),'3.13')
        self.assertEqual(r.percent(10**60,10**60),'100.00')
        self.buy('CN:600519',10,5)
        g=self.current()['groups']['CNY']
        self.assertEqual(g['coverage'],'NO_VALUATION')
        self.assertEqual(g['unpriced_count_pct'],'100.00')
        self.assertEqual(g['unpriced_book_cost_pct'],'100.00')
        self.assertIsNone(g['market_value_subtotal'])

    def test_top_uses_unrounded_value_order_with_stable_ties_and_limits(self):
        self.fund('USD',1000)
        self.buy('US:ZZZ',1,100,100)
        self.buy('US:AAA',1,100,100)
        self.buy('US:CCC',1,50,50)
        g=self.current(top=2)['groups']['USD']
        self.assertEqual([row['symbol'] for row in g['top_positions']],['US:AAA','US:ZZZ'])
        self.assertEqual(g['top_positions_pct_of_stock_value'],'80.00')
        for n in (0,21):
            with self.assertRaisesRegex(ValueError,'1–20'):
                self.current(top=n)

    def test_cli_is_readonly_for_both_dbs_and_json_parseable(self):
        self.fund('USD',1000)
        self.buy('US:AAA',10,30,30)
        before = [path.read_bytes() for path in (self.pdb,self.qdb)]
        def run(*args):
            return subprocess.run([sys.executable,str(s.ROOT/'stocklab.py'),'paper','--paper-db',str(self.pdb),
                'risk','--prices-db',str(self.qdb),'--us-source','fixture',*args],capture_output=True,text=True)
        out=run('--json')
        self.assertEqual(out.returncode,0,out.stderr)
        report=json.loads(out.stdout)
        self.assertEqual(report['ledger_seq'],3)
        self.assertEqual(report['quote_sources']['US'],'fixture')
        self.assertEqual(report['groups']['USD']['cash_balance'],'700.0000')
        self.assertIn('风险概览',run().stdout)
        self.assertEqual(run('--top','0').returncode,1)
        self.assertEqual(before,[path.read_bytes() for path in (self.pdb,self.qdb)])
