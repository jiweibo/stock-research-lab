"""Single-symbol, close-only research simulation. No brokerage or network."""
import csv
import json
import os
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING

import market_data as m

ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10000)
CENT = Decimal('0.01')


@dataclass(frozen=True)
class Settings:
    lookback: int
    capital: Decimal
    lot: int
    fee: Decimal
    sell_fee: Decimal
    min_fee: Decimal
    slip: Decimal


def bounded_decimal(text, field, lo, hi):
    try:
        v = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f'{field} 须为有效数字') from exc
    if not v.is_finite() or not lo <= v <= hi or max(0, -v.as_tuple().exponent) > 6:
        raise ValueError(f'{field} 须在 {lo}–{hi} 之间，最多 6 位小数')
    return v


def config(args, market):
    if not 2 <= args.lookback <= 250:
        raise ValueError('--lookback 须在 2–250 之间')
    lot = args.lot if args.lot is not None else {'CN': 100, 'US': 1}[market]
    if not 1 <= lot <= 100000:
        raise ValueError('--lot 须在 1–100000 之间')
    return Settings(
        args.lookback, bounded_decimal(args.capital, '--capital', 1, 1000000000000), lot,
        bounded_decimal(args.fee_bps, '--fee-bps', 0, 1000),
        bounded_decimal(args.sell_fee_bps, '--sell-fee-bps', 0, 1000),
        bounded_decimal(args.min_fee, '--min-fee', 0, 1000000),
        bounded_decimal(args.slippage_bps, '--slippage-bps', 0, 1000),
    )


def read_blocks(path, days):
    if path is None:
        return {}
    allowed = set(days)
    blocks = {}
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        if sorted(reader.fieldnames or []) != ['buy', 'date', 'sell']:
            raise ValueError('成交限制 CSV 必须包含 date,buy,sell，1 允许 / 0 禁止')
        for row in reader:
            day, buy, sell = row['date'], row['buy'], row['sell']
            if day not in allowed or day in blocks or buy not in ('0', '1') or sell not in ('0', '1') or None in row:
                raise ValueError(f'成交限制 CSV 第 {reader.line_num} 行：交易日须在区间内且不重复，买卖只填 0 或 1')
            blocks[day] = (buy == '1', sell == '1')
    return blocks


def load_series(conn, ticker, source, start, end, calendar=m.completed_sessions):
    days, calendar_label = calendar(ticker, start, end)
    if not days:
        raise ValueError(f'无法确认回测交易日：{calendar_label}')
    rows = {day: (close, currency) for day, close, currency in conn.execute(
        "SELECT day,close,currency FROM bars WHERE symbol=? AND source=? AND basis='raw' AND day BETWEEN ? AND ?",
        (ticker, source, start, end))}
    missing = [day for day in days if day not in rows]
    if missing:
        sample = ', '.join(missing[:8])
        raise ValueError(f'缺少 {len(missing)} 个应有交易日收盘价（{sample}）；不跨缺口模拟成交')
    nominal = {'CN': 'CNY', 'US': 'USD'}[ticker[:2]]
    if {rows[day][1] for day in days} != {nominal}:
        raise ValueError(f'回测仅接受同一币种 {nominal}，不会自动换汇')
    closes = []
    for day in days:
        p = bounded_decimal_price(rows[day][0], day)
        if closes and abs(p / closes[-1] - ONE) >= Decimal('0.35'):
            raise ValueError(f'{day} 未复权涨跌达到 35%，请核对拆股、分红或行情；本版不自动修复')
        closes.append(p)
    excluded = sorted(set(rows) - set(days))
    return days, closes, nominal, calendar_label, excluded


def bounded_decimal_price(text, day):
    try:
        p = Decimal(text)
        if p.is_finite() and Decimal('0.000000000001') <= p <= Decimal('1000000000000'):
            return p
    except InvalidOperation:
        pass
    raise ValueError(f'{day} 收盘价无效')


def charge(gross, sell, c):
    fee = max(c.min_fee, gross * c.fee / BPS) + (gross * c.sell_fee / BPS if sell else ZERO)
    return fee.quantize(CENT, rounding=ROUND_CEILING)


def affordable(cash, price, c):
    """Max number of whole lots including fees; monotone binary search."""
    per_lot = price * c.lot
    lo, hi = 0, int(cash // per_lot)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        gross = mid * per_lot
        if gross + charge(gross, False, c) <= cash:
            lo = mid
        else:
            hi = mid - 1
    return lo * c.lot


def simulate(days, closes, indices, c, blocks, rule, signals, actions=None):
    cash, shares = c.capital, 0
    peak, dd = cash, ZERO
    total_fee = total_gross = slippage_cost = ZERO
    fills = missed = 0
    ledger, equity = [], []
    intent = None
    action_log, dividends = [], {}
    for i in indices:
        day, close = days[i], closes[i]
        if actions is not None:
            for action in actions.get(day, ()):
                old_shares = shares
                if action['kind'] == 'split':
                    shares, remainder = divmod(shares * action['numerator'],action['denominator'])
                    if remainder:
                        raise ValueError(f'{day} 拆股产生碎股；本模型不估算碎股现金')
                    change = dict(before_shares=old_shares,after_shares=shares)
                else:
                    credited = shares * Decimal(action['cash_per_share'])
                    pay_day = action['pay_day']
                    dividends[pay_day] = dividends.get(pay_day,ZERO) + credited
                    change = dict(eligible_shares=shares,receivable=credited,pay_day=pay_day)
                action_log.append(dict(date=day,action_id=action['id'],kind=action['kind'],**change))
            if day in dividends:
                payment = dividends.pop(day)
                cash += payment
                action_log.append(dict(date=day,kind='dividend_payment',cash_credit=payment))
        if intent is not None:
            signal_day, side = intent
            sell = side == 'SELL'
            can_buy, can_sell = blocks.get(day, (True, True))
            fill = close * (ONE + (-c.slip if sell else c.slip) / BPS)
            qty = shares if sell else affordable(cash, fill, c)
            gross = qty * fill
            fee = charge(gross, sell, c) if qty else ZERO
            status = 'FILLED'
            if not (can_sell if sell else can_buy):
                status = 'BLOCKED'
            elif qty == 0:
                status = 'INSUFFICIENT_CASH'
            elif sell and cash + gross - fee < 0:
                status = 'INSUFFICIENT_CASH_FOR_SELL_FEE'
            if status == 'FILLED':
                shares += -qty if sell else qty
                cash += gross - fee if sell else -(gross + fee)
                total_gross += gross
                total_fee += fee
                slippage_cost += abs(fill - close) * qty
                fills += 1
            else:
                missed += 1
            ledger.append(dict(signal_date=signal_day, execution_date=day, side=side, status=status,
                               reference_close=close, execution_price=fill if status == 'FILLED' else None,
                               shares=qty if status == 'FILLED' else 0,
                               fee=fee if status == 'FILLED' else ZERO,
                               gross=gross if status == 'FILLED' else ZERO,
                               cash_after=cash, position_after=shares))
        nav = cash + shares * close + sum(dividends.values(),ZERO)
        peak = max(peak, nav)
        dd = max(dd, ONE - nav / peak)
        equity.append(dict(date=day, close=close, equity=nav, cash=cash, shares=shares))
        if actions is not None:
            equity[-1]['dividend_receivable'] = sum(dividends.values(),ZERO)
        # Today's close is used only after today's potential fill. Order expires after one try.
        want = rule(i, signals)
        intent = None
        if want is not None and want != bool(shares):
            intent = (day, 'BUY' if want else 'SELL')
    if intent is not None:
        ledger.append(dict(signal_date=intent[0], execution_date=None, side=intent[1],
                           status='OUTSIDE_WINDOW', reference_close=None, execution_price=None,
                           shares=0, fee=ZERO, gross=ZERO, cash_after=cash, position_after=shares))
    return dict(summary=dict(initial_equity=c.capital, end_equity=equity[-1]['equity'],
                             return_pct=(equity[-1]['equity'] / c.capital - ONE) * 100,
                             max_drawdown_pct=dd * 100, gross_turnover=total_gross,
                             turnover_pct=total_gross / c.capital * 100, fees=total_fee,
                             modeled_slippage_cost=slippage_cost, fill_count=fills,
                             missed_execution_count=missed, final_shares=shares),
                ledger=ledger, equity=equity,
                **({'corporate_action_log':action_log} if actions is not None else {}))


def run_model(days, closes, c, split_day, blocks, actions=None, signal_closes=None):
    split = next((i for i, day in enumerate(days) if day >= split_day), len(days))
    if split < c.lookback + 1 or len(days) - split < 2:
        raise ValueError('样本内须至少为均线日数 + 1 个交易日，样本外须至少有 2 个交易日')
    signals = {}
    rolling = ZERO
    signal_closes = closes if signal_closes is None else signal_closes
    for i, close in enumerate(signal_closes):
        rolling += close
        if i >= c.lookback:
            rolling -= signal_closes[i - c.lookback]
        if i >= c.lookback - 1:
            signals[i] = close * c.lookback > rolling
    def trend(i, values):
        return values.get(i)

    def benchmark(i, values):
        return True if i in values else None
    result = {}
    for name, a, b in (('in_sample', 0, split), ('out_of_sample', split, len(days))):
        idx = range(a, b)
        result[name] = dict(start=days[a], end=days[b - 1], sessions=len(idx),
                            strategy=simulate(days, closes, idx, c, blocks, trend, signals, actions),
                            buy_and_hold=simulate(days, closes, idx, c, blocks, benchmark, signals, actions))
    return result


def atomic_write(output, write):
    output = output.expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=output.parent,
                                         prefix='.stocklab-backtest-', delete=False) as f:
            tmp = f.name
            write(f)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, output)
        except FileExistsError as exc:
            raise FileExistsError(f'回测文件已存在，不覆盖：{output}') from exc
    finally:
        if tmp:
            os.unlink(tmp)


def atomic_export(output, report):
    def write(file):
        json.dump(report, file, ensure_ascii=False, indent=2, default=str, allow_nan=False)
        file.write('\n')

    atomic_write(output, write)


def print_report(report):
    print(f"{report['symbol']} | {report['currency']} | {report['source']}/raw | {report['calendar']}")
    c = report['settings']
    print(f"研究模拟，非真实成交。日线收盘信号，最早下一交易日收盘模拟成交；每段起始资金 {c['capital']}。")
    if report['excluded_price_dates']:
        print('未使用非已完成交易日价格：' + ', '.join(report['excluded_price_dates'][:8]))
    print('区间\t模型\t收益率\t最大回撤\t累计成交额/本金\t总费用\t成交数')
    for key, label in (('in_sample', '样本内'), ('out_of_sample', '样本外')):
        segment = report['segments'][key]
        print(f"{label}：{segment['start']} 至 {segment['end']}（{segment['sessions']} 个交易日）")
        for key2, label2 in (('strategy', '趋势'), ('buy_and_hold', '买入持有')):
            s = segment[key2]['summary']
            print(f"{label}\t{label2}\t{s['return_pct']:+.2f}%\t{s['max_drawdown_pct']:.2f}%\t"
                  f"{s['turnover_pct']:.2f}%\t{s['fees']:.2f}\t{s['fill_count']}")
    print('期末按收盘价估值，不强制平仓；未验证成交通道或公司行动。')
