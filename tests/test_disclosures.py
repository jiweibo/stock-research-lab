import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import disclosures as d
import stocklab as s

START, END = '2025-01-01','2025-01-31'


def filing_data():
    return {'cik': '320193', 'name': 'APPLE INC.', 'tickers': ['AAPL'], 'filings': {
        'recent': {'filingDate': ['2025-01-30', '2025-01-30', '2024-12-30'],
                   'accessionNumber': ['0000320193-25-000001', '0000320193-25-000002',
                                       '0000320193-24-000003'],
                   'acceptanceDateTime': ['2025-01-30T21:30:00.000Z', '', '2024-12-30T20:00:00Z'],
                   'form': ['10-Q/A', '4', '8-K'],
                   'primaryDocument': ['form.htm', '../bad.htm', 'news.htm']},
        'files': [{'name':'archive.json'}]}}


class Disclosures(unittest.TestCase):
    def test_cn_shapes_dates_links_and_ticker(self):
        loader = Mock()
        cn = 'https://static.cninfo.com.cn/finalpage/2025-01-15/123456.PDF'
        loader.return_value.to_dict.return_value = [
            {'代码':'000001', '公告时间':'2025-01-15 16:00:00', '公告标题':'2024 年年度报告',
             '公告链接':cn, 'announcementId':'123456'},
            {'secCode':'000001', 'announcementTime':'2025-01-16', 'announcementTitle':'更新公告',
             'announcementId':'123457', 'orgId':'abc'},
            {'代码':'000002', '公告时间':'2025-01-15', '公告标题':'另一家公司'}]
        rows, note = d.cn_records('000001', START, END, loader)
        loader.assert_called_once_with(symbol='000001', market='沪深京', start_date='20250101', end_date='20250131')
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0].url, rows[0].published_at), (cn, '2025-01-15T16:00:00+08:00'))
        self.assertIn('定期报告', rows[0].kind)
        self.assertIsNone(rows[1].published_at)
        self.assertIn('announcementId=123457', rows[1].url)

    def test_cn_host_allowlist_and_millisecond_conversion(self):
        self.assertEqual(d._cn_url('https://cninfo.com.cn.example.net/a'), '')
        self.assertEqual(d._cn_url('https://www.cninfo.com.cn@evil.invalid/a'), '')
        self.assertEqual(d._cn_url('https://www.cninfo.com.cn/a\\b'), '')
        self.assertEqual(d.cn_time(1736942400000), ('2025-01-15', '2025-01-15T20:00:00+08:00'))

    def test_sec_ticker_mapping_filter_and_url(self):
        get = Mock(side_effect=[{'0': {'ticker':'AAPL','cik_str':320193}}, filing_data()])
        rows, note = d.sec_records('AAPL', START, END, get=get)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, '10-Q/A')
        self.assertEqual(rows[0].published_at, '2025-01-30T21:30:00+00:00')
        self.assertEqual(rows[0].url,
                         'https://www.sec.gov/Archives/edgar/data/320193/000032019325000001/form.htm')
        self.assertIn('未下载归档分片', note)
        self.assertEqual(get.call_args_list[0].args, (d.SEC_TICKERS,))
        self.assertEqual(get.call_args_list[1].args, ('https://data.sec.gov/submissions/CIK0000320193.json',))

    def test_sec_cik_and_missing_timestamp(self):
        get = Mock(return_value=filing_data())
        rows, _ = d.sec_records('AAPL', START, END, cik='320193', get=get, all_forms=True)
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[1].published_at)
        self.assertTrue(rows[1].url.endswith('0000320193-25-000002-index.htm'))
        get.assert_called_once()
        with self.assertRaisesRegex(ValueError, '不匹配'):
            d.sec_records('MSFT', START, END, cik='320193', get=get)
        with self.assertRaisesRegex(ValueError, '联系邮箱'):
            d.sec_getter('')

    def test_bad_schema_and_wrong_response_cik(self):
        data = filing_data()
        data['filings']['recent']['form'].pop()
        with self.assertRaisesRegex(ValueError, '列长度'):
            d.sec_records('AAPL', START, END, cik=320193, get=Mock(return_value=data))
        data['cik'] = '2'
        with self.assertRaisesRegex(ValueError, 'CIK 与请求不一致'):
            d.sec_records('AAPL', START, END, cik=320193, get=Mock(return_value=data))

    def test_end_to_end_repeat_failure_and_no_broker(self):
        with tempfile.TemporaryDirectory() as work:
            db = str(Path(work)/'research.sqlite3')
            args = ['--db', db]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(s.main(args + ['add','US:AAPL','Apple']), 0)
                self.assertEqual(s.main(args + ['add','CN:000001']), 0)
            sec = d.sec_records('AAPL', START, END, cik='320193', get=Mock(return_value=filing_data()))
            cn = ([d.Record('123','2025-01-16',None,'公告','样例',
                            'https://www.cninfo.com.cn/new/disclosure/detail?announcementId=123')], 'mock')
            tail = ['--start', START, '--end', END]
            with patch('disclosures.sec_records', return_value=sec), patch('disclosures.cn_records', return_value=cn):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(s.main(args + ['sync-disclosures','US:AAPL'] + tail), 0)
                    self.assertEqual(s.main(args + ['sync-disclosures','US:AAPL'] + tail), 0)
                    self.assertEqual(s.main(args + ['sync-disclosures','CN:000001'] + tail), 0)
            with patch.dict(os.environ, {'STOCKLAB_SEC_CONTACT':''}), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(s.main(args + ['sync-disclosures','US:AAPL'] + tail), 1)
            out = io.StringIO()
            with patch('disclosures.urlopen', side_effect=AssertionError('offline')), contextlib.redirect_stdout(out):
                self.assertEqual(s.main(args + ['disclosures']), 0)
            output = out.getvalue()
            self.assertIn('旧缓存保留', output)
            self.assertEqual(output.count('form.htm'), 1)
            self.assertIn('仅日期', output)
            self.assertIn('样例', output)

    def test_current_date_range_bounded(self):
        self.assertEqual(d.current_range(START, END), (START, END))
        for pair in ((END, START), ('2025-01-01', '2025-05-01'), ('2025-01-01','2099-01-01')):
            with self.assertRaises(ValueError):
                d.current_range(*pair)


if __name__ == '__main__':
    unittest.main()
