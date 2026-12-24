# 单股分析 V1

从股票代码进入日线研究。页面并列展示空仓与已持仓两种情景，给出触发条件、缺失数据和历史对照。MU 是美股代码示例。所有动作都是研究标签，输出固定为 `executable=false`。任何模式都不创建、发送或撤销订单。

## 快速体验

在仓库根目录用 Python 3.10 以上版本运行。以下示例不联网、不创建数据库。第二条命令读取随附的虚构老虎模拟仓位。

```bash
python3 -S stocklab.py analyze --demo
python3 -S stocklab.py analyze --demo --tiger-paper examples/tiger-paper-position-synthetic.json --cap 5
```

### 查询 MU

使用本机环境变量 `STOCKLAB_AV_KEY` 配置自己的 Alpha Vantage 密钥。不要把密钥填入 Web 表单、JSON、命令参数或 Git。官方 demo 只适用于 IBM。没有密钥可以走 CSV 或合成示例。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-calendar.txt -r requirements-web.txt

# 从供应方获取价格和财务信息，仅在内存里分析
python stocklab.py analyze MU --online --output data/mu-review.json

# 或将日线同步到原有缓存，之后离线查看。两条路径互相独立
python stocklab.py fetch-us US:MU
python stocklab.py analyze MU --weight 0 --cap 5
python stocklab.py analyze MU --weight 8 --cap 5 --json

# 自有未复权收盘价 CSV，表头为 symbol,date,close,currency
python stocklab.py import-csv my-prices.csv --source local-feed --basis raw
python stocklab.py analyze US:MU --source local-feed --facts data/mu-facts.json
python stocklab.py analyze CN:600519 --source local-feed
```

`--weight` 和 `--cap` 用组合市值百分比表示，5 代表 5%。示例数值用于展示计算方式。未填写当前仓位时保留两个情景，不猜测持仓。JSON 输出不会覆盖同名文件。报告含行情、手填仓位比例和可能的本地披露，保存在私有目录。

### Web Console

源码版本按下列命令构建。若下载的包已经含有 `frontend/dist/index.html`，可直接启动最后一条命令。

```bash
npm ci --prefix frontend
npm run build --prefix frontend
python -m uvicorn webapp.api:app --host 127.0.0.1 --port 8000
```

打开 [本机 Web Console](http://127.0.0.1:8000/)，选择「单股分析」。点击「查看合成示例」仅使用 US:DEMO。输入 MU 默认读项目内的 `data/research.sqlite3`。可在「自定义行情来源与基本面」选择与导入操作相同的来源标签并添加当前财务资料。移动端可以拖动行情图下方的滑块逐日查看数值。

要启用美股在线查询，先在本机进程环境中安全设置 `STOCKLAB_AV_KEY`，再用下列命令启动。只绑定本地回环地址。

```bash
STOCKLAB_WEB_QUOTES=1 python -m uvicorn webapp.api:app --host 127.0.0.1 --port 8000
```

勾选「美股联网查询」后，点击「联网分析」才访问供应方。每次至多请求 5 次，未自动重试。分析路径不保存、覆盖或回退到行情缓存。供应方只收到查询参数和服务端配置的密钥，不会收到仓位、财务文件或券商信息。Web 端不接受本地文件路径、券商配置或下单参数。

## 数据如何流动

```mermaid
flowchart TD
    A["本地缓存或显式美股查询"] --> B{"日线完整且已收盘"}
    B -->|否| C["停止并说明原因"]
    B -->|是| D["三种价格策略与风险指标"]
    D --> E["下一交易日模拟与基准对照"]
    D --> F["当日研究情景"]
    G["当前财报、估值与事件"] --> F
    H["手填仓位或老虎模拟快照"] --> F
    E --> I["研究报告"]
    F --> I
```

- **价格。** 只接收同币种、同来源的未复权日线。美股按 XNYS 参考日历，A 股沿用项目原日历。当天需经过收盘后 90 分钟缓冲。取最近 252 个交易日范围内连续至最新完整交易日的记录，至少 21 条。缺交易日、跨币种、日历不可用、相邻变动绝对值达到 35% 时停止。未识别的小幅公司行动仍会影响计算。
- **联网。** [Alpha Vantage 文档](https://www.alphavantage.co/documentation/) 中的 TIME_SERIES_DAILY 紧凑响应最多 100 条。EARNINGS_CALENDAR 按标的过滤未来事件，OVERVIEW 提供最新季度、滚动 EPS 与预期 PE，INCOME_STATEMENT 提供单季营收和毛利，EARNINGS 提供单季报告 EPS。后两者须对应同一个最新报告期。同比使用相差 350 至 380 天的唯一可比季度，去年基数非正时留空。供应方预测日期可能变动，需核对公司 IR 公告。
- **补充资料。** 本地可查看最近五条已缓存的 SEC 或巨潮披露。可单独使用 README 中的 `sync-disclosures` 同步。标题不参与打分，未读到记录不代表没有重大公告。在线模式不混入本地记录。
- **风险。** RSI14、ATR14 与 ADX14 用 Wilder 平滑。平价序列的 RSI 为 50。MACD 使用 12、26、9 日 EMA，以首个完整窗口的平均值初始化，柱值为差线减信号线。完整信号至少需 34 条，ADX 至少需 28 条。高低价未提供或冲突时 ATR、ADX 留空。20 日年化波动率为日简单收益的样本标准差乘以 √252。最大回撤为所选价格区间相对历史峰值的最大跌幅。

### 本地财务资料

以下为虚构字段示例。使用时更换证券、真实数据和日期，数值均按行情币种。仅知道财报日期时，可以只提供 symbol、observed_on、earnings_date。采集日需在最近完整交易日至市场当地今天之间，报告期结束日不得晚于采集日，距今天最多 150 天。百分数 12.5 代表 12.5%。不要将合成数字直接用于真实标的。

```json
{
  "symbol": "US:EXAMPLE",
  "observed_on": "2025-05-23",
  "period_end": "2025-03-31",
  "earnings_date": "2025-06-23",
  "eps_ttm": 4.0,
  "forward_pe": 18.0,
  "revenue_yoy_pct": 12.5,
  "eps_yoy_pct": 10.0,
  "gross_margin_pct": 38.5,
  "pe_history": {"2025-05-20": 18.1, "2025-05-21": 18.4}
}
```

滚动 PE 为最新完整收盘价除以正的过去 12 个月每股收益。可选的历史 PE 由调用者提供，须为行情日前独立日期的正数，20 至 1,260 条时显示分位。分位为小于等于当前 PE 的样本比例。程序不会拿当前 EPS 倒推历史 PE。没有足够历史时不使用该项筛选，在线查询也不包含 PE 历史。

## 情景规则与局限

`trend-review-v1` 是可解释的初始研究假设，阈值尚未经过长期样本外校准。趋势条件复用项目内置策略，分别比较收盘价与 MA20、MA5 与 MA20、收盘价与 20 个交易日前收盘价，均须严格大于。三个条件来自同一组价格，满足数量不能解释为概率。

| 仓位情景 | 条件 | 研究标签与目标 |
| --- | --- | --- |
| 空仓 | 三项均满足且所有开仓检查通过 | BUY 候选。若填写上限，用它作为假设仓位，未填则不指定 |
| 空仓 | 其余情况 | WAIT，维持空仓 |
| 持仓 | 至少两项满足 | HOLD，保持现有比例 |
| 持仓 | 仅一项满足 | REDUCE，本次情景取当前比例的一半 |
| 持仓 | 均不满足或上限为零 | SELL，目标为零 |

有仓位上限时目标不能超过上限，超配时可触发 REDUCE。开仓需满足以下额外条件。

- 财报日期已知且距离市场本地当前日期超过 3 个自然日。
- 滚动 EPS、预期 PE 和毛利率均为正，季度营收及 EPS 同比非负。
- RSI14 低于 75。有足够历史 PE 时，分位还须低于 90%。
- 仓位上限未指定或大于零。

当天财务条件只筛选开仓。持仓情景只考虑趋势和仓位上限，持有标签不代表已排除财报风险。重复评估不得串成逐次减半或自动交易的指令。

### 策略设置

Web 的「策略设置」和 CLI 使用同一套规则。分析默认选择 `full_review`，当期基本面不完整就阻止开仓。显式选择 `price_only` 可以和历史校准对照。当天的财务资料不会进入历史决策。两个入口均只生成研究报告。

```bash
python3 -S stocklab.py analyze --demo --weight 8 --cap 10 --scope price_only \
  --reduce-mode transition_once --reduce-exposure 0.5 --rsi-period 7 --rsi-max 75 --json
```

下表假设初始仓位为 80%，上限设为 100%，连续三日都只有一票，前一天有两票。示例忽略价格波动和取整，每天按上一次的目标更新仓位。

| 模式 | 第一日 | 第二日 | 第三日 |
| --- | ---: | ---: | ---: |
| `legacy_half` 默认每次保留 0.5 | 40% | 20% | 10% |
| `transition_once` 进入一票时保留 0.5 | 40% | 40% | 40% |
| `fixed_target` 固定上限 0.5 | 50% | 50% | 50% |

`--weight` 和 `--cap` 用百分数。保留比例 `--reduce-exposure` 和固定目标 `--reduce-target-exposure` 用 0–1 的小数。固定目标不会买入补足差额。持仓时即使仍满足两项条件，超限也会减至上限。上限为零时空仓等待，持仓退出。没有填当前仓位时只展示情景。

RSI 周期可选 2–249，默认 14。先取最近至多 250 个完整收盘价，从首个完整周期的平均涨跌幅开始做 Wilder 平滑。初始趋势需要 21 日，状态转换需要 22 日，RSI 至少需要周期加一天。取三者中实际要求的最长窗口。JSON 的 `decision.rsi` 对应本次配置，`indicators.rsi14` 保留兼容字段。策略配置、版本及源码指纹在 `policy` 中。校准报告的 `policies` 按候选策略记录。

### 历史回放

保留前 20 个交易日预热，从第 21 个交易日起分别重放三项内置价格策略和买入持有基准。至少 22 条记录才展示回放。统一从 100,000 本币现金开始，A 股按 100 股、美股按 1 股为最小单位，手续费和滑点各 5 基点，最早下一交易日收盘模拟。区间末尾的意图不在当日成交。表中回撤按各自净值计算。

回放没有重建历史财报、数据修订、成交限制或拆股分红，不用于证明组合情景规则有效。需要更严格的历史评估时请使用[时间点快照与滚动验证](strategy-evaluation.md)。报告 SHA-256 只检查内容变化，不能认证报价、账户或交易授权。

## 老虎模拟仓位及后续实盘工作

命令行 `--tiger-paper` 支持两种输入。V1 由使用者按[合成文件](../examples/tiger-paper-position-synthetic.json)整理。V2 由 [Tiger Paper 只读采集](tiger-paper.md)生成，附有前后两份资产、持仓与时间记录，导入时重新检查一致性和收盘价。请勿传入老虎 SDK 原始文件、私钥、账号或应用配置。文件上限 8 KiB，禁止额外字段、重复字段、实盘类型、跨日行情和非 USD 口径。该参数不能与 `--weight` 或 `--online` 一起使用。

本阶段仅处理单只美股长仓。以已独立核对的同一模拟账户、同一常规交易时段收盘估值为准。使用证券分段 S 的 USD 净清算值作分母，持仓市值作分子。示例中 927.50 / 10000 = 9.275%。未找到持仓时不能默认填零。只有已核实完整、确实空仓时才可明确填零。报告仅保留比例和来源标签。V1 文件中的 PAPER 与 complete 是提供者声明，程序不能据此认证账户。

| 阶段 | 交付与验收 |
| --- | --- |
| 已实现的文件输入 | 拒绝账户类型、日期、币种和标的不匹配。校验样例比例和敏感字段隔离 |
| 已实现的 Paper 只读采集 | 独立进程查询 PAPER 账户、证券资产和持仓。已用官方 SDK 和模拟响应验证，仍需模拟账户联调 |
| 后续只读对账 | 补充订单、成交和费用，核对采集范围及终端记录。断线或覆盖不足时暂停 |
| 后续模拟订单 | 独立接入 OMS，验证限额、重复意图、部分成交、撤单、费用、重连对账和未知状态。研究报告不能直接转换成委托 |
| 实盘前评审 | 隔离模拟和实盘凭证，验证账户与交易权限，重新检查最新行情、可用资金、可卖股数和风险限额，设置人工确认、停机开关及审计记录。需另行授权 |

[老虎账户查询文档](https://docs.itigerup.com/docs/accounts)列出了账户分类、持仓市值和证券净清算值。RTH 只选择行情口径，单独查询资产和持仓并不保证同一时点。[账户类型说明](https://docs.itigerup.com/docs/account-type)可用于下一阶段核对账户范围。

## 验证

```bash
python3 -S -m unittest discover -s tests -p 'test_stock_analysis.py' -v
bash scripts/verify.sh --require-calendars
python3 -m unittest discover -s tests -p 'test_web_api.py' -v
npm run build --prefix frontend
cd frontend
npx playwright install --only-shell chromium
npx playwright install webkit
npm test
```

供应方测试使用模拟响应。浏览器覆盖合成示例、逐日读数、导出内容、手机导航、切换标的、错误和联网开关。以上步骤均不需要真实券商账户。
