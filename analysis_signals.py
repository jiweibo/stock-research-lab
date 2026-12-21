"""Daily price signals and independent, next-close simulations for one stock."""
from decimal import Decimal as D
from statistics import stdev

import backtest
import strategies

# One source for both the analysis view and the strategy catalog.
DEFAULTS = {
    'sma': {'lookback': 20},
    'dual_sma': {'fast': 5, 'slow': 20},
    'momentum': {'lookback': 20},
}
MODELS = {name: strategies.BUILTINS.create(dict(name=name, params=params))
          for name, params in DEFAULTS.items()}
WARMUP = max(model.history_length for model in MODELS.values()) - 1


def average(values):
    return sum(values) / len(values)


def smooth(values, n, *, wilder=False):
    """Seed at the first complete window. Output starts at input index n - 1."""
    if len(values) < n:
        return []
    alpha = D(1) / n if wilder else D(2) / (n + 1)
    result = [average(values[:n])]
    for value in values[n:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return result


def ranges(closes, highs, lows):
    if not highs or not lows:
        return None, None
    tr, positive, negative = [], [], []
    for i in range(1, len(closes)):
        tr.append(max(highs[i], closes[i-1]) - min(lows[i], closes[i-1]))
        up, down = highs[i] - highs[i-1], lows[i-1] - lows[i]
        positive.append(max(up, 0) if up > down else D(0))
        negative.append(max(down, 0) if down > up else D(0))
    atr, plus, minus = (smooth(v, 14, wilder=True) for v in (tr, positive, negative))
    # The common ATR denominator cancels in DX. Flat periods contribute zero.
    dx = [100 * abs(p - m) / (p + m) if p + m else D(0) for p, m in zip(plus, minus)]
    adx = smooth(dx, 14, wilder=True)
    return atr[-1], adx[-1] if adx else None


def wilder_rsi(closes, period=14):
    if type(period) is not int or period < 2 or len(closes) <= period:
        raise ValueError('RSI 需要有效周期和至少周期加一条收盘价')
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains, losses = (smooth([max(sign * dx, D(0)) for dx in changes], period, wilder=True)[-1]
                     for sign in (1, -1))
    return 100 * gains / (gains + losses) if gains + losses else D(50)


def indicators(closes, highs=None, lows=None):
    """All percentage fields are in percentage points. Requires 21 completed bars."""
    fast, slow = smooth(closes, 12), smooth(closes, 26)
    macd = [a - b for a, b in zip(fast[14:], slow)]
    signal = smooth(macd, 9)
    atr, adx = ranges(closes, highs, lows)
    returns = [b / a - 1 for a, b in zip(closes[-21:], closes[-20:])]
    peak = closes[0]
    drawdown = D(0)
    for close in closes:
        peak = max(peak, close)
        drawdown = max(drawdown, 1 - close / peak)
    ma20 = average(closes[-20:])
    return dict(
        ma5=average(closes[-5:]), ma20=ma20, bias_pct=100 * (closes[-1] / ma20 - 1),
        momentum_pct=100 * (closes[-1] / closes[-21] - 1),
        rsi14=wilder_rsi(closes),
        macd=macd[-1] if macd else None, macd_signal=signal[-1] if signal else None,
        macd_histogram=macd[-1] - signal[-1] if signal else None, atr14=atr, adx14=adx,
        volatility_pct=100 * stdev(returns) * D(252).sqrt(), max_drawdown_pct=100 * drawdown,
    )


def signals(symbol, days, closes):
    """Use the registered implementations with each model's exact trailing window."""
    history = []
    for i, day in enumerate(days):
        row = {}
        for name, model in MODELS.items():
            window = tuple(closes[max(0, i + 1 - model.history_length):i+1])
            # Close-only inputs carry no historical publication timestamps.
            context = strategies.DecisionContext(symbol[:2], day, '', {symbol: window})
            row[name] = model.generate(context)[symbol].status
        history.append(row)
    return history


def replay(symbol, days, closes, history):
    """Equal warm-up, fees and start date for all strategies. No current facts here."""
    if len(days) - WARMUP < 2:
        return None
    cfg = backtest.Settings(20, D(100000), 1 if symbol.startswith('US:') else 100,
                            D(5), D(0), D(0), D(5))
    indices = range(WARMUP, len(days))
    rows = {}
    for name in [*MODELS, 'buy_and_hold']:
        def rule(i, data):
            return name == 'buy_and_hold' or data[i][name] == 'eligible'
        run = backtest.simulate(days, closes, indices, cfg, {}, rule, history)
        summary = run['summary']
        rows[name] = {key: summary[key] for key in (
            'return_pct', 'max_drawdown_pct', 'fill_count', 'missed_execution_count',
            'fees', 'modeled_slippage_cost')}
    return dict(start=days[WARMUP], end=days[-1], sessions=len(indices), capital=cfg.capital,
                lot=cfg.lot, fee_bps=cfg.fee, slippage_bps=cfg.slip, results=rows,
                execution='next_session_close', scope='price_only')
