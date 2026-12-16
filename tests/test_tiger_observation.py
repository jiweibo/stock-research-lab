"""Offline Paper file, command, privacy and exchange-close boundary tests."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import market_data
import stock_analysis
import stocklab
import tiger_observation as obs
import tiger_reader as reader

NOW = datetime(2025, 5, 23, 23, tzinfo=timezone.utc)
PRICE = Decimal('92.75')
DAY = '2025-05-23'
DEMO = 'US:DEMO'


def check_demo(snapshot):
    return obs.check_close(snapshot, DEMO, DAY, PRICE, None, synthetic=True)


class ObservationTests(unittest.TestCase):
    def test_no_inference_for_missing_position_or_drift(self):
        for section, field, value, issue in [
                (None, 'position', None, 'POSITION_NOT_OBSERVED'),
                ('before', 'cash_balance', '9072.51', 'ASSETS_CHANGED'),
                ('after', 'cash_available_for_trade', None, 'BALANCE_MISSING'),
                ('after', 'net_liquidation', '100', 'EXCEEDS_NAV'),
                ('position', 'unrealized_pnl', None, 'POSITION_FIELDS_MISSING'),
                ('position', 'market_value', '927.52', 'VALUE_MISMATCH'),
                ('position', 'shares', '0', 'INVALID_LONG_POSITION'),
                ('position', 'delayed', True, 'DELAYED_QUOTE'),
                ('position', 'delayed', None, 'UNKNOWN_QUOTE_STATUS')]:
            with self.subTest(issue=issue):
                raw = obs._demo()
                (raw[section] if section else raw)[field] = value
                snapshot = obs.report(raw, DEMO, True)
                self.assertEqual(snapshot['status'], 'INCOMPLETE')
                self.assertIn(issue, snapshot['issues'])
                with self.assertRaises(ValueError):
                    check_demo(snapshot)

    def test_recalculate_status_scope_hash_and_types(self):
        for key, value in [('status', 'MATCHED'), ('account_type', 'LIVE'), ('synthetic', False),
                           ('asset_quote_type', 'ETH'), ('currency', 'HKD'), ('segment', 'C'),
                           ('executable', 0), ('atomic', True), ('symbol', 'US:MU'),
                           ('account', 'extra'), ('sha256', '0' * 64)]:
            with self.subTest(field=key), self.assertRaises(ValueError):
                snapshot = obs.report(obs._demo(), DEMO, True)
                snapshot[key] = value
                check_demo(snapshot)
        changed = obs.report(obs._demo(), DEMO, True)
        changed['observation']['position']['average_cost'] = '80'
        with self.assertRaises(ValueError):
            check_demo(changed)

    def test_reject_invalid_order_or_stale_assets(self):
        for key, value in [('started_ms', True), ('first_received_ms', 1748037599999),
                           ('ended_ms', 1748037630001), ('started_ms', 1748034000000)]:
            raw = obs._demo()
            raw[key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                check_demo(obs.report(raw, DEMO, True))
        for timestamp in [1748030399999, 1748037600101]:
            raw = obs._demo()
            raw['before']['updated_ms'] = timestamp
            with self.assertRaises(ValueError):
                check_demo(obs.report(raw, DEMO, True))

    def test_no_calendar_and_mismatched_prices_fail_closed(self):
        snapshot = obs.report(obs._demo(), 'US:MU')
        with patch('market_data.session_calendar', return_value=(None, 'missing')):
            with self.assertRaisesRegex(ValueError, '日历'):
                obs.check_close(snapshot, 'US:MU', DAY, PRICE, NOW)
        with self.assertRaisesRegex(ValueError, '收盘价'):
            obs.check_close(obs.report(obs._demo(), DEMO, True), DEMO, DAY, PRICE + 1, None,
                            synthetic=True)

    @unittest.skipUnless(importlib.util.find_spec('exchange_calendars'), 'optional calendars')
    def test_short_session_holiday_and_reopening(self):
        self.assertEqual(obs._session('US:MU', DAY, False), obs._session(DEMO, DAY, True))
        close, next_open = obs._session('US:MU', '2025-11-28', False)
        self.assertEqual(datetime.fromtimestamp(close / 1000, timezone.utc).hour, 18)
        for lag, offset, valid in [(5400, 1, True), (5399, 1, False), (5400, 0, False)]:
            raw = obs._demo()
            for key in obs.TIMES:
                raw[key] = close + lag * 1000
            for label in ('before', 'after'):
                raw[label]['updated_ms'] = close
            snapshot = obs.report(raw, 'US:MU')
            now = datetime.fromtimestamp(next_open / 1000 - offset, timezone.utc)
            args = snapshot, 'US:MU', '2025-11-28', PRICE, now
            if valid:
                self.assertEqual(obs.check_close(*args), ('927.50', '10000'))
            else:
                with self.assertRaises(ValueError):
                    obs.check_close(*args)
        with self.assertRaisesRegex(ValueError, '未来'):
            obs.check_close(obs.report(obs._demo(), 'US:MU'), 'US:MU', DAY, PRICE, NOW.replace(hour=21))


class CommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'capture.tiger-paper.json'
        self.collect = ['paper-collect', 'tiger', '--output', str(self.path)]
        self.review = ['paper-observe', 'tiger', str(self.path)]
        self.read = ['analyze', '--demo', '--tiger-paper', str(self.path), '--json']

    def cli(self, *args, rc=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = stocklab.main(list(args))
        self.assertEqual(result, rc, out.getvalue()[:200])
        return out.getvalue()

    def test_demo_review_and_weight_without_sdk_or_database(self):
        with patch('subprocess.run', side_effect=AssertionError('unexpected worker')):
            self.assertIn('OBSERVED', self.cli(*self.collect, '--demo'))
            if os.name == 'posix':
                self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('927.50', self.cli(*self.review))
            details = self.cli(*self.review, '--show-amounts')
            for amount in ('927.50 USD', '10 股', '90 USD', '27.50 USD', '9000 USD'):
                self.assertIn(amount, details)
            data = self.cli(*self.read)
            result = json.loads(data)
            self.assertFalse(result['executable'])
            self.assertEqual(result['decision']['current_weight_pct'], 9.275)
            self.assertEqual(result['position_source'], 'tiger_paper_observation')
            for field in ('927.50', 'net_liquidation', 'average_cost', 'unrealized_pnl', 'cash_balance'):
                self.assertNotIn(field, data)
            previous = self.path.read_bytes()
            self.cli(*self.collect, 'MU', '--confirm-paper-read-only', rc=1)
            self.assertEqual(previous, self.path.read_bytes())
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_explicit_mode_and_scope_required(self):
        with patch('subprocess.run') as run:
            for flags in [[], ['--confirm'], ['--demo', '--confirm-paper-read-only']]:
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    stocklab.main([*self.collect, 'MU', *flags])
            self.cli(*self.collect, 'MU', '--demo', rc=1)
            self.cli(*self.collect, 'CN:600519', '--confirm-paper-read-only', rc=1)
            with patch.dict(os.environ, {}, clear=True):
                self.cli(*self.collect, 'MU', '--confirm-paper-read-only', rc=1)
            run.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_isolated_worker_rejects_empty_config_dir_without_sdk(self):
        # Run the actual child process. An empty temporary directory cannot pass preflight.
        env = {reader.ACCOUNT_ENV: '9' * 17, reader.PROPS_ENV: str(self.path.parent)}
        with patch.dict(os.environ, env):
            out = self.cli(*self.collect, 'MU', '--confirm-paper-read-only', rc=1)
        self.assertIn(obs.ERRORS['PRIVATE_CONFIG_REQUIRED'], out)
        self.assertNotIn(env[reader.ACCOUNT_ENV], out)
        self.assertNotIn(str(self.path.parent), out)
        self.assertFalse(self.path.exists())

    def test_child_isolation_and_errors_never_escape(self):
        secret = 'PRIVATE_TEST_ONLY'
        env = {reader.ACCOUNT_ENV: '9' * 17, reader.PROPS_ENV: str(self.path.parent),
               'TIGEROPEN_ACCOUNT': secret, 'STOCKLAB_AV_KEY': secret, 'HTTPS_PROXY': secret}
        with patch.dict(os.environ, env, clear=True), patch('subprocess.run') as run:
            run.side_effect = [subprocess.TimeoutExpired(secret, 30), SimpleNamespace(stdout=secret),
                               SimpleNamespace(stdout=json.dumps({'error': secret}))]
            for _ in range(3):
                out = self.cli(*self.collect, 'MU', '--confirm-paper-read-only', rc=1)
                self.assertNotIn(secret, out)
                self.assertFalse(self.path.exists())
            args, kwargs = run.call_args
            self.assertIn('-I', args[0])
            self.assertNotIn(env[reader.ACCOUNT_ENV], args[0])
            self.assertEqual(kwargs['input'], 'MU')
            self.assertEqual(set(kwargs['env']), {reader.ACCOUNT_ENV, reader.PROPS_ENV})

    def test_incomplete_collection_is_auditable_and_blocked(self):
        raw = obs._demo()
        raw['position'] = None
        with patch('tiger_observation._worker', return_value=raw):
            self.cli(*self.collect, 'MU', '--confirm-paper-read-only', rc=2)
        self.assertIn('POSITION_NOT_OBSERVED', self.cli(*self.review, rc=2))
        with self.assertRaisesRegex(ValueError, '不完整'):
            obs.check_close(json.loads(self.path.read_text()), 'US:MU', DAY, PRICE, NOW)
        self.cli(*self.read, rc=1)

    def test_malformed_or_duplicate_fields_rejected(self):
        for payload in ['[]', '{"schema_version":2,"schema_version":1}', '{"schema_version":2}',
                        ' ' * 8193, '{"symbol":"US:MU","observation":{"secret":"PRIVATE_TEST_ONLY"}}']:
            self.path.write_text(payload)
            self.assertNotIn('PRIVATE_TEST_ONLY', self.cli(*self.review, '--show-amounts', rc=1))
            self.cli(*self.read, rc=1)

    @unittest.skipUnless(importlib.util.find_spec('exchange_calendars'), 'optional calendars')
    def test_local_mu_database_to_research_never_reaches_provider(self):
        db = self.path.parent / 'test.db'
        days, _ = market_data.expected_sessions('US:MU', None, 40, now=NOW)
        with contextlib.closing(stocklab.connect(db)) as conn:
            rows = [('US:MU', day, str(PRICE), 'USD') for day in days]
            for source in ['fixture', 'synthetic']:
                stocklab.write_bars(conn, rows, source, 'raw')
        self.path.write_text(json.dumps(obs.report(obs._demo(), 'US:MU')))
        with patch('market_data.av_get', side_effect=AssertionError), patch('tiger_observation._worker') as worker:
            args = dict(now=NOW, tiger_paper=self.path)
            result = stock_analysis.analyze(db, 'MU', source='fixture', **args)
            self.assertEqual(result['decision']['current_weight_pct'], 9.275)
            self.assertFalse(result['executable'])
            for other in [dict(source='synthetic'), dict(mode='online'), dict(current_weight_pct=0)]:
                with self.assertRaises(ValueError):
                    stock_analysis.analyze(db, 'MU', **args, **other)
            worker.assert_not_called()
