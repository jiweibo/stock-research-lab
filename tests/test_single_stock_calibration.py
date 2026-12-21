"""Deterministic tests for the MU price-only walk-forward calibration."""
import math
import unittest
from datetime import date, timedelta
from decimal import Decimal as D

import research_data as pit
import single_stock_calibration as calibration
import strategies

PARAMS = {
    'sma_lookback': 20,
    'dual_fast': 5,
    'dual_slow': 20,
    'momentum_lookback': 20,
    'rsi_period': 14,
    'rsi_max': '75',
    'reduce_exposure': '0.5',
}


def context(values, exposure='0'):
    return strategies.DecisionContext(
        'US', '2025-01-02', '2025-01-02T21:30:00Z',
        {'mu': tuple(values)}, {'mu': D(exposure)},
    )


def weak_vote_streak():
    # Three consecutive decisions each have exactly one trend vote (SMA, SMA, Dual SMA).
    tail = [D(value) for value in (
        100, 98, 95, 95, 97, 96, 94, 94, 93, 94, 94, 97, 95, 94, 94,
        93, 90, 92, 90, 90, 91, 88, 89, 89, 87, 86, 89, 91, 93, 94, 91,
    )]
    return [
        [D(100)] * (calibration.COMBINED_HISTORY - len(tail[:end + 1])) + tail[:end + 1]
        for end in (28, 29, 30)
    ]


def weekdays(count):
    result = []
    current = date(2024, 1, 2)
    while len(result) < count:
        if current.weekday() < 5:
            result.append(current.isoformat())
        current += timedelta(days=1)
    return result


def fake_schedule(days):
    def schedule(instrument, start, end):
        ticks = []
        for day in days:
            close = pit.time(day + 'T20:00:00Z')
            decision = pit.time(day + 'T21:30:00Z')
            ticks.append(dict(day=day, close_at=close, decision_at=decision))
        return ticks, 'synthetic-XNYS-calendar'
    return schedule


class TrendReviewPriceRuleTests(unittest.TestCase):
    def setUp(self):
        self.strategy = calibration.TrendReviewPriceOnly(PARAMS)

    def test_period_changes_the_gate_and_short_windows_work(self):
        params = dict(PARAMS, sma_lookback=4, dual_fast=2, dual_slow=4,
                      momentum_lookback=3, rsi_max='75', reduce_exposure='0')
        def check(period, values):
            strategy = calibration.TrendReviewPriceOnly(dict(params, rsi_period=period))
            return strategy.generate(context(list(map(D, values))))['mu'].status
        self.assertEqual(check(2, [10, 11, 12, 13]), 'wait_price_rules')
        prices = [100, 90, 100, 90, 100, 90, 100, 90, 100, 90, 100, 101, 102, 103, 104]
        self.assertEqual(check(2, prices), 'wait_price_rules')
        self.assertEqual(check(14, prices), 'buy_price_rules_only')

    def test_flat_entry_requires_three_votes_and_rsi_gate(self):
        rising_with_pullbacks = [
            D(100) + D(i) / 50 + (D('0.2') if i % 2 else D(0))
            for i in range(calibration.COMBINED_HISTORY)
        ]
        signal = self.strategy.generate(context(rising_with_pullbacks))['mu']
        self.assertEqual(signal.exposure, D(1))
        self.assertEqual(signal.status, 'buy_price_rules_only')

        overbought = [D(100) + D(i) / 10 for i in range(calibration.COMBINED_HISTORY)]
        signal = self.strategy.generate(context(overbought))['mu']
        self.assertEqual(signal.exposure, D(0))
        self.assertEqual(signal.status, 'wait_price_rules')

    def test_held_scenario_sell_reduce_each_vote_and_hold(self):
        falling = [D(150) - D(i) / 10 for i in range(calibration.COMBINED_HISTORY)]
        sold = self.strategy.generate(context(falling, '0.9'))['mu']
        self.assertEqual((sold.exposure, sold.status), (D(0), 'sell_all'))

        one_vote = [D(100)] * calibration.COMBINED_HISTORY
        one_vote[-21] = D(90)
        one_vote[-20:-1] = [D(105)] * 19
        one_vote[-1] = D(100)
        reduced = self.strategy.generate(context(one_vote, '0.8'))['mu']
        self.assertEqual((reduced.exposure, reduced.status), (D('0.4'), 'reduce_half'))

        # The current scenario contract halves the current exposure on every one-vote decision.
        reduced_again = self.strategy.generate(context(one_vote, '0.4'))['mu']
        self.assertEqual((reduced_again.exposure, reduced_again.status),
                         (D('0.2'), 'reduce_half'))

        two_votes = [D(100)] * calibration.COMBINED_HISTORY
        two_votes[-21] = D(100)
        two_votes[-20:-5] = [D(100)] * 15
        two_votes[-5:] = [D(80), D(80), D(80), D(80), D(101)]
        held = self.strategy.generate(context(two_votes, '0.4'))['mu']
        self.assertIsNone(held.exposure)
        self.assertEqual(held.status, 'hold')

    def test_transition_once_reduces_only_when_entering_one_vote_state(self):
        strategy = calibration.TrendReviewPriceOnly({
            **PARAMS, 'reduce_mode': 'transition_once',
        })
        values = weak_vote_streak()
        first = strategy.generate(context(values[0], '0.8'))['mu']
        second = strategy.generate(context(values[1], '0.4'))['mu']
        third = strategy.generate(context(values[2], '0.4'))['mu']

        self.assertEqual((first.exposure, first.status),
                         (D('0.4'), 'reduce_on_weak_signal_entry'))
        self.assertEqual((second.exposure, second.status), (None, 'hold_weak_signal'))
        self.assertEqual((third.exposure, third.status), (None, 'hold_weak_signal'))

    def test_fixed_target_is_idempotent_and_never_increases_exposure(self):
        strategy = calibration.TrendReviewPriceOnly({
            **PARAMS, 'reduce_mode': 'fixed_target', 'reduce_target_exposure': '0.5',
        })
        values = weak_vote_streak()[-1]
        reduced = strategy.generate(context(values, '0.8'))['mu']
        at_target = strategy.generate(context(values, '0.5'))['mu']
        below_target = strategy.generate(context(values, '0.3'))['mu']

        self.assertEqual((reduced.exposure, reduced.status),
                         (D('0.5'), 'reduce_to_fixed_target'))
        self.assertEqual((at_target.exposure, at_target.status),
                         (None, 'hold_at_or_below_fixed_target'))
        self.assertEqual((below_target.exposure, below_target.status),
                         (None, 'hold_at_or_below_fixed_target'))

    def test_zero_target_and_unreachable_previous_window(self):
        strategy = calibration.TrendReviewPriceOnly(dict(
            PARAMS, reduce_mode='fixed_target', reduce_target_exposure='0'))
        self.assertEqual(strategy.generate(context(weak_vote_streak()[0], '0.5'))['mu'].exposure, D(0))
        with self.assertRaisesRegex(ValueError, 'transition_once'):
            calibration.TrendReviewPriceOnly(dict(PARAMS, reduce_mode='transition_once', sma_lookback=250))

    def test_reduction_mode_and_target_are_validated(self):
        with self.assertRaisesRegex(ValueError, 'reduce_mode'):
            calibration.TrendReviewPriceOnly({**PARAMS, 'reduce_mode': 'unknown'})
        with self.assertRaisesRegex(ValueError, 'reduce_target_exposure'):
            calibration.TrendReviewPriceOnly({
                **PARAMS, 'reduce_mode': 'fixed_target', 'reduce_target_exposure': '1.1',
            })

    def test_flat_position_never_opens_on_one_vote_and_requires_exposure_context(self):
        one_vote = [D(100)] * calibration.COMBINED_HISTORY
        one_vote[-21] = D(90)
        one_vote[-20:-1] = [D(105)] * 19
        one_vote[-1] = D(100)
        signal = self.strategy.generate(context(one_vote, '0'))['mu']
        self.assertEqual((signal.exposure, signal.status), (D(0), 'wait_price_rules'))
        legacy_context = strategies.DecisionContext(
            'US', '2025-01-02', '', {'mu': tuple(one_vote)}
        )
        with self.assertRaisesRegex(ValueError, '敞口上下文'):
            self.strategy.generate(legacy_context)


class CalibrationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.days = weekdays(450)
        cls.closes = [
            D(str(round(50 + i * 0.025 + 2.1 * math.sin(i / 11) + 1.1 * math.sin(i / 3.7), 4)))
            for i in range(len(cls.days))
        ]

    def test_rolling_holdout_metrics_and_deterministic_replay(self):
        options = dict(
            train_sessions=84,
            test_sessions=21,
            holdout_sessions=63,
            objective='total_return',
            schedule=fake_schedule(self.days),
        )
        holdout_start = self.days[-63]
        snapshot, report = calibration.calibrate_prices(
            'US:MU', self.days, self.closes, 'synthetic',
            holdout_start=holdout_start, **options,
        )
        repeated_snapshot, repeated = calibration.calibrate_prices(
            'US:MU', self.days, self.closes, 'synthetic',
            holdout_start=holdout_start, **options,
        )
        self.assertEqual(snapshot['snapshot_sha256'], repeated_snapshot['snapshot_sha256'])
        self.assertEqual(report['report_sha256'], repeated['report_sha256'])
        self.assertTrue(report['input']['synthetic'])
        self.assertEqual(len(report['policies']), 3)
        engine = report['evaluation']['engine']
        self.assertEqual(engine['policies']['trend_review_price_only']['scope'], 'price_only')
        for meta in report['policies'].values():
            self.assertEqual(meta['config_sha256'], pit.fingerprint(meta['config']))
            self.assertEqual(meta['source_sha256']['trend_policy.py'], engine['source_sha256']['trend_policy.py'])
        self.assertEqual(snapshot['dataset']['facts'], [])
        self.assertEqual(snapshot['dataset']['actions'], [])

        book = report['evaluation']['books']['US']
        self.assertEqual(book['holdout']['evaluation']['start'], holdout_start)
        self.assertEqual(book['holdout']['evaluation']['sessions'], 63)
        self.assertGreaterEqual(len(book['walk_forward']), 2)
        for left, right in zip(book['walk_forward'], book['walk_forward'][1:]):
            self.assertLess(left['evaluation']['end'], right['evaluation']['start'])

        results = book['holdout']['results']
        expected = {
            'trend-review-v1-price-only',
            'trend-review-v1-transition-once',
            'trend-review-v1-fixed-target',
            'sma', 'dual-sma', 'momentum', 'buy-and-hold', 'benchmark',
        }
        self.assertTrue(expected <= results.keys())

        # The evaluated candidate spec is replayed by the same registered strategy class.
        calendar = snapshot['clocks']['US']['sessions']
        start = next(i for i, tick in enumerate(calendar) if tick['day'] == holdout_start)
        weak_days = self.days[435:441]
        expected_statuses = {
            'trend-review-v1-price-only': ['reduce_half'] * 6,
            'trend-review-v1-transition-once': (
                ['reduce_on_weak_signal_entry'] + ['hold_weak_signal'] * 5
            ),
        }
        candidate_ids = (
            'trend-review-v1-price-only',
            'trend-review-v1-transition-once',
            'trend-review-v1-fixed-target',
        )
        for candidate_id in candidate_ids:
            candidate = next(
                item for item in report['config']['candidates'] if item['id'] == candidate_id
            )
            spec = {'name': candidate['name'], 'params': candidate['params']}
            self.assertEqual(results[candidate_id]['strategy'], spec)
            replay = calibration.portfolio.simulate(
                snapshot, 'US',
                dict(snapshot['spec']['books']['US'], strategy=spec),
                registry=calibration.registry(),
                inputs=calibration.portfolio.load_book(
                    snapshot, 'US', snapshot['spec']['books']['US']
                ),
                start=start, stop=len(calendar),
            )
            statuses = {
                decision['day']: decision['targets']['mu']['status']
                for decision in replay['decisions']
            }
            actual = [statuses[day] for day in weak_days]
            if candidate_id == 'trend-review-v1-fixed-target':
                self.assertEqual(actual[0], 'reduce_to_fixed_target')
                self.assertTrue(set(actual) <= {
                    'reduce_to_fixed_target', 'hold_at_or_below_fixed_target',
                })
            else:
                self.assertEqual(actual, expected_statuses[candidate_id], candidate_id)

        metrics = results['trend-review-v1-price-only']['metrics']
        for field in ('total_return', 'max_drawdown', 'sharpe', 'turnover',
                      'fees', 'slippage_cost', 'trading_cost', 'trading_cost_rate'):
            self.assertIn(field, metrics)
        self.assertEqual(results['buy-and-hold']['metrics']['fill_count'], 1)
        self.assertGreater(D(results['buy-and-hold']['metrics']['trading_cost']), D(0))
        markdown = calibration.render_markdown(report)
        html = calibration.render_html(report)
        self.assertIn('<svg', html)
        self.assertIn('价格规则研究边界', html)
        self.assertIn('MU Single Stock Strategy Calibration V1', markdown)
        self.assertIn('price-only', markdown)
        self.assertIn('Transition Once', markdown)
        self.assertIn('Fixed Target', markdown)
        self.assertIn('测试警告', markdown)
        self.assertIn('没有时点财务数据', markdown)

    def test_rejects_insufficient_history_and_non_mu_symbols(self):
        with self.assertRaisesRegex(ValueError, '历史不足'):
            calibration.calibrate_prices(
                'US:MU', self.days[:300], self.closes[:300], 'synthetic',
                schedule=fake_schedule(self.days[:300]),
            )
        with self.assertRaisesRegex(ValueError, '仅支持 US:MU'):
            calibration.build_snapshot(
                'US:AAPL', self.days[:2], self.closes[:2], 'synthetic',
                schedule=fake_schedule(self.days[:2]),
            )


if __name__ == '__main__':
    unittest.main()
