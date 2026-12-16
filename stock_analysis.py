"""Single-stock, read-only research. Outputs describe scenarios, never orders."""
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import analysis_data as data
import analysis_signals as signals
import backtest
import market_data
import research_data

POLICY = 'trend-review-v1'


def weight(value):
    if value is None:
        return None
    v = data.number(value)
    if not 0 <= v <= 100 or v.as_tuple().exponent < -4:
        raise ValueError('仓位须为 0–100 的百分比，最多四位小数')
    return v


def scenarios(votes, facts, metrics, today, current, cap):
    """A conservative entry checklist. Price exits never depend on earnings availability."""
    blockers = []
    if votes != 3:
        blockers.append('三项趋势条件未全部满足')
    event = facts['earnings_date']
    if not event or data.iso(event) < today:
        blockers.append('下一次财报日期未确认')
    elif (data.iso(event) - today).days <= 3:
        blockers.append('未来三天内有财报，等待披露后重新分析')
    if any(facts[k] is None for k in data.FACTS):
        blockers.append('盈利、增长、毛利率或估值数据不完整')
    elif (facts['eps_ttm'] <= 0 or facts['gross_margin_pct'] <= 0
          or min(facts['revenue_yoy_pct'], facts['eps_yoy_pct']) < 0):
        blockers.append('盈利、营收增长或毛利率未通过筛选')
    if facts['pe_rank_pct'] is not None and facts['pe_rank_pct'] >= 90:
        blockers.append('市盈率处于所给历史样本的最高一成')
    if metrics['rsi14'] >= 75:
        blockers.append('RSI 达到 75，暂缓追涨')
    if cap == 0:
        blockers.append('仓位上限为零')

    flat = 'WAIT' if blockers else 'BUY'
    held = 'SELL' if votes == 0 else ('REDUCE' if votes == 1 else 'HOLD')
    reason = ['趋势条件全部失效', '只剩一项趋势条件', '仍满足两项趋势条件', '三项趋势条件均满足'][votes]
    if cap == 0 and held != 'SELL':
        held, reason = 'SELL', '仓位上限为零'
    target = None
    if current is not None:
        if current == 0:
            target = cap if flat == 'BUY' else 0
        else:
            target = 0 if held == 'SELL' else (current / 2 if held == 'REDUCE' else current)
            if cap is not None and target > cap:
                target = cap
                reason += '，当前仓位超过设定上限'
                held = 'REDUCE' if cap else 'SELL'
    return dict(policy=POLICY, eligible_count=votes, flat=flat, held=held,
                entry_blockers=blockers, held_reason=reason,
                current_weight_pct=current, max_weight_pct=cap, target_weight_pct=target,
                selected=None if current is None else (flat if current == 0 else held))


def analyze(db, symbol, *, mode='local', source=None, facts=None,
            current_weight_pct=None, max_weight_pct=None, tiger_paper=None, now=None):
    symbol = data.ticker(symbol)
    current, cap = weight(current_weight_pct), weight(max_weight_pct)
    if mode not in ('local', 'online', 'demo') or (mode != 'local' and (source is not None or facts is not None)):
        raise ValueError('仅本地模式允许指定行情源和补充基本面')
    if source is not None and (not isinstance(source, str) or not re.fullmatch('[a-z0-9][a-z0-9_-]{0,39}', source)):
        raise ValueError('行情来源标签无效')
    if tiger_paper is not None and (current is not None or mode == 'online'):
        raise ValueError('老虎模拟仓位仅供离线分析，不能同时手填仓位')
    market = symbol[:2]
    if mode == 'demo':
        if symbol != 'US:DEMO':
            raise ValueError('合成示例仅允许 US:DEMO')
        window = data.demo()
        today = data.iso(window.days[-1])
        source, calendar, facts = 'synthetic', '合成工作日', window.facts
    else:
        if symbol == 'US:DEMO':
            raise ValueError('请在合成示例中使用 US:DEMO')
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(ZoneInfo(market_data.MARKET_TZ[market])).date()
        sessions, calendar = market_data.expected_sessions(symbol, None, 252, now=now)
        if not sessions:
            raise ValueError(f'无法确认完整交易日。{calendar}')
        source = source or market_data.DEFAULT_SOURCE[market]
        if mode == 'online':
            window = data.online(symbol, sessions, today, now)
            facts = window.facts
        else:
            try:
                window = data.local(db, symbol, source, sessions, today)
            except sqlite3.Error:
                raise ValueError('行情库无法读取，请检查本地数据库') from None
            data.check_prices(window, sessions)
    prices, days = window.closes, window.days
    position_source = 'manual' if current is not None else None
    if tiger_paper is not None:
        from tiger_paper import research_weight
        current, position_source = research_weight(
            tiger_paper, symbol, days[-1], prices[-1], now,
            synthetic=mode == 'demo' or source == 'synthetic')
        if position_source == 'tiger_paper_observation':
            window.warnings.append('老虎模拟资产与持仓为分次查询，仓位仅供估算，文件不能证明账户身份或采样同步')
        else:
            window.warnings.append('仓位来自本地老虎模拟文件，仅完成字段校验，未验证账户或券商数据')
    financials = data.fundamentals(facts, symbol, today, days[-1], prices[-1])
    metrics = signals.indicators(prices, window.highs, window.lows)
    history = signals.signals(symbol, days, prices)
    decisions = scenarios(list(history[-1].values()).count('eligible'), financials, metrics, today, current, cap)
    if mode == 'local':
        window.warnings.append('本地仅有收盘价，无法计算 ATR 和 ADX')
    if len(days) < 34:
        window.warnings.append('部分指标尚在预热，完整 MACD 信号需要 34 日')
    if financials['pe_samples'] < 20:
        window.warnings.append('历史市盈率样本不足 20 条，不计算分位')
    series = [dict(day=d, close=c,
                   ma5=signals.average(prices[i-5:i]) if i >= 5 else None,
                   ma20=signals.average(prices[i-20:i]) if i >= 20 else None)
              for i, (d, c) in enumerate(zip(days, prices), 1)]
    report = dict(schema_version=1, symbol=symbol, mode=mode, source=source, basis='raw',
                  currency='USD' if market == 'US' else 'CNY', calendar=calendar, as_of=days[-1],
                  review_day=today.isoformat(), synthetic=mode == 'demo' or source == 'synthetic',
                  executable=False, position_source=position_source, prices=series, indicators=metrics, fundamentals=financials,
                  facts_source='manual' if mode == 'local' and facts is not None else (source if facts else None),
                  disclosures=window.filings, warnings=window.warnings, decision=decisions,
                  signals={name: dict(params=params, status=history[-1][name], previous=history[-2][name])
                           for name, params in signals.DEFAULTS.items()},
                  backtest=signals.replay(symbol, days, prices, history))
    # Normalize Decimal values once so CLI and HTTP expose the same JSON contract.
    result = json.loads(json.dumps(report, default=lambda x: float(format(x, '.12g')), allow_nan=False))
    result['report_sha256'] = research_data.fingerprint(result)
    return result


def add_parser(commands):
    p = commands.add_parser('analyze', help='单股研究，默认只读本地缓存')
    p.add_argument('symbol', nargs='?', help='MU、US:MU 或 CN:600519')
    options = p.add_mutually_exclusive_group()
    options.add_argument('--online', action='store_true', help='显式请求美股行情、概览、财报及日历')
    options.add_argument('--demo', action='store_true', help='仅用 US:DEMO 合成数据')
    p.add_argument('--source')
    p.add_argument('--facts', type=Path, help='当前基本面 JSON，仅限本地缓存模式')
    position = p.add_mutually_exclusive_group()
    position.add_argument('--tiger-paper', type=Path, help='本地老虎模拟仓位或只读采集文件，仅限离线')
    position.add_argument('--weight', help='当前持仓占组合的百分比，空仓填 0')
    p.add_argument('--cap', help='研究场景的单股仓位上限百分比')
    p.add_argument('--output', type=Path, help='新建 JSON 报告')
    p.add_argument('--json', action='store_true', help='直接打印 JSON')


def main(args):
    if not args.symbol and not args.demo:
        raise ValueError('请提供股票代码或使用 --demo')
    result = analyze(args.db, args.symbol or 'US:DEMO',
                     mode='demo' if args.demo else ('online' if args.online else 'local'),
                     source=args.source, facts=research_data.read(args.facts) if args.facts else None,
                     current_weight_pct=args.weight, max_weight_pct=args.cap, tiger_paper=args.tiger_paper)
    if args.output:
        backtest.atomic_export(args.output, result)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if result['synthetic']:
        print('合成示例，不代表真实行情。')
    last, stats, decision = result['prices'][-1], result['indicators'], result['decision']
    print(f"{result['symbol']} | {result['source']} | {last['day']} 收盘 {last['close']} {result['currency']}")
    print(f"MA5 {stats['ma5']:.2f} · MA20 {stats['ma20']:.2f} · 20 日动量 {stats['momentum_pct']:+.2f}%")
    for name, signal in result['signals'].items():
        print(f"{name}  {signal['previous']} → {signal['status']}")
    print(f"空仓 {decision['flat']} · 已持有 {decision['held']}（{decision['held_reason']}）")
    if decision['selected']:
        print(f"当前仓位 {decision['current_weight_pct']}%")
        target = decision['target_weight_pct']
        print(f"所选场景 {decision['selected']} · 研究目标仓位 " + ('未设定' if target is None else f'{target}%'))
    for line in decision['entry_blockers'] + result['warnings']:
        print('· ' + line)
    print('仅供研究，未连接券商。完整数据可用 --json 查看。')
