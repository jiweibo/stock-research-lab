import sqlite3
import subprocess
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import disclosures as d
import market_data as m
import stocklab as s

NOW = datetime(2025, 7, 7, 19, tzinfo=timezone.utc)


def response(symbol='IBM'):
    return {'Meta Data': {'2. Symbol': symbol}, 'Time Series (Daily)': {
        '2025-07-07': {'4. close': '91.25'}, '2025-07-03': {'4. close': '89.50'},
        '2025-07-02': {'4. close': '88'}}}


def schedule(ticker, *_args, **_kw):
    return ['2025-07-01','2025-07-02','2025-07-03'], 'XNYS test'


class MarketDataTests(unittest.TestCase):
    def test_av_uses_raw_compact_and_discards_current_intraday(self):
        get = Mock(return_value=response())
        rows, note = m.us_bars('IBM', s.bar, key='demo', get=get, now=NOW, sessions=schedule)
        self.assertEqual(rows[-1], ('US:IBM','2025-07-03','89.5','USD'))
        self.assertIn('最多 100 条', note)
        get.assert_called_once_with({'function':'TIME_SERIES_DAILY','symbol':'IBM'}, 'demo')

    def test_av_after_confirmed_close_can_include_today(self):
        rows, _ = m.us_bars('IBM', s.bar, key='demo', get=Mock(return_value=response()), now=NOW,
                           sessions=lambda *a, **k: (['2025-07-07'],'XNYS'))
        self.assertEqual(rows[-1][1], '2025-07-07')

    def test_av_rejects_wrong_symbol_rate_limit_and_invalid_range(self):
        for result, message in ((response('AAPL'),'不一致'), ({'Note':'API frequency limit secret'},'频率'),
                                ({'Note':'temporarily unavailable secret'},'没有返回')):
            with self.assertRaisesRegex(ValueError, message) as caught:
                m.us_bars('IBM', s.bar, key='demo', get=Mock(return_value=result), now=NOW, sessions=schedule)
            self.assertNotIn('secret', str(caught.exception))
        with self.assertRaisesRegex(ValueError, '日期范围内'):
            m.us_bars('IBM', s.bar, end='2025-07-01', key='demo', get=Mock(return_value=response()), now=NOW)
        rows, note = m.us_bars('IBM', s.bar, start='2025-07-01', end='2025-07-03', key='demo',
                               get=Mock(return_value=response()), now=NOW)
        self.assertEqual(len(rows), 2)
        self.assertIn('早于源返回范围', note)

    def test_http_errors_never_echo_key_or_contact(self):
        with patch('market_data.urlopen', side_effect=HTTPError('https://x?a=HIDDEN', 429, '', {}, None)):
            with self.assertRaisesRegex(ValueError, '限流') as err:
                m.av_get({'symbol':'IBM'},'HIDDEN')
            self.assertNotIn('HIDDEN', str(err.exception))
        with patch('disclosures.urlopen', side_effect=HTTPError('https://x?q=HIDDEN', 403, '', {}, None)):
            with self.assertRaisesRegex(ValueError, 'SEC 拒绝') as err:
                d.sec_getter('a@example.com')('https://data.sec.gov/submissions/CIK0000000001.json')
            self.assertNotIn('HIDDEN', str(err.exception))
        with patch('disclosures.subprocess.run', side_effect=subprocess.TimeoutExpired('dummy', 35)):
            with self.assertRaisesRegex(ValueError, '35 秒'):
                d.cn_records('000001','2025-01-01','2025-01-03')

    def test_sqlite_cache_failure_and_gap_are_independent(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript(s.SCHEMA)
        data = [s.bar('US:IBM','2025-07-01','100','USD'),
                s.bar('US:IBM','2025-07-03','110','USD')]
        self.assertEqual(m.sync_prices(conn,'US:IBM',m.AV_SOURCE,lambda:(data,'ok'),s.write_bars)[:2], (2,2))
        self.assertEqual(m.sync_prices(conn,'US:IBM',m.AV_SOURCE,lambda:(data,'ok'),s.write_bars)[0], 0)
        failure = Mock(side_effect=ValueError('temporary failure'))
        with self.assertRaises(ValueError):
            m.sync_prices(conn,'US:IBM',m.AV_SOURCE,failure,s.write_bars)
        r = m.price_status(conn,'US:IBM',None,'raw',now=NOW,schedule=schedule)
        self.assertEqual((r['expected'],r['latest'],r['missing']), ('2025-07-03','2025-07-03',['2025-07-02']))
        self.assertIn('旧缓存保留',r['last_sync'][1])
        self.assertEqual(m.price_status(conn,'US:AAPL',None,'raw',now=NOW,schedule=schedule)['state'],'无数据')
        unknown = m.price_status(conn,'US:IBM',None,'raw',now=NOW,schedule=lambda *a,**k:(None,'out of range'))
        self.assertIn('未知', unknown['state'])
        s.write_bars(conn, [s.bar('US:IBM','2025-07-05','110','USD')], m.AV_SOURCE, 'raw')
        r = m.price_status(conn,'US:IBM',None,'raw',now=NOW,schedule=schedule)
        self.assertEqual(r['off_calendar'], ['2025-07-05'])
        self.assertEqual(r['state'],'待核对')

    def test_cn_tencent_route_does_not_relabel_eastmoney(self):
        loader = Mock()
        loader.return_value.to_dict.return_value = [{'date':'2025-07-03','close':10}]
        got = s.fetch_ashare('CN:000001','2025-07-01','2025-07-06',loader,provider='tencent')
        self.assertEqual(got,[('CN:000001','2025-07-03','10','CNY')])
        loader.assert_called_once_with(symbol='sz000001', start_date='20250701', end_date='20250706', adjust='')
        self.assertEqual(m.DEFAULT_SOURCE['CN'],'akshare-tx')
        
    def test_explicit_early_close_and_holiday_from_calendar(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest('optional exchange-calendars is not installed')
        # July 4 closed; July 3 early close 13:00 EDT, with 90 min buffer.
        for hour, expected in ((17,'2025-07-02'), (19,'2025-07-03')):
            days, _ = m.expected_sessions('US:IBM','2025-07-03',4,
                           now=datetime(2025,7,3,hour,tzinfo=timezone.utc))
            self.assertEqual(days[-1],expected)
        days, _ = m.expected_sessions('US:IBM','2025-07-06',4,now=NOW)
        self.assertEqual(days[-1],'2025-07-03')
        self.assertNotIn('2025-07-04',days)
        days, _ = m.expected_sessions('CN:600519','2025-10-03',4,
                                      now=datetime(2025,10,4,10,tzinfo=timezone.utc))
        self.assertEqual(days[-1],'2025-09-30')


if __name__ == '__main__':
    unittest.main()
