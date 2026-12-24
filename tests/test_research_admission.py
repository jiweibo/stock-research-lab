"""Synthetic fixtures only. Even the formal-path fixtures are NOT market evidence."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import portfolio
import research_admission as gate
import research_data as pit
import single_stock_calibration as calibration
import stocklab
from scripts import collect_mu_history as mu


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db, self.csv, self.ref = (root / name for name in ('db', 'fixture.csv', 'events.csv'))
        self.manifest = root / 'fixture.csv.manifest.json'
        self.outputs = [root / name for name in ('snapshot.json', 'report.json', 'r.md', 'r.html')]
        self.admit_args = ['admit-mu', '--csv', self.csv, '--actions-reference', self.ref]
        self.run_args = ['calibrate', 'MU']
        for flag, path in zip(('--snapshot-output', '--output', '--report', '--html-report'), self.outputs):
            self.run_args.extend([flag, path])
        self.days = calibration._demo_window(1200)[0].days
        self.calendar = patch.object(mu, 'expected_sessions_between', return_value=(self.days, 'fixture'))
        self.calendar.start()
        self.addCleanup(self.calendar.stop)
        self.fixture()

    def fixture(self, indices=(10, 73, 136, 199, 262, 325), *, calendar='fixture'):
        # Event placement is artificial, to exercise the clean suffix path.
        prices = calibration._demo_window(len(self.days))[0].closes
        rows = [dict(symbol=mu.SYMBOL, date=d, close=f'{v:.2f}', currency='USD')
                for d, v in zip(self.days, prices)]
        self.csv.write_text(mu.render_csv(rows))
        actions = [dict(date=self.days[i], dividend='0.1', split_factor='1') for i in indices]
        meta = mu.make_manifest(self.csv, rows, actions, calendar, '2024-01-02T01:00:00+00:00',
                                mu.sha256_file(self.csv))
        self.manifest.write_text(json.dumps(meta))
        self.ref.write_text('date,dividend,split_factor\n' +
                            ''.join(f"{e['date']},0.1,1\n" for e in actions))

    def cli(self, args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = stocklab.main(list(map(str, ['--db', self.db, *args])))
        self.assertEqual(code, expected, err.getvalue() or out.getvalue())
        if expected:
            self.assertFalse(any(path.exists() for path in self.outputs))
        return err.getvalue() if expected else out.getvalue()

    def admit(self):
        receipt = json.loads(self.cli(self.admit_args))
        self.assertEqual(receipt['validation']['status'], 'PASS')
        self.assertFalse(receipt['executable'])
        self.assertEqual(receipt.pop('full_window_raw_price_policy'), 'BLOCKED')
        key = receipt.pop('admission_sha256')
        self.assertEqual(key, pit.fingerprint(receipt))
        return key

    def test_direct_import_and_in_memory_prices_cannot_claim_formal_status(self):
        self.cli(['import-csv', self.csv, '--source', gate.SOURCE, '--basis', 'raw'])
        self.assertIn('admit-mu', self.cli(self.run_args, 2))
        self.assertIn('准入记录', self.cli(self.run_args + ['--admission', '0' * 64], 2))
        for func in (calibration.calibrate_prices, calibration.build_snapshot):
            with self.assertRaisesRegex(ValueError, 'synthetic'):
                func(mu.SYMBOL, [], [], gate.SOURCE)

    def test_blocked_or_invalid_evidence_never_imports(self):
        self.fixture(indices=())
        self.assertIn('BLOCKED', self.cli(self.admit_args, 2))
        self.fixture()
        self.ref.write_text('date,dividend,split_factor\n')
        self.assertIn('mismatch', self.cli(self.admit_args, 1))
        self.ref.unlink()
        self.cli(self.admit_args, 1)
        self.assertFalse(self.db.exists())

    def test_reject_split_and_raw_basis_or_provenance_conflicts(self):
        original = json.loads(self.manifest.read_text())
        for change in [dict(price_field='adjClose'), dict(price_basis='adjusted'),
                       dict(requested_sessions=756), dict(schema_version=True), dict(synthetic=True),
                       dict(retrieved_at_utc='2010-01-05T00:00:00Z'), dict(currency='CNY')]:
            with self.subTest(change=change):
                self.manifest.write_text(json.dumps(dict(original, **change)))
                self.cli(self.admit_args, 1)
        original['actions'][0]['split_factor'] = '2'
        original['split_event_count'] = 1
        self.manifest.write_text(json.dumps(original))
        self.assertIn('split event', self.cli(self.admit_args, 1))
        self.assertFalse(self.db.exists())

    def test_duplicate_manifest_keys(self):
        self.manifest.write_text('{"symbol":"US:MU",' + self.manifest.read_text()[1:])
        self.assertIn('Duplicate', self.cli(self.admit_args, 1))

    def test_rollback_including_bars_on_receipt_failure(self):
        with closing(stocklab.connect(self.db)) as conn:
            conn.execute(gate.SCHEMA)
            conn.execute("CREATE TRIGGER reject BEFORE INSERT ON research_admissions "
                         "BEGIN SELECT RAISE(ABORT, 'forced'); END")
        self.assertIn('forced', self.cli(self.admit_args, 1))
        with closing(sqlite3.connect(self.db)) as conn:
            for table in ('bars', 'research_admissions'):
                self.assertEqual(conn.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)

    def test_hash_pins_all_original_files_even_when_values_unchanged(self):
        key = self.admit()
        self.assertEqual(self.admit(), key)
        for path in (self.csv, self.manifest, self.ref):
            with self.subTest(file=path.name):
                data = path.read_bytes()
                path.write_bytes(data + b'\n')
                self.cli(self.run_args + ['--admission', key], 1)
                path.write_bytes(data)
        self.ref.unlink()
        self.cli(self.run_args + ['--admission', key], 1)

    def test_rewritten_csv_and_matching_manifest_still_rejected(self):
        key = self.admit()
        self.csv.write_text(self.csv.read_text().replace('100.00', '100.50', 1))
        meta = json.loads(self.manifest.read_text())
        meta['csv_sha256'] = mu.sha256_file(self.csv)
        self.manifest.write_text(json.dumps(meta))
        self.assertIn('指纹', self.cli(self.run_args + ['--admission', key], 1))

    def test_full_db_batch_and_receipt_are_rechecked(self):
        key = self.admit()
        with closing(sqlite3.connect(self.db)) as conn:
            for sql in ["UPDATE bars SET close='101' WHERE day=?", "DELETE FROM bars WHERE day=?",
                        "UPDATE bars SET basis='forward-adjusted' WHERE day=?",
                        "UPDATE bars SET currency='EUR' WHERE day=?",
                        "UPDATE research_admissions SET receipt='{}' WHERE ? IS NOT NULL"]:
                with self.subTest(sql=sql):
                    conn.execute(sql, (self.days[0],))
                    conn.commit()
                    self.assertIn('指纹', self.cli(self.run_args + ['--admission', key], 1))
                    if 'admissions' not in sql:
                        self.assertEqual(key, self.admit())

    def test_source_and_windows_are_bound(self):
        key = self.admit()
        args = self.run_args + ['--admission', key]
        self.cli(args + ['--source', 'other'], 1)
        self.cli(args + ['--source', 'synthetic'], 1)
        self.cli(args + ['--lookback-sessions', '755'], 2)
        self.cli(args + ['--lookback-sessions', '1201'], 2)
        self.cli(self.admit_args + ['--source', 'synthetic'], 1)
        self.cli(self.run_args + ['--synthetic', '--source', gate.SOURCE], 1)

    def test_dividends_block_even_on_first_or_last_session_before_evaluation(self):
        for index in (-756, -1):
            self.fixture(indices=(10, 73, 136, 199, 262, index))
            key = self.admit()
            with patch.object(calibration.portfolio_evaluation, 'evaluate') as evaluate:
                self.assertIn('公司行动', self.cli(self.run_args + ['--admission', key], 2))
                evaluate.assert_not_called()

    def test_admitted_clean_suffix_and_snapshot_provenance(self):
        key = self.admit()
        _, schedule = calibration._demo_window(len(self.days))
        ticks, _ = schedule()
        with patch.object(pit, 'sessions', return_value=(ticks[-756:], 'fixture')):
            self.cli(self.run_args + ['--admission', key])
        snapshot = portfolio.open_snapshot(self.outputs[0])
        report = pit.read(self.outputs[1])
        evidence = report['input']['admission']
        self.assertEqual(evidence['admission_sha256'], key)
        self.assertEqual(evidence['window_events'], 0)
        self.assertEqual(evidence['validation']['dividend_events'], 6)
        self.assertEqual(snapshot['spec']['action_source'], key)
        self.assertEqual(snapshot['snapshot_sha256'], report['evaluation']['snapshot_sha256'])
        self.assertEqual(report.pop('report_sha256'), pit.fingerprint(report))
        self.assertFalse(report['input']['synthetic'])
        for path in self.outputs[2:]:
            self.assertIn(key, path.read_text())

    def test_synthetic_is_independent_and_labelled_in_every_output(self):
        self.cli(self.run_args + ['--synthetic', '--lookback-sessions', '543'])
        self.assertFalse(self.db.exists())
        for path in self.outputs:
            self.assertIn('synthetic', path.read_text().lower())
        self.assertIsNone(pit.read(self.outputs[1])['input']['admission']['admission_sha256'])

    def test_raw_policy_rejects_events_at_replay(self):
        window, schedule = calibration._demo_window(40)
        snap = calibration.build_snapshot(mu.SYMBOL, window.days, window.closes, 'synthetic',
                                          schedule=schedule)
        cfg = snap['spec']['books']['US']
        candidate = calibration.evaluation_config(window.days[-1])['candidates'][0]
        inputs = portfolio.load_book(snap, 'US', cfg)
        inputs[1]['mu'][3][window.days[-1]].append(dict(kind='cash_dividend'))
        strategy = {k: candidate[k] for k in ('name', 'params')}
        with self.assertRaisesRegex(ValueError, '公司行动'):
            portfolio.simulate(snap, 'US', dict(cfg, strategy=strategy),
                               registry=calibration.registry(), inputs=inputs)

    def test_snapshot_cannot_hide_an_action_behind_another_source(self):
        window, schedule = calibration._demo_window(40)
        snap = calibration.build_snapshot(mu.SYMBOL, window.days, window.closes, 'synthetic',
                                          schedule=schedule)
        day = window.days[-1]
        snap['dataset']['actions'].append(dict(instrument_id='mu', source='other', id='d1',
            kind='cash_dividend', effective_day=day, pay_day=day, cash_per_share='0.1',
            available_at=pit.time(day + 'T19:00:00Z')))
        snap = portfolio.freeze(snap['dataset'], snap['spec'], schedule=schedule)
        cfg = snap['spec']['books']['US']
        candidate = calibration.evaluation_config(day)['candidates'][0]
        strategy = {k: candidate[k] for k in ('name', 'params')}
        with self.assertRaisesRegex(ValueError, '公司行动'):
            portfolio.simulate(snap, 'US', dict(cfg, strategy=strategy),
                               registry=portfolio.load_registry(['single_stock_calibration']))

    def timed_fixture(self, *, real=False, split=True):
        if real:
            self.calendar.stop()
            days, label = mu.expected_sessions_between('2019-01-02', '2023-12-29')
            self.days = days[-756:]
        else:
            self.days = calibration._demo_window(756)[0].days
            label = 'fixture'
            mock = patch.object(mu, 'expected_sessions_between', return_value=(self.days, label))
            mock.start()
            self.addCleanup(mock.stop)
            schedule = patch.object(pit, 'sessions', calibration._demo_window(756)[1])
            schedule.start()
            self.addCleanup(schedule.stop)
        self.fixture(range(30, 756, 63), calendar=label)
        meta = pit.read(self.manifest)
        if split:
            rows = mu.read_csv(self.csv)
            for row in rows[650:]:
                row['close'] = str(D(row['close']) / 2)
            self.csv.write_text(mu.render_csv(rows))
            meta['csv_sha256'] = mu.sha256_file(self.csv)
            meta['actions'].append(dict(date=self.days[650], dividend='0', split_factor='2'))
            meta['split_event_count'] = 1
            self.manifest.write_text(json.dumps(meta))
        lines = ['date,dividend,split_factor,available_at,pay_day']
        for event in meta['actions']:
            day = event['date']
            pay = self.days[self.days.index(day) + 2] if event['split_factor'] == '1' else ''
            lines.append(f"{day},{event['dividend']},{event['split_factor']},{day}T12:00:00Z,{pay}")
        self.ref.write_text('\n'.join(lines) + '\n')
        self.admit_args.extend(['--corporate-actions', 'total-return'])

    def test_timed_events_ledger_and_calibration(self):
        self.timed_fixture()
        key = self.admit()
        self.cli(self.run_args + ['--admission', key, '--corporate-actions', 'total-return'])
        snap = portfolio.open_snapshot(self.outputs[0])
        report = pit.read(self.outputs[1])
        self.assertEqual(report['input']['admission']['window_events'], 13)
        self.assertEqual(report['input']['signal_basis'], 'pit_total_return_index')
        self.assertEqual(len(snap['dataset']['actions']), 13)
        self.assertTrue(all(a['source'] == key for a in snap['dataset']['actions']))
        book = report['evaluation']['books']['US']
        self.assertEqual(len(book['walk_forward']), 12)
        trend = book['holdout']['results']['trend-review-v1-total-return']['strategy']
        self.assertEqual(trend['name'], 'trend_review_total_return')
        for output in self.outputs[2:]:
            self.assertIn('总收益指数', output.read_text())
            self.assertNotIn('要求窗口内没有拆股和分红', output.read_text())
        cfg = snap['spec']['books']['US']
        inputs = portfolio.load_book(snap, 'US', cfg)
        _, raw, index, _ = inputs[1]['mu']
        self.assertAlmostEqual(index[650] / index[649], 2 * raw[650] / raw[649])
        self.assertAlmostEqual(index[660] / index[659], (raw[660] + D('0.1')) / raw[659])
        hold = dict(cfg, strategy=dict(name='buy_and_hold', params={}))
        sim = portfolio.simulate(snap, 'US', hold, registry=calibration.registry(),
                                 inputs=inputs, start=630)
        marks = {m['day']: m for m in sim['marks']}
        qty = marks[self.days[649]]['shares']['mu']
        self.assertGreater(qty, 0)
        self.assertEqual(marks[self.days[650]]['shares']['mu'], 2 * qty)
        payment = D('0.1') * 2 * qty
        self.assertEqual(marks[self.days[660]]['dividend_receivables'], payment)
        self.assertEqual(marks[self.days[662]]['dividend_receivables'], 0)
        self.assertEqual(marks[self.days[662]]['settled_cash'] - marks[self.days[661]]['settled_cash'],
                         payment)
        self.assertEqual(sum(e['kind'] == 'dividend_payment' for e in sim['ledger']), 2)
        raw_spec = dict(trend, name='trend_review_price_only')
        with self.assertRaisesRegex(ValueError, '公司行动'):
            portfolio.simulate(snap, 'US', dict(cfg, strategy=raw_spec), registry=calibration.registry())
        snap['spec']['action_source'] = 'unverified'
        with self.assertRaisesRegex(ValueError, '来源'):
            portfolio.simulate(snap, 'US', dict(cfg, strategy=trend),
                               registry=calibration.registry(), inputs=inputs)

    def test_holdout_cash_revision_cannot_change_training(self):
        self.timed_fixture(split=False)
        def run():
            key = self.admit()
            self.cli(self.run_args + ['--admission', key, '--corporate-actions', 'total-return'])
            result = pit.read(self.outputs[1])
            for path in self.outputs:
                path.unlink()
            return result

        first = run()
        meta = pit.read(self.manifest)
        event = meta['actions'][-1]
        event['dividend'] = '0.25'
        self.manifest.write_text(json.dumps(meta))
        day = event['date']
        self.ref.write_text(self.ref.read_text().replace(f'{day},0.1,', f'{day},0.25,'))
        second = run()
        self.assertNotEqual(first['snapshot_sha256'], second['snapshot_sha256'])
        a, b = (r['evaluation']['books']['US'] for r in (first, second))
        self.assertEqual(a['walk_forward'], b['walk_forward'])
        for name, old in a['holdout']['results'].items():
            new = b['holdout']['results'][name]
            self.assertEqual(old['strategy'], new['strategy'])
            self.assertEqual(old.get('training_trials'), new.get('training_trials'))
        self.assertNotEqual(a['holdout']['results']['buy-and-hold']['metrics']['final_nav'],
                            b['holdout']['results']['buy-and-hold']['metrics']['final_nav'])

    def test_mode_binding_and_timing_tamper(self):
        self.timed_fixture(split=False)
        key = self.admit()
        self.assertIn('口径', self.cli(self.run_args + ['--admission', key], 2))
        self.ref.write_text(self.ref.read_text().replace('T12:', 'T13:', 1))
        self.assertIn('指纹', self.cli(self.run_args + ['--admission', key,
                                                    '--corporate-actions', 'total-return'], 1))
        self.cli(self.run_args + ['--synthetic', '--corporate-actions', 'total-return'], 1)

    def test_timing_missing_invalid_or_late_is_rejected_before_writes(self):
        self.timed_fixture()
        original = self.ref.read_text()
        for bad in [original.replace('T12:', 'T21:', 1),
                    original.replace(self.days[32], '', 1),
                    original.replace(self.days[32], self.days[29], 1),
                    original.replace('0.1,1,', '0.2,1,', 1),
                    original.replace('0,2,', '0,3,', 1),
                    original.replace('available_at,pay_day', 'pay_day,available_at'),
                    original.rstrip() + self.days[651]]:
            with self.subTest(case=bad[-50:]):
                self.ref.write_text(bad)
                self.cli(self.admit_args, 1)
                self.assertFalse(self.db.exists())

    def test_split_cannot_mask_unexplained_jump(self):
        self.timed_fixture()
        meta = pit.read(self.manifest)
        meta['actions'][-1]['split_factor'] = '3'
        self.manifest.write_text(json.dumps(meta))
        self.ref.write_text(self.ref.read_text().replace('0,2,', '0,3,'))
        self.assertIn('35%', self.cli(self.admit_args, 1))
        self.assertFalse(self.db.exists())

    def test_dividends_only_756_real_calendar(self):
        try:
            import exchange_calendars  # noqa: F401
        except ImportError:
            self.skipTest('exchange-calendars unavailable')
        self.timed_fixture(real=True, split=False)
        key = self.admit()
        self.cli(self.run_args + ['--admission', key, '--corporate-actions', 'total-return'])
        result = pit.read(self.outputs[1])
        self.assertEqual(result['input']['admission']['window_events'], 12)
        self.assertEqual(result['evaluation']['books']['US']['holdout']['evaluation']['sessions'], 126)
        self.assertEqual(result.pop('report_sha256'), pit.fingerprint(result))

    def test_real_calendar_with_fictional_prices(self):
        try:
            import exchange_calendars  # noqa: F401
        except ImportError:
            self.skipTest('exchange-calendars unavailable')
        self.calendar.stop()
        days, label = mu.expected_sessions_between('2018-01-01', '2023-12-29')
        self.days = days[-756:]
        self.fixture(indices=range(30, 756, 63), calendar=label)
        key = self.admit()
        self.assertIn('公司行动', self.cli(self.run_args + ['--admission', key], 2))
