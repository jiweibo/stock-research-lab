"""Signal plugins for point-in-time portfolio decisions."""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from inspect import isabstract

import research_data as pit

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass(frozen=True)
class DecisionContext:
    market: str
    day: str
    decision_at: str
    # Oldest to newest, ending at the decision day's total-return index.
    history: Mapping[str, tuple[Decimal, ...]]
    # Current position as a fraction of the configured base weight. Optional for legacy plugins.
    exposures: Mapping[str, Decimal] | None = None


@dataclass(frozen=True)
class Signal:
    # Multiply the base weight by exposure. None leaves the holding alone.
    exposure: Decimal | None
    status: str


class Strategy(ABC):
    history_length: int

    @abstractmethod
    def __init__(self, params: dict):
        """Validate parameters and set the number of observations required."""

    @abstractmethod
    def generate(self, context: DecisionContext) -> Mapping[str, Signal]:
        """Return one signal per instrument in the context."""


def window(params, name, minimum):
    value = params[name]
    if type(value) is not int or not minimum <= value <= 250:
        raise ValueError(f'{name} 须为 {minimum}–250 的整数')
    return value


def trend_signals(context, length, is_positive, exit_status):
    signals = {}
    for ident, values in context.history.items():
        if len(values) < length:
            signals[ident] = Signal(None, 'warming_up')
        elif is_positive(values):
            signals[ident] = Signal(ONE, 'eligible')
        else:
            signals[ident] = Signal(ZERO, exit_status)
    return signals


class FixedWeight(Strategy):
    history_length = 1

    def __init__(self, params):
        if params != {}:
            raise ValueError('fixed_weight 的 params 须为空对象')

    def generate(self, context):
        return {ident: Signal(ONE, 'eligible') for ident in context.history}


class SingleSMA(Strategy):
    def __init__(self, params):
        pit.fields(params, ('lookback',))
        self.history_length = window(params, 'lookback', 2)

    def generate(self, context):
        length = self.history_length
        return trend_signals(context, length, lambda v: v[-1] * length > sum(v, ZERO),
                             'below_or_at_sma')


class DualSMA(Strategy):
    def __init__(self, params):
        pit.fields(params, ('fast', 'slow'))
        self.fast = window(params, 'fast', 1)
        self.history_length = window(params, 'slow', 2)
        if self.fast >= self.history_length:
            raise ValueError('双均线窗口须满足 fast < slow')

    def generate(self, context):
        fast, slow = self.fast, self.history_length
        return trend_signals(
            context, slow, lambda v: sum(v[-fast:], ZERO) * slow > sum(v, ZERO) * fast,
            'fast_at_or_below_slow',
        )


class Momentum(Strategy):
    def __init__(self, params):
        pit.fields(params, ('lookback',))
        self.history_length = window(params, 'lookback', 1) + 1

    def generate(self, context):
        return trend_signals(context, self.history_length, lambda v: v[-1] > v[0],
                             'nonpositive_momentum')


class StrategyRegistry:
    def __init__(self):
        self._types = {
            'fixed_weight': FixedWeight,
            'sma': SingleSMA,
            'dual_sma': DualSMA,
            'momentum': Momentum,
        }

    def register(self, name, implementation):
        name = pit.token(name)
        if name in self._types:
            raise ValueError(f'策略已注册：{name}')
        if (not isinstance(implementation, type) or not issubclass(implementation, Strategy)
                or isabstract(implementation)):
            raise ValueError('策略须提供 Strategy 的完整实现')
        self._types[name] = implementation

    def implementation(self, spec):
        pit.fields(spec, ('name', 'params'))
        name = pit.token(spec['name'])
        if name not in self._types:
            raise ValueError(f'未知策略：{name}')
        if not isinstance(spec['params'], dict):
            raise ValueError('策略 params 须为对象')
        return self._types[name]

    def create(self, spec):
        implementation = self.implementation(spec)
        strategy = implementation(deepcopy(spec['params']))
        length = getattr(strategy, 'history_length', None)
        if type(length) is not int or length < 1:
            raise ValueError('策略 history_length 须为正整数')
        return strategy


BUILTINS = StrategyRegistry()
