"""Convert strategy exposure into long-only portfolio targets."""
from collections.abc import Mapping
from decimal import Decimal

import research_data as pit
from strategies import Signal

ZERO = Decimal(0)


def normalize_weights(raw):
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 100:
        raise ValueError('每市场须有 1–100 只标的')
    weights = {pit.token(ident): pit.number(weight) for ident, weight in raw.items()}
    if sum(map(Decimal, weights.values()), ZERO) > 1:
        raise ValueError('单市场目标权重之和不能超过 1')
    return dict(sorted(weights.items()))


def build_targets(weights, signals, nav, holdings, prices, quote_ids, lot):
    if not isinstance(signals, Mapping) or signals.keys() != weights.keys():
        raise ValueError('策略须为本账本每只标的返回一条信号')
    targets = {}
    for ident, current in holdings.items():
        signal = signals[ident]
        if not isinstance(signal, Signal) or not isinstance(signal.status, str) or not signal.status:
            raise ValueError(f'{ident} 策略信号无效')
        exposure = signal.exposure
        if exposure is None:
            targets[ident] = dict(status=signal.status, quote_id=quote_ids[ident])
            continue
        if not isinstance(exposure, Decimal) or not exposure.is_finite() or not ZERO <= exposure <= 1:
            raise ValueError(f'{ident} 策略敞口须为 0–1 的有限 Decimal 或 None')
        weight = Decimal(weights[ident]) * exposure if exposure else ZERO
        target = int((nav * weight) // (prices[ident] * lot)) * lot
        targets[ident] = dict(status=signal.status, weight=weight, target_qty=target,
                              held_qty=current, quote_id=quote_ids[ident])
    return targets
