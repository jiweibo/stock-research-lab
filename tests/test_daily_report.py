import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import daily_report as r
import disclosures as d
import stocklab as s

CLOCK = datetime(2026, 10, 21, 23, tzinfo=timezone.utc)
SOURCES = {'CN': 'akshare-tx', 'US': 'alpha-vantage'}
SES = {'CN': ('2026-10-20', '2026-10-21'), 'US': ('2026-10-20', '2026-10-21')}
ARGS = SOURCES, 'raw', Decimal('2'), 7


def sessions(ticker, *_args, **_kwargs):
    return list(SES[ticker[:2]]), '合成日历'


class ReportTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.db = self.root / 'copied DB #2.sqlite3'
        self.conn = s.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.executescript(d.SCHEMA)
        with self.conn:
            self.conn.executemany('INSERT INTO watchlist VALUES (?,?)', [
                ('CN:600519', '<b>样例</b>'), ('US:IBM', 'IBM'), ('US:NVDA', 'NVDA'),
                ('US:OLD', 'Stale'), ('US:GAP', 'Gap'), ('US:EMPTY', '未同步'),
                ('AU:OTHER', '非目标市场')])

    def bars(self, ticker, *pairs, source=None, basis='raw', currency=None):
        market = ticker[:2]
        c = currency or {'CN': 'CNY', 'US': 'USD'}[market]
        s.write_bars(self.conn, [s.bar(ticker, day, close, c) for day, close in pairs],
                     source or SOURCES[market], basis)

    def filing(self, doc, title, day='2026-10-22', when='2026-10-21T22:15:58Z', url=None):
        with self.conn:
            self.conn.execute('INSERT OR REPLACE INTO disclosures VALUES (?,?,?,?,?,?,?,?,?)', (
                'US:IBM', 'SEC EDGAR', doc, day, when, '8-K', title,
                url or 'https://www.sec.gov/Archives/edgar/data/51143/000005114326000095/0000051143-26-000095-index.htm',
                CLOCK.isoformat()))

    def render(self, now=CLOCK, calendar=sessions):
        return r.build(self.conn, *ARGS, now=now, schedule=calendar)[0]

    def test_price_uses_exact_sessions_and_same_source_and_basis(self):
        self.bars('CN:600519', ('2026-10-20', '100'), ('2026-10-21', '104'))
        self.bars('US:IBM', ('2026-10-20', '100'), ('2026-10-21', '103'), ('2026-10-22', '999'))
        self.bars('US:NVDA', ('2026-10-20', '1000'), ('2026-10-21', '100'))
        self.bars('US:OLD', ('2026-10-19', '10'), ('2026-10-20', '20'))
        self.bars('US:OLD', ('2026-10-21', '103'), source='custom')
        self.bars('US:GAP', ('2026-10-19', '10'), ('2026-10-21', '20'))
        self.bars('US:GAP', ('2026-10-20', '12'), basis='forward-adjusted')
        result = self.render()
        self.assertIn('+4.00%', result)
        self.assertIn('+3.00%', result)
        self.assertIn('最近交易日日线未到', result)
        self.assertIn('缺少前一交易日日线', result)
        self.assertIn('未复权变动 -90.00%', result)
        self.assertNotIn('US:NVDA', result.split('## 美股')[1].split('### 行情与数据缺口')[0])
        self.assertNotIn('2026-10-22：', result)
        self.assertNotIn('<b>', result)
        self.assertNotIn('非目标市场', result)

    def test_currency_conflict_and_unknown_calendar(self):
        self.bars('US:IBM', ('2026-10-20', '100'))
        self.bars('US:IBM', ('2026-10-21', '104'), currency='CAD')
        self.assertIn('币种不一致', self.render())
        unknown = self.render(calendar=lambda *a, **kw: (None, '缺少日历'))
        self.assertIn('应到 未知', unknown)
        self.assertIn('没有可纳入异动榜', unknown)

    def test_disclosures_acceptance_original_link_and_safe_markdown(self):
        self.filing('acc', 'SEC [样例]', when='2026-10-21T18:15:58-04:00')
        self.filing('badlink', '外链样例', url='https://www.sec.gov.evil.test/x')
        self.filing('future', '尚未接收样例', when='2026-10-22T01:00:00Z')
        self.filing('dateonly', '仅日期的次日样例', when=None)
        result = self.render()
        self.assertIn('官方日期 2026-10-22；SEC 接收 2026-10-21T22:15:58Z', result)
        self.assertIn('SEC \\[样例\\]', result)
        self.assertIn('0000051143-26-000095-index.htm', result)
        self.assertIn('原文链接不可用', result)
        self.assertNotIn('evil.test', result)
        self.assertNotIn('尚未接收样例', result)
        self.assertNotIn('仅日期的次日样例', result)
        self.assertIn('从未同步', result)

    def test_checkpoint_repeats_no_docs_but_does_not_drop_late_arrivals(self):
        self.filing('new', '第一次见到')
        self.filing('old', '窗口以前的缓存', day='2026-10-01', when=None)
        self.filing('future', '延后一时揭露', when='2026-10-22T01:00:00Z')
        out = self.root / 'one.md'
        with patch('daily_report.datetime', wraps=datetime) as fake:
            fake.now.return_value = CLOCK
            r.save(self.conn, out, *ARGS)
        self.assertIn('第一次见到', out.read_text())
        self.assertNotIn('窗口以前的缓存', out.read_text())
        self.filing('new', '同一 ID 的标题修正')
        self.filing('late', '后补旧公告', day='2026-10-01', when=None)
        now = datetime(2026, 10, 22, 2, tzinfo=timezone.utc)
        first_preview = self.render(now)
        self.assertEqual(first_preview, self.render(now))
        self.assertIn('后补旧公告', first_preview)
        self.assertIn('本次首次见到的旧披露', first_preview)
        self.assertIn('延后一时揭露', first_preview)
        self.assertNotIn('同一 ID 的标题修正', first_preview)
        self.assertNotIn('窗口以前的缓存', first_preview)

    def test_differentiate_stale_failed_and_partial_sync(self):
        self.conn.executescript(r.SCHEMA)
        with self.conn:
            self.conn.execute('INSERT INTO report_watch VALUES (?,?)', ('US:IBM', '2026-10-21T22:30:00Z'))
            d._upsert_run(self.conn, 'US:IBM', 'SEC EDGAR', '2026-10-21T22:00:00Z',
                          '2026-10-20', '2026-10-20', '成功', 0, 'recent 批次')
            d._upsert_run(self.conn, 'CN:600519', 'CNINFO', '2026-10-21T22:00:00Z',
                          '2026-10-20', '2026-10-20', '失败', None, 'old')
        result = self.render()
        self.assertIn('上次日报后未重新同步', result)
        self.assertIn('查询窗口未确认覆盖本期', result)
        self.assertIn('旧缓存保留，覆盖未确认', result)
        self.assertIn('不代表市场没有披露', result)

    def test_save_collision_rolls_back_progress_and_removes_temp_file(self):
        self.filing('acc', '未消耗的公告')
        out = self.root / 'output.md'
        with patch('daily_report.os.link', side_effect=FileExistsError('collision')):
            with self.assertRaises(FileExistsError):
                r.save(self.conn, out, *ARGS)
        self.assertFalse(out.exists())
        self.assertEqual(list(self.root.glob('.stocklab-*')), [])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM report_seen').fetchone()[0], 0)
        out.write_text('保留原样')
        with self.assertRaises(FileExistsError):
            r.save(self.conn, out, *ARGS)
        self.assertEqual(out.read_text(), '保留原样')

    def test_cli_preview_output_dedupe_and_invalid_threshold(self):
        def run(*args):
            return subprocess.run([sys.executable, str(s.ROOT / 'stocklab.py'), '--db',
                                   str(self.db), 'daily-report', *args],
                                  check=False, text=True, capture_output=True)
        self.filing('acc', '端到端样例', day=datetime.now(timezone.utc).date().isoformat())
        # This fixture uses a known completed timestamp, so any local day offset is harmless.
        preview = run()
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn('端到端样例', preview.stdout)
        self.assertIsNone(self.conn.execute(
            "SELECT name FROM sqlite_master WHERE name='report_seen'").fetchone())
        output = self.root / 'reports' / 'one.md'
        saved = run('--output', str(output))
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertIn('端到端样例', output.read_text())
        self.assertNotIn('端到端样例', run().stdout)
        self.assertNotEqual(run('--output', str(output)).returncode, 0)
        self.assertEqual(run('--threshold', 'NaN').returncode, 1)
