# Strategy Framework V1

在 `portfolio` 组合回放中，为每个 A 股或美股账本选择一个策略。将账本中的 `sma_lookback` 替换为下列对象，保留其余组合参数。

```json
"strategy": {"name": "dual_sma", "params": {"fast": 2, "slow": 5}}
```

| 策略名 | `params` | 保留基础权重的条件 |
|---|---|---|
| `fixed_weight` | `{}` | 每次调仓均保留 |
| `sma` | `{"lookback": 20}`，2–250 | 当前收益指数严格高于含当日的均线 |
| `dual_sma` | `{"fast": 5, "slow": 20}`，1 ≤ fast < slow ≤ 250 | 短均线严格高于长均线，两者均含当日 |
| `momentum` | `{"lookback": 20}`，1–250 | 当前收益指数严格高于 lookback 个交易日前，需 lookback + 1 条观测 |

未满足条件时，目标权重为零。历史不足时延后该标的的调仓，结果记录为 `warming_up`。各账本的 `weights` 指定稳定证券 ID 和正数基础权重，总和最多为 1。份额被削减后，剩余资金留在账本中。

```bash
python3 stocklab.py portfolio freeze --input examples/portfolio-synthetic.json \
  --plan examples/portfolio-strategies-synthetic.json --output strategy.snapshot.json
python3 -S stocklab.py portfolio replay --snapshot strategy.snapshot.json --output strategy.run.json
python3 -S stocklab.py portfolio verify-run --snapshot strategy.snapshot.json --run strategy.run.json
```

冻结需要 README 中指定的交易日历包。回放和复验内置策略只需标准库。输出的 `decisions` 包含策略状态和目标，`orders` 包含下一本地交易日的模拟意图，`ledger` 记录模拟成交及风控结果。已有 `sma_lookback` 计划仍生成版本 1 快照。显式配置 `strategy` 的计划使用版本 2。旧快照可用新引擎重跑，旧版运行报告的源码指纹需用生成它的旧引擎复验。

## 开发一个新策略

在仓库目录下保存 `my_strategy.py`。本例在近两个收益指数值上涨时保留一半基础权重。

```python
from decimal import Decimal

from strategies import Signal, Strategy


class HalfOnRise(Strategy):
    history_length = 2

    def __init__(self, params):
        if params != {}:
            raise ValueError("half_on_rise 的 params 须为空对象")

    def generate(self, context):
        signals = {}
        for ident, values in context.history.items():
            if len(values) < self.history_length:
                signals[ident] = Signal(None, "warming_up")
            elif values[-1] > values[-2]:
                signals[ident] = Signal(Decimal("0.5"), "rising")
            else:
                signals[ident] = Signal(Decimal(0), "flat_or_falling")
        return signals


def register_strategies(registry):
    registry.register("half_on_rise", HalfOnRise)
```

将账本配置改为 `"strategy": {"name": "half_on_rise", "params": {}}`，并给 `freeze`、`replay` 和 `verify-run` 加上 `--strategy-module my_strategy`。Python 调用方也可实例化 `StrategyRegistry`，注册策略后将同一个 `registry=` 传给 `portfolio.freeze`、`portfolio.open_snapshot` 和 `portfolio.replay`。配置文件中的名称只在已注册的策略中查找。显式加载的 Python 模块会执行模块代码，请使用自己信任的源码。

- `DecisionContext` 提供账本市场、交易日、UTC 决策时间和只读行情窗口。窗口按时间正序排列，最长为 `history_length`，最后一个观测是当日决策截止前可见的收益指数。历史起点为冻结窗口首个交易日。收益指数仅使用当时已知的公司行动。策略应依据传入的数据和参数确定性地计算。
- `DecisionContext.exposures` 提供当前持仓市值占净值的比例，再除以该标的配置的基础权重，表示当前敞口相对基础权重的倍数。组合模拟器始终提供该只读映射；旧调用方可省略它，未使用持仓状态的既有策略保持兼容。需要区分空仓与持仓情景的策略可以使用它计算 BUY/WAIT/REDUCE/HOLD。
- 每只标的返回一个 `Signal`。敞口用 0 至 1 的 `Decimal` 表示基础权重倍数，`None` 表示本次保留现有持仓。非法敞口、漏掉标的和额外标的会终止回放。组合构建按决策时点净值、未复权收盘价和整手规则换算目标股数，成交时再检查成交限制、可用现金和持仓，并处理结算。
- 运行报告记录已选策略的 Python 源文件 SHA-256。自定义策略复验需使用同一份源码和依赖版本。可在回归测试中更改决策之后的行情，确认此前的目标股数和委托意图逐项一致。

模拟盘账本、OMS 和券商只读采集继续使用各自的输入格式。组合回放输出供离线研究，和模拟盘的订单、成交及对账证据分别处理。
