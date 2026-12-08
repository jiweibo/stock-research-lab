import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from math import prod, sqrt
from pathlib import Path

import portfolio
import portfolio_evaluation as evaluation
import research_data as pit
from strategies import Signal, Strategy, StrategyRegistry
from test_portfolio import JUL, ROOT, fixture, old_price, schedule


def configuration(holdout_start, *candidates, train=2, test=2, objective='total_return'):
    return dict(schema_version=1, candidates=list(candidates),
                validation=dict(train_sessions=train, test_sessions=test,
                                holdout_start=holdout_start, objective=objective))


class Exposure(Strategy):
    def __init__(self, params):
        pit.fields(params, ('exposure', 'history_length'))
        self.exposure = Decimal(params['exposure'])
        self.history_length = params['history_length']

    def generate(self, context):
        return {ident: Signal(self.exposure if len(values) >= self.history_length else None, 'fixture')
                for ident, values in context.history.items()}


def longer_fixture():
    data, plan = fixture()
    start = date.fromisoformat(plan['start'])
    weekdays = [start + timedelta(days=i) for i in range(26) if (start + timedelta(days=i)).weekday() < 5]
    days = dict(CN=[day.strftime('%m-%d') for day in weekdays],
                US=[day.strftime('%m-%d') for day in weekdays if day.day != 3])
    times = dict(CN='T07:15:00Z', US='T20:15:00Z')
    prices = (10, 10, 11, 12, 12, 12, 10, 9, 10, 8, 9, 10, 11, 12, 12, 11, 10, 11, 12, 11)
    plan['end'] = weekdays[-1].isoformat()
    data['prices'] = []
    for market, book in plan['books'].items():
        ident = f'{market.lower()}-demo-a'
        book.update(weights={ident: '1'}, settlement_days=None, rebalance_every=250)
        for day, close in zip(days[market], prices):
            stamp = '2026-' + day
            data['prices'].append(dict(instrument_id=ident, source='synthetic', day=stamp,
                                       close=str(close), available_at=stamp + times[market]))
    return data, plan, days


class EvaluationTests(unittest.TestCase):
    def test_grid_only_uses_training_and_keeps_final_holdout_separate(self):
        data, plan, days = longer_fixture()
        registry = StrategyRegistry()
        registry.register('exposure', Exposure)
        config = configuration('2026-07-17', dict(id='sized', name='exposure', params={},
                               grid=dict(exposure=['1', '0'], history_length=[2, 1])), train=4, test=3)
        config['markets'] = ['CN']

        def run(raw):
            snap = portfolio.freeze(raw, plan, schedule(days))
            return evaluation.evaluate(snap, config, registry=registry)['books']['CN']

        original = run(data)
        folds = original['walk_forward']
        self.assertEqual(len(folds), 3)
        self.assertEqual(original['warmup_sessions'], 1)
        self.assertEqual([f['evaluation']['start'] for f in folds],
                         ['2026-07-06', '2026-07-09', '2026-07-14'])
        self.assertTrue(all(f['training']['end'] < f['evaluation']['start'] for f in folds))
        self.assertEqual(original['holdout']['training']['end'], '2026-07-16')
        first = folds[0]['results']['sized']
        self.assertEqual(len(first['training_trials']), 4)
        self.assertEqual(first['strategy']['params'], {'exposure': '1', 'history_length': 1})
        self.assertLess(Decimal(first['metrics']['total_return']), 0)
        self.assertEqual(folds[1]['results']['sized']['strategy']['params']['exposure'], '0')
        fold_returns = [float(f['results']['sized']['metrics']['total_return']) for f in folds]
        self.assertAlmostEqual(float(original['walk_forward_summary']['sized']['compounded_return']),
                               prod(1 + result for result in fold_returns) - 1)

        changed_fold = deepcopy(data)
        for day, close in [('2026-07-07', '13'), ('2026-07-08', '14')]:
            old_price(changed_fold, 'cn-demo-a', day)['close'] = close
        changed_first = run(changed_fold)['walk_forward'][0]['results']['sized']
        self.assertEqual(changed_first['training_trials'], first['training_trials'])
        self.assertEqual(changed_first['strategy'], first['strategy'])
        self.assertGreater(Decimal(changed_first['metrics']['total_return']), 0)

        changed_holdout = deepcopy(data)
        for i, day in enumerate(days['CN'][14:]):
            old_price(changed_holdout, 'cn-demo-a', '2026-' + day)['close'] = str(13 + i)
        revised = run(changed_holdout)
        self.assertEqual(revised['walk_forward'], folds)
        self.assertEqual(revised['walk_forward_summary'], original['walk_forward_summary'])
        old_final = original['holdout']['results']['sized']
        new_final = revised['holdout']['results']['sized']
        self.assertEqual(new_final['training_trials'], old_final['training_trials'])
        self.assertEqual(new_final['strategy'], old_final['strategy'])
        self.assertNotEqual(new_final['nav'], old_final['nav'])

    def test_sharpe_selection_ignores_undefined_trials(self):
        data, plan, days = longer_fixture()
        snap = portfolio.freeze(data, plan, schedule(days))
        registry = StrategyRegistry()
        registry.register('exposure', Exposure)
        candidate = dict(id='sized', name='exposure', params={'history_length': 1},
                         grid={'exposure': ['0', '1']})
        config = configuration('2026-07-17', candidate, train=4, test=3, objective='sharpe')
        config['markets'] = ['CN']
        result = evaluation.evaluate(snap, config, registry=registry)
        first = result['books']['CN']['walk_forward'][0]['results']['sized']
        self.assertIsNone(first['training_trials'][0]['score'])
        self.assertIsNotNone(first['training_trials'][1]['score'])
        self.assertEqual(first['strategy']['params']['exposure'], '1')
        candidate['grid']['exposure'] = ['0', '0.001']
        with self.assertRaisesRegex(ValueError, 'sharpe 全部未定义'):
            evaluation.evaluate(snap, config, registry=registry)

    def test_windows_use_warm_history_and_reset_cash_orders_and_rebalance_clock(self):
        data, plan = fixture()
        book = plan['books']['US']
        book.update(weights={'us-demo-a': '1'}, rebalance_every=2)
        del book['sma_lookback']
        book['strategy'] = dict(name='momentum', params={'lookback': 1})
        snap = portfolio.freeze(data, plan, schedule(JUL))
        cfg = snap['spec']['books']['US']
        inputs = portfolio.load_book(snap, 'US', cfg)
        result = portfolio.simulate(snap, 'US', cfg, inputs=inputs, start=1, stop=4)
        self.assertEqual(result['marks'][0]['nav'], Decimal(cfg['capital']))
        self.assertEqual(result['marks'][0]['shares'], {'us-demo-a': 0})
        self.assertEqual([d['day'] for d in result['decisions']], ['2026-06-30', '2026-07-02'])
        self.assertEqual(result['decisions'][0]['targets']['us-demo-a']['status'], 'eligible')
        self.assertEqual(result['orders'][0]['execution_day'], '2026-07-01')
        self.assertIsNone(result['orders'][-1]['execution_day'])
        self.assertEqual([entry['day'] for entry in result['ledger'] if entry['kind'] == 'fill'], ['2026-07-01'])

    def test_fixed_weight_benchmark_known_net_return_drawdown_sharpe_and_costs(self):
        data, plan = fixture()
        book = plan['books']['US']
        plan['books'] = {'US': book}
        book.update(weights={'us-demo-a': '0.5'}, capital='1000',
                    rebalance_every=250, slippage_bps='100')
        old_price(data, 'us-demo-a', '2026-07-07')['close'] = '11'
        old_price(data, 'us-demo-a', '2026-07-08')['close'] = '9'
        config = configuration('2026-07-06', dict(id='control', name='fixed_weight', params={}))
        snap = portfolio.freeze(data, plan, schedule(JUL))
        results = evaluation.evaluate(snap, config)['books']['US']['holdout']['results']
        benchmark = results['benchmark']
        metrics = benchmark['metrics']
        self.assertEqual([Decimal(p['nav']) for p in benchmark['nav']],
                         [Decimal('1000'), Decimal('993.50'), Decimal('893.50')])
        expected = dict(total_return='-0.1065', max_drawdown='0.1065', turnover='0.5555',
                        gross_traded='555.50', fees='1', slippage_cost='5.5',
                        trading_cost='6.5', trading_cost_rate='0.0065')
        for key, value in expected.items():
            self.assertEqual(Decimal(metrics[key]), Decimal(value), key)
        a, b = 993.5 / 1000 - 1, 893.5 / 993.5 - 1
        self.assertAlmostEqual(float(metrics['sharpe']), (a + b) / 2 / (abs(a - b) / sqrt(2)) * sqrt(252))
        self.assertEqual(metrics['return_observations'], 2)
        self.assertEqual(results['control']['metrics'], metrics)
        self.assertEqual(Decimal(results['control']['excess_return']), 0)

    def test_local_holiday_cutoff_late_quote_and_currency_isolation(self):
        data, plan = fixture()
        config = configuration('2026-07-03', dict(id='control', name='fixed_weight', params={}))
        snap = portfolio.freeze(data, plan, schedule(JUL))
        books = evaluation.evaluate(snap, config)['books']
        self.assertEqual(books['CN']['currency'], 'CNY')
        self.assertEqual(books['US']['currency'], 'USD')
        self.assertEqual(books['CN']['holdout']['evaluation']['start'], '2026-07-03')
        self.assertEqual(books['US']['holdout']['evaluation']['start'], '2026-07-06')

        revision = dict(old_price(data, 'us-demo-a', '2026-07-07'),
                        close='30', available_at='2026-07-08T12:00:00Z')
        data['prices'].append(revision)
        plan['books']['CN']['capital'] = '50000'
        changed = evaluation.evaluate(portfolio.freeze(data, plan, schedule(JUL)), config)['books']
        self.assertNotEqual(changed['CN'], books['CN'])
        self.assertEqual(changed['US'], books['US'])

    def test_invalid_grid_and_short_market_are_rejected(self):
        snap = portfolio.freeze(*fixture(), schedule(JUL))
        config = pit.read(ROOT / 'examples' / 'strategy-evaluation-synthetic.json')
        short = dict(config, markets=['US'])
        with self.assertRaisesRegex(ValueError, 'US 快照不足'):
            evaluation.evaluate(snap, short)
        for values, error in [([2, 2], '重复参数组合'), ([], '非空取值列表'), ([1], '无效')]:
            with self.subTest(values=values):
                broken = deepcopy(config)
                broken['candidates'][0]['grid']['lookback'] = values
                with self.assertRaisesRegex(ValueError, error):
                    evaluation.evaluate(snap, broken)

    def test_offline_cli_reproduces_evaluation_and_checks_report_digest(self):
        snap = portfolio.freeze(*fixture(), schedule(JUL))
        with tempfile.TemporaryDirectory() as work:
            snapshot, first, second, report, db = (Path(work) / name for name in
                                                   ('snapshot.json', 'one.json', 'two.json', 'report.html', 'db'))
            snapshot.write_text(json.dumps(snap), encoding='utf-8')
            prefix = [sys.executable, '-S', 'stocklab.py', '--db', str(db), 'portfolio']

            def run(*args, check=True):
                return subprocess.run([*prefix, *map(str, args)], cwd=ROOT, capture_output=True,
                                      check=check, text=True)

            config = ROOT / 'examples' / 'strategy-evaluation-synthetic.json'
            for path in (first, second):
                run('evaluate', '--snapshot', snapshot, '--config', config, '--output', path)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            command = ('evaluation-report', '--evaluation', first, '--output', report)
            run(*command)
            page = report.read_text(encoding='utf-8')
            for fragment in ('固定权重基准', '最终样本外', '合成行情', '<svg', '<details'):
                self.assertIn(fragment, page)
            self.assertEqual(run(*command, check=False).returncode, 1)
            self.assertEqual(report.read_text(encoding='utf-8'), page)

            result = pit.read(first)
            result['books']['CN']['currency'] = 'USD'
            first.write_text(json.dumps(result), encoding='utf-8')
            bad_report = Path(work) / 'tampered.html'
            failed = run('evaluation-report', '--evaluation', first, '--output', bad_report, check=False)
            self.assertEqual(failed.returncode, 1)
            self.assertIn('SHA-256', failed.stderr)
            self.assertFalse(bad_report.exists())
            self.assertFalse(db.exists())
