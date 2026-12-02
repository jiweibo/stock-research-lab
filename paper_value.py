"""Read-only mark-to-market for the current local paper portfolio."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path
from zoneinfo import ZoneInfo

import market_data as m
from paper_costs import money, SCALE

LOOKBACK_DAYS = 90
JUMP = Decimal('0.35')


def sources(cn, us):
    chosen = {'CN': m.DEFAULT_SOURCE['CN'] if cn is None else cn,
              'US': m.DEFAULT_SOURCE['US'] if us is None else us}
    if any(not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,39}', s) for s in chosen.values()):
        raise ValueError('行情来源标签须为 1–40 位小写字母、数字、下划线或连字符')
    return chosen


def utc(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')


def local_day(market, now):
    return now.astimezone(ZoneInfo(m.MARKET_TZ[market])).date()


def quote_window(code, now):
    today = local_day(code[:2], now)
    cal, label = m.session_calendar(code)
    if cal is None:
        return None, None, None, label
    try:
        if not cal.first_session.date() <= today <= cal.last_session.date():
            return None, None, None, f'{label} 日历不覆盖估值日期'
        start = max(today - timedelta(days=LOOKBACK_DAYS), cal.first_session.date())
        # The current calendar day is not necessarily a session; prior days are not
        # blindly trusted either. Check the close for each actual session.
        eligible, closed, ready_at = [], None, None
        for session in cal.sessions_in_range(start.isoformat(), today.isoformat()):
            close = cal.session_close(session)
            if close > now:
                continue
            day = session.date().isoformat()
            closed, ready_at = day, close + m.CLOSE_BUFFER
            if ready_at <= now:
                eligible.append(day)
        return eligible, closed, utc(ready_at) if ready_at else None, label
    except Exception as exc:
        return None, None, None, f'{label} 日历不可用（{type(exc).__name__}）'


def quote_price(text):
    try:
        val = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if (val.is_finite() and Decimal('0.000000000001') <= val <= Decimal('1000000000000')
            and len(val.as_tuple().digits) <= 40 and val.as_tuple().exponent >= -80):
        return val
    return None


def inspect_quote(conn, code, source, currency, trade_day, now, schedule):
    eligible, closed, ready, label = schedule(code, now)
    expected = eligible[-1] if eligible else None
    report = dict(source=source, basis='raw', calendar=label, expected_day=expected,
                  latest_closed_day=closed, latest_close_ready_at_utc=ready,
                  waiting_on_close_buffer=bool(closed and closed != expected),
                  quote_day=None, close=None, quote_currency=None, cache_written_at_utc=None,
                  sessions_behind=None, market_value=None, unrealized_pnl=None)
    if not eligible:
        return dict(report, status='UNKNOWN_CALENDAR', reason='无法确认可用于估值的交易日')
    if conn is None:
        return dict(report, status='NO_PRICE_DB', reason='行情库不存在，保留持仓成本')
    lo = eligible[0]
    rows = {day:(price,ccy,updated) for day,price,ccy,updated in conn.execute(
        "SELECT day,close,currency,imported_at FROM bars "
        "WHERE source=? AND basis='raw' AND symbol=? AND day BETWEEN ? AND ? ORDER BY day",
        (source,code,lo,expected))}
    latest = next((day for day in reversed(eligible) if day in rows), None)
    if latest is None:
        older = conn.execute(
            "SELECT 1 FROM bars WHERE source=? AND basis='raw' AND symbol=? AND day<? LIMIT 1",
            (source,code,lo)).fetchone()
        if older:
            return dict(report, status='OUTSIDE_LOOKBACK', reason=f'最近 {LOOKBACK_DAYS} 天无可核对收盘价，旧缓存未用于估值')
        return dict(report, status='MISSING_QUOTE', reason='选定来源没有可用未复权日线')
    raw, ccy, updated = rows[latest]
    val = quote_price(raw)
    report.update(quote_day=latest, close=format(val,'f') if val is not None else None,
                  quote_currency=ccy, cache_written_at_utc=updated,
                  sessions_behind=len(eligible)-1-eligible.index(latest))
    if ccy != currency:
        return dict(report, status='CURRENCY_MISMATCH', reason=f'报价币种 {ccy} 与账本 {currency} 不同')
    if val is None:
        return dict(report, status='INVALID_QUOTE', reason='缓存收盘价无效')
    if latest != expected:
        return dict(report, status='STALE_QUOTE', reason='缺最近应到收盘价；旧价仅供参考')
    if trade_day and trade_day > latest:
        return dict(report, status='TRADE_AFTER_QUOTE', reason='最近模拟成交晚于报价所属交易日')
    if len(eligible) >= 2:
        prev = rows.get(eligible[-2])
        prior = quote_price(prev[0]) if prev and prev[1] == currency else None
        if prior is not None:
            with localcontext() as ctx:
                ctx.prec = 100
                if abs(val - prior) >= JUMP * prior:
                    return dict(report, status='SUSPECT_RAW_JUMP',
                                reason='相邻未复权日线跳变达 35%，请核对拆股或行情')
    return dict(report, status='FRESH', reason='使用最近应到的已完成交易日收盘价')


def build(ledger, prices, chosen, seq, digest, now=None, schedule=quote_window):
    now = now or datetime.now(timezone.utc)
    # This is a current-positions valuation, not a historical account replay.
    for market, day in ledger.last_day.items():
        if day > local_day(market, now).isoformat():
            raise ValueError(f'{market} 账本模拟日期 {day} 晚于该市场当前日期；不能混用时点估值')
    costs = ledger.costs.costs()
    last_trade = {fill['symbol']:fill['day'] for fill in ledger.costs.fills}
    groups = {ccy:dict(cash_balance=money(value), total_positions=0, priced_positions=0,
                       book_cost_total=0, book_cost_unpriced=0, market_value_subtotal=0,
                       unrealized_pnl_subtotal=0) for ccy,value in ledger.cash.items()}
    positions = []
    for code, qty in sorted(ledger.pos.items()):
        if not qty:
            continue
        market = code[:2]
        currency = 'CNY' if market == 'CN' else 'USD'
        cost = costs[code]
        group = groups[currency]
        group['total_positions'] += 1
        group['book_cost_total'] += cost
        row = inspect_quote(prices, code, chosen[market], currency, last_trade.get(code), now, schedule)
        if row['status'] == 'FRESH':
            with localcontext() as ctx:
                ctx.prec = len(str(qty)) + 100
                marked = int((Decimal(row['close'])*qty*SCALE).to_integral_value(rounding=ROUND_HALF_UP))
            unrealized = marked - cost
            group['priced_positions'] += 1
            group['market_value_subtotal'] += marked
            group['unrealized_pnl_subtotal'] += unrealized
            row.update(market_value=money(marked), unrealized_pnl=money(unrealized))
        else:
            group['book_cost_unpriced'] += cost
        positions.append(dict(symbol=code, currency=currency, shares=qty, book_cost=money(cost),
                              latest_trade_day=last_trade.get(code), **row))
    for ccy, group in groups.items():
        priced, total = group['priced_positions'], group['total_positions']
        complete = priced == total
        group['coverage'] = 'COMPLETE' if complete else 'PARTIAL' if priced else 'NO_VALUATION'
        group['unpriced_positions'] = total - priced
        group['estimated_account_value'] = (money(ledger.cash[ccy] + group['market_value_subtotal'])
                                            if complete else None)
        for k in ('book_cost_total','book_cost_unpriced','market_value_subtotal','unrealized_pnl_subtotal'):
            group[k] = money(group[k]) if priced or not total or k.startswith('book_cost') else None
    return dict(schema_version=1, evaluated_at_utc=utc(now), ledger_seq=seq, ledger_digest=digest,
                quote_basis='raw', quote_sources=chosen,
                synthetic_source_selected='synthetic' in chosen.values(), close_buffer_minutes=int(m.CLOSE_BUFFER.total_seconds()//60),
                price_db_available=prices is not None, simulated_market_days=ledger.last_day,
                groups=groups, positions=positions)


def read_current(ledger, path, chosen, seq, digest, require_path=False):
    path = Path(path).expanduser()
    if not path.is_file():
        if require_path or path.exists() or path.is_symlink():
            raise ValueError(f'找不到行情数据库文件：{path}')
        return build(ledger, None, chosen, seq, digest)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        cols = {r[1] for r in conn.execute('PRAGMA table_info(bars)')}
        if not {'symbol','source','basis','day','close','currency','imported_at'} <= cols:
            raise ValueError('不是兼容的 Stock Research Lab 行情数据库；未修改文件')
        return build(ledger, conn, chosen, seq, digest)


def print_report(report):
    print(f"本地模拟持仓估值 | {report['evaluated_at_utc']} | 未复权日线；不含假设的卖出费用")
    if report['synthetic_source_selected']:
        print('所选来源含合成数据，不代表真实行情。')
    if not report['price_db_available']:
        print('默认行情库未创建；持仓仍显示账面成本。')
    print('标的\t股数\t本币成本\t收盘价 / 日期\t应到交易日\t市值\t未实现盈亏\t状态')
    for r in report['positions']:
        quote = f"{r['close']} {r['quote_currency']} / {r['quote_day']}" if r['close'] else '—'
        buffer = f"；{r['latest_closed_day']} 已收盘，缓冲至 {r['latest_close_ready_at_utc']}" if r['waiting_on_close_buffer'] else ''
        print(f"{r['symbol']}\t{r['shares']}\t{r['book_cost']} {r['currency']}\t{quote}\t"
              f"{r['expected_day'] or '—'}\t{r['market_value'] or '—'}\t{r['unrealized_pnl'] or '—'}\t"
              f"{r['reason']}（{r['source']}；{r['calendar']}）{buffer}")
    for currency, g in report['groups'].items():
        print(f"{currency} 现金 {g['cash_balance']} | 已估价 {g['priced_positions']}/{g['total_positions']} | "
              f"未估价账面成本 {g['book_cost_unpriced']}")
        if g['estimated_account_value'] is not None:
            print(f"  持仓市值 {g['market_value_subtotal']} | 未实现盈亏 {g['unrealized_pnl_subtotal']} | "
                  f"现金加持仓市值 {g['estimated_account_value']}")
        elif g['market_value_subtotal'] is not None:
            print(f"  仅已估价持仓小计：市值 {g['market_value_subtotal']} | 未实现盈亏 {g['unrealized_pnl_subtotal']}；"
                  "未提供账户总值")
        else:
            print('  无可用估值；未提供账户总值')
    print('币种不合并。不核对公司行动、交易费用或真实成交；非实盘净值。')
