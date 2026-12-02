"""Deterministic, offline multi-asset rebalancing from PIT quotes."""
import hashlib
import json
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path
from types import SimpleNamespace

import backtest as bt
import research_data as pit

SCHEMA = 1
MODE = 'pit-portfolio-close-v1'
D = Decimal
ZERO = D(0)
BPS = D(10000)


def normalize(raw):
    pit.fields(raw, ('start', 'end', 'price_source', 'listing_source', 'action_source', 'books'))
    start, end = pit.day(raw['start']), pit.day(raw['end'])
    if start >= end:
        raise ValueError('组合起始日期须早于结束日期')
    if not isinstance(raw['books'], dict) or not raw['books'] or not raw['books'].keys() <= pit.MONEY.keys():
        raise ValueError('组合分账仅接受 CN、US')
    spec = dict(start=start, end=end, books={})
    for k in ('price_source', 'listing_source', 'action_source'):
        spec[k] = pit.token(raw[k])
    for market, book in sorted(raw['books'].items()):
        pit.fields(book, ('capital', 'weights', 'rebalance_every', 'sma_lookback',
                          'fee_bps', 'sell_fee_bps', 'min_fee', 'slippage_bps',
                          'blocks', 'settlement_days'))
        for k in ('capital', 'fee_bps', 'sell_fee_bps', 'min_fee', 'slippage_bps'):
            if not isinstance(book[k], str):
                raise ValueError(f'{k} 须为十进制字符串')
        c = bt.config(SimpleNamespace(**{**book, 'lookback': 2, 'lot': None}), market)
        if (type(book['rebalance_every']) is not int or not 1 <= book['rebalance_every'] <= 250 or
                type(book['sma_lookback']) is not int or not (book["sma_lookback"] == 0 or 2 <= book["sma_lookback"] <= 250)):
            raise ValueError('调仓周期须为 1–250，均线窗口须为 0（禁用）或 2–250')
        if not isinstance(book['weights'], dict) or not 1 <= len(book['weights']) <= 100:
            raise ValueError('每市场须有 1–100 只标的')
        weights = {pit.token(k): pit.number(v) for k, v in sorted(book['weights'].items())}
        if sum(map(D, weights.values()), ZERO) > 1:
            raise ValueError('单市场目标权重之和不能超过 1')
        blocks = []
        if not isinstance(book['blocks'], list):
            raise ValueError('blocks 须为列表')
        for block in book['blocks']:
            pit.fields(block, ('id', 'day', 'side'))
            ident, day = pit.token(block['id']), pit.day(block['day'])
            if ident not in weights or not start <= day <= end or block['side'] not in ('buy', 'sell'):
                raise ValueError('无效的模拟成交限制')
            blocks.append((ident, day, block['side']))
        if len(set(blocks)) != len(blocks):
            raise ValueError('模拟成交限制重复')
        settle = book['settlement_days']
        if settle is not None:
            if market != 'US' or not isinstance(settle, list) or not settle:
                raise ValueError('仅 USD 账本可指定非空结算日列表')
            settle = [pit.day(x) for x in settle]
            if sorted(set(settle)) != settle or settle[0] < start or settle[-1] > end:
                raise ValueError('结算日须在冻结区间内有序且不重复')
        spec['books'][market] = dict(book, weights=weights, settlement_days=settle,
                                    capital=str(c.capital), fee_bps=str(c.fee), sell_fee_bps=str(c.sell_fee),
                                    min_fee=str(c.min_fee), slippage_bps=str(c.slip),
                                    blocks=[dict(id=i, day=d, side=s) for i,d,s in sorted(blocks)])
    return spec


def validate_clocks(dataset, spec, clocks):
    pit.fields(clocks, spec['books'])
    instruments = {x['id']: x for x in dataset['instruments']}
    for market, cfg in spec['books'].items():
        clock = clocks[market]
        pit.fields(clock, ('sessions', 'calendar'))
        if not isinstance(clock['calendar'], str) or not clock['calendar']:
            raise ValueError('组合缺少冻结日历来源')
        ticks = clock['sessions']
        if not isinstance(ticks, list) or len(ticks) < 2:
            raise ValueError(f'{market} 组合回测至少需要两个交易日')
        days = []
        for tick in ticks:
            pit.fields(tick, ('day', 'close_at', 'decision_at'))
            d = pit.day(tick['day'])
            if not spec['start'] <= d <= spec['end']:
                raise ValueError('交易日不在冻结区间')
            close, decision = [datetime.fromisoformat(pit.time(tick[k]).replace('Z', '+00:00'))
                               for k in ('close_at', 'decision_at')]
            if close.date().isoformat() != d or decision - close != timedelta(minutes=90):
                raise ValueError('组合冻结时钟无效')
            if any(pit.time(tick[k]) != tick[k] for k in ('close_at', 'decision_at')):
                raise ValueError('组合冻结时钟不是规范 UTC')
            days.append(d)
        if days != sorted(set(days)) or any(row['day'] not in days for row in cfg['blocks']):
            raise ValueError('交易日重复、无序或成交限制用错日历')
        if any(i not in instruments or instruments[i]['market'] != market for i in cfg['weights']):
            raise ValueError('组合标的不存在或不属于该分账')


def freeze(raw, plan, schedule=pit.sessions):
    data, spec = pit.validate(raw), normalize(plan)
    instruments = {x['id']: x for x in data['instruments']}
    wanted = {i for cfg in spec['books'].values() for i in cfg['weights']}
    if not wanted <= instruments.keys():
        raise ValueError('组合标的不存在')
    data = dict(data, instruments=[i for i in data['instruments'] if i['id'] in wanted])
    data.update({k:[r for r in data[k] if r['instrument_id'] in wanted] for k in pit.KEYS})
    clocks = {}
    for market, cfg in spec['books'].items():
        candidates = [schedule(instruments[i], spec['start'], spec['end']) for i in cfg['weights']]
        ticks, label = candidates[0]
        if any(other != ticks for other, _ in candidates):
            raise ValueError('同币种组合本版只支持交易时钟一致的标的')
        clocks[market] = dict(sessions=ticks, calendar=' | '.join(sorted({label for _,label in candidates})))
    validate_clocks(data, spec, clocks)
    body = dict(schema_version=SCHEMA, dataset=data, spec=spec, clocks=clocks)
    return dict(body, snapshot_sha256=pit.fingerprint(body))


def open_snapshot(path):
    snap = pit.read(path)
    pit.fields(snap, ('schema_version', 'dataset', 'spec', 'clocks', 'snapshot_sha256'))
    if type(snap['schema_version']) is not int or snap['schema_version'] != SCHEMA or (
            pit.fingerprint({k:v for k,v in snap.items() if k != 'snapshot_sha256'}) != snap['snapshot_sha256']):
        raise ValueError('组合快照版本或 SHA-256 不匹配')
    spec, dataset = normalize(snap['spec']), pit.validate(snap['dataset'])
    if spec != snap['spec'] or dataset != snap['dataset']:
        raise ValueError('组合快照不是规范形式')
    validate_clocks(dataset, spec, snap['clocks'])
    return snap


def load_book(snap, market, cfg):
    clock = snap['clocks'][market]
    calendar = clock['sessions']
    spec = snap['spec']
    feeds = {}
    for ident in cfg['weights']:
        view = dict(dataset=snap['dataset'], instrument_id=ident, sessions=calendar,
                    **{k: spec[k] for k in ('price_source','listing_source','action_source')})
        feeds[ident] = pit.run_inputs(view)[1:]
    return calendar, feeds


def simulate(snap, market, cfg):
    calendar, feeds = load_book(snap, market, cfg)
    days = [tick['day'] for tick in calendar]
    c = bt.config(SimpleNamespace(**{**cfg,'lookback':2,'lot':None}), market)
    slip = c.slip / BPS
    settlement_days = cfg['settlement_days'] if cfg['settlement_days'] is not None else days
    blocks = {(row['id'],row['day'],row['side']) for row in cfg['blocks']}
    holdings = dict.fromkeys(sorted(feeds), 0)
    cash, peak = c.capital, c.capital
    pending, dividends, dues = {}, [], []
    marks, decisions, orders, ledger = [], [], [], []
    fees, slippage_cost, turnover, max_dd = ZERO, ZERO, ZERO, ZERO
    def event(kind, day, **fields):
        ledger.append(dict(kind=kind, day=day, **fields))

    for idx, tick in enumerate(calendar):
        day = tick['day']
        prices = {i: feed[1][idx] for i,feed in feeds.items()}
        quote_ids = {i:pit.fingerprint(dict(instrument_id=i, source=snap['spec']['price_source'],
                          day=day, available_at=feed[0][idx]['price_available_at'], close=feed[0][idx]['close']))
                     for i,feed in feeds.items()}
        action_rows = {i: feed[3][day] for i,feed in feeds.items()}
        split_ids = set()
        mature = sorted((due for due in dues if due[0] is not None and due[0] <= day), key=lambda x:x[0])
        for due in mature:
            dues.remove(due)
            due_day, order_id, credit = due
            cash += credit
            event('sale_settlement', due_day, order_id=order_id, amount=credit, settled_cash_after=cash)
        for ident, actions in action_rows.items():
            for a in actions:
                qty = holdings[ident]
                if a['kind'] == 'split':
                    units, rem = divmod(qty * a['numerator'], a['denominator'])
                    if rem:
                        raise ValueError(f'{day} {ident} 拆股产生碎股，本版不模拟碎股')
                    split_ids.add(ident)
                    holdings[ident] = units
                    event('split', day, id=ident, action_id=a['id'], before=qty, after=units)
                elif qty:
                    credit = D(a['cash_per_share']) * qty
                    dividends.append((a['pay_day'], ident, a['id'], credit))
                    event('dividend_entitlement', day, id=ident, action_id=a['id'], qty=qty, amount=credit)
        for item in [d for d in dividends if d[0] == day]:
            dividends.remove(item)
            _, ident, action_id, credit = item
            cash += credit
            event('dividend_payment', day, id=ident, action_id=action_id, amount=credit, settled_cash_after=cash)
        # Orders submitted by a prior decision. Never resize demand upward using a later quote.
        for order in sorted(pending.values(),key=lambda o:(o['side']!='sell',o['id'])):
            ident, order_id, side, requested = [order[k] for k in ('id','order_id','side','qty')]
            sell = side == 'sell'
            price = prices[ident] * (1-slip if sell else 1+slip)
            reason, qty = None, 0
            if ident in split_ids:
                reason = 'split_invalidated_intent'
            elif (ident,day,side) in blocks:
                reason = 'configured_execution_block'
            elif sell:
                qty = min(requested, holdings[ident])
                if qty * price < bt.charge(qty * price, True, c):
                    reason, qty = 'fee_exceeds_sale_proceeds', 0
            else:
                qty = min(requested, bt.affordable(cash, price, c))
                if qty < requested:
                    reason = 'settled_cash_limit'
            if qty:
                gross = qty * price
                fee = bt.charge(gross, sell, c)
                holdings[ident] += -qty if sell else qty
                fees += fee
                turnover += gross
                slippage_cost += qty * abs(price-prices[ident])
                due_day = None
                if sell and market == 'US':
                    next_idx = bisect_right(settlement_days, day)
                    due_day = settlement_days[next_idx] if next_idx < len(settlement_days) else None
                    dues.append((due_day,order_id,gross-fee))
                else:
                    cash += gross-fee if sell else -gross-fee
                event('fill', day, id=ident, order_id=order_id, side=side, qty=qty, price=price,
                      quote_id=quote_ids[ident], fee=fee, gross=gross,
                      expected_sale_settlement=due_day, settled_cash_after=cash)
            if qty < requested:
                event('unfilled', day, id=ident, order_id=order_id, side=side, qty=requested-qty,
                      reason=reason or 'position_limit', disposition='expired')
        pending.clear()
        unsettled = sum((o[2] for o in dues), ZERO)
        receivable = sum((o[3] for o in dividends), ZERO)
        nav = cash + unsettled + receivable + sum((prices[i]*q for i,q in holdings.items()), ZERO)
        peak = max(peak, nav)
        max_dd = max(max_dd, (peak-nav)/peak)
        marks.append(dict(**tick, nav=nav, settled_cash=cash, unsettled_sale_proceeds=unsettled,
                          dividend_receivables=receivable, shares=dict(holdings), quote_ids=quote_ids))
        if idx % cfg['rebalance_every']:
            continue
        targets = {}
        decisions.append(dict(day=day, decision_at=tick['decision_at'], sizing_nav=nav, targets=targets))
        for ident, current in holdings.items():
            history = feeds[ident][2]
            lookback = cfg['sma_lookback']
            if lookback and idx+1 < lookback:
                targets[ident] = dict(status='warming_up', quote_id=quote_ids[ident])
                continue
            eligible = not lookback or history[idx]*lookback > sum(history[idx+1-lookback:idx+1], ZERO)
            weight = D(cfg['weights'][ident]) if eligible else ZERO
            target_capital = nav * weight
            target = int(target_capital // (prices[ident] * c.lot)) * c.lot
            targets[ident] = dict(status='eligible' if eligible else 'below_or_at_sma', weight=weight,
                                  target_qty=target, held_qty=current, quote_id=quote_ids[ident])
            delta = target-current
            if not delta:
                continue
            # Keep synthetic buy and partial sell lots aligned; a whole liquidation may clear odd lots.
            qty = abs(delta) if delta < 0 and target == 0 else abs(delta)//c.lot*c.lot
            if not qty:
                event('lot_residual', day, id=ident, target_qty=target, held_qty=current)
                continue
            order = dict(order_id=f'{market}:{day}:{ident}', side='buy' if delta>0 else 'sell',
                         id=ident, qty=qty, target_qty=target, target_weight=weight,
                         decision_day=day, decision_at=tick['decision_at'], decision_quote_id=quote_ids[ident],
                         execution_day=days[idx+1] if idx+1<len(days) else None)
            orders.append(order)
            if order['execution_day'] is not None:
                pending[ident] = order
            else:
                event('unfilled', day, id=ident, order_id=order['order_id'], side=order['side'],
                      qty=qty, reason='outside_replay_window', disposition='not_simulated')
    return dict(currency=pit.MONEY[market], calendar=snap['clocks'][market]['calendar'],
                lot=c.lot, marks=marks, decisions=decisions, orders=orders, ledger=ledger,
                selected_inputs={i:feed[0] for i,feed in feeds.items()},
                outstanding_sale_settlements=[dict(day=d,order_id=o,amount=a) for d,o,a in dues],
                outstanding_dividends=[dict(pay_day=d,id=i,action_id=o,amount=a) for d,i,o,a in dividends],
                settlement_policy=('sale_cash_immediate' if market == 'CN' else
                  'settled_cash_only_explicit_days' if cfg['settlement_days'] is not None else
                  'settled_cash_only_next_frozen_exchange_session_proxy'),
                summary=dict(initial_nav=c.capital, final_nav=marks[-1]['nav'], total_return=marks[-1]['nav']/c.capital-1,
                             max_drawdown=max_dd, fees=fees, slippage_cost=slippage_cost, gross_traded=turnover,
                             fill_count=sum(e['kind']=='fill' for e in ledger)))


def replay(snap):
    root = Path(__file__).resolve().parent
    names = ('portfolio.py', 'research_data.py', 'backtest.py')
    engine = dict(mode=MODE, version=(root/'VERSION').read_text().strip(),
                  source_sha256={name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in names})
    with localcontext(Context(prec=38)):
        books = {m:simulate(snap, m, cfg) for m,cfg in sorted(snap['spec']['books'].items())}
    body = json.loads(pit.canonical(dict(schema_version=SCHEMA, snapshot_sha256=snap['snapshot_sha256'],
                                        engine=engine, spec=snap['spec'], books=books)))
    return dict(body, run_sha256=pit.fingerprint(body))


def add_parser(commands):
    cmd = commands.add_parser('portfolio', help='低频多资产离线组合回放')
    actions = cmd.add_subparsers(dest='portfolio_action', required=True)
    for name, paths in (('freeze',('input','plan','output')), ('replay',('snapshot','output')),
                        ('verify-run',('snapshot','run'))):
        sub = actions.add_parser(name)
        for flag in paths:
            sub.add_argument('--'+flag,type=Path,required=True)


def main(args):
    if args.portfolio_action == 'freeze':
        snap = freeze(pit.read(args.input),pit.read(args.plan))
        bt.atomic_export(args.output,snap)
        print(f"组合快照 SHA-256 {snap['snapshot_sha256']}")
        return
    snap = open_snapshot(args.snapshot)
    result = replay(snap)
    if args.portfolio_action == 'replay':
        bt.atomic_export(args.output,result)
        for name, book in result['books'].items():
            print(f"{name} {book['currency']} 净值 {book['summary']['final_nav']}，模拟成交 {book['summary']['fill_count']} 笔")
    elif pit.read(args.run) != result:
        raise ValueError('组合运行记录无法复现：输入、引擎、参数或结果不一致')
    else:
        print(f"PASS 组合快照、引擎和完整运行一致；SHA-256 {result['run_sha256']}")
