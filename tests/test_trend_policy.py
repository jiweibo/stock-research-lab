"""Cross-entry checks using synthetic prices, with no external providers."""
import contextlib
import io
import json
import unittest
from decimal import Decimal as D
from unittest.mock import patch

import analysis_data
import analysis_signals
import portfolio
import research_data as pit
import single_stock_calibration as calibration
import stock_analysis
import stocklab
import trend_policy as policy
from test_single_stock_calibration import PARAMS, context, fake_schedule, weak_vote_streak, weekdays


class TrendPolicyTests(unittest.TestCase):
    def test_scopes_and_fundamentals_are_isolated(self):
        missing = policy.PolicyContext(3, None, D(50), D(0))
        full = policy.PolicyConfig(max_exposure='0.1')
        price = policy.PolicyConfig(scope='price_only', max_exposure='0.1')
        self.assertEqual(policy.evaluate_policy(full, missing)['selected'], 'WAIT')
        self.assertEqual(policy.evaluate_policy(price, missing)['selected'], 'BUY')
        with self.assertRaises(ValueError):
            calibration.TrendReviewPriceOnly(dict(PARAMS, scope='full_review'))
        with self.assertRaises(ValueError):
            calibration.TrendReviewPriceOnly(dict(PARAMS, facts={'eps_ttm': 1}))

    def test_limits_apply_to_every_mode_even_on_a_repeated_signal(self):
        for mode in policy.MODES:
            for cap in ('0', '0.2', '1'):
                for votes in range(4):
                    for exposure in ('0', '0.1', '0.8', '1.2'):
                        cfg = policy.PolicyConfig(scope='price_only', reduce_mode=mode, max_exposure=cap)
                        ctx = policy.PolicyContext(votes, 1, D(50), D(exposure))
                        result = policy.evaluate_policy(cfg, ctx)
                        target = result['target_exposure']
                        self.assertLessEqual(target, D(cap))
                        if ctx.current:
                            self.assertLessEqual(target, ctx.current)
                        if cap == '0':
                            self.assertEqual(result['selected'], 'SELL' if ctx.current else 'WAIT')
        with self.assertRaises(ValueError):
            policy.evaluate_policy(policy.PolicyConfig(reduce_mode='transition_once'),
                                   policy.PolicyContext(1, None, D(50), D('0.4')))

    def test_reduction_status_agrees_with_quantity(self):
        ctx = policy.PolicyContext(1, 2, D(50), D('0.8'))
        for mode in policy.MODES:
            cfg = policy.PolicyConfig(scope='price_only', reduce_mode=mode,
                                      reduce_exposure='0', reduce_target_exposure='0')
            result = policy.evaluate_policy(cfg, ctx)
            self.assertEqual((result['selected'], result['status'], result['target_exposure']),
                             ('SELL', 'sell_all', D(0)))
        cfg = policy.PolicyConfig(scope='price_only', reduce_exposure='0.25')
        result = policy.evaluate_policy(cfg, ctx)
        self.assertEqual((result['status'], result['target_exposure']), ('reduce_by_factor', D('0.2')))
        repeated = policy.PolicyContext(1, 1, D(50), D('0.8'))
        cfg = policy.PolicyConfig(scope='price_only', reduce_mode='transition_once', reduce_exposure='0')
        self.assertEqual(policy.evaluate_policy(cfg, repeated)['selected'], 'HOLD')

    def test_same_wilder_seed_and_no_price_before_trailing_window(self):
        prices = [D(100 + (i % 7)) for i in range(250)]
        cfg = policy.PolicyConfig(scope='price_only', rsi_period=200)
        a = policy.price_context(cfg, 'US:MU', [D(10)] * 2 + prices, D(0))
        b = policy.price_context(cfg, 'US:MU', prices, D(0))
        self.assertEqual(a, b)
        self.assertEqual(analysis_signals.wilder_rsi(list(map(D, [1, 3, 2, 1])), 2), D(40))
        self.assertEqual(analysis_signals.wilder_rsi([D(1)] * 10, 7), D(50))
        with self.assertRaises(ValueError):
            policy.price_context(cfg, 'US:MU', prices[:200], D(0))

    def test_analysis_and_strategy_agree_through_repeated_weak_signals(self):
        for mode in policy.MODES:
            for prices in weak_vote_streak():
                window = analysis_data.demo()
                window.days = weekdays(len(prices))
                window.closes, window.highs, window.lows, window.facts = prices, None, None, None
                with patch('analysis_data.demo', return_value=window):
                    report = stock_analysis.analyze(None, 'US:DEMO', mode='demo', scope='price_only',
                                                    current_weight_pct=80, max_weight_pct=100,
                                                    reduce_mode=mode, rsi_period=7)
                decision = report['decision']
                params = dict(PARAMS, reduce_mode=mode, rsi_period=7)
                plugin = calibration.TrendReviewPriceOnly(params)
                signal = plugin.generate(context(prices, '0.8'))['mu']
                self.assertEqual(decision['status'], signal.status)
                expected = D('0.8') if signal.exposure is None else signal.exposure
                self.assertEqual(D(str(decision['target_weight_pct'])), expected * 100)
                self.assertEqual(report['policy'], plugin.config.metadata())

    def test_raw_close_parity_and_plugin_replay(self):
        days = weekdays(40)
        prices = [D(100) + D(i) / 5 + (1 if i % 2 else -1) for i in range(40)]
        snap = calibration.build_snapshot('US:MU', days, prices, 'synthetic', schedule=fake_schedule(days))
        cfg = snap['spec']['books']['US']
        registry = portfolio.load_registry(['single_stock_calibration'])
        params = dict(PARAMS, max_exposure='0.1')
        spec = dict(name='trend_review_price_only', params=params)
        inputs = portfolio.load_book(snap, 'US', cfg)
        run = portfolio.simulate(snap, 'US', dict(cfg, strategy=spec), registry=registry,
                                 inputs=inputs, start=39)
        row = run['decisions'][0]['targets']['mu']
        decision = policy.evaluate_policy(
            policy.PolicyConfig(scope='price_only', **params),
            policy.price_context(policy.PolicyConfig(scope='price_only', **params), 'US:MU', prices, D(0)))
        self.assertEqual(row['status'], decision['status'])
        self.assertEqual(row['weight'], D('0.1'))
        self.assertEqual(row['weight'], decision['target_exposure'])
        self.assertEqual(run['summary']['fill_count'], 0)
        metadata = portfolio.engine_metadata([spec], registry=registry)
        self.assertIn('trend_policy.py', metadata['source_sha256'])
        self.assertNotIn('trend_policy.py', portfolio.engine_metadata([cfg['strategy']])['source_sha256'])
        # A source mismatch must not hide a corporate action in the frozen window.
        alternate = dict(instrument_id='mu', source='other', id='d1', kind='cash_dividend',
                         effective_day=days[-1], pay_day=days[-1], cash_per_share='0.1',
                         available_at=pit.time(days[-1] + 'T19:00:00Z'))
        revised = portfolio.freeze(dict(snap['dataset'], actions=[alternate]), snap['spec'],
                                   schedule=fake_schedule(days))
        with self.assertRaisesRegex(ValueError, '公司行动'):
            portfolio.simulate(revised, 'US', dict(cfg, strategy=spec), registry=registry)
        inputs[1]['mu'][3][days[-1]].append({'kind': 'split'})
        with self.assertRaisesRegex(ValueError, '公司行动'):
            portfolio.simulate(snap, 'US', dict(cfg, strategy=spec), registry=registry, inputs=inputs)

    def test_cli_json_has_auditable_configuration(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = stocklab.main(['analyze', '--demo', '--json', '--scope', 'price_only',
                                  '--reduce-mode', 'fixed_target', '--reduce-target-exposure', '0',
                                  '--rsi-period', '7', '--weight', '8', '--cap', '10'])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        meta = report['policy']
        self.assertEqual(meta['config_sha256'], pit.fingerprint(meta['config']))
        self.assertEqual(meta['version'], policy.VERSION)
        self.assertEqual(meta['config']['rsi_period'], 7)
        self.assertEqual(meta['config']['max_exposure'], '0.1')
        self.assertFalse(report['executable'])
        self.assertEqual(report.pop('report_sha256'), pit.fingerprint(report))
