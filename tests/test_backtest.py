import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import backtest as bt
import market_data as m
import stocklab as s

DAYS = ('2025-07-01', '2025-07-02', '2025-07-03', '2025-07-07',
        '2025-07-08', '2025-07-09', '2025-07-10', '2025-07-11')
CLOSES = tuple(map(D, (90, 100, 105, 95, 90, 110, 108, 100)))
C = bt.Settings(2, D('10000'), 1, D('10'), D('5'), D('1'), D('10'))


class BacktestTests(unittest.TestCase):
    def test_trend_fills_next_session_and_same_first_eligibility_for_baseline(self):
        segment = bt.run_model(DAYS, CLOSES, C, DAYS[5], {})['in_sample']
        ledger = segment['strategy']['ledger']
        self.assertEqual([(x['signal_date'], x['execution_date'], x['side']) for x in ledger],
                         [(DAYS[1], DAYS[2], 'BUY'), (DAYS[3], DAYS[4], 'SELL')])
        buy, sell = ledger
        self.assertEqual(buy['execution_price'], D('105.105'))
        self.assertEqual(sell['execution_price'], D('89.910'))
        self.assertEqual(buy['shares'], 95)
        self.assertEqual(buy['fee'], D('9.99'))
        self.assertEqual(sell['fee'], D('12.82'))
        self.assertEqual(buy['cash_after'], C.capital - buy['gross'] - buy['fee'])
        self.assertEqual(sell['cash_after'], buy['cash_after'] + sell['gross'] - sell['fee'])
        model = segment['strategy']
        self.assertEqual(model['summary']['fees'], buy['fee'] + sell['fee'])
        self.assertEqual(model['summary']['gross_turnover'], buy['gross'] + sell['gross'])
        self.assertEqual(model['summary']['end_equity'], sell['cash_after'])
        self.assertEqual(model['summary']['max_drawdown_pct'],
                         (1 - sell['cash_after'] / C.capital) * 100)
        self.assertEqual(segment['buy_and_hold']['ledger'][0]['execution_date'], DAYS[2])

    def test_oos_flat_reset_and_only_uses_prior_history(self):
        result = bt.run_model(DAYS, CLOSES, C, DAYS[4], {})
        a = result['in_sample']['strategy']
        b = result['out_of_sample']['strategy']
        self.assertEqual(a['ledger'][-1]['status'], 'OUTSIDE_WINDOW')
        self.assertIsNone(a['ledger'][-1]['execution_date'])
        self.assertEqual(b['equity'][0]['shares'], 0)
        self.assertEqual(b['equity'][0]['equity'], C.capital)
        self.assertEqual((b['ledger'][0]['signal_date'], b['ledger'][0]['execution_date']), (DAYS[5], DAYS[6]))
        improved_later = (*CLOSES[:-1], D(120))
        b2 = bt.run_model(DAYS, improved_later, C, DAYS[4], {})['out_of_sample']['strategy']
        def earlier(model):
            return [x for x in model['ledger'] if x['execution_date'] and x['execution_date'] < DAYS[-1]]
        self.assertEqual(earlier(b), earlier(b2))
        self.assertEqual(b['equity'][:-1], b2['equity'][:-1])

    def test_buy_block_expires_and_is_not_replayed_on_reversal(self):
        original = (D(90), D(100), D(89), *CLOSES[3:])
        result = bt.run_model(DAYS, original, C, DAYS[5], {DAYS[2]: (False,True)})['in_sample']
        ledger = result['strategy']['ledger']
        self.assertEqual(ledger[0]['status'], 'BLOCKED')
        self.assertEqual(ledger[0]['cash_after'], C.capital)
        self.assertNotIn(DAYS[3], [x['execution_date'] for x in ledger])
        bench = result['buy_and_hold']['ledger']
        self.assertEqual([t['status'] for t in bench], ['BLOCKED','FILLED'])
        self.assertEqual((bench[1]['signal_date'], bench[1]['execution_date']), (DAYS[2], DAYS[3]))

    def test_sell_block_and_lot_size(self):
        config = replace(C, lot=100, capital=D('11000'))
        a = bt.run_model(DAYS, CLOSES, config, DAYS[6], {DAYS[4]: (True,False)})['in_sample']['strategy']
        self.assertEqual(a['ledger'][0]['shares'], 100)
        self.assertEqual(a['ledger'][1]['status'], 'BLOCKED')
        self.assertEqual(a['ledger'][1]['position_after'], 100)
        self.assertEqual(a['ledger'][2]['status'], 'FILLED')
        self.assertEqual(a['ledger'][2]['execution_date'], DAYS[5])
        self.assertEqual(bt.affordable(D('10000'), D('100'), config), 0)
        self.assertEqual(bt.affordable(D('10001'), D('100'), replace(config,fee=D(0))), 100)

    def test_reject_gap_wrong_currency_and_large_raw_jump(self):
        with sqlite3.connect(':memory:') as conn:
            conn.executescript(s.SCHEMA)
            schedule = lambda *_: (DAYS[:3], 'test')
            s.write_bars(conn, [s.bar('US:IBM', day, p, 'USD') for day, p in zip(DAYS[:2], CLOSES)],
                         'synthetic', 'raw')
            s.write_bars(conn, [s.bar('US:IBM', DAYS[2], 100, 'USD')],
                         'synthetic', 'forward-adjusted')
            with self.assertRaisesRegex(ValueError, '不跨缺口'):
                bt.load_series(conn,'US:IBM','synthetic',DAYS[0],DAYS[2],schedule)
            for value, currency, msg in ((100, 'CAD','币种'),(10,'USD','35%')):
                s.write_bars(conn, [s.bar('US:IBM', DAYS[2], value, currency)], 'synthetic', 'raw')
                with self.assertRaisesRegex(ValueError, msg):
                    bt.load_series(conn,'US:IBM','synthetic',DAYS[0],DAYS[2],schedule)

    def test_blocks_validate_dates_sides_and_duplicates(self):
        with tempfile.TemporaryDirectory() as temp:
            f = Path(temp) / 'restrictions.csv'
            for line in ('2025-07-04,1,0','2025-07-01,1,x','2025-07-01,1,1\n2025-07-01,0,0'):
                f.write_text('date,buy,sell\n'+line+'\n')
                with self.assertRaisesRegex(ValueError, '成交限制 CSV 第'):
                    bt.read_blocks(f,DAYS)
            f.write_text('date,buy,sell\n2025-07-03,0,1\n')
            self.assertEqual(bt.read_blocks(f,DAYS), {DAYS[2]: (False,True)})

    def test_calendar_half_day_holiday_and_unclosed_boundary(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('optional exchange-calendars is not installed')
        sessions, _ = m.completed_sessions('US:IBM','2025-07-02','2025-07-04',
                        datetime(2025,7,4,20,tzinfo=timezone.utc))
        self.assertEqual(sessions, ['2025-07-02','2025-07-03'])
        sessions, _ = m.completed_sessions('US:IBM','2025-07-02','2025-07-03',
                        datetime(2025,7,3,17,tzinfo=timezone.utc))
        self.assertEqual(sessions, ['2025-07-02'])
        self.assertIsNone(m.completed_sessions('US:IBM','1900-01-01','2025-07-03')[0])

    def test_cli_uses_readonly_db_and_exports_for_both_markets(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('optional exchange-calendars is not installed')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / 'prices #.sqlite3'
            csv_path = root / 'input.csv'
            start, split, end = '2025-07-01','2025-07-08','2025-07-11'
            def cli(*args):
                return subprocess.run([sys.executable,str(s.ROOT/'stocklab.py'),'--db',str(db),*args],
                                       text=True,capture_output=True)
            with csv_path.open('w',newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['symbol','date','close','currency'])
                for ticker, cur in (('CN:600519','CNY'), ('US:IBM','USD')):
                    days, _ = m.completed_sessions(ticker,start,end)
                    writer.writerows((ticker, day, 80+(i%4)*3, cur) for i,day in enumerate(days))
            loaded = cli('import-csv',str(csv_path),'--source','synthetic','--basis','raw')
            self.assertEqual(loaded.returncode,0,loaded.stderr)
            before = db.read_bytes()
            for ticker, lot in (('CN:600519',100), ('US:IBM',1)):
                out = root / (ticker[-3:]+'.json')
                args = ('backtest',ticker,'--start',start,'--split',split,'--end',end,'--lookback','2',
                        '--source','synthetic','--output',str(out))
                first = cli(*args)
                self.assertEqual(first.returncode,0,first.stderr)
                data = json.loads(out.read_bytes())
                self.assertTrue(data['synthetic'])
                self.assertEqual(data['settings']['lot'],lot)
                self.assertIn('样本外',first.stdout)
                self.assertEqual(cli(*args).returncode,1)
            self.assertEqual(db.read_bytes(),before)
