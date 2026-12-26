"""Walk-forward calibration of the MU trend-review price rules; offline and read-only."""
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import analysis_data as analysis_data
import trend_policy as policy
import backtest
import research_admission as admission
import portfolio
import portfolio_evaluation
import portfolio_evaluation_report
import research_data as pit
import strategies

D = Decimal
ZERO = D(0)
ONE = D(1)
COMBINED_HISTORY = policy.HISTORY
DEFAULT_TRAIN = 126
DEFAULT_TEST = 21
DEFAULT_HOLDOUT = 126
DEFAULT_LOOKBACK = 756


class TrendReviewPriceOnly(strategies.Strategy):
    """Adapter between the common policy and the portfolio signal contract."""

    history_length = COMBINED_HISTORY
    policy_sources = policy.SOURCES
    policy_version = policy.VERSION
    policy_scope = 'price_only'
    raw_price_only = True

    def __init__(self, params):
        required = {'sma_lookback', 'dual_fast', 'dual_slow', 'momentum_lookback',
                    'rsi_period', 'rsi_max', 'reduce_exposure'}
        allowed = required | {'reduce_mode', 'reduce_target_exposure', 'max_exposure'}
        if not isinstance(params, dict) or not required <= params.keys() <= allowed:
            raise ValueError('trend_review_price_only 参数字段无效')
        self.config = policy.PolicyConfig(scope='price_only', **{'max_exposure': '1', **params})
        if self.config.max_exposure is None:
            raise ValueError('回放须有明确的 max_exposure')
        self.models = self.config.models()

    def generate(self, context):
        if context.exposures is None:
            raise ValueError('trend_review_price_only 需要组合当前敞口上下文')
        output = {}
        for ident, values in context.history.items():
            current = context.exposures[ident]
            if len(values) < self.config.required:
                output[ident] = strategies.Signal(None, 'warming_up')
                continue
            ctx = policy.price_context(self.config, ident, values, current, models=self.models)
            decision = policy.evaluate_policy(self.config, ctx)
            target = None if decision['selected'] == 'HOLD' else decision['target_exposure']
            output[ident] = strategies.Signal(target, decision['status'])
        return output


class TrendReviewTotalReturn(TrendReviewPriceOnly):
    """Same policy on the PIT total-return index. Trades still use raw closes."""

    raw_price_only = False
    policy_scope = 'total_return_signals'
    require_action_source = True


class BuyAndHold(strategies.Strategy):
    """Buy once on the first eligible decision and retain the position."""

    history_length = 1

    def __init__(self, params):
        if params != {}:
            raise ValueError('buy_and_hold 的 params 须为空对象')

    def generate(self, context):
        if context.exposures is None:
            raise ValueError('buy_and_hold 需要组合当前敞口上下文')
        return {
            ident: strategies.Signal(ONE, 'buy_and_hold_entry')
            if context.exposures[ident] <= ZERO
            else strategies.Signal(None, 'buy_and_hold_hold')
            for ident in context.history
        }


def register_strategies(result):
    result.register('trend_review_price_only', TrendReviewPriceOnly)
    result.register('trend_review_total_return', TrendReviewTotalReturn)
    result.register('buy_and_hold', BuyAndHold)


def registry():
    result = strategies.StrategyRegistry()
    register_strategies(result)
    return result


def evaluation_config(holdout_start, *, train_sessions=DEFAULT_TRAIN,
                      test_sessions=DEFAULT_TEST, objective='sharpe',
                      legacy_reduce_factor='0.5', transition_reduce_factor='0.5',
                      fixed_target_exposure='0.5', rsi_period=14, rsi_max='75', max_exposure='1',
                      total_return=False):
    trend = 'trend_review_total_return' if total_return else 'trend_review_price_only'
    common = {
        'sma_lookback': 20,
        'dual_fast': 5,
        'dual_slow': 20,
        'momentum_lookback': 20,
        'rsi_period': rsi_period,
        'rsi_max': str(rsi_max),
        'max_exposure': str(max_exposure),
    }
    return {
        'schema_version': 1,
        'markets': ['US'],
        'candidates': [
            {
                'id': 'trend-review-v1-total-return' if total_return else 'trend-review-v1-price-only',
                'name': trend,
                'params': {
                    **common,
                    'reduce_mode': 'legacy_half',
                    'reduce_exposure': str(legacy_reduce_factor),
                },
            },
            {
                'id': 'trend-review-v1-transition-once',
                'name': trend,
                'params': {
                    **common,
                    'reduce_mode': 'transition_once',
                    'reduce_exposure': str(transition_reduce_factor),
                },
            },
            {
                'id': 'trend-review-v1-fixed-target',
                'name': trend,
                'params': {
                    **common,
                    'reduce_mode': 'fixed_target',
                    'reduce_exposure': '0.5',
                    'reduce_target_exposure': str(fixed_target_exposure),
                },
            },
            {'id': 'sma', 'name': 'sma', 'params': {}, 'grid': {'lookback': [10, 20, 40, 60]}},
            {'id': 'dual-sma', 'name': 'dual_sma', 'params': {'fast': 5},
             'grid': {'slow': [20, 40, 60]}},
            {'id': 'momentum', 'name': 'momentum', 'params': {},
             'grid': {'lookback': [10, 20, 40, 60]}},
            {'id': 'buy-and-hold', 'name': 'buy_and_hold', 'params': {}},
        ],
        'validation': {
            'train_sessions': train_sessions,
            'test_sessions': test_sessions,
            'holdout_start': holdout_start,
            'objective': objective,
        },
    }

def _synthetic_evidence(source):
    if source != 'synthetic':
        raise ValueError('直接传入价格仅限 synthetic，正式校准必须核验准入指纹')
    return dict(mode='synthetic', policy='test_only', admission_sha256=None, executable=False)


def build_snapshot(symbol, days, closes, source, **kwargs):
    """Compatibility helper for in-memory synthetic tests only."""
    return _build_snapshot(symbol, days, closes, source, _synthetic_evidence(source), **kwargs)


def _build_snapshot(symbol, days, closes, source, evidence, *, fee_bps='5', sell_fee_bps='0',
                   min_fee='0', slippage_bps='5', capital='100000', schedule=None):
    """Build a price-only PIT snapshot; availability is conservatively assumed at close."""
    if symbol != 'US:MU':
        raise ValueError('Single Stock Strategy Calibration V1 当前仅支持 US:MU')
    if len(days) != len(closes) or len(days) < 2 or days != sorted(set(days)):
        raise ValueError('MU 行情日期与收盘价长度、顺序或数量无效')
    source = pit.token(source)
    instrument = dict(id='mu', market='US', currency='USD', calendar_symbol=symbol)
    schedule = schedule or pit.sessions
    ticks, calendar_label = schedule(instrument, days[0], days[-1])
    if [tick['day'] for tick in ticks] != days:
        raise ValueError('MU 日线与交易日历不一致；拒绝填补或跳过缺失交易日')
    listing_source = 'mu-listing-assumption'
    # Bind the action audit to the existing snapshot and evaluation hashes.
    action_source = evidence['admission_sha256'] or 'synthetic-no-actions'
    dataset = {
        'schema_version': 1,
        'instruments': [instrument],
        'listings': [{
            'instrument_id': 'mu', 'listing_id': 'mu', 'symbol': symbol,
            'from_day': days[0], 'until_day': None, 'source': listing_source,
            'available_at': ticks[0]['close_at'],
        }],
        'prices': [
            {
                'instrument_id': 'mu', 'day': day, 'close': format(close, 'f'),
                'source': source, 'available_at': tick['close_at'],
            }
            for day, close, tick in zip(days, closes, ticks)
        ],
        'facts': [],
        'actions': [dict(event, source=action_source) for event in evidence.get('events', [])
                    if days[0] <= event['effective_day'] <= days[-1]],
    }
    plan = {
        'start': days[0],
        'end': days[-1],
        'price_source': source,
        'listing_source': listing_source,
        'action_source': action_source,
        'books': {
            'US': {
                'capital': str(capital),
                'weights': {'mu': '1'},
                'rebalance_every': 1,
                'strategy': {'name': 'fixed_weight', 'params': {}},
                'fee_bps': str(fee_bps),
                'sell_fee_bps': str(sell_fee_bps),
                'min_fee': str(min_fee),
                'slippage_bps': str(slippage_bps),
                'blocks': [],
                'settlement_days': None,
            },
        },
    }
    return portfolio.freeze(dataset, plan, schedule=lambda *_: (ticks, calendar_label))


def calibrate_prices(symbol, days, closes, source, **kwargs):
    """In-memory prices never acquire formal provenance."""
    return _calibrate(symbol, days, closes, source, _synthetic_evidence(source), **kwargs)


def _calibrate(symbol, days, closes, source, evidence, *, train_sessions=DEFAULT_TRAIN,
                     test_sessions=DEFAULT_TEST, holdout_sessions=DEFAULT_HOLDOUT,
                     holdout_start=None, objective='sharpe', fee_bps='5',
                     sell_fee_bps='0', min_fee='0', slippage_bps='5',
                     capital='100000', legacy_reduce_factor='0.5',
                     transition_reduce_factor='0.5', fixed_target_exposure='0.5',
                     rsi_period=14, rsi_max='75', max_exposure='1', schedule=None):
    if not 2 <= train_sessions <= 1000 or not 2 <= test_sessions <= 250:
        raise ValueError('训练窗口须为 2–1000 日，验证窗口须为 2–250 日')
    if not 2 <= holdout_sessions <= 1000:
        raise ValueError('最终保留期须为 2–1000 个交易日')
    if objective not in ('sharpe', 'total_return'):
        raise ValueError('objective 须为 sharpe 或 total_return')
    minimum = (COMBINED_HISTORY - 1) + train_sessions + test_sessions + holdout_sessions + test_sessions
    if len(days) < minimum:
        raise ValueError(f'MU 价格历史不足：至少需要 {minimum} 个完整交易日，当前 {len(days)} 日')
    if holdout_start is None:
        holdout_start = days[-holdout_sessions]
    pit.day(holdout_start)
    if holdout_start not in days:
        raise ValueError('holdout_start 必须是 MU 本地交易日')
    snap = _build_snapshot(
        symbol, days, closes, source, evidence, fee_bps=fee_bps, sell_fee_bps=sell_fee_bps,
        min_fee=min_fee, slippage_bps=slippage_bps, capital=capital, schedule=schedule,
    )
    total_return = evidence['policy'] == 'total_return_v1'
    config = evaluation_config(
        holdout_start, train_sessions=train_sessions, test_sessions=test_sessions,
        objective=objective, legacy_reduce_factor=legacy_reduce_factor,
        transition_reduce_factor=transition_reduce_factor,
        fixed_target_exposure=fixed_target_exposure, rsi_period=rsi_period,
        rsi_max=rsi_max, max_exposure=max_exposure, total_return=total_return,
    )
    strategies_by_name = registry()
    result = portfolio_evaluation.evaluate(snap, config, registry=strategies_by_name)
    input_info = {
        'symbol': symbol,
        'source': source,
        'basis': 'raw',
        'currency': 'USD',
        'listing_history': 'assumed_current_mu_symbol_valid_for_entire_window; no historical ticker or delisting events supplied',
        'start': days[0],
        'end': days[-1],
        'sessions': len(days),
        'calendar': snap['clocks']['US']['calendar'],
        'price_availability': 'assumed_at_exchange_close; source publication timestamps and revisions are not retained',
        'fundamentals': 'not_available_point_in_time; no current facts were backfilled',
        'corporate_actions': ('synthetic; no action evidence' if source == 'synthetic' else
                              'PIT total-return index; cash dividends and split quantities in ledger' if total_return else
                              'independently cross-checked; no events in the calibration window'),
        'signal_basis': 'pit_total_return_index' if total_return else 'raw_close',
        'synthetic': evidence['mode'] == 'synthetic',
        'admission': evidence,
    }
    assumptions = {
        'scope': 'price_only',
        'position_cap': str(max_exposure),
        'listing': 'current MU symbol mapping is assumed valid throughout the sample',
        'combined_rule': 'trend-review-v1 price gates only; earnings calendar/date, EPS, forward PE, revenue/EPS growth, gross margin and historical PE rank are not evaluated',
        'entry': f'flat: BUY requires three trend votes, RSI{rsi_period} < {rsi_max} and a positive cap',
        'held': 'zero cap or zero votes SELL; one vote applies the configured reduction mode; otherwise HOLD subject to cap',
        'reduction_modes': {
            'legacy_half': {
                'factor': str(legacy_reduce_factor),
                'behavior': 'every one-vote decision multiplies current exposure by the factor',
            },
            'transition_once': {
                'factor': str(transition_reduce_factor),
                'behavior': 'reduce once when votes enter the one-vote state; hold while that state persists',
                'state_source': 'previous-session price history; no mutable replay state',
            },
            'fixed_target': {
                'target_exposure': str(fixed_target_exposure),
                'behavior': 'reduce to min(current exposure, target exposure); never increase exposure',
            },
        },
        'execution': 'decision after close; earliest next local session close; no same-close fills',
        'costs': {
            'capital': str(capital), 'fee_bps': str(fee_bps), 'sell_fee_bps': str(sell_fee_bps),
            'min_fee': str(min_fee), 'slippage_bps': str(slippage_bps),
        },
        'executable': False,
    }
    body = {
        'schema_version': 1,
        'symbol': symbol,
        'input': input_info,
        'assumptions': assumptions,
        'policies': {c['id']: strategies_by_name.create(dict(name=c['name'], params=c['params'])).config.metadata()
                     for c in config['candidates'] if c['name'] in ('trend_review_price_only', 'trend_review_total_return')},
        'config': config,
        'snapshot_sha256': snap['snapshot_sha256'],
        'evaluation': result,
        'executable': False,
    }
    report = dict(body, report_sha256=pit.fingerprint(body))
    return snap, report


def _metric(value, multiplier=ONE, suffix=''):
    if value is None:
        return '—'
    return f'{D(str(value)) * multiplier:.2f}{suffix}'


def _admission_label(report):
    evidence = report['input']['admission']
    if evidence['mode'] == 'synthetic':
        return 'SYNTHETIC · 合成测试，未获正式数据准入'
    basis = '总收益指数信号、原价成交' if evidence['policy'] == 'total_return_v1' else '原始收盘价信号'
    return (f"正式研究 · {basis} · 窗口内公司行动 {evidence['window_events']} 次 · "
            f"准入 SHA-256 {evidence['admission_sha256']}")


def _accounting(report):
    if report['input']['signal_basis'] == 'pit_total_return_index':
        return ('信号使用逐日总收益指数。成交和持仓估值使用原始收盘价。除息日确认应收，'
                '派息日转入现金，拆股调整持股数量。未扣股息税，未假设自动再投资。')
    return '仅计算价格收益，正式原价模式要求窗口内没有拆股和分红。'


def render_markdown(report):
    evaluation = report['evaluation']
    book = evaluation['books']['US']
    holdout = book['holdout']
    rows = [
        ('trend-review-v1-total-return', '总收益指数（连续减半 / Legacy 对照）')
        if report['input']['signal_basis'] == 'pit_total_return_index' else
        ('trend-review-v1-price-only', 'trend-review-v1-price-only（连续减半 / Legacy 对照）'),
        ('trend-review-v1-transition-once', 'Transition Once（状态转换时减仓一次）'),
        ('trend-review-v1-fixed-target', 'Fixed Target（固定目标仓位上限）'),
        ('sma', 'SMA（训练期选参）'),
        ('dual-sma', 'Dual SMA（训练期选参）'),
        ('momentum', 'Momentum（训练期选参）'),
        ('buy-and-hold', 'Buy & Hold'),
        ('benchmark', '固定权重基准（框架对照）'),
    ]
    lines = [
        '# MU Single Stock Strategy Calibration V1',
        '',
        '**研究范围：价格规则样本外校准；非投资建议、非交易信号。**',
        '',
        f"- {_admission_label(report)}",
        f"- 数据：{report['input']['source']} / 未复权收盘价，{report['input']['start']} 至 {report['input']['end']}，{report['input']['sessions']} 个交易日。",
        f"- 最终保留期：{holdout['evaluation']['start']} 至 {holdout['evaluation']['end']}（{holdout['evaluation']['sessions']} 个交易日）。",
        f"- 滚动验证：{len(book['walk_forward'])} 折；训练 {report['config']['validation']['train_sessions']} 日，验证 {report['config']['validation']['test_sessions']} 日。",
        f"- 参数选择目标：{report['config']['validation']['objective']}；每折独立空仓、独立初始资金。",
        "- Sharpe：日净值收益均值 / 样本标准差 × √252，无风险利率按 0 处理。",
        f"- 策略 {policy.VERSION} · price_only · 最大敞口 {report['assumptions']['position_cap']} · "
        f"源码 {evaluation['engine']['source_sha256']['trend_policy.py']}",
        f"- 结果指纹：{report['report_sha256']}",
        '',
        '## 最终独立保留期',
        '',
        '| 策略 | 选定参数 | 净收益 | 最大回撤 | Sharpe | 累计换手率 | 手续费（USD） | 滑点（USD） | 总成本（USD） |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    if report['input'].get('synthetic'):
        lines.insert(4, '> 测试警告：此报告使用合成价格，仅验证程序机制，不代表 MU 市场表现。')
    for ident, label in rows:
        item = holdout['results'].get(ident)
        if item is None:
            continue
        params = item.get('strategy', {}).get('params', {})
        metrics = item['metrics']
        lines.append(
            f"| {label} | {json.dumps(params, ensure_ascii=False, sort_keys=True)} "
            f"| {_metric(metrics.get('total_return'), D(100), '%')} "
            f"| {_metric(metrics.get('max_drawdown'), D(100), '%')} "
            f"| {_metric(metrics.get('sharpe'))} "
            f"| {_metric(metrics.get('turnover'), D(100), '%')} "
            f"| {_metric(metrics.get('fees'))} "
            f"| {_metric(metrics.get('slippage_cost'))} "
            f"| {_metric(metrics.get('trading_cost'))} |"
        )
    lines.extend(['', '## 滚动验证汇总', '',
                  '| 策略 | 折间复合收益 | 相对固定权重基准 | 胜过基准折数 |',
                  '|---|---:|---:|---:|'])
    summary = book['walk_forward_summary']
    for ident, label in rows:
        if ident not in summary:
            continue
        item = summary[ident]
        lines.append(
            f"| {label} | {_metric(item['compounded_return'], D(100), '%')} "
            f"| {_metric(item['excess_return'], D(100), '%')} "
            f"| {item['folds_above_benchmark']} / {len(book['walk_forward'])} |"
        )
    lines.extend([
        '',
        '## 研究边界与局限',
        '',
        '- **没有时点财务数据。** 本次只验证趋势、RSI 和仓位状态转换。财报日期、EPS、Forward PE、营收/EPS 同比、毛利率和历史 PE 分位均未参与历史开仓筛选；不能据此声称完整财务版 trend-review-v1 已通过验证。',
        f'- **公司行动。** {_accounting(report)} 假设 MU 代码在样本期持续有效。未验证历史上市状态。',
        '- **价格可用时点是假设。** 本地 bars 表只有导入时间，没有原始供应方发布时间和修订版本；快照将收盘价视为收盘时已可用。它能避免同日收盘信号同日成交，但不能证明数据供应方历史版本。',
        '- **模拟成交。** 收盘后生成信号，下一交易日收盘模拟成交；手续费和滑点按配置计入。未建模真实盘口冲击、停牌、部分成交、税费差异或券商限制。',
        '- **减仓模式对照。** Legacy 每次一票信号都按当前敞口乘以配置系数；Transition Once 只在进入一票弱信号状态时减仓一次，并从前一交易日价格历史推导状态，不依赖可变的进程内状态；Fixed Target 将敞口限制到 min(当前敞口, 配置目标)，不会因目标高于当前敞口而加仓。',
        '- **参数边界。** --legacy-reduce-factor 和 --transition-reduce-factor 配置减仓比例；--fixed-target-exposure 配置固定目标敞口，均按基础权重倍数解释，范围为 0–1。',
        '- **避免保留期泄漏。** 参数只在每折训练窗口和最终保留期之前的训练窗口选择。查看保留期后修改规则或参数，应另留未使用数据重新验证。',
        '',
        '## 输入与复现',
        '',
        f"- 快照 SHA-256：{report['snapshot_sha256']}",
        f"- 评估 SHA-256：{evaluation['evaluation_sha256']}",
        f"- 输入声明：{report['input']['fundamentals']}; {report['input']['corporate_actions']}.",
        '- 使用命令行同时保存 PIT 快照、JSON 评估和本 Markdown 报告；复跑时固定相同快照、配置和源码版本。',
        '',
        '所有收益、回撤、Sharpe、换手率及成本均来自本次输入快照的模拟账本，不是预测或实盘结果。',
        '',
    ])
    return '\n'.join(lines)



def render_html(report):
    html = portfolio_evaluation_report.render(report['evaluation'])
    notice = (
        '<section><h2>MU 价格规则研究边界</h2>'
        f"<p>{policy.VERSION} · price_only · 源码 {report['evaluation']['engine']['source_sha256']['trend_policy.py']}</p>"
        f'<p>{_admission_label(report)}</p>'
        f'<p>{_accounting(report)} 本报告只验证 trend-review-v1 的价格条件。没有使用历史财务数据。'
        '日线可用时点按交易所收盘假设，不代表完整基本面策略或实盘结果。</p>'
        '<p>单股基础权重为净值的 100%。报告对照 Legacy 连续减仓、Transition Once 状态转换减仓和 Fixed Target 固定目标敞口三种规则；固定目标采用 reduce-only 约束，不会增加低于目标的现有仓位。</p>'
    )
    if report['input'].get('synthetic'):
        notice += '<p><strong>测试警告：</strong>合成数据仅验证程序机制，不代表 MU 市场表现。</p>'
    return html.replace('</header>', '</header>' + notice + '</section>', 1)


def _demo_window(count):
    """Fictitious weekdays and prices. No clock, calendar package, files or DB."""
    first = date(2010, 1, 4)
    days = [(first + timedelta(days=i + 2 * (i // 5))).isoformat() for i in range(count)]
    closes = [D(100) + D(i % 31) / 10 + D(i) / 100 for i in range(count)]

    def schedule(*_):
        return [dict(day=d, close_at=pit.time(d + 'T20:00:00Z'),
                     decision_at=pit.time(d + 'T21:30:00Z')) for d in days], 'synthetic-weekdays'

    return analysis_data.Window(days, closes), schedule


def compute(args):
    """Shared offline CLI/Web entry point. Verify inputs before any evaluation."""
    symbol = analysis_data.ticker(args.symbol)
    if symbol != 'US:MU':
        raise ValueError('Single Stock Strategy Calibration V1 当前以 MU 为研究示例，仅接受 MU / US:MU')
    if not (2 <= args.train_sessions <= 1000 and 2 <= args.test_sessions <= 250
            and 2 <= args.holdout_sessions <= 1000 and 2 <= args.lookback_sessions <= 3500):
        raise ValueError('校准窗口参数超出允许范围')
    minimum = (COMBINED_HISTORY - 1) + args.train_sessions + args.test_sessions + args.holdout_sessions + args.test_sessions
    if args.lookback_sessions < minimum:
        raise ValueError(f'校准窗口不足，至少需要 {minimum} 个交易日')
    if args.synthetic:
        if args.source is not None or args.admission is not None or args.corporate_actions != 'raw':
            raise ValueError('合成测试不能指定来源、正式准入记录或总收益模式')
        source = 'synthetic'
        window, schedule = _demo_window(args.lookback_sessions)
        evidence = _synthetic_evidence(source)
    else:
        source = pit.token(args.source if args.source is not None else admission.SOURCE)
        window, evidence = admission.load(args.db, args.admission, source, args.lookback_sessions,
                                          args.corporate_actions)
        schedule = None
    holdout_start = args.holdout_start
    return _calibrate(
        symbol, window.days, window.closes, source, evidence, schedule=schedule,
        train_sessions=args.train_sessions, test_sessions=args.test_sessions,
        holdout_sessions=args.holdout_sessions, holdout_start=holdout_start,
        objective=args.objective, fee_bps=args.fee_bps, sell_fee_bps=args.sell_fee_bps,
        min_fee=args.min_fee, slippage_bps=args.slippage_bps, capital=args.capital,
        legacy_reduce_factor=args.legacy_reduce_factor,
        transition_reduce_factor=args.transition_reduce_factor,
        fixed_target_exposure=args.fixed_target_exposure, rsi_period=args.rsi_period,
        rsi_max=args.rsi_max, max_exposure=args.max_exposure,
    )


def run(args):
    snap, report = compute(args)
    paths = [Path(args.snapshot_output), Path(args.output), Path(args.report), Path(args.html_report)]
    resolved = [path.expanduser().resolve() for path in paths]
    if len(set(resolved)) != len(resolved):
        raise ValueError('快照、JSON、Markdown 和 HTML 输出路径必须互不相同')
    if any(path.exists() for path in resolved):
        raise FileExistsError('输出文件已存在；为防止覆盖，请选择四个新路径')
    backtest.atomic_export(paths[0], snap)
    backtest.atomic_export(paths[1], report)
    backtest.atomic_write(paths[2], lambda file: file.write(render_markdown(report)))
    backtest.atomic_write(paths[3], lambda file: file.write(render_html(report)))
    book = report['evaluation']['books']['US']
    print(_admission_label(report))
    data = report['input']
    print(f"MU {data['start']} 至 {data['end']}：{data['sessions']} 个完整交易日")
    print(f"滚动验证 {len(book['walk_forward'])} 折；最终保留期 {book['holdout']['evaluation']['start']} 至 {book['holdout']['evaluation']['end']}")
    print(f"快照：{paths[0]}；评估：{paths[1]}；Markdown：{paths[2]}；HTML 图表报告：{paths[3]}")
    print(f"报告 SHA-256：{report['report_sha256']}")
    print('仅价格规则校准；缺少时点财务数据，不代表完整基本面策略已验证。未执行交易。')


def add_parser(commands):
    parser = commands.add_parser('calibrate', help='MU 单股组合规则校准：滚动验证与独立保留期')
    parser.add_argument('symbol', help='当前 V1 仅支持 MU / US:MU')
    parser.add_argument('--source', help='须匹配准入来源，默认 mu-tiingo-eod')
    admission.add_action_mode(parser)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--admission', help='admit-mu 返回的准入 SHA-256，正式校准必填')
    mode.add_argument('--synthetic', action='store_true', help='仅离线合成测试，不读取行情库')
    parser.add_argument('--train-sessions', type=int, default=DEFAULT_TRAIN)
    parser.add_argument('--test-sessions', type=int, default=DEFAULT_TEST)
    parser.add_argument('--holdout-sessions', type=int, default=DEFAULT_HOLDOUT)
    parser.add_argument('--holdout-start', help='显式指定最终保留期首个本地交易日')
    parser.add_argument('--lookback-sessions', type=int, default=DEFAULT_LOOKBACK)
    parser.add_argument('--objective', choices=('sharpe', 'total_return'), default='sharpe')
    parser.add_argument('--rsi-period', type=int, default=14)
    parser.add_argument('--rsi-max', default='75')
    parser.add_argument('--max-exposure', default='1', help='组合规则最大敞口，0–1，不改变对照策略')
    parser.add_argument('--legacy-reduce-factor', default='0.5',
                        help='Legacy 每次一票信号时乘以当前敞口的比例（0–1）')
    parser.add_argument('--transition-reduce-factor', default='0.5',
                        help='Transition Once 进入一票弱信号状态时的减仓比例（0–1）')
    parser.add_argument('--fixed-target-exposure', default='0.5',
                        help='Fixed Target 的基础权重敞口上限（0–1）')
    parser.add_argument('--capital', default='100000')
    parser.add_argument('--fee-bps', default='5')
    parser.add_argument('--sell-fee-bps', default='0')
    parser.add_argument('--min-fee', default='0')
    parser.add_argument('--slippage-bps', default='5')
    parser.add_argument('--snapshot-output', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='JSON 评估报告，新文件')
    parser.add_argument('--report', type=Path, required=True, help='Markdown 研究报告，新文件')
    parser.add_argument('--html-report', type=Path, required=True, help='带净值曲线的 HTML 报告，新文件')


def main(args):
    run(args)
