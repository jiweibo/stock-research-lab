"""One deterministic, non-executable trend decision for analysis and replay."""
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Context, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path

import analysis_data as data
import analysis_signals as signals
import research_data as pit
import strategies

VERSION = 'trend-review-v1'
HISTORY = 250
MODES = ('legacy_half', 'transition_once', 'fixed_target')
SOURCES = ('trend_policy.py', 'analysis_signals.py', 'analysis_data.py', 'strategies.py')
ZERO, ONE = D(0), D(1)


@dataclass(frozen=True)
class PolicyConfig:
    scope: str = 'full_review'
    sma_lookback: int = 20
    dual_fast: int = 5
    dual_slow: int = 20
    momentum_lookback: int = 20
    rsi_period: int = 14
    rsi_max: str = '75'
    reduce_mode: str = 'legacy_half'
    reduce_exposure: str = '0.5'
    reduce_target_exposure: str = '0.5'
    max_exposure: str | None = None

    def __post_init__(self):
        if self.scope not in ('full_review', 'price_only') or self.reduce_mode not in MODES:
            raise ValueError('scope 或 reduce_mode 无效')
        for field in ('sma_lookback', 'dual_fast', 'dual_slow', 'momentum_lookback', 'rsi_period'):
            value = getattr(self, field)
            if type(value) is not int or not 2 <= value <= HISTORY:
                raise ValueError(f'{field} 须为 2–250 的整数')
        if self.dual_fast >= self.dual_slow:
            raise ValueError('dual_fast 必须小于 dual_slow')
        if self.required > HISTORY:
            raise ValueError('历史窗口超限，transition_once 还需前一交易日的趋势窗口')
        for name in ('reduce_exposure', 'reduce_target_exposure', 'max_exposure', 'rsi_max'):
            value = getattr(self, name)
            if name == 'max_exposure' and value is None:
                continue
            low, high = (1, 100) if name == 'rsi_max' else (0, 1)
            try:
                canonical = pit.number(value, signed=True)
            except ValueError:
                raise ValueError(f'{name} 须为十进制字符串') from None
            if not low <= D(canonical) <= high:
                raise ValueError(f'{name} 须在 {low}–{high} 之间')
            object.__setattr__(self, name, canonical)

    @property
    def required(self):
        trend = max(self.sma_lookback, self.dual_slow, self.momentum_lookback + 1)
        return max(self.rsi_period + 1, trend + (self.reduce_mode == 'transition_once'))

    def models(self):
        return {
            'sma': strategies.SingleSMA(dict(lookback=self.sma_lookback)),
            'dual_sma': strategies.DualSMA(dict(fast=self.dual_fast, slow=self.dual_slow)),
            'momentum': strategies.Momentum(dict(lookback=self.momentum_lookback)),
        }

    def metadata(self):
        config = asdict(self)
        return dict(version=VERSION, scope=self.scope, history_limit=HISTORY,
                    config=config, config_sha256=pit.fingerprint(config),
                    source_sha256={f: sha256(Path(__file__).with_name(f).read_bytes()).hexdigest()
                                   for f in SOURCES})


@dataclass(frozen=True)
class PolicyContext:
    votes: int
    previous_votes: int | None
    rsi: D
    current: D | None
    facts: dict | None = None
    today: date | None = None


def price_context(config, symbol, values, current, *, models=None, facts=None, today=None):
    """Use only the last 250 observations, including today's completed close."""
    closes = values[-HISTORY:]
    if len(closes) < config.required:
        raise ValueError(f'策略预热需要至少 {config.required} 个完整交易日')
    models = models or config.models()

    def votes(window):
        return list(signals.vote_row(symbol, '', window, models).values()).count('eligible')

    with localcontext(Context(prec=38)):
        rsi = signals.wilder_rsi(closes, config.rsi_period)
        previous = votes(closes[:-1]) if config.reduce_mode == 'transition_once' else None
        return PolicyContext(votes(closes), previous, rsi, current, facts, today)


def _entry_blockers(cfg, ctx, cap):
    blockers = []
    if ctx.votes != 3:
        blockers.append('三项趋势条件未全部满足')
    if cfg.scope == 'full_review':
        facts = ctx.facts or {}
        event = facts.get('earnings_date')
        if not event or not ctx.today or data.iso(event) < ctx.today:
            blockers.append('下一次财报日期未确认')
        elif (data.iso(event) - ctx.today).days <= 3:
            blockers.append('未来三天内有财报，等待披露后重新分析')
        if any(facts.get(k) is None for k in data.FACTS):
            blockers.append('盈利、增长、毛利率或估值数据不完整')
        elif (facts['eps_ttm'] <= 0 or facts['gross_margin_pct'] <= 0 or facts['forward_pe'] <= 0
              or min(facts['revenue_yoy_pct'], facts['eps_yoy_pct']) < 0):
            blockers.append('盈利、营收增长、毛利率或估值未通过筛选')
        if facts.get('pe_rank_pct') is not None and facts['pe_rank_pct'] >= 90:
            blockers.append('市盈率处于所给历史样本的最高一成')
    if ctx.rsi >= D(cfg.rsi_max):
        blockers.append(f'RSI 达到 {cfg.rsi_max}，暂缓追涨')
    if cap == ZERO:
        blockers.append('仓位上限为零')
    return blockers


def evaluate_policy(cfg, ctx):
    """Exposures are fractions of base weight. A held position can only shrink."""
    with localcontext(Context(prec=38)):
        return _evaluate(cfg, ctx)


def _evaluate(cfg, ctx):
    votes, current = ctx.votes, ctx.current
    if type(votes) is not int or not 0 <= votes <= 3:
        raise ValueError('趋势票数无效')
    if cfg.reduce_mode == 'transition_once' and (
            type(ctx.previous_votes) is not int or not 0 <= ctx.previous_votes <= 3):
        raise ValueError('transition_once 缺少前一日趋势票数')
    if current is not None and (not current.is_finite() or current < ZERO):
        raise ValueError('当前敞口无效')
    if not ctx.rsi.is_finite() or not 0 <= ctx.rsi <= 100:
        raise ValueError('RSI 无效')
    cap = D(cfg.max_exposure) if cfg.max_exposure is not None else None
    blockers = _entry_blockers(cfg, ctx, cap)
    flat = 'WAIT' if blockers else 'BUY'
    held, status, target = 'HOLD', 'hold', current
    reason = ('趋势条件全部失效', '只剩一项趋势条件', '仍满足两项趋势条件', '三项趋势条件均满足')[votes]
    if cap == ZERO or votes == 0:
        held, status, target = 'SELL', 'sell_all', ZERO
        if cap == ZERO:
            reason = '仓位上限为零'
    elif votes == 1:
        if cfg.reduce_mode == 'transition_once' and ctx.previous_votes == 1:
            status, reason = 'hold_weak_signal', '连续一票，未再次进入弱信号状态'
        elif cfg.reduce_mode == 'fixed_target':
            limit = D(cfg.reduce_target_exposure)
            if limit == ZERO:
                held, status, target = 'SELL', 'sell_all', ZERO
                reason += '，固定目标为零'
            elif current is not None and current <= limit:
                status, reason = 'hold_at_or_below_fixed_target', '当前仓位已不高于固定目标'
            else:
                held, status, target = 'REDUCE', 'reduce_to_fixed_target', limit
                reason += '，按固定目标限制仓位'
        elif D(cfg.reduce_exposure) == ZERO:
            held, status, target = 'SELL', 'sell_all', ZERO
            reason += '，配置保留比例为零'
        elif D(cfg.reduce_exposure) == ONE:
            reason += '，配置保留全部仓位'
        else:
            held = 'REDUCE'
            status = 'reduce_on_weak_signal_entry'
            if cfg.reduce_mode == 'legacy_half':
                status = 'reduce_half' if D(cfg.reduce_exposure) == D('0.5') else 'reduce_by_factor'
            target = current * D(cfg.reduce_exposure) if current is not None else None
            reason += f'，保留原仓位的 {D(cfg.reduce_exposure) * 100:g}%'
    if current and cap is not None and target > cap:
        held, status, target = 'REDUCE', 'reduce_to_cap', cap
        reason += '，当前仓位超过设定上限'
    if current is None:
        selected, status, target = None, None, None
    elif current == ZERO:
        selected, target = flat, (cap if flat == 'BUY' else ZERO)
        if cfg.scope == 'price_only':
            status = 'buy_price_rules_only' if flat == 'BUY' else 'wait_price_rules'
        else:
            status = 'buy_full_review' if flat == 'BUY' else 'wait_full_review'
    else:
        selected = held
    if selected == 'WAIT':
        reason_selected = '，'.join(blockers)
    elif selected == 'BUY':
        reason_selected = '通过价格筛选' if cfg.scope == 'price_only' else '通过价格和基本面筛选'
    else:
        reason_selected = reason if selected else None
    return dict(policy=VERSION, scope=cfg.scope, eligible_count=votes, flat=flat, held=held,
                reason=reason_selected,
                entry_blockers=blockers, held_reason=reason, selected=selected, status=status,
                target_exposure=target, rsi=ctx.rsi, previous_votes=ctx.previous_votes)
