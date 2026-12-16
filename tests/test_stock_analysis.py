"""Offline single-stock regression checks. No account or provider access."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import analysis_data as data
import analysis_signals as signals
import disclosures
import market_data
import research_data
import stock_analysis as analysis
import stocklab
from tiger_paper import weight_from_file


TODAY = date(2025, 5, 23)
NOW = datetime(2025, 5, 23, 23, tzinfo=timezone.utc)
DAYS = data.demo().days[-40:]
CLOSES = [D(90) + D(i) / 5 + (1 if i % 2 else -1) for i in range(40)]
FACTS = dict(symbol='US:MU', observed_on=DAYS[-1], period_end='2025-03-31',
             earnings_date='2025-06-23', eps_ttm=4, forward_pe=18,
             revenue_yoy_pct=10, eps_yoy_pct=12, gross_margin_pct=31)


class SignalTests(unittest.TestCase):
    def test_indicators_rising_and_flat(self):
        p = list(map(D, range(70, 110)))
        result = signals.indicators(p, [x+1 for x in p], [x-1 for x in p])
        self.assertEqual(result['ma5'], 107)
        self.assertEqual(result['ma20'], D('99.5'))
        self.assertEqual(result['atr14'], 2)
        self.assertEqual(result['adx14'], 100)
        self.assertEqual(result['rsi14'], 100)
        self.assertEqual(result['max_drawdown_pct'], 0)
        self.assertEqual(result['macd'], 7)
        self.assertEqual(result['macd_histogram'], 0)
        flat = [D(10)] * 40
        result = signals.indicators(flat, flat, flat)
        self.assertEqual(result['rsi14'], 50)
        self.assertEqual(result['volatility_pct'], 0)
        self.assertEqual(result['adx14'], 0)
        self.assertEqual(result['atr14'], 0)
        self.assertNotIn('eligible', signals.signals('US:MU', DAYS, flat)[-1].values())

    def test_warm_up_and_no_lookahead(self):
        history = signals.signals('US:MU', DAYS, CLOSES)
        self.assertEqual(history[19]['momentum'], 'warming_up')
        self.assertIsNone(signals.replay('US:MU', DAYS[:21], CLOSES[:21], history))
        self.assertIsNone(signals.indicators(CLOSES[:21])['macd'])
        self.assertIsNone(signals.indicators(CLOSES[:33])['macd_signal'])
        changed = signals.signals('US:MU', DAYS, CLOSES[:-1] + [D(75)])
        self.assertEqual(history[:-1], changed[:-1])
        self.assertNotEqual(history[-1], changed[-1])
        replay = signals.replay('US:MU', DAYS[:22], CLOSES[:22], history)
        row = replay['results']['buy_and_hold']
        self.assertEqual(row['fill_count'], 1)
        self.assertLess(row['return_pct'], 0)  # only next-close costs, no same-day gains
        self.assertEqual(replay['start'], DAYS[20])

    def test_action_matrix(self):
        for count, expected in enumerate(['SELL', 'REDUCE', 'HOLD', 'HOLD']):
            with self.subTest(count=count):
                result = analysis.scenarios(count, FACTS | {'pe_rank_pct': None}, {'rsi14': 50}, TODAY, D(8), D(10))
                self.assertEqual(result['selected'], expected)
                self.assertEqual(result['target_weight_pct'], [0,4,8,8][count])
                self.assertEqual(result['flat'], 'BUY' if count == 3 else 'WAIT')
        for change in ({'earnings_date': None}, {'earnings_date':'2025-05-26'}, {'pe_rank_pct':90},
                       {'eps_ttm':-1}, {'gross_margin_pct':None}, {'revenue_yoy_pct':-1}):
            res = analysis.scenarios(3, FACTS | {'pe_rank_pct': None} | change, {'rsi14': 50}, TODAY, 0, 10)
            self.assertEqual((res['selected'], res['target_weight_pct']), ('WAIT', 0))

    def test_zero_cap_and_overheated_entry(self):
        facts = FACTS | {'pe_rank_pct': None}
        locked = analysis.scenarios(3, facts, {'rsi14': 50}, TODAY, None, D(0))
        self.assertEqual((locked['flat'], locked['held']), ('WAIT', 'SELL'))
        hot = analysis.scenarios(3, facts, {'rsi14': 75}, TODAY, None, None)
        self.assertEqual(hot['flat'], 'WAIT')
        self.assertEqual(hot['held'], 'HOLD')

    def test_facts_and_history_dates(self):
        samples = {d: i+1 for i,d in enumerate(DAYS[:20])}
        facts = data.fundamentals(FACTS | {'pe_history': samples}, 'US:MU', TODAY, DAYS[-1], D(40))
        self.assertEqual((facts['pe'], facts['pe_rank_pct']), (10, 50))
        for bad in [{'symbol':'US:IBM'}, {'observed_on':'2025-05-24'}, {'observed_on':'2025-05-22'},
                    {'period_end':'2024-01-01'}, {'eps_ttm':'NaN'}, {'eps_ttm':True},
                    {'pe_history':{DAYS[-1]:5}}, {'pe_history':{'2025-01-01':-1}}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                data.fundamentals(FACTS | bad, 'US:MU', TODAY, DAYS[-1], D(40))


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'prices.db'
        calendar = patch('market_data.expected_sessions', return_value=(DAYS, 'test calendar'))
        self.calendar = calendar.start()
        self.addCleanup(calendar.stop)

    def seed(self, symbol='US:MU', currency='USD'):
        with contextlib.closing(stocklab.connect(self.db)) as conn:
            stocklab.write_bars(conn, [(symbol,d,str(v),currency) for d,v in zip(DAYS,CLOSES)],
                                'fixture', 'raw')
            conn.executescript(disclosures.SCHEMA)
            with conn:
                for d in [DAYS[-1], '2025-05-26']:
                    conn.execute('INSERT INTO disclosures VALUES (?,?,?,?,?,?,?,?,?)',
                                 (symbol, 'SEC EDGAR', d, d, None, '8-K', 'Test', 'local', d))

    def run_local(self, **kwargs):
        return analysis.analyze(self.db, 'mu', source='fixture', now=NOW, **kwargs)

    def test_offline_db_is_read_only_and_filtered(self):
        self.seed()
        original = self.db.read_bytes()
        with patch('market_data.av_get', side_effect=AssertionError):
            plain = self.run_local()
            result = self.run_local(facts=FACTS, current_weight_pct='0', max_weight_pct='6')
            held = self.run_local(facts=FACTS, current_weight_pct=8, max_weight_pct=5)
        self.assertEqual(result['symbol'], 'US:MU')
        self.assertEqual(result['decision']['selected'], 'BUY')
        self.assertEqual(result['decision']['target_weight_pct'], 6)
        self.assertEqual(held['decision']['selected'], 'REDUCE')
        self.assertEqual(held['decision']['target_weight_pct'], 5)
        self.assertIsNone(plain['indicators']['atr14'])
        self.assertIsNone(plain['indicators']['adx14'])
        self.assertEqual(plain['decision']['flat'], 'WAIT')
        self.assertIsNone(plain['decision']['selected'])
        self.assertEqual(plain['backtest'], result['backtest'])
        self.assertEqual(len(plain['disclosures']), 1)
        self.assertEqual(original, self.db.read_bytes())
        self.assertFalse(result['executable'])
        digest = result.pop('report_sha256')
        self.assertEqual(digest, research_data.fingerprint(result))

    def test_missing_db_and_calendar_never_create_files(self):
        with self.assertRaisesRegex(ValueError, '行情库'):
            self.run_local()
        self.calendar.return_value = (None, 'missing calendar')
        with self.assertRaisesRegex(ValueError, 'missing calendar'):
            self.run_local()
        self.assertFalse(self.db.exists())

    def test_gap_stale_currency_jump_and_short_history(self):
        for sql in [f"DELETE FROM bars WHERE day='{DAYS[-1]}'", f"DELETE FROM bars WHERE day='{DAYS[11]}'",
                    "UPDATE bars SET currency='CNY'", f"UPDATE bars SET close='202' WHERE day='{DAYS[1]}'",
                    f"DELETE FROM bars WHERE day<'{DAYS[-20]}'", "UPDATE bars SET basis='forward-adjusted'"]:
            self.seed()
            with contextlib.closing(stocklab.connect(self.db)) as conn, conn:
                conn.execute(sql)
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.run_local()
            self.db.unlink()

    def test_cn_and_input_bounds(self):
        self.seed('CN:600519', 'CNY')
        res = analysis.analyze(self.db, '600519', now=NOW, source='fixture')
        self.assertEqual(res['backtest']['lot'], 100)
        self.assertEqual(res['currency'], 'CNY')
        for code in ['HK:1','US:../','MU?key=x','CN:123','']:
            with self.assertRaises(ValueError):
                data.ticker(code)
        for value in [True,'nan','1e999999','-1',101,'1.00001']:
            with self.assertRaises(ValueError):
                analysis.weight(value)

    def test_cli_demo_export_and_no_overwrite(self):
        out = self.db.with_suffix('.json')
        command = ['--db', str(self.db), 'analyze', '--demo', '--output', str(out)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(stocklab.main(command), 0)
            before = out.read_bytes()
            self.assertEqual(stocklab.main(command), 1)
            self.assertEqual(stocklab.main(['analyze','MU','--demo']), 1)
        self.assertEqual(before, out.read_bytes())
        self.assertTrue(json.loads(before)['synthetic'])
        self.assertFalse(self.db.exists())


def av_fixture(query, key):
    series = {day: {'2. high':str(price+1), '3. low':str(price-1), '4. close':str(price)}
              for day,price in zip(DAYS,CLOSES)}
    return {
        'TIME_SERIES_DAILY': {'Meta Data':{'2. Symbol':'MU'}, 'Time Series (Daily)':series},
        'OVERVIEW': {'Symbol':'MU','Currency':'USD','LatestQuarter':'2025-03-31',
                     'DilutedEPSTTM':'4','ForwardPE':'18'},
        'EARNINGS_CALENDAR': 'symbol,reportDate\nIBM,2025-05-24\nMU,2025-06-23\n',
        'INCOME_STATEMENT': {'symbol':'MU','quarterlyReports':[
            dict(fiscalDateEnding='2025-03-31',reportedCurrency='USD',grossProfit='55',totalRevenue='110'),
            dict(fiscalDateEnding='2024-03-31',reportedCurrency='USD',totalRevenue='100')]},
        'EARNINGS': {'symbol':'MU','quarterlyEarnings':[
            dict(fiscalDateEnding='2025-03-31',reportedDate='2025-04-21',reportedEPS='3'),
            dict(fiscalDateEnding='2024-03-31',reportedDate='2024-04-20',reportedEPS='2')]},
    }[query['function']]


@patch.dict(os.environ, {'STOCKLAB_AV_KEY':'TESTONLY'})
@patch('market_data.expected_sessions', return_value=(DAYS, 'test calendar'))
class OnlineTests(unittest.TestCase):
    def report(self, getter):
        with patch('market_data.av_get', side_effect=getter) as av:
            result = analysis.analyze(None, 'MU', mode='online', now=NOW)
        self.assertNotIn('TESTONLY', json.dumps(result))
        self.assertLessEqual(av.call_count, 5)
        return result

    def test_optional_data_and_symbol_filter(self, calendar):
        result = self.report(av_fixture)
        f = result['fundamentals']
        self.assertEqual(f['earnings_date'], '2025-06-23')
        self.assertEqual([f[k] for k in data.FACTS], [4,18,10,50,50])
        self.assertIsNotNone(result['indicators']['atr14'])
        self.assertIsNotNone(result['indicators']['adx14'])
        self.assertEqual(result['decision']['flat'], 'BUY')

    def test_supplements_refuse_unmatched_period_wrong_symbol_or_negative_base(self, calendar):
        def mixed(query, key):
            data = av_fixture(query, key)
            if query['function'] == 'INCOME_STATEMENT':
                data['quarterlyReports'][0]['fiscalDateEnding'] = '2025-04-30'
            if query['function'] == 'EARNINGS':
                data['quarterlyEarnings'][1]['reportedEPS'] = '-2'
            return data
        result = self.report(mixed)
        self.assertIsNone(result['fundamentals']['eps_yoy_pct'])
        self.assertIsNone(result['fundamentals']['revenue_yoy_pct'])
        self.assertEqual(result['decision']['flat'], 'WAIT')
        def wrong_symbol(query, key):
            return {'Symbol':'AAPL'} if query['function'] == 'OVERVIEW' else av_fixture(query, key)
        self.assertIsNone(self.report(wrong_symbol)['fundamentals']['pe'])

    def test_provider_error_does_not_expose_secret_or_assume_good_facts(self, calendar):
        def error(query, key):
            if query['function'] == 'TIME_SERIES_DAILY':
                result = av_fixture(query, key)
                del result['Time Series (Daily)'][DAYS[-1]]['2. high']
                return result
            raise ValueError('provider error ' + key)
        result = self.report(error)
        self.assertIsNone(result['indicators']['adx14'])
        self.assertEqual(result['decision']['flat'], 'WAIT')
        self.assertIsNone(result['fundamentals']['eps_ttm'])

    def test_wrong_symbol_and_incomplete_prices_abort_before_supplements(self, calendar):
        for error in ['symbol','missing','split']:
            raw = av_fixture({'function':'TIME_SERIES_DAILY'}, '')
            if error == 'symbol':
                raw['Meta Data']['2. Symbol'] = 'IBM'
            elif error == 'missing':
                del raw['Time Series (Daily)'][DAYS[-1]]
            else:
                raw['Time Series (Daily)'][DAYS[-1]]['4. close'] = '1000'
            with patch('market_data.av_get', return_value=raw) as av, self.assertRaises(ValueError):
                analysis.analyze(None,'MU',mode='online',now=NOW)
            self.assertEqual(av.call_count, 1)

    def test_http_error_redaction(self, calendar):
        with patch('market_data.urlopen', side_effect=HTTPError('https://example.com/TESTONLY', 302, '', {}, None)):
            with self.assertRaisesRegex(ValueError, '302') as caught:
                analysis.analyze(None,'MU',mode='online',now=NOW)
            self.assertNotIn('TESTONLY',str(caught.exception))
        self.assertIsNone(market_data._NoRedirect().redirect_request(None, None, None, None, None, None))


class TigerPaperFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'paper.json'
        self.raw = research_data.read(stocklab.ROOT / 'examples/tiger-paper-position-synthetic.json')
        self.path.write_text(json.dumps(self.raw))

    def test_weight_only_never_account_or_amounts(self):
        result = analysis.analyze(None,'US:DEMO',mode='demo',tiger_paper=self.path)
        self.assertEqual(result['position_source'], 'tiger_paper_file')
        self.assertEqual(result['decision']['current_weight_pct'],9.275)
        self.assertNotIn('927.50', json.dumps(result))
        self.assertFalse(result['executable'])
        with self.assertRaises(ValueError):
            analysis.analyze(None,'MU',mode='online',tiger_paper=self.path)

    def test_reject_live_incomplete_future_and_ambiguous(self):
        for k,v in [('account_type','STANDARD'),('account_type','GLOBAL'),('currency','HKD'),
                    ('asset_quote_type','ETH'),('symbol','US:MU'),('close_day','2025-05-22'),
                    ('close_day','2025-05-24'),('account','PRIVATE'),('complete',False),
                    ('market_value',-1),('market_value','0.0000001'),('net_liquidation',0),
                    ('market_value',11000), ('market_value',None)]:
            self.path.write_text(json.dumps(self.raw | {k:v}))
            with self.subTest(field=k), self.assertRaises(ValueError) as caught:
                weight_from_file(self.path,'US:DEMO','2025-05-23')
            self.assertNotIn('PRIVATE',str(caught.exception))
