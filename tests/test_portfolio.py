import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import portfolio as p
import portfolio_targets
import research_data as pit
from strategies import Signal, Strategy, StrategyRegistry

ROOT = Path(__file__).resolve().parents[1]
JUL = {
    'CN':['06-29','06-30','07-01','07-02','07-03','07-06','07-07','07-08'],
    'US':['06-29','06-30','07-01','07-02','07-06','07-07','07-08'],
}


def schedule(days):
    def get(instrument, start, end):
        market = instrument['market']
        clock = []
        for d in days[market]:
            stamp = '2026-'+d
            close = pit.time(stamp+('T07:00:00Z' if market=='CN' else 'T20:00:00Z'))
            decision = pit.time((datetime.fromisoformat(close.replace('Z','+00:00'))
                                  +timedelta(minutes=90)).isoformat())
            clock.append(dict(day=stamp,close_at=close,decision_at=decision))
        return clock, 'test-'+market
    return get


def fixture():
    return tuple(pit.read(ROOT/'examples'/name) for name in
                 ('portfolio-synthetic.json', 'portfolio-plan-synthetic.json'))


def old_price(data, ident, day):
    return next(q for q in data['prices'] if q['instrument_id']==ident and q['day']==day)


def select_strategy(book, name, **params):
    del book['sma_lookback']
    book['strategy'] = dict(name=name, params=params)


class HalfWeight(Strategy):
    history_length = 1

    def __init__(self, params):
        pit.fields(params, ('status',))
        self.status = params['status']

    def generate(self, context):
        return {ident: Signal(Decimal('0.5'), self.status) for ident in context.history}


def register_strategies(registry):
    registry.register('half_weight', HalfWeight)


class PortfolioTests(unittest.TestCase):
    def test_shared_cash_clips_second_buy_and_keeps_currency_separate(self):
        data, plan = fixture()
        plan['books']['CN']['capital'] = '1000000'
        result = p.replay(p.freeze(data, plan, schedule(JUL)))
        us = result['books']['US']
        fills = [e for e in us['ledger'] if e['kind']=='fill' and e['day']=='2026-06-30']
        requests = [e for e in us['orders'] if e['decision_day']=='2026-06-29']
        self.assertEqual([e['qty'] for e in requests], [55,50])
        self.assertEqual([e['qty'] for e in fills], [55,44])
        self.assertEqual([e['id'] for e in fills], ['us-demo-a','us-demo-b'])
        self.assertEqual(Decimal(fills[-1]['settled_cash_after']), 9)
        self.assertTrue(any(e.get('reason')=='settled_cash_limit' and e['qty']==6 for e in us['ledger']))
        plan['books']['CN']['capital'] = '10000'
        changed = p.replay(p.freeze(data, plan, schedule(JUL)))
        self.assertEqual(changed['books']['US'], us)
        self.assertNotIn('nav',result)
        self.assertEqual(changed['books']['CN']['currency'],'CNY')

    def test_settlement_holiday_no_double_credit_or_nav_change(self):
        data, plan = fixture()
        cfg = plan['books']['US']
        cfg['weights'] = {'us-demo-a':'1'}
        cfg['sma_lookback'] = 2
        old_price(data,'us-demo-a','2026-07-01')['close']='10'
        old_price(data,'us-demo-a','2026-07-06')['close']='10.01'
        us = p.replay(p.freeze(data, plan, schedule(JUL)))['books']['US']
        marks = {e['day']:e for e in us['marks']}
        orders = [e for e in us['ledger'] if e['kind']=='fill']
        self.assertEqual([(e['day'], e['side'], e['qty']) for e in orders],
                         [('2026-07-01','buy',100),('2026-07-02','sell',100),('2026-07-07','buy',99),
                          ('2026-07-08','sell',99)])
        sale = marks['2026-07-02']
        self.assertEqual(tuple(Decimal(sale[k]) for k in ('nav','unsettled_sale_proceeds','settled_cash')), (999,999,0))
        self.assertNotIn('2026-07-03', marks)
        settlement = next(e for e in us['ledger'] if e['kind']=='sale_settlement')
        self.assertEqual((settlement['day'], Decimal(settlement['amount'])), ('2026-07-06',999))
        self.assertEqual(len([e for e in us['ledger'] if e.get('order_id')==settlement['order_id']
                              and e['kind']=='sale_settlement']),1)
        self.assertEqual(Decimal(marks['2026-07-06']['nav']), 999)
        self.assertEqual(Decimal(marks['2026-07-06']['settled_cash']), 999)
        self.assertEqual(Decimal(marks['2026-07-07']['settled_cash']), 8)

    def test_unsettled_sale_cannot_fund_other_asset_same_close(self):
        data, plan = fixture()
        cfg = plan['books']['US']
        cfg.update(capital='100', weights={'us-demo-a':'0.99','us-demo-b':'0.01'},sma_lookback=2)
        # B's cheap price creates a material order count even at a tiny target weight.
        for day, value in [('06-29','0.01'),('06-30','0.01'),('07-01','0.011'),('07-02','0.012'),
                           ('07-06','0.012'),('07-07','0.012'),('07-08','0.012')]:
            old_price(data,'us-demo-b','2026-'+day)['close']=value
        for day,val in [('06-29','8'),('06-30','9'),('07-01','9'),('07-02','9.09')]:
            old_price(data,'us-demo-a','2026-'+day)['close']=val
        # Make A's July 1 signal exit via a flat total-return signal, while 11 shares
        # purchased at 9 almost exhaust settled cash.
        # A fills 11 x 9; a $1 flat fee consumes the remaining dollar.
        cfg['min_fee']='1'
        us = p.replay(p.freeze(data,plan,schedule(JUL)))['books']['US']
        day = [e for e in us['ledger'] if e['day']=='2026-07-02']
        self.assertEqual([(e['side'],e['qty']) for e in day if e['kind']=='fill'], [('sell',11)])
        self.assertTrue(any(e.get('reason')=='settled_cash_limit' and e['id']=='us-demo-b' for e in day))
        mark = next(e for e in us['marks'] if e['day']=='2026-07-02')
        self.assertEqual((Decimal(mark['settled_cash']),Decimal(mark['unsettled_sale_proceeds'])),
                         (0, Decimal('98.99')))
        # Without a sale fill, there is nothing to settle.
        cfg['blocks'] = [dict(id='us-demo-a',day='2026-07-02',side='sell')]
        changed = p.replay(p.freeze(data,plan,schedule(JUL)))['books']['US']
        self.assertFalse(any(e['kind']=='sale_settlement' and e['order_id']=='US:2026-07-01:us-demo-a'
                             for e in changed['ledger']))

    def test_market_local_holidays_and_late_quote(self):
        days = dict(CN=['09-30','10-08','10-09'],US=['09-30','10-01','10-02','10-05','10-06','10-07','10-08','10-09'])
        data, plan = fixture()
        plan.update(start='2026-09-30',end='2026-10-09')
        plan['books']['US']['settlement_days']=None
        data['prices'] = []
        for i in data['instruments']:
            for tick in schedule(days)(i,None,None)[0]:
                data['prices'].append(dict(instrument_id=i['id'],source='synthetic',day=tick['day'],
                                           close='10',available_at=tick['decision_at']))
        first = p.replay(p.freeze(data,plan,schedule(days)))
        orders = {k: v['orders'][0] for k,v in first['books'].items()}
        self.assertTrue(orders['CN']['decision_at'].endswith('08:30:00.000000Z'))
        self.assertTrue(orders['US']['decision_at'].endswith('21:30:00.000000Z'))
        self.assertEqual((orders['CN']['execution_day'], orders['US']['execution_day']), ('2026-10-08','2026-10-01'))
        quote = old_price(data,'us-demo-a','2026-09-30')
        quote['close']='12'
        second = p.replay(p.freeze(data,plan,schedule(days)))
        self.assertEqual(first['books']['CN'], second['books']['CN'])
        self.assertNotEqual(first['books']['US']['orders'],second['books']['US']['orders'])
        data['prices'].append(dict(quote,close='13',available_at='2026-10-01T00:00:00Z'))
        third = p.replay(p.freeze(data,plan,schedule(days)))
        self.assertEqual(second['books'],third['books'])

    def test_no_fill_on_block_and_one_session_intent(self):
        data, plan = fixture()
        plan['books']['CN']['blocks'] = [dict(id='cn-demo-a',day='2026-06-30',side='buy')]
        cn = p.replay(p.freeze(data,plan,schedule(JUL)))['books']['CN']
        self.assertEqual(cn['orders'][0]['execution_day'],'2026-06-30')
        expired = next(e for e in cn['ledger'] if e.get('reason')=='configured_execution_block')
        retry = next(e for e in cn['ledger'] if e['kind']=='fill' and e['id']=='cn-demo-a')
        self.assertNotEqual(expired['order_id'],retry['order_id'])

    def test_actions_invalidate_old_intent_and_book_dividend_once(self):
        data, plan = fixture()
        a = 'us-demo-a'
        for stamp, price in [('07-01','4.5'),('07-02','5'),('07-06','5'),('07-07','5'),('07-08','5')]:
            old_price(data,a,'2026-'+stamp)['close'] = price
        data['actions'] = [
            dict(instrument_id=a,source='synthetic',id='split-test',kind='split',
                 available_at='2026-06-29T12:00:00Z',effective_day='2026-07-01',numerator=2,denominator=1),
            dict(instrument_id=a,source='synthetic',id='div-test',kind='cash_dividend',
                 available_at='2026-06-29T12:00:00Z',effective_day='2026-07-02',cash_per_share='0.1',
                 pay_day='2026-07-06')]
        us = p.replay(p.freeze(data,plan,schedule(JUL)))['books']['US']
        amounts = {e['day']: Decimal(e['dividend_receivables']) for e in us['marks']}
        split = next(e for e in us['ledger'] if e['kind']=='split')
        self.assertEqual((split['before'],split['after']),(55,110))
        self.assertTrue(any(e.get('reason')=='split_invalidated_intent' for e in us['ledger']))
        self.assertEqual(amounts['2026-07-02'],11)
        self.assertEqual(amounts['2026-07-06'],0)
        paid = [e for e in us['ledger'] if e['kind']=='dividend_payment']
        self.assertEqual([(e['day'],Decimal(e['amount'])) for e in paid],[('2026-07-06',11)])

    def test_missing_quote_and_invalid_weights_fail_closed(self):
        data, plan = fixture()
        data['prices'].pop()
        with self.assertRaisesRegex(ValueError,'有效行情'):
            p.replay(p.freeze(data,plan,schedule(JUL)))
        plan['books']['US']['weights']['us-demo-b']='0.6'
        with self.assertRaisesRegex(ValueError,'权重'):
            p.freeze(data,plan,schedule(JUL))

    def test_book_input_scan_preserves_instrument_and_source_isolation(self):
        class ScanCount(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        data, plan = fixture()
        ident, day = 'us-demo-a', '2026-06-29'
        data['prices'].append(dict(old_price(data, ident, day), source='other', close='12',
                                   available_at=day + 'T21:00:00Z'))
        data['listings'].append(dict(
            next(row for row in data['listings'] if row['instrument_id'] == ident), source='other',
        ))
        data['actions'].append(dict(instrument_id=ident, source='other', id='alternate-split',
                                    kind='split', available_at=day + 'T12:00:00Z',
                                    effective_day=day, numerator=2, denominator=1))
        snap = p.freeze(data, plan, schedule(JUL))
        sections = ('prices', 'listings', 'actions')
        for section in sections:
            snap['dataset'][section] = ScanCount(snap['dataset'][section])

        _, feeds = p.load_book(snap, 'US', snap['spec']['books']['US'])
        self.assertEqual(list(feeds), [ident, 'us-demo-b'])
        self.assertEqual([feed[0][0]['close'] for feed in feeds.values()], ['9', '10'])
        self.assertEqual(feeds[ident][0][0]['action_ids'], [])
        self.assertEqual([snap['dataset'][section].scans for section in sections], [1, 1, 1])

    def test_explicit_fixed_and_sma_match_legacy_books(self):
        data, plan = fixture()
        plan['books']['US']['sma_lookback'] = 2
        legacy = p.freeze(data, plan, schedule(JUL))
        select_strategy(plan['books']['CN'], 'fixed_weight')
        select_strategy(plan['books']['US'], 'sma', lookback=2)
        current = p.freeze(data, plan, schedule(JUL))
        self.assertEqual((legacy['schema_version'], current['schema_version']), (1, 2))
        self.assertEqual(p.replay(legacy)['books'], p.replay(current)['books'])

    def test_dual_sma_and_momentum_have_distinct_signals_and_next_session_orders(self):
        data, plan = fixture()
        old_price(data, 'us-demo-a', '2026-07-01')['close'] = '9.4'
        cfg = plan['books']['US']
        select_strategy(cfg, 'dual_sma', fast=1, slow=3)
        for name, params, first_status, order_days in (
            ('dual_sma', {'fast': 1, 'slow': 3}, 'fast_at_or_below_slow', ('2026-07-02', '2026-07-06')),
            ('momentum', {'lookback': 2}, 'eligible', ('2026-07-01', '2026-07-02')),
        ):
            with self.subTest(strategy=name):
                cfg['strategy'] = dict(name=name, params=params)
                book = p.replay(p.freeze(data, plan, schedule(JUL)))['books']['US']
                targets = [row['targets']['us-demo-a'] for row in book['decisions']]
                self.assertEqual([row['status'] for row in targets[:3]], ['warming_up'] * 2 + [first_status])
                self.assertTrue(all('target_qty' not in row for row in targets[:2]))
                self.assertEqual(targets[2]['weight'], '0.5' if name == 'momentum' else '0')
                self.assertTrue(all(order['id'] == 'us-demo-a' for order in book['orders']))
                first = book['orders'][0]
                self.assertEqual((first['decision_day'], first['execution_day']), order_days)

    def test_pluggable_signal_ignores_future_quote_and_late_revision(self):
        data, plan = fixture()
        book = plan['books']['US']
        select_strategy(book, 'momentum', lookback=2)
        old_price(data, 'us-demo-a', '2026-07-01')['close'] = '9.4'

        def replay():
            return p.replay(p.freeze(data, plan, schedule(JUL)))['books']

        original = replay()
        data['prices'].append(dict(old_price(data, 'us-demo-a', '2026-07-01'),
                                   close='8', available_at='2026-07-01T22:00:00Z'))
        self.assertEqual(replay(), original)
        old_price(data, 'us-demo-a', '2026-07-02')['close'] = '9'
        changed = replay()
        self.assertEqual(changed['CN'], original['CN'])
        self.assertEqual(changed['US']['decisions'][:3], original['US']['decisions'][:3])
        self.assertEqual(changed['US']['orders'][0], original['US']['orders'][0])
        self.assertNotEqual(changed['US']['decisions'][3:], original['US']['decisions'][3:])

    def test_momentum_uses_split_adjusted_index_and_raw_quote_for_size(self):
        data, plan = fixture()
        select_strategy(plan['books']['CN'], 'momentum', lookback=1)
        ident = 'cn-demo-a'
        for quote in data['prices']:
            if quote['instrument_id'] == ident and quote['day'] >= '2026-07-01':
                quote['close'] = '5.1'
        data['actions'] = [dict(instrument_id=ident, source='synthetic', id='split-test',
                                kind='split', available_at='2026-06-30T12:00:00Z',
                                effective_day='2026-07-01', numerator=2, denominator=1)]
        cn = p.replay(p.freeze(data, plan, schedule(JUL)))['books']['CN']
        order = cn['orders'][0]
        self.assertEqual((order['decision_day'], order['execution_day'], order['qty']),
                         ('2026-07-01', '2026-07-02', 900))

    def test_invalid_strategy_configuration_fails_freeze(self):
        data, plan = fixture()
        book = plan['books']['CN']
        select_strategy(book, 'fixed_weight')
        for spec, error in (
            (dict(name='missing', params={}), '未知策略'),
            (dict(name='fixed_weight', params=[]), 'params'),
            (dict(name='fixed_weight', params={'extra': 1}), 'params'),
            (dict(name='dual_sma', params={'fast': 3, 'slow': 3}), 'fast < slow'),
            (dict(name='momentum', params={'lookback': True}), 'lookback'),
        ):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, error):
                book['strategy'] = spec
                p.freeze(data, plan, schedule(JUL))
        book['strategy'] = dict(name='fixed_weight', params={})
        book['sma_lookback'] = 0
        with self.assertRaises(ValueError):
            p.freeze(data, plan, schedule(JUL))

    def test_invalid_plugin_signals_rejected_before_target_sizing(self):
        ident = 'cn-demo-a'
        args = (Decimal(10000), {ident: 100}, {ident: Decimal(10)}, {ident: 'quote'}, 100)
        for signals in (
            {},
            {ident: Signal(Decimal(1), 'eligible'), 'us-demo-a': Signal(Decimal(1), 'eligible')},
            {ident: Signal(Decimal('NaN'), 'eligible')},
            {ident: Signal(Decimal('1.01'), 'eligible')},
            {ident: Signal(Decimal('-0.01'), 'eligible')},
        ):
            with self.subTest(signals=signals), self.assertRaises(ValueError):
                portfolio_targets.build_targets({ident: '0.5'}, signals, *args)
        targets = portfolio_targets.build_targets({ident: '0.5'}, {ident: Signal(None, 'skip')}, *args)
        self.assertEqual(targets[ident], dict(status='skip', quote_id='quote'))

    def test_custom_plugin_requires_explicit_registration_and_replays_via_cli(self):
        data, plan = fixture()
        select_strategy(plan['books']['CN'], 'half_weight', status='half')
        registry = StrategyRegistry()
        register_strategies(registry)
        with self.assertRaisesRegex(ValueError, '已注册'):
            register_strategies(registry)
        snap = p.freeze(data, plan, schedule(JUL), registry=registry)
        with tempfile.TemporaryDirectory() as folder:
            snapshot = Path(folder) / 'snapshot.json'
            run = Path(folder) / 'run.json'
            snapshot.write_text(json.dumps(snap))
            env = dict(os.environ, PYTHONPATH=str(ROOT/'tests'))

            def cli(action, export_flag, *args):
                return subprocess.run(
                    [sys.executable, '-S', str(ROOT/'stocklab.py'), 'portfolio', action,
                     '--snapshot', str(snapshot), export_flag, str(run), *args],
                    capture_output=True, text=True, env=env,
                )

            result = cli('replay', '--output')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('未知策略', result.stderr)
            self.assertFalse(run.exists())
            plugin_args = ('--strategy-module', 'test_portfolio')
            result = cli('replay', '--output', *plugin_args)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = cli('verify-run', '--run', *plugin_args)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(run.read_text())
            self.assertEqual(report, p.replay(snap, registry=registry))
            self.assertEqual(len(report['engine']['strategy_source_sha256']['half_weight']), 64)
            target = report['books']['CN']['decisions'][0]['targets']['cn-demo-a']
            self.assertEqual((target['status'], Decimal(target['weight']), target['target_qty']),
                             ('half', Decimal('0.25'), 200))

    def test_cli_offline_replay_verification_and_tamper_detection(self):
        data, plan = fixture()
        snap = p.freeze(data,plan,schedule(JUL))
        with tempfile.TemporaryDirectory() as folder:
            snapshot, run, again = (Path(folder)/x for x in ('snapshot.json','run.json','again.json'))
            snapshot.write_text(json.dumps(snap))
            def cli(*args):
                return subprocess.run([sys.executable,'-S', str(ROOT/'stocklab.py'),'portfolio',*map(str,args)],
                                      capture_output=True,text=True)
            for path in (run,again):
                done=cli('replay','--snapshot',snapshot,'--output',path)
                self.assertEqual(done.returncode,0,done.stderr)
            self.assertEqual(run.read_bytes(),again.read_bytes())
            self.assertEqual(cli('verify-run','--snapshot',snapshot,'--run',run).returncode,0)
            bad=json.loads(run.read_text())
            bad['books']['US']['marks'][0]['nav']='8'
            run.write_text(json.dumps(bad))
            self.assertNotEqual(cli('verify-run','--snapshot',snapshot,'--run',run).returncode,0)
            snap['spec']['books']['US']['capital']='8'
            snapshot.write_text(json.dumps(snap))
            self.assertNotEqual(cli('replay','--snapshot',snapshot,'--output',again).returncode,0)


if __name__=='__main__':
    unittest.main()
