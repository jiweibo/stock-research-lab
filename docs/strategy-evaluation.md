# Strategy Evaluation V1

用同一份 `portfolio freeze` 快照比较多个策略。候选和固定权重基准沿用相同的证券、基础权重、调仓周期、初始资金、成交限制、手续费、滑点和结算设置。A 股与美股各自选参、模拟成交并按 CNY 或 USD 出报告。

## 运行合成示例

在仓库根目录执行。冻结需要交易日历包。已有冻结快照可以从第二条命令开始，评估和导出 HTML 只需 Python 3.10+ 标准库。

```bash
python3 -m pip install -r requirements-calendar.txt
python3 stocklab.py portfolio freeze --input examples/portfolio-synthetic.json \
  --plan examples/portfolio-plan-synthetic.json --output evaluation.snapshot.json
python3 -S stocklab.py portfolio evaluate --snapshot evaluation.snapshot.json \
  --config examples/strategy-evaluation-synthetic.json --output evaluation.json
python3 -S stocklab.py portfolio evaluation-report --evaluation evaluation.json \
  --output evaluation.html
```

用浏览器打开 `evaluation.html`。输出路径须为新文件。HTML 展示最终样本外收益曲线、基准对比和逐轮验证结果，展开各轮可查看训练评分。合成示例使用短窗口演示执行流程，Sharpe 因有效日收益条数不足而显示为「—」。

## 配置候选和窗口

`schema_version` 填 `1`。可用 `markets` 选择 `["CN"]`、`["US"]` 或两者。下列配置省略了该字段，评估快照内的所有市场。

```json
{
  "schema_version": 1,
  "candidates": [
    {"id": "sma", "name": "sma", "params": {}, "grid": {"lookback": [10, 20, 40]}},
    {"id": "dual-sma", "name": "dual_sma", "params": {"fast": 5}, "grid": {"slow": [20, 40]}},
    {"id": "momentum", "name": "momentum", "params": {"lookback": 20}}
  ],
  "validation": {
    "train_sessions": 126,
    "test_sessions": 21,
    "holdout_start": "2026-07-01",
    "objective": "total_return"
  }
}
```

- `id` 为候选标识，可以用不同 ID 对比同一个策略的多组配置。`benchmark` 是固定权重基准的保留 ID。沿用[策略开发指南](strategy-framework.md)中的内置策略和参数。评估自定义策略时显式传入 `--strategy-module my_strategy`，可重复传入。若冻结快照本身引用插件，也需加载该插件。
- 将固定参数放在 `params`，待搜索参数放在 `grid`。多维网格取笛卡尔积；各组合都按注册策略的参数约束验证。每个参数放在其中一个字段。固定配置只需 `params`。
- `train_sessions` 和 `test_sessions` 各至少 2 个本地交易日。以 `sharpe` 选参时训练至少 3 日。每个市场都要覆盖最长策略历史窗口所需的预热期、至少一轮完整训练和验证，以及至少 2 个最终保留交易日。
- 参数候选按训练净收益 `total_return` 或年化 `sharpe` 选择。同分时按参数的规范 JSON 字典序确定。网格所有 Sharpe 均未定义时报告该训练窗口的选参失败。单个固定参数组合可以保留未定义的训练分数。

## 验证顺序

1. 每个市场以 `holdout_start` 当日或之后的第一个本地交易日分界。从冻结窗口开头预留共同预热期，其长度等于最长策略历史窗口减一。候选和基准都从同一个时点开始交易模拟。
2. 在分界前，用固定长度的滚动训练窗口对每个候选 ID 选参。紧随其后的完整验证窗口只回放训练选出的组合和固定权重基准。每轮向前移动 `test_sessions` 个交易日，验证窗口互不重叠。尾部不足一轮的交易日可用于最终训练。
3. 用分界前最后 `train_sessions` 个本地交易日再次选参。锁定参数后构建最终保留期的行情输入，并输出各候选和基准的样本外表现。JSON 记录每轮训练得分、所选参数、评估日期、逐日净值、输入快照与源码指纹。使用同一份快照、配置和可追溯源码可复跑出相同的 `evaluation_sha256`。

每段从初始资金、空仓和空委托簿开始。历史行情只用于计算信号，插件在窗口首日开始收到决策调用。插件应根据当前提供的时点上下文和参数确定性生成信号。调仓从本段首个交易日开始计数，当地收盘后的决策最早在下一本地交易日模拟成交。末日生成的委托记为超出窗口。持仓在收盘价估值，待交收款和分红应收沿用组合回放口径。

固定权重基准按同一套规则定期再平衡。每轮验证收益的连乘汇总描述独立资金窗口的结果，连续持仓和跨窗口变更成本需要另行建模。参数试验数量可在训练明细中核对。评估策略时在查看保留期之前固定标的池、候选网格和指标；看到最终结果后再调整方案，需要为验证新方案另留一段未使用的数据。

## 指标口径

| 指标 | 计算 |
|---|---|
| 净收益率 | 期末净值 / 初始资金 − 1。净值包含成交费用和滑点影响 |
| 超额收益 | 同市场和同窗口的策略净收益率减去基准净收益率 |
| 最大回撤 | 窗口内各点相对当时历史净值峰值的最大跌幅，含初始资金 |
| Sharpe Ratio | 相邻收盘净值日收益的均值 / 样本标准差 × √252，采用零无风险利率。至少需要两个有效日收益，标准差为零或遇到零净值导致收益无定义时显示空值 |
| 累计换手率 | 买卖成交额之和 / 初始资金 |
| 交易成本 | 模拟成交产生的手续费与滑点金额之和。JSON 也记录其占初始资金比例 |

跨币种组合需要时点汇率和现金流口径。本版结果按账本本币列示。合成示例用于校验时点、公式和输出。研究结果沿用组合回放的成交、流动性与结算假设。
