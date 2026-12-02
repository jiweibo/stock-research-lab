import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import portfolio as p
import research_data as pit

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
