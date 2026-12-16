"""Bounded read-only inputs for single-stock research. No brokerage dependencies."""
import csv
import io
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal as D, InvalidOperation
from math import sin

import backtest
import market_data as market

FACTS = ('eps_ttm', 'forward_pe', 'revenue_yoy_pct', 'eps_yoy_pct', 'gross_margin_pct')


@dataclass
class Window:
    days: list[str]
    closes: list[D]
    highs: list[D] | None = None
    lows: list[D] | None = None
    facts: dict = field(default_factory=dict)
    filings: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def ticker(value):
    if not isinstance(value, str):
        raise ValueError('请填写股票代码')
    value = value.strip().upper()
    if ':' not in value:
        value = ('CN:' if value.isdigit() else 'US:') + value
    if not re.fullmatch(r'US:[A-Z][A-Z0-9]{0,7}(?:[.-][A-Z])?|CN:[0-9]{6}', value):
        raise ValueError('请输入 MU、US:MU 或 CN:600519 等代码')
    return value


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, D)) or len(str(value)) > 48:
        raise ValueError('数字格式无效')
    try:
        result = D(str(value))
    except InvalidOperation:
        raise ValueError('数字格式无效') from None
    if not result.is_finite() or abs(result.as_tuple().exponent) > 32 or result.copy_abs() > 10**12:
        raise ValueError('数值超出范围')
    return result


def iso(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d', value):
        raise ValueError('日期须为 YYYY-MM-DD')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError('日期无效') from None


def fundamentals(raw, symbol, today, last, close):
    """Validate current evidence separately from the historical price window."""
    out = dict.fromkeys((*FACTS, 'period_end', 'observed_on', 'earnings_date', 'pe', 'pe_rank_pct'))
    out['pe_samples'] = 0
    if raw is None:
        return out
    allowed = {*FACTS, 'symbol', 'observed_on', 'period_end', 'earnings_date', 'pe_history'}
    if not isinstance(raw, dict) or raw.keys() - allowed or raw.get('symbol') != symbol:
        raise ValueError('基本面字段或股票代码不匹配')
    observed = iso(raw.get('observed_on'))
    if not iso(last) <= observed <= today:
        raise ValueError('基本面采集日须在最近完整交易日至今天之间')
    out['observed_on'] = observed.isoformat()
    if raw.get('earnings_date') is not None:
        event = iso(raw['earnings_date'])
        if not observed <= event <= observed + timedelta(days=180):
            raise ValueError('须提供未来 180 天内的财报日期')
        out['earnings_date'] = event.isoformat()
    if any(raw.get(k) is not None for k in FACTS):
        period = iso(raw.get('period_end'))
        if period > observed or (today - period).days > 150:
            raise ValueError('财务报告期过旧或在未来')
        out['period_end'] = period.isoformat()
        for key in FACTS:
            if raw.get(key) is not None:
                out[key] = number(raw[key])
        if (out['gross_margin_pct'] or 0) > 100:
            raise ValueError('毛利率超出范围')
        if (out['eps_ttm'] or 0) > 0:
            out['pe'] = close / out['eps_ttm']
        if (out['forward_pe'] or 0) <= 0:
            out['forward_pe'] = None
    history = raw.get('pe_history', {})
    if not isinstance(history, dict) or len(history) > 1260:
        raise ValueError('市盈率历史须为日期到正数的映射，最多 1260 条')
    samples = []
    for day, value in history.items():
        pe = number(value)
        if iso(day) >= iso(last) or pe <= 0:
            raise ValueError('市盈率样本须为行情日前的正值')
        samples.append(pe)
    out['pe_samples'] = len(samples)
    if len(samples) >= 20 and out['pe'] is not None:
        out['pe_rank_pct'] = D(100) * sum(p <= out['pe'] for p in samples) / len(samples)
    return out


def local(path, symbol, source, sessions, today):
    if not path.is_file():
        raise ValueError('找不到行情库，请先同步日线或选择合成示例')
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        first = conn.execute(
            "SELECT min(day) FROM bars WHERE symbol=? AND source=? AND basis='raw' AND day BETWEEN ? AND ?",
            (symbol, source, sessions[0], sessions[-1])).fetchone()[0]
        if not first:
            raise ValueError(f'{symbol} 在所选来源中没有近期未复权日线，请先同步')
        days, prices, _, _, _ = backtest.load_series(
            conn, symbol, source, first, sessions[-1],
            calendar=lambda *_: ([s for s in sessions if s >= first], 'verified'))
        window = Window(days, prices)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='disclosures'").fetchone():
            window.filings = [dict(day=d, kind=k, title=t, source=s) for d, k, t, s in conn.execute(
                'SELECT filing_day,kind,title,source FROM disclosures WHERE symbol=? AND filing_day<=? '
                'ORDER BY filing_day DESC, doc_id DESC LIMIT 5', (symbol, today.isoformat()))]
        return window


def _quarter(items, period):
    by_date = {item['fiscalDateEnding']: item for item in items}
    if len(by_date) != len(items) or max(by_date) != period:
        raise ValueError('报告期重复或概览与最新季度不一致')
    previous = [v for day, v in by_date.items() if 350 <= (iso(period) - iso(day)).days <= 380]
    return by_date[period], previous[0] if len(previous) == 1 else None


def _growth(current, previous, field):
    if previous and (prior := number(previous[field])) > 0:
        return (number(current[field]) / prior - 1) * 100
    return None


def _enrich(window, symbol, today, key):
    code = symbol[3:].replace('.', '-')
    facts = {'symbol': symbol, 'observed_on': today.isoformat()}
    window.facts = facts

    def get(function):
        result = market.av_get({'function': function, 'symbol': code}, key)
        if not isinstance(result, dict) or str(result.get('Symbol', result.get('symbol'))).replace('.', '-') != code:
            raise ValueError('返回标的不匹配')
        return result

    # Optional endpoints may be unavailable on some subscriptions. Fail closed on entry.
    errors = (ValueError, KeyError, TypeError, AttributeError, csv.Error, ArithmeticError)
    try:
        raw = market.av_get({'function': 'EARNINGS_CALENDAR', 'symbol': code, 'horizon': '6month'}, key)
        events = [iso(r['reportDate']) for r in csv.DictReader(io.StringIO(raw))
                  if r['symbol'].replace('.', '-') == code]
        facts['earnings_date'] = min(d for d in events if today <= d <= today + timedelta(days=180)).isoformat()
    except errors:
        window.warnings.append('财报日历缺失或未覆盖该标的')
    try:
        data = get('OVERVIEW')
        period = data['LatestQuarter']
        if data['Currency'] != 'USD' or not 0 <= (today - iso(period)).days <= 150:
            raise ValueError('概览过期或币种不符')
        facts['period_end'] = period
        for field, key_name in [('eps_ttm', 'DilutedEPSTTM'), ('forward_pe', 'ForwardPE')]:
            if data.get(key_name) not in (None, '', 'None', '-'):
                facts[field] = number(data[key_name])
    except errors:
        window.warnings.append('公司概览缺失、过期或币种异常')
        return
    try:
        now, old = _quarter(get('INCOME_STATEMENT')['quarterlyReports'], period)
        if now['reportedCurrency'] != 'USD' or (old and old['reportedCurrency'] != 'USD'):
            raise ValueError('币种不一致')
        revenue = number(now['totalRevenue'])
        if revenue > 0 and number(now['grossProfit']) <= revenue:
            facts['gross_margin_pct'] = number(now['grossProfit']) / revenue * 100
        facts['revenue_yoy_pct'] = _growth(now, old, 'totalRevenue')
    except errors:
        window.warnings.append('季度利润表未覆盖同一报告期或币种')
    try:
        now, old = _quarter(get('EARNINGS')['quarterlyEarnings'], period)
        if iso(now['reportedDate']) > today or (old and iso(old['reportedDate']) > today):
            raise ValueError('报告尚未发布')
        facts['eps_yoy_pct'] = _growth(now, old, 'reportedEPS')
    except errors:
        window.warnings.append('季度 EPS 数据不完整或报告期不匹配')


def check_prices(window, sessions):
    days = window.days
    if len(days) < 21:
        raise ValueError('需要至少 21 个连续完整交易日的收盘价')
    if days != sessions[-len(days):]:
        raise ValueError(f'日线存在缺口或未更新至 {sessions[-1]}，不使用旧行情')
    if any(abs(b / a - 1) >= D('0.35') for a, b in zip(window.closes, window.closes[1:])):
        raise ValueError('未复权行情跳变达到 35%，请核对公司行动')


def online(symbol, sessions, today, now):
    if not symbol.startswith('US:'):
        raise ValueError('联网分析仅支持美股，A 股请选择本地缓存')
    key = os.getenv('STOCKLAB_AV_KEY', '')
    series = {}

    def get(query, api_key):
        data = market.av_get(query, api_key)
        if isinstance(data, dict) and isinstance(data.get('Time Series (Daily)'), dict):
            series.update(data['Time Series (Daily)'])
        return data

    def validate(code, day, value, currency):
        iso(day)
        return code, day, backtest.bounded_decimal_price(number(value), day), currency

    rows, _ = market.us_bars(symbol[3:], validate, end=sessions[-1], now=now, key=key, get=get,
                             sessions=lambda *_a, **_k: (sessions, 'verified'))
    days = [row[1] for row in rows]
    window = Window(days, [row[2] for row in rows])
    check_prices(window, sessions)
    try:
        highs = [number(series[d]['2. high']) for d in days]
        lows = [number(series[d]['3. low']) for d in days]
        if any(not 0 < lo <= c <= hi for lo, c, hi in zip(lows, window.closes, highs)):
            raise ValueError('高低价冲突')
        window.highs, window.lows = highs, lows
    except (ValueError, KeyError, TypeError):
        window.warnings.append('高低价缺失或冲突，省略 ATR 和 ADX')
    _enrich(window, symbol, today, key)
    return window


def demo():
    """Fictional security, dates and fundamentals, independent of the local clock."""
    first = date(2025, 1, 6)
    days = [first + timedelta(days=i) for i in range(140) if i % 7 < 5]
    values = [D(str(round(75 + i * .22 + 4 * sin(i / 6) + 1.7 * sin(i / 2), 2))) for i in range(len(days))]
    facts = dict(symbol='US:DEMO', observed_on=days[-1].isoformat(), period_end='2025-03-31',
                 earnings_date=(days[-1] + timedelta(days=2)).isoformat(), eps_ttm=4,
                 forward_pe=19, revenue_yoy_pct=18, eps_yoy_pct=23, gross_margin_pct=43,
                 pe_history={d.isoformat(): 17 + i % 10 for i, d in enumerate(days[:-1])})
    return Window([d.isoformat() for d in days], values, [p + 1 for p in values],
                  [p - 1 for p in values], facts=facts)
