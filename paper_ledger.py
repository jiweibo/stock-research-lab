"""Local-only, manually matched limit-order ledger. No network or brokerage."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import deque
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from market_data import session_calendar
from paper_costs import CostBook, SCALE, money
import paper_exports

APP_ID = 0x534C5042
VERSION = 1
EMPTY_HEAD = '0' * 64
CURRENCIES = {'CN': 'CNY', 'US': 'USD'}
MARKET_REFERENCE = {'CN': 'CN:600519', 'US': 'US:IBM'}
OPEN = {'OPEN', 'PARTIAL'}
SCHEMA = """
CREATE TABLE checkpoint (
  singleton INTEGER PRIMARY KEY CHECK (singleton=1),
  seq INTEGER NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE events (
  seq INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL, payload TEXT NOT NULL, logged_at TEXT NOT NULL, digest TEXT NOT NULL
);
"""


def amount(value, field, positive=False):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,4})?', value):
        raise ValueError(f'{field} 须为非负金额，最多 12 位整数和 4 位小数')
    whole, _, fraction = value.partition('.')
    units = int(whole) * SCALE + int(fraction.ljust(4, '0'))
    if positive and units == 0:
        raise ValueError(f'{field} 须大于 0')
    return units


def token(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', value):
        raise ValueError('订单编号或操作编号须为 1–80 位字母、数字、点、下划线或连字符')
    return value


def ticker(value):
    if not isinstance(value, str):
        raise ValueError('模拟标的须为文本')
    v = value.strip().upper()
    if not re.fullmatch(r'(?:CN:[0-9]{6}|US:[A-Z0-9][A-Z0-9.\-]{0,19})', v):
        raise ValueError('模拟账本仅接受 CN:600519 或 US:IBM 形式的标的')
    return v


def trade_day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('模拟日期须为 YYYY-MM-DD')
    return value


def check_session(code, day):
    cal, label = session_calendar(code)
    if cal is None:
        raise ValueError(f'无法确认模拟交易日：{label}')
    try:
        is_trading = cal.is_session(day)
    except ValueError as exc:
        raise ValueError(f'{label} 日历未覆盖 {day}') from exc
    if not is_trading:
        raise ValueError(f'{day} 不是 {label} 交易日')


def quantity(value):
    if type(value) is not int or not 1 <= value <= 100_000_000:
        raise ValueError('股数须为 1–100000000 之间的整数')
    return value


def validate_event(kind, args):
    fields = {
        'fund': ('currency','amount'),
        'order': ('order_id','day','symbol','side','quantity','limit','fee_cap'),
        'fill': ('order_id','day','quantity','price','fee'),
        'cancel': ('order_id','day'),
        'advance': ('market','day'),
    }
    if not isinstance(args, dict) or kind not in fields or set(args) != set(fields[kind]):
        raise ValueError('模拟流水字段错误')
    if 'day' in args:
        trade_day(args['day'])
    if 'order_id' in args:
        token(args['order_id'])
    if 'symbol' in args and ticker(args['symbol']) != args['symbol']:
        raise ValueError('模拟流水标的格式错误')
    if 'quantity' in args:
        quantity(args['quantity'])
    if (('currency' in args and args['currency'] not in CURRENCIES.values()) or
            ('market' in args and args['market'] not in MARKET_REFERENCE) or
            ('side' in args and args['side'] not in ('buy','sell'))):
        raise ValueError('模拟流水市场、币种或买卖方向错误')
    for k in {'limit','amount','price','fee','fee_cap'} & args.keys():
        minimum = 0 if k in ('fee','fee_cap') else 1
        if type(args[k]) is not int or not minimum <= args[k] < 10**16:
            raise ValueError('模拟流水金额错误')


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(prev, seq, req, kind, payload, logged):
    return hashlib.sha256(dumps([prev,seq,req,kind,payload,logged]).encode('utf-8')).hexdigest()


def initialize(path):
    if os.path.lexists(path):
        raise ValueError(f'文件已存在，未覆盖：{path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.stocklab-paper-', dir=path.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(name)) as c, c:
            c.executescript(SCHEMA)
            c.execute(f'PRAGMA application_id={APP_ID}')
            c.execute(f'PRAGMA user_version={VERSION}')
            c.execute('INSERT INTO checkpoint VALUES (1,0,?)', (EMPTY_HEAD,))
        try:
            os.link(name, path)
        except FileExistsError as exc:
            raise ValueError(f'文件已存在，未覆盖：{path}') from exc
    finally:
        os.unlink(name)


def connect(path, write=False):
    if not path.is_file():
        raise ValueError('未找到模拟账本，请先运行 paper init')
    conn = sqlite3.connect(path.resolve().as_uri() + ('?mode=rw' if write else '?mode=ro'),
                           uri=True, timeout=10)
    try:
        if conn.execute('PRAGMA application_id').fetchone()[0] != APP_ID:
            raise ValueError('不是 Stock Research Lab 的模拟账本；未修改文件')
        if conn.execute('PRAGMA user_version').fetchone()[0] != VERSION:
            raise ValueError('不支持此模拟账本版本；未修改文件')
        return conn
    except Exception:
        conn.close()
        raise


class Ledger:
    def __init__(self):
        self.cash = dict.fromkeys(CURRENCIES.values(), 0)
        self.funded = dict.fromkeys(CURRENCIES.values(), 0)
        self.costs = CostBook()
        self.pos = {}
        self.orders = {}
        self.last_day = {}
        self.cn_buys = {}

    def move_day(self, market, day):
        if day < self.last_day.get(market, ''):
            raise ValueError(f'{market} 模拟日期不能早于最近操作 {self.last_day[market]}')
        if market == 'CN' and day != self.last_day.get(market):
            self.cn_buys.clear()
        self.last_day[market] = day

    def reservations(self):
        cash, shares = dict.fromkeys(CURRENCIES.values(), 0), {}
        for order in self.orders.values():
            if order['status'] not in OPEN:
                continue
            remaining = order['quantity'] - order['filled']
            if order['side'] == 'buy':
                cash[order['currency']] += remaining * order['limit'] + order['fee_cap'] - order['fees']
            else:
                code = order['symbol']
                shares[code] = shares.get(code, 0) + remaining
        return cash, shares

    def sellable(self, code):
        return self.pos.get(code, 0) - self.cn_buys.get(code, 0)

    def apply(self, kind, args, seq, request):
        validate_event(kind, args)
        if kind == 'fund':
            cur = args['currency']
            self.cash[cur] += args['amount']
            self.funded[cur] += args['amount']
            return
        if kind == 'advance':
            self.move_day(args['market'], args['day'])
            return
        if kind == 'order':
            order_id, code, side = args['order_id'], args['symbol'], args['side']
            if order_id in self.orders:
                raise ValueError('模拟订单编号已存在；重试请使用原操作编号和参数')
            self.move_day(code[:2], args['day'])
            currency = CURRENCIES[code[:2]]
            cash, shares = self.reservations()
            if side == 'buy':
                required = args['quantity'] * args['limit'] + args['fee_cap']
                if self.cash[currency] - cash[currency] < required:
                    raise ValueError(f'{currency} 可用模拟资金不足（含未成交订单预留）')
            elif self.sellable(code) - shares.get(code, 0) < args['quantity']:
                raise ValueError('可卖模拟股数不足（含已预留股数及 A 股当日买入锁定）')
            self.orders[order_id] = {**args, 'currency':currency, 'filled':0, 'fees':0,
                                     'status':'OPEN', 'last_day':args['day']}
            return
        o = self.orders.get(args['order_id'])
        if o is None:
            raise ValueError('模拟订单不存在')
        if o['status'] not in OPEN:
            raise ValueError('模拟订单已结束，不接受新的成交或撤单')
        code, cur = o['symbol'], o['currency']
        self.move_day(code[:2], args['day'])
        if kind == 'cancel':
            o.update(status='CANCELED', last_day=args['day'])
            return
        if kind != 'fill':
            raise ValueError('无效的模拟事件类型')
        qty, price, fee = args['quantity'], args['price'], args['fee']
        if qty > o['quantity'] - o['filled']:
            raise ValueError('模拟成交股数超过未成交股数')
        if o['fees'] + fee > o['fee_cap']:
            raise ValueError('累计模拟费用超过订单费用预算')
        gross, buy = qty * price, o['side'] == 'buy'
        if (buy and price > o['limit']) or (not buy and price < o['limit']):
            raise ValueError('模拟成交价格不符合订单限价')
        if buy:
            self.cash[cur] -= gross + fee
            self.pos[code] = self.pos.get(code, 0) + qty
            if code.startswith('CN:'):
                self.cn_buys[code] = self.cn_buys.get(code, 0) + qty
        else:
            if gross < fee or self.sellable(code) < qty:
                raise ValueError('费用超过成交额或可卖股数不足')
            self.cash[cur] += gross - fee
            self.pos[code] -= qty
        self.costs.fill(seq, request, o, args)
        o['filled'] += qty
        o['fees'] += fee
        o['last_day'] = args['day']
        o['status'] = 'FILLED' if o['filled'] == o['quantity'] else 'PARTIAL'

    def snapshot(self):
        return dict(cash={k:money(v) for k,v in sorted(self.cash.items())},
                    positions={k:v for k,v in sorted(self.pos.items()) if v})

    def economics_snapshot(self):
        return dict(cost_basis={code:money(cost) for code,cost in self.costs.costs().items() if cost},
                    realized_pnl={cur:money(value) for cur,value in self.costs.totals(
                        CURRENCIES,self.costs.realized).items()})

    def verify(self):
        cash, shares = self.reservations()
        if any(v < cash[k] for k,v in self.cash.items()) or any(
                self.sellable(k) < shares.get(k,0) for k in self.pos):
            raise ValueError('账本预留资金或持仓与流水不一致')
        if self.costs.quantities() != self.pos:
            raise ValueError('FIFO 批次股数与模拟持仓不一致')
        inventory, realized = (self.costs.totals(CURRENCIES, values)
                               for values in (self.costs.costs(),self.costs.realized))
        for cur in inventory:
            if self.cash[cur] + inventory[cur] != self.funded[cur] + realized[cur]:
                raise ValueError(f'{cur} 现金 + 持仓成本与累计入金 + 已实现盈亏不一致')

    def status(self):
        funds, shares = self.reservations()
        return dict(cash={k:dict(balance=money(v), reserved=money(funds[k]), available=money(v-funds[k]))
                          for k,v in sorted(self.cash.items())},
                    positions={k:dict(total=v, reserved=shares.get(k,0), locked=self.cn_buys.get(k,0),
                                      available=self.sellable(k)-shares.get(k,0))
                               for k,v in sorted(self.pos.items()) if v},
                    last_simulated_day=self.last_day, reconciliation_snapshot=self.snapshot(),
                    economics=self.costs.view(CURRENCIES), economics_snapshot=self.economics_snapshot(),
                    orders=[{**o,'limit':money(o['limit']),'fee_cap':money(o['fee_cap']),'fees':money(o['fees']),
                             'unfilled':o['quantity']-o['filled'],
                             'open_remaining':o['quantity']-o['filled'] if o['status'] in OPEN else 0}
                            for o in self.orders.values()])


def replay(conn, log_limit=0):
    state = Ledger()
    previous, count, log = EMPTY_HEAD, 0, deque(maxlen=log_limit)
    head = conn.execute('SELECT seq,digest FROM checkpoint WHERE singleton=1').fetchone()
    for seq, req, kind, payload, logged, saved in conn.execute('SELECT seq,request_id,kind,payload,logged_at,digest FROM events ORDER BY seq'):
        try:
            want = digest(previous,seq,req,kind,payload,logged)
            if seq != count + 1 or saved != want:
                raise ValueError('流水序号或校验值不符')
            args = json.loads(payload)
            state.apply(kind, args, seq, req)
            previous, count = want, seq
            if log_limit:
                log.append(dict(seq=seq, request_id=req, kind=kind, payload=args, logged_at=logged))
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise ValueError(f'模拟流水第 {seq} 条无法核对：{exc}') from exc
    if head != (count, previous):
        raise ValueError('模拟流水末尾与检查点不符；未确认账本完整性')
    state.verify()
    return state, count, previous, list(log)


def record(conn, request_id, kind, payload, calendar=check_session):
    token(request_id)
    validate_event(kind, payload)
    body = dumps(payload)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        state, count, prev, _ = replay(conn)
        old = conn.execute('SELECT seq,kind,payload FROM events WHERE request_id=?',(request_id,)).fetchone()
        if old:
            if old[1:] != (kind,body):
                raise ValueError('操作编号已被其他参数使用；未重复记账')
            return old[0], True
        if kind in ('order','fill','cancel','advance'):
            if kind == 'order':
                code = payload['symbol']
            elif kind == 'advance':
                code = MARKET_REFERENCE[payload['market']]
            else:
                order = state.orders.get(payload['order_id'])
                if order is None:
                    raise ValueError('模拟订单不存在')
                code = order['symbol']
            calendar(code,payload['day'])
        seq = count + 1
        state.apply(kind, payload, seq, request_id)
        state.verify()
        logged = datetime.now(timezone.utc).isoformat(timespec='microseconds')
        hashed = digest(prev,seq,request_id,kind,body,logged)
        conn.execute('INSERT INTO events VALUES (?,?,?,?,?,?)',(seq,request_id,kind,body,logged,hashed))
        conn.execute('UPDATE checkpoint SET seq=?,digest=? WHERE singleton=1',(seq,hashed))
    return seq, False


def snapshot_value(value, field, signed=False):
    pattern = ('-?' if signed else '') + r'[0-9]{1,32}(?:\.[0-9]{1,4})?'
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f'{field} 须是金额字符串（最多四位小数）')
    negative = value.startswith('-')
    integer, _, fraction = value.lstrip('-').partition('.')
    units = int(integer) * SCALE + int(fraction.ljust(4,'0'))
    return money(-units if negative else units)


def expected_snapshot(path):
    with path.open(encoding='utf-8-sig') as source:
        data = json.load(source)
    if isinstance(data, dict) and 'reconciliation_snapshot' in data:
        basic = data['reconciliation_snapshot']
        extra = data.get('economics_snapshot', {})
        if not isinstance(basic,dict) or not isinstance(extra,dict) or set(extra)-{'cost_basis','realized_pnl'}:
            raise ValueError('预期快照结构错误')
        data = {**basic, **extra}
    core = {'cash','positions'}
    if not isinstance(data,dict) or not core <= data.keys() or data.keys()-core-{'cost_basis','realized_pnl'}:
        raise ValueError('预期快照须含 cash（CNY、USD）及 positions（标的到整数股数）')
    cash, pos = data['cash'], data['positions']
    if not isinstance(cash,dict) or set(cash) != set(CURRENCIES.values()) or not isinstance(pos,dict):
        raise ValueError('预期快照须含 CNY、USD 金额字符串和持仓对象')
    positions = {}
    for k,v in pos.items():
        if type(v) is not int or v < 0 or ticker(k) != k:
            raise ValueError('预期持仓的代码须为大写，股数须为非负整数')
        if v:
            positions[k] = v
    result = dict(cash={k:snapshot_value(v,'预期余额') for k,v in cash.items()}, positions=positions)
    if 'cost_basis' in data:
        costs = data['cost_basis']
        if not isinstance(costs,dict) or any(ticker(k) != k for k in costs):
            raise ValueError('预期 cost_basis 须按大写标的列出金额字符串')
        result['cost_basis'] = {k:v for k,v in
                                ((k,snapshot_value(v,'预期持仓成本')) for k,v in costs.items()) if v != '0.0000'}
    if 'realized_pnl' in data:
        pnl = data['realized_pnl']
        if not isinstance(pnl,dict) or set(pnl) != set(CURRENCIES.values()):
            raise ValueError('预期 realized_pnl 须含 CNY、USD 金额字符串')
        result['realized_pnl'] = {k:snapshot_value(v,'预期已实现盈亏',signed=True) for k,v in pnl.items()}
    return result


def add_parser(commands, paper_db):
    paper = commands.add_parser('paper', help='本地模拟交易账本，不联网或发送订单')
    paper.add_argument('--paper-db', type=Path, default=paper_db)
    actions = paper.add_subparsers(dest='paper_action', required=True)
    actions.add_parser('init', help='初始化独立的模拟数据库')
    funding = actions.add_parser('fund', help='增加模拟余额，不涉及真钱')
    funding.add_argument('currency', choices=('CNY','USD'))
    funding.add_argument('amount')
    order = actions.add_parser('order', help='记入一笔本地模拟限价单')
    order.add_argument('order_id')
    order.add_argument('symbol')
    order.add_argument('side', choices=('buy','sell'))
    order.add_argument('quantity', type=int)
    order.add_argument('--limit', required=True)
    order.add_argument('--fee-cap', default='0', help='该订单所有模拟成交的费用上限，本币')
    fill = actions.add_parser('fill', help='手工记入全量或部分模拟成交')
    fill.add_argument('order_id')
    fill.add_argument('quantity', type=int)
    fill.add_argument('--price', required=True)
    fill.add_argument('--fee', default='0')
    cancel = actions.add_parser('cancel', help='撤销未成交余量，保留既有成交')
    cancel.add_argument('order_id')
    advance = actions.add_parser('advance', help='推进单个市场的模拟时钟，不产生交易')
    advance.add_argument('market', choices=('CN','US'))
    for cmd in (funding,order,fill,cancel,advance):
        cmd.add_argument('--request-id', required=True, help='此操作的重试编号，不同操作使用不同编号')
    for cmd in (order,fill,cancel,advance):
        cmd.add_argument('--day', required=True, help='模拟日期 YYYY-MM-DD')
    status = actions.add_parser('status', help='查看现金、预留、持仓和模拟订单')
    status.add_argument('--json', action='store_true')
    events = actions.add_parser('events', help='输出最近的已核对模拟流水，金额使用万分之一货币单位')
    events.add_argument('--limit', type=int, default=30)
    check = actions.add_parser('reconcile', help='重放流水核对账本，可额外对比预期快照')
    check.add_argument('--expect', type=Path)
    pnl = actions.add_parser('pnl', help='查看持仓成本与已实现盈亏（FIFO）')
    pnl.add_argument('--json', action='store_true')
    export = actions.add_parser('export', help='导出单张 CSV 或整包 ZIP（只读账本）')
    export.add_argument('--table', choices=('all',*paper_exports.TABLES), default='all')
    export.add_argument('--output', type=Path, required=True)
    value = actions.add_parser('value', help='用本地未复权收盘价估值当前模拟持仓')
    risk = actions.add_parser('risk', help='查看分币种现金、集中度和报价覆盖')
    risk.add_argument('--top', type=int, default=3, help='集中度排名显示几只，默认 3')
    for view in (value,risk):
        view.add_argument('--prices-db', type=Path, help='独立行情 SQLite；默认使用项目行情库')
        view.add_argument('--cn-source', help='A 股行情源标签，默认 akshare-tx')
        view.add_argument('--us-source', help='美股行情源标签，默认 alpha-vantage')
        view.add_argument('--json', action='store_true')


def payload_from(args, kind):
    if kind == 'fund':
        return dict(currency=args.currency, amount=amount(args.amount,'入账金额',True))
    if kind == 'advance':
        return dict(market=args.market, day=trade_day(args.day))
    common = dict(order_id=token(args.order_id), day=trade_day(args.day))
    if kind == 'order':
        common.update(symbol=ticker(args.symbol), side=args.side, quantity=quantity(args.quantity),
                      limit=amount(args.limit,'限价',True), fee_cap=amount(args.fee_cap,'费用预算'))
    elif kind == 'fill':
        common.update(quantity=quantity(args.quantity), price=amount(args.price,'模拟成交价',True),
                      fee=amount(args.fee,'模拟费用'))
    return common


def run(args, research_default):
    target = args.paper_db.expanduser()
    if args.db != research_default:
        raise ValueError('模拟账本请用 paper --paper-db，不使用 --db')
    if target.resolve() == research_default.resolve():
        raise ValueError('模拟账本必须与行情数据库分开')
    kind = args.paper_action
    if kind == 'init':
        initialize(target)
        print(f'已创建本地模拟账本：{target}')
        return
    if kind in ('fund','order','fill','cancel','advance'):
        with closing(connect(target, write=True)) as conn:
            seq, repeat = record(conn,token(args.request_id),kind,payload_from(args,kind))
        print(f"本地模拟流水 #{seq}：{'此前已记录，未重复记账' if repeat else '已记录'}")
        return
    if kind == 'events' and not 1 <= args.limit <= 1000:
        raise ValueError('--limit 须在 1–1000 之间')
    with closing(connect(target)) as conn:
        conn.execute('BEGIN')
        ledger, count, head, log = replay(conn,args.limit if kind=='events' else 0)
    if kind == 'reconcile':
        if args.expect:
            expected = expected_snapshot(args.expect)
            actual = {**ledger.snapshot(), **ledger.economics_snapshot()}
            mismatches = [f'{group}.{key} 预期 {expected[group].get(key,0)}，实际 {actual[group].get(key,0)}'
                          for group in expected for key in sorted(set(expected[group]) | set(actual[group]))
                          if expected[group].get(key,0) != actual[group].get(key,0)]
            if mismatches:
                raise ValueError('模拟对账不一致：' + '；'.join(mismatches))
        print(f'PASS 模拟流水 {count} 条，账本重放一致' + ('；预期快照一致' if args.expect else '；未与外部快照比对'))
    elif kind == 'export':
        paper_exports.save(args.output, args.table, paper_exports.rows(ledger,CURRENCIES), count, head)
        print(f'已导出模拟账本（流水 #{count}）：{args.output}')
    elif kind in ('value','risk'):
        import paper_value
        prices = (args.prices_db or research_default).expanduser()
        if prices.resolve() == target.resolve() or (prices.is_file() and prices.samefile(target)):
            raise ValueError('行情库与模拟账本必须是不同文件')
        view = paper_value.read_current(ledger, prices, paper_value.sources(args.cn_source,args.us_source),
                                        count, head, require_path=args.prices_db is not None)
        renderer = paper_value.print_report
        if kind == 'risk':
            import paper_risk
            view = paper_risk.build(view, ledger, args.top)
            renderer = paper_risk.print_report
        if args.json:
            print(json.dumps(view,ensure_ascii=False,indent=2))
        else:
            renderer(view)
    elif kind == 'pnl':
        view = ledger.costs.view(CURRENCIES)
        if args.json:
            print(json.dumps(view,ensure_ascii=False,indent=2))
        else:
            print('本地模拟盈亏 | FIFO | 按币种分列，不含未实现盈亏')
            for cur, realized in view['realized_by_currency'].items():
                print(f'{cur} 已实现：{realized}')
            print('标的\t币种\t股数\t持仓成本\t每股成本\t已实现盈亏')
            for code,r in view['positions'].items():
                print(f"{code}\t{r['currency']}\t{r['quantity']}\t{r['cost_basis']}\t"
                      f"{r['average_cost'] or '—'}\t{r['realized_pnl']}")
    elif kind == 'events':
        print(json.dumps(dict(amount_unit='1/10000 local currency', events=log),ensure_ascii=False,indent=2))
    else:
        view = ledger.status()
        if args.json:
            print(json.dumps(view,ensure_ascii=False,indent=2))
        else:
            print('本地模拟账本（非真实资金或持仓）')
            print('模拟日期：' + (' | '.join(f'{k} {v}' for k,v in sorted(ledger.last_day.items())) or '尚无'))
            for k,v in view['cash'].items():
                print(f"{k} 余额 {v['balance']} | 预留 {v['reserved']} | 可用 {v['available']}")
            for k,v in view['positions'].items():
                print(f"{k} 持仓 {v['total']} | 预留 {v['reserved']} | 当日锁定 {v['locked']} | 可卖 {v['available']}")
            for o in view['orders']:
                print(f"{o['order_id']} {o['symbol']} {o['side']} {o['status']} | 成交 {o['filled']}/{o['quantity']} | 待成交 {o['open_remaining']}")
