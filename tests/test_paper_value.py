import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import paper_ledger as p
import paper_value as v
import stocklab as s

BEFORE = datetime(2026,11,27,17,59,tzinfo=timezone.utc)
PENDING = datetime(2026,11,27,18,1,tzinfo=timezone.utc)
READY = datetime(2026,11,27,19,31,tzinfo=timezone.utc)
DAY = '2026-11-25'
CNS, USS = 'demo-cn', 'demo-us'
SOURCES = v.sources(CNS, USS)


def schedule(code, _):
    days = [DAY,'2026-11-27']
    return days,days[-1],'2026-11-27T19:30:00Z','fixture cal'


class ValuationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdb = self.root/'paper #3.sqlite3'
        self.rdb = self.root/'quotes #2.sqlite3'
        p.initialize(self.pdb)
        self.pay = p.connect(self.pdb, write=True)
        self.prices = s.connect(self.rdb)
        self.addCleanup(self.pay.close)
        self.addCleanup(self.prices.close)

    def add(self, req, kind, **args):
        return p.record(self.pay,req,kind,args,calendar=lambda *_: None)

    def buy(self, code, qty, cost, fee='0', day=DAY):
        order = code.replace(':','-')
        units = p.amount(cost,'test')
        charge = p.amount(fee,'test')
        ccy = p.CURRENCIES[code[:2]]
        if not self.pay.execute('SELECT 1 FROM events WHERE request_id=?',('fund-'+ccy,)).fetchone():
            self.add('fund-'+ccy,'fund',currency=ccy,amount=p.amount('2000','test'))
        self.add(order+'-order','order',order_id=order,symbol=code,side='buy',day=day,quantity=qty,
                 limit=units,fee_cap=charge)
        self.add(order+'-fill','fill',order_id=order,day=day,quantity=qty,price=units,fee=charge)

    def bar(self, code, day, close, source=None, currency=None, basis='raw'):
        market=code[:2]
        s.write_bars(self.prices,[s.bar(code,day,close,currency or p.CURRENCIES[market])],
                     source or SOURCES[market],basis)

    def portfolio(self, now=READY, clock=schedule, no_db=False):
        with closing(p.connect(self.pdb)) as reader:
            reader.execute('BEGIN')
            ledger, seq, h, _ = p.replay(reader)
        report=v.build(ledger,None if no_db else self.prices,SOURCES,seq,h,now,clock)
        return report,{row['symbol']:row for row in report['positions']}

    def test_value_fee_inclusive_basis_partial_and_no_cross_currency_sum(self):
        self.buy('CN:600519',100,'10','5')
        self.buy('US:IBM',5,'10')
        self.buy('US:NONE',1,'10')
        self.bar('CN:600519','2026-11-27','11')
        self.bar('US:IBM','2026-11-27','9')
        report, rows=self.portfolio()
        self.assertEqual(rows['CN:600519']['market_value'],'1100.0000')
        self.assertEqual(rows['CN:600519']['unrealized_pnl'],'95.0000')
        self.assertEqual(rows['US:IBM']['unrealized_pnl'],'-5.0000')
        self.assertEqual(rows['US:NONE']['status'],'MISSING_QUOTE')
        self.assertEqual(rows['US:NONE']['book_cost'],'10.0000')
        cny,usd=report['groups']['CNY'],report['groups']['USD']
        self.assertEqual(cny['estimated_account_value'],'2095.0000')
        self.assertEqual(usd['coverage'],'PARTIAL')
        self.assertEqual(usd['market_value_subtotal'],'45.0000')
        self.assertIsNone(usd['estimated_account_value'])
        self.assertEqual(usd['book_cost_unpriced'],'10.0000')

    def test_wrong_currency_adjusted_fallback_source_and_non_session_rows_never_mark(self):
        self.buy('US:X',2,'10')
        self.bar('US:X',DAY,'9')
        self.bar('US:X','2026-11-26','11')  # closed market
        self.bar('US:X','2026-11-27','99',source='other')
        self.bar('US:X','2026-11-27','99',basis='forward-adjusted')
        report, rows=self.portfolio()
        self.assertEqual(rows['US:X']['status'],'STALE_QUOTE')
        self.assertEqual(rows['US:X']['quote_day'],DAY)
        self.assertEqual(rows['US:X']['sessions_behind'],1)
        self.assertIsNone(report['groups']['USD']['market_value_subtotal'])
        self.bar('US:X','2026-11-27','9',currency='CAD')
        _,rows=self.portfolio()
        self.assertEqual(rows['US:X']['status'],'CURRENCY_MISMATCH')
        self.assertIsNone(rows['US:X']['market_value'])

    def test_wrong_price_and_large_raw_jump_are_excluded(self):
        self.buy('US:X',2,'10')
        self.bar('US:X',DAY,'10')
        self.bar('US:X','2026-11-27','5')
        self.assertEqual(self.portfolio()[1]['US:X']['status'],'SUSPECT_RAW_JUMP')
        with self.prices:
            self.prices.execute("UPDATE bars SET close='NaN' WHERE day='2026-11-27'")
        self.assertEqual(self.portfolio()[1]['US:X']['status'],'INVALID_QUOTE')

    def test_provenance_rounding_and_cash_only_total(self):
        self.buy('US:IBM',3,'0.1')
        self.bar('US:IBM','2026-11-27','0.12345')
        report, rows=self.portfolio()
        self.assertEqual(rows['US:IBM']['market_value'],'0.3704')
        self.assertEqual(rows['US:IBM']['unrealized_pnl'],'0.0704')
        self.assertIsNotNone(rows['US:IBM']['cache_written_at_utc'])
        self.assertEqual(report['groups']['CNY']['coverage'],'COMPLETE')
        self.assertEqual(report['groups']['CNY']['estimated_account_value'],'0.0000')

    def test_unknown_calendar_old_cache_no_db_and_future_ledger(self):
        self.buy('US:X',2,'10')
        self.bar('US:X','2026-09-01','10')
        _,rows=self.portfolio()
        self.assertEqual(rows['US:X']['status'],'OUTSIDE_LOOKBACK')
        _, rows=self.portfolio(clock=lambda *_:(None,None,None,'Unavailable'))
        self.assertEqual(rows['US:X']['status'],'UNKNOWN_CALENDAR')
        report, rows=self.portfolio(no_db=True)
        self.assertFalse(report['price_db_available'])
        self.assertEqual(rows['US:X']['status'],'NO_PRICE_DB')
        self.add('future','advance',market='US',day='2026-11-30')
        with self.assertRaisesRegex(ValueError,'晚于'):
            self.portfolio()

    def test_new_trade_newer_than_eligible_quote_does_not_mark(self):
        self.buy('US:X',3,'10',day='2026-11-27')
        self.bar('US:X',DAY,'11')
        self.bar('US:X','2026-11-27','10')
        def pending(code, now):
            return [DAY], '2026-11-27', '2026-11-27T19:30:00Z', 'fixture cal'
        report,rows=self.portfolio(PENDING,pending)
        self.assertEqual(rows['US:X']['status'],'TRADE_AFTER_QUOTE')
        self.assertIsNone(report['groups']['USD']['estimated_account_value'])

    def test_nyse_early_close_thanksgiving_and_shanghai_default_buffer(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('exchange-calendars is not installed')
        self.buy('CN:600519',100,'10','5')
        self.buy('US:IBM',2,'10')
        self.bar('CN:600519','2026-11-27','11')
        self.bar('US:IBM',DAY,'10')
        self.bar('US:IBM','2026-11-26','999')
        self.bar('US:IBM','2026-11-27','11')
        for now, quote, waiting in ((BEFORE,DAY,False),(PENDING,DAY,True),(READY,'2026-11-27',False)):
            with self.subTest(now=now,quote=quote):
                _,r=self.portfolio(now,v.quote_window)
                self.assertEqual(r['CN:600519']['market_value'],'1100.0000')
                self.assertEqual(r['US:IBM']['quote_day'],quote)
                self.assertEqual(r['US:IBM']['status'],'FRESH')
                self.assertEqual(r['US:IBM']['waiting_on_close_buffer'],waiting)
        with self.prices:
            self.prices.execute("DELETE FROM bars WHERE symbol='US:IBM' AND day='2026-11-27'")
        before=self.portfolio(PENDING,v.quote_window)[1]['US:IBM']
        self.assertEqual(before['status'],'FRESH')
        after=self.portfolio(READY,v.quote_window)[1]['US:IBM']
        self.assertEqual((after['expected_day'],after['quote_day'],after['status']),
                         ('2026-11-27',DAY,'STALE_QUOTE'))

    def test_value_cli_does_not_write_either_database_and_rejects_wrong_file(self):
        self.buy('US:IBM',2,'10')
        self.bar('US:IBM','2026-11-27','9')
        shell=[sys.executable,str(s.ROOT/'stocklab.py'),'paper','--paper-db',str(self.pdb),'value']
        paper,quotes=self.pdb.read_bytes(),self.rdb.read_bytes()
        result=subprocess.run(shell+['--prices-db',str(self.rdb), '--cn-source',CNS,'--us-source',USS,'--json'],
                              text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        out=json.loads(result.stdout)
        self.assertEqual(out['ledger_seq'],3)
        self.assertEqual(out['positions'][0]['book_cost'],'20.0000')
        self.assertEqual(out['quote_sources'],SOURCES)
        absent=self.root/'absent.sqlite3'
        wrong=self.root/'wrong.sqlite3'
        with closing(sqlite3.connect(wrong)) as c:
            c.execute('CREATE TABLE bogus(i)')
        for path in (str(self.pdb),str(absent),str(wrong)):
            result=subprocess.run(shell+['--prices-db',path],text=True,capture_output=True)
            self.assertEqual(result.returncode,1,result.stderr)
        self.assertFalse(absent.exists())
        self.assertEqual((self.pdb.read_bytes(),self.rdb.read_bytes()),(paper,quotes))
