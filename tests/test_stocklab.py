import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import stocklab as s


class Prices(unittest.TestCase):
    def test_symbol_and_price_validation(self):
        self.assertEqual(s.symbol(' cn:000001 '), 'CN:000001')
        for value in ('CN:1', 'US:A/PL', 'not-a-symbol'):
            with self.assertRaises(ValueError):
                s.symbol(value)
        for value in ('NaN', 'Infinity', '0', '-1', '1e999'):
            with self.assertRaises(ValueError):
                s.price(value)
        self.assertEqual(s.price('10.2500'), '10.25')
        self.assertEqual(s.price('100.00'), '100')

    def test_table_snapshot_point_in_time_basis_source_missing_and_currency(self):
        with tempfile.TemporaryDirectory() as work, closing(s.connect(Path(work) / 'a.sqlite3')) as conn:
            with conn:
                conn.executemany('INSERT INTO watchlist VALUES (?,?)', [('US:DEMO','A'), ('US:EMPTY','B')])
            make = lambda day, close, curr='USD': s.bar('US:DEMO', day, close, curr)
            rows = [make('2025-01-06', '10'), make('2025-01-07', '11'), make('2025-01-08', '150')]
            self.assertEqual(s.write_bars(conn, rows, 'one', 'raw'), 3)
            self.assertEqual(s.write_bars(conn, rows, 'one', 'raw'), 0)
            s.write_bars(conn, [make('2025-01-07', '20')], 'one', 'forward-adjusted')
            s.write_bars(conn, [make('2025-01-07', '50')], 'two', 'raw')
            result = s.snapshot(conn, 'one', 'raw', '2025-01-07')
            self.assertEqual(result[0][2:], ('2025-01-07','11 USD','2025-01-06','+10.00%'))
            self.assertEqual(result[1][2], '无数据')
            self.assertEqual(s.snapshot(conn, 'two', 'raw', '2025-01-07')[0][3:], ('50 USD','—','—'))
            self.assertEqual(s.snapshot(conn, 'one', 'forward-adjusted', '2025-01-07')[0][3], '20 USD')
            self.assertEqual(s.write_bars(conn, [make('2025-01-07', '12', 'HKD')], 'one', 'raw'), 1)
            self.assertEqual(s.snapshot(conn, 'one', 'raw', '2025-01-07')[0][-1], '—')
            with self.assertRaises(ValueError):
                s.write_bars(conn, [rows[0], rows[0]], 'three', 'raw')
            self.assertEqual(s.snapshot(conn, 'three', 'raw', '2025-01-07')[0][2], '无数据')

    def test_invalid_csv_does_not_create_database(self):
        with tempfile.TemporaryDirectory() as work:
            db = Path(work) / 'a.sqlite3'
            p = Path(work) / 'bad.csv'
            p.write_text('symbol,date,close,currency\nUS:DEMO,2025-01-06,1,USD\nUS:DEMO,2025-01-07,NaN,USD\n')
            result = subprocess.run([sys.executable, str(s.ROOT/'stocklab.py'), '--db', str(db),
                                     'import-csv', str(p), '--source', 'custom', '--basis', 'raw'],
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn('第 3 行', result.stderr)
            self.assertFalse(db.exists())

    def test_demo_does_not_touch_selected_database(self):
        with tempfile.TemporaryDirectory() as work:
            db = Path(work) / 'a.sqlite3'
            result = subprocess.run([sys.executable, str(s.ROOT/'stocklab.py'), '--db', str(db), 'demo'],
                                    capture_output=True, text=True, check=True)
            self.assertIn('合成样例', result.stdout)
            self.assertIn('+2.50%', result.stdout)
            self.assertFalse(db.exists())

    def test_ashare_adapter_preserves_leading_zero_and_raw_basis(self):
        frame = Mock()
        frame.to_dict.return_value = [{'日期': '2025-01-07', '收盘': 10.25}]
        loader = Mock(return_value=frame)
        self.assertEqual(s.fetch_ashare('CN:000001', '2025-01-01','2025-01-08',loader),
                         [('CN:000001','2025-01-07','10.25','CNY')])
        loader.assert_called_once_with(symbol='000001', period='daily', start_date='20250101',
                                       end_date='20250108', adjust='', timeout=12)

    def test_bad_ashare_data_and_market_rejected(self):
        frame = Mock()
        frame.to_dict.return_value = [{'日期': '2025-01-09', '收盘': 10}]
        with self.assertRaisesRegex(ValueError, '超出请求'):
            s.fetch_ashare('CN:000001','2025-01-01','2025-01-08',Mock(return_value=frame))
        with self.assertRaisesRegex(ValueError, '只支持'):
            s.fetch_ashare('US:AAPL','2025-01-01','2025-01-08',Mock())
        with self.assertRaisesRegex(ValueError, '未写入'):
            s.fetch_ashare('CN:000001','2025-01-01','2025-01-08',Mock(side_effect=TimeoutError()))


if __name__ == '__main__':
    unittest.main()
