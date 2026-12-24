"""Deterministic, offline multi-asset rebalancing from PIT quotes."""
import hashlib
import inspect
import json
from bisect import bisect_right
from copy import deepcopy
from decimal import Context, Decimal, localcontext
from importlib import import_module
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import backtest as bt
import portfolio_risk
import portfolio_targets
import research_data as pit
import strategies

SCHEMA = 1
STRATEGY_SCHEMA = 2
MODE = 'pit-portfolio-close-v1'
D = Decimal
ZERO = D(0)
BPS = D(10000)


def strategy_spec(book):
    if 'strategy' in book:
        return book['strategy']
    if book['sma_lookback']:
        return dict(name='sma', params=dict(lookback=book['sma_lookback']))
    return dict(name='fixed_weight', params={})


def snapshot_schema(spec):
    return STRATEGY_SCHEMA if any('strategy' in book for book in spec['books'].values()) else SCHEMA


def normalize(raw, *, registry=strategies.BUILTINS):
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
        strategy_field = 'strategy' if isinstance(book, dict) and 'strategy' in book else 'sma_lookback'
        pit.fields(book, ('capital', 'weights', 'rebalance_every', strategy_field,
                          'fee_bps', 'sell_fee_bps', 'min_fee', 'slippage_bps',
                          'blocks', 'settlement_days'))
        for k in ('capital', 'fee_bps', 'sell_fee_bps', 'min_fee', 'slippage_bps'):
            if not isinstance(book[k], str):
                raise ValueError(f'{k} 须为十进制字符串')
        c = bt.config(SimpleNamespace(**{**book, 'lookback': 2, 'lot': None}), market)
        if type(book['rebalance_every']) is not int or not 1 <= book['rebalance_every'] <= 250:
            raise ValueError('调仓周期须为 1–250 的整数')
        if strategy_field == 'sma_lookback':
            lookback = book['sma_lookback']
            if type(lookback) is not int or not (lookback == 0 or 2 <= lookback <= 250):
                raise ValueError('均线窗口须为 0（禁用）或 2–250')
        registry.create(strategy_spec(book))
        weights = portfolio_targets.normalize_weights(book['weights'])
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
        if strategy_field == 'strategy':
            spec['books'][market]['strategy'] = deepcopy(book['strategy'])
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
        days = set(pit.validate_sessions(ticks, spec['start'], spec['end']))
        if any(row['day'] not in days for row in cfg['blocks']):
            raise ValueError('成交限制用错日历')
        if any(i not in instruments or instruments[i]['market'] != market for i in cfg['weights']):
            raise ValueError('组合标的不存在或不属于该分账')


def freeze(raw, plan, schedule=pit.sessions, *, registry=strategies.BUILTINS):
    data, spec = pit.validate(raw), normalize(plan, registry=registry)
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
    body = dict(schema_version=snapshot_schema(spec), dataset=data, spec=spec, clocks=clocks)
    return dict(body, snapshot_sha256=pit.fingerprint(body))


def open_snapshot(path, *, registry=strategies.BUILTINS):
    snap = pit.read(path)
    pit.fields(snap, ('schema_version', 'dataset', 'spec', 'clocks', 'snapshot_sha256'))
    version = snap['schema_version']
    if type(version) is not int or version not in (SCHEMA, STRATEGY_SCHEMA) or (
            pit.fingerprint({k:v for k,v in snap.items() if k != 'snapshot_sha256'}) != snap['snapshot_sha256']):
        raise ValueError('组合快照版本或 SHA-256 不匹配')
    spec, dataset = normalize(snap['spec'], registry=registry), pit.validate(snap['dataset'])
    if spec != snap['spec'] or dataset != snap['dataset'] or version != snapshot_schema(spec):
        raise ValueError('组合快照不是规范形式')
    validate_clocks(dataset, spec, snap['clocks'])
    return snap


def load_book(snap, market, cfg, *, calendar=None):
    if calendar is None:
        calendar = snap['clocks'][market]['sessions']
    spec = snap['spec']
    inputs = pit.run_inputs_many(
        snap['dataset'], cfg['weights'], calendar, price_source=spec['price_source'],
        listing_source=spec['listing_source'], action_source=spec['action_source'],
    )
    return calendar, {ident: feed[1:] for ident, feed in inputs.items()}


def simulate(snap, market, cfg, *, registry=strategies.BUILTINS, inputs=None, start=0, stop=None):
    """Run an independent cash book, allowing earlier sessions as signal history."""
    calendar, feeds = load_book(snap, market, cfg) if inputs is None else inputs
    bounded = stop is not None
    stop = len(calendar) if stop is None else stop
    if not 0 <= start < stop <= len(calendar):
        raise ValueError('组合回放交易日范围无效')
    strategy = registry.create(strategy_spec(cfg))
    # Raw-price policies use exact closes: compounding a normalized index can
    # change a strict SMA comparison at equality. Never silently ignore actions.
    history_column = 2
    if getattr(strategy, 'require_action_source', False):
        # Reused inputs must carry the same events and economic terms as
        # the frozen window. A development fold excludes the holdout.
        expected = {}
        for e in snap['dataset']['actions']:
            ident, day = e['instrument_id'], e['effective_day']
            if ident in cfg['weights'] and calendar[0]['day'] <= day <= calendar[-1]['day']:
                if e['source'] != snap['spec']['action_source']:
                    raise ValueError('总收益策略的公司行动来源不匹配')
                expected.setdefault((ident, day), []).append(e)
        loaded = {(ident, day): events for ident, feed in feeds.items()
                  for day, events in feed[3].items() if events}
        if loaded != expected:
            raise ValueError('总收益策略的公司行动与冻结快照不一致')
    if getattr(strategy, 'raw_price_only', False):
        # A mismatched action_source must not conceal an event in the frozen data.
        in_window = any(e['instrument_id'] in feeds
                        and calendar[0]['day'] <= e['effective_day'] <= calendar[-1]['day']
                        for e in snap['dataset']['actions'])
        if in_window or any(events for feed in feeds.values() for events in feed[3].values()):
            raise ValueError('仅原始价格策略不支持含公司行动的回放')
        history_column = 1
    c = bt.config(SimpleNamespace(**{**cfg,'lookback':2,'lot':None}), market)
    slip = c.slip / BPS
    settlement_days = cfg['settlement_days']
    if settlement_days is None:
        settlement_days = [tick['day'] for tick in calendar[start:stop]]
    elif bounded:
        last_day = calendar[stop - 1]['day']
        settlement_days = settlement_days[:bisect_right(settlement_days, last_day)]
    blocks = {(row['id'],row['day'],row['side']) for row in cfg['blocks']}
    holdings = dict.fromkeys(sorted(feeds), 0)
    cash, peak = c.capital, c.capital
    pending, dividends, dues = {}, [], []
    marks, decisions, orders, ledger = [], [], [], []
    fees, slippage_cost, turnover, max_dd = ZERO, ZERO, ZERO, ZERO
    def event(kind, day, **fields):
        ledger.append(dict(kind=kind, day=day, **fields))

    for idx in range(start, stop):
        tick = calendar[idx]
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
            qty, reason = portfolio_risk.fill_quantity(
                order, holdings[ident], cash, price, c,
                split=ident in split_ids, blocked=(ident, day, side) in blocks,
            )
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
        if (idx - start) % cfg['rebalance_every']:
            continue
        history_end = idx + 1
        history_start = max(0, history_end - strategy.history_length)
        history = MappingProxyType({
            ident: tuple(feed[history_column][history_start:history_end]) for ident, feed in feeds.items()
        })
        exposures = MappingProxyType({
            ident: (prices[ident] * holdings[ident] / nav / Decimal(cfg['weights'][ident])
                    if nav > ZERO else ZERO)
            for ident in feeds
        })
        context = strategies.DecisionContext(market, day, tick['decision_at'], history, exposures)
        targets = portfolio_targets.build_targets(
            cfg['weights'], strategy.generate(context), nav, holdings, prices, quote_ids, c.lot,
        )
        decisions.append(dict(day=day, decision_at=tick['decision_at'], sizing_nav=nav, targets=targets))
        for ident, row in targets.items():
            if 'target_qty' not in row:
                continue
            target, current, weight = row['target_qty'], row['held_qty'], row['weight']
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
                         execution_day=calendar[idx + 1]['day'] if idx + 1 < stop else None)
            orders.append(order)
            if order['execution_day'] is not None:
                pending[ident] = order
            else:
                event('unfilled', day, id=ident, order_id=order['order_id'], side=order['side'],
                      qty=qty, reason='outside_replay_window', disposition='not_simulated')
    return dict(currency=pit.MONEY[market], calendar=snap['clocks'][market]['calendar'],
                lot=c.lot, marks=marks, decisions=decisions, orders=orders, ledger=ledger,
                selected_inputs={i:feed[0][start:stop] for i,feed in feeds.items()},
                outstanding_sale_settlements=[dict(day=d,order_id=o,amount=a) for d,o,a in dues],
                outstanding_dividends=[dict(pay_day=d,id=i,action_id=o,amount=a) for d,i,o,a in dividends],
                settlement_policy=('sale_cash_immediate' if market == 'CN' else
                  'settled_cash_only_explicit_days' if cfg['settlement_days'] is not None else
                  'settled_cash_only_next_frozen_exchange_session_proxy'),
                summary=dict(initial_nav=c.capital, final_nav=marks[-1]['nav'], total_return=marks[-1]['nav']/c.capital-1,
                             max_drawdown=max_dd, fees=fees, slippage_cost=slippage_cost, gross_traded=turnover,
                             fill_count=sum(e['kind']=='fill' for e in ledger)))


def engine_metadata(specs, *, registry=strategies.BUILTINS):
    root = Path(__file__).resolve().parent
    names = ('portfolio.py', 'research_data.py', 'backtest.py', 'strategies.py',
             'portfolio_targets.py', 'portfolio_risk.py')
    strategy_sources = {}
    dependencies = set()
    policies = {}
    for spec in specs:
        if spec['name'] in strategy_sources:
            continue
        implementation = registry.implementation(spec)
        if getattr(implementation, 'policy_sources', ()):
            dependencies.update(implementation.policy_sources)
            policies[spec['name']] = dict(version=implementation.policy_version,
                                          scope=implementation.policy_scope)
        source = inspect.getsourcefile(implementation)
        if source is None or not Path(source).is_file():
            raise ValueError(f"策略 {spec['name']} 需要可追溯的 Python 源文件")
        strategy_sources[spec['name']] = hashlib.sha256(Path(source).read_bytes()).hexdigest()
    hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
              for name in (*names, *sorted(dependencies))}
    engine = dict(mode=MODE, version=(root/'VERSION').read_text().strip(),
                  source_sha256=hashes, strategy_source_sha256=strategy_sources)
    if policies:
        engine['policies'] = policies
    return engine


def replay(snap, *, registry=strategies.BUILTINS):
    engine = engine_metadata((strategy_spec(cfg) for cfg in snap['spec']['books'].values()),
                             registry=registry)
    with localcontext(Context(prec=38)):
        books = {m:simulate(snap, m, cfg, registry=registry)
                 for m,cfg in sorted(snap['spec']['books'].items())}
    body = json.loads(pit.canonical(dict(schema_version=snap['schema_version'], snapshot_sha256=snap['snapshot_sha256'],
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
        sub.add_argument('--strategy-module', action='append', default=[],
                         help='显式加载受信任的本地 Python 策略模块，可重复指定')
        sub.set_defaults(portfolio_handler=main)
    return actions


def load_registry(modules):
    registry = strategies.StrategyRegistry()
    for name in modules:
        try:
            module = import_module(name)
        except ImportError as exc:
            raise ValueError(f'无法加载策略模块 {name}：{exc}') from exc
        register = getattr(module, 'register_strategies', None)
        if not callable(register):
            raise ValueError(f'策略模块 {name} 须提供 register_strategies(registry)')
        register(registry)
    return registry


def main(args):
    registry = load_registry(args.strategy_module)
    if args.portfolio_action == 'freeze':
        snap = freeze(pit.read(args.input), pit.read(args.plan), registry=registry)
        bt.atomic_export(args.output,snap)
        print(f"组合快照 SHA-256 {snap['snapshot_sha256']}")
        return
    snap = open_snapshot(args.snapshot, registry=registry)
    result = replay(snap, registry=registry)
    if args.portfolio_action == 'replay':
        bt.atomic_export(args.output,result)
        for name, book in result['books'].items():
            print(f"{name} {book['currency']} 净值 {book['summary']['final_nav']}，模拟成交 {book['summary']['fill_count']} 笔")
    elif pit.read(args.run) != result:
        raise ValueError('组合运行记录无法复现：输入、引擎、参数或结果不一致')
    else:
        print(f"PASS 组合快照、引擎和完整运行一致；SHA-256 {result['run_sha256']}")
