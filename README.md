# Stock Research Lab · 0.18.0

独立的本地股票研究项目。不依赖 Raycast，默认不访问券商和交易账户，不生成或提交真实订单。可以用命令行管理自选、查看日线快照和 A 股/美股披露，手动同步两市日线并检查数据质量。核心 CLI 支持 Python 3.10+，建议用 Python 3.11 或 3.12 安装在线/日历依赖。主动取数命令会联网。可选的模拟账户采集支持本机 TWS、IB Gateway 以及老虎 Paper 只读查询。冻结交易日历需要本地日历包；基于已冻结快照的回放和验证只需标准库。

## 单股分析 V1

输入 MU 或 CN:600519，查看趋势、财报风险、仓位情景和日线历史回放。默认只读本地缓存。也可在 Web Console 选择「单股分析」。详见[配置、规则、风险与老虎模拟仓位示例](docs/stock-analysis.md)。

```bash
python3 -S stocklab.py analyze --demo
python3 -S stocklab.py analyze --demo --tiger-paper examples/tiger-paper-position-synthetic.json
# 配置交易日历与本机 STOCKLAB_AV_KEY 后，显式查询美股
python3 stocklab.py analyze MU --online
```

老虎模拟持仓可以从本地文件导入，也可显式启用 [Tiger Paper 只读采集](docs/tiger-paper.md)。采集后先核对资产、持仓和收盘价，单股研究只使用仓位比例。默认不加载 SDK，未开放实盘或订单接口。

## 在 Mac 上快速体验

解压后进入包含 `stocklab.py` 的目录，执行：

```bash
python3 stocklab.py demo
python3 -m unittest discover -s tests -v
```

演示价格是合成数据，不代表真实历史行情。每次用独立临时数据库，不碰你的自选或已有数据库。

## 建自己的自选和快照（本地 CSV）

```bash
python3 stocklab.py add US:AAPL Apple
python3 stocklab.py add CN:000001 '平安银行'
python3 stocklab.py list
python3 stocklab.py import-csv my-prices.csv --source my-data --basis raw
python3 stocklab.py snapshot --source my-data --basis raw --as-of 2025-01-07
```

CSV 用 UTF-8，字段为 `symbol,date,close,currency`。每行一只股票的一条日线收盘记录。支持 `CN:000001`、`HK:00700`、`US:AAPL`、`AU:BHP` 等格式，用文本保存标的代码以免丢失前导零。样本见 `examples/synthetic.csv`。请给不同来源独立标签，并如实指定价格口径：`raw`（未复权）、`forward-adjusted`（前复权）或 `backward-adjusted`（后复权）。同来源、口径、标的、日期重复导入时，无变化就不更新；数据更正可以覆盖同一条记录。整批校验成功才写入。默认数据库为项目下 `data/research.sqlite3`；可把 `--db 路径` 放在子命令前。移除自选不会删除行情。

快照只选截至日期已出现的行情日期，并标出最新与上一条记录日期。上一条记录不保证是上一个交易日；两条不同币种不计算变动。它不做跨币种组合计算，也不按交易所日历判断新鲜度。历史查询按行情日期筛选、不是数据修订历史；不能据此声称数据在过去当时就已可用。

## 可选：显式联网取 A 股过去的未复权日线

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install akshare
python stocklab.py add CN:000001 '平安银行'
python stocklab.py fetch-a CN:000001 --start 2025-01-01 --end 2025-01-10
python stocklab.py snapshot --source akshare-tx --basis raw --as-of 2025-01-10
```

[AKShare](https://github.com/akfamily/akshare) 在线路径不需要 API 密钥，只有手动运行 `fetch-a` 才会发请求，最多单次 366 天跨度，拒绝中国本地未来日期；只有日历确认当天已收盘并经过 90 分钟缓冲才收当天，日历不可用时只读此前日期。供应方或网络变化可能令请求失败；不会静默改用其他来源。默认使用 AKShare 的腾讯接口（`akshare-tx`，沪深股票），因为受测 AKShare 构建已不能调用旧东方财富接口。老数据库中的 `akshare-em` 记录保持不变，仍可用 `--source akshare-em` 查看；若你的 AKShare 版本仍提供旧接口，可用 `fetch-a --provider eastmoney` 明确选择。港股、澳股和腾讯接口未覆盖的代码仍可走 CSV。

## 美股未复权日线
```bash
STOCKLAB_AV_KEY=demo python3 stocklab.py fetch-us US:IBM
python3 stocklab.py price-status US:IBM
```

[Alpha Vantage Daily](https://www.alphavantage.co/documentation/#daily) 官方 demo 仅用于 IBM 示例，可能是延迟样本。其他标的用自己的 `STOCKLAB_AV_KEY` 环境变量，不写入项目或数据库。标准紧凑响应最多 100 条。可用 `--start` / `--end` 筛选返回日期；这两个参数不会向上游补拉更老的记录。回测需要长历史时仍可导入独立来源的 CSV。超过额度不会自动重试。

## 行情新鲜度与缺口

```bash
python3 -m pip install exchange-calendars
python3 stocklab.py price-status
python3 stocklab.py price-status CN:600519 --as-of 2026-04-20 --sessions 10
python3 stocklab.py price-status US:IBM --source my-data --basis raw
```

`price-status` 全程离线。不指定标的就检查 A 股和美股自选。它按市场时区和交易日历给出最近应有的已收盘日、缓存日期、最近同步情况、检查区间及缺口；区间从最早入库日与窗口起点中较晚者开始。它不会将节假日当缺口，也不会把个股停牌等同于数据错误。今日需过收盘后 90 分钟缓冲，可能仍受供应方发布延迟影响。

上海和美国分别使用 [exchange-calendars](https://github.com/gerrymanoim/exchange_calendars) 的 XSHG、XNYS；在未提供 XSHE 的版本上，深圳明确标为使用上海市场参考。其他 A 股代码（例如北交所）没有日历时显示未知，不伪造交易日。发现同一来源/口径下币种不一致时提示核对，不自动修复。缺口与同步失败分别显示。

## A 股公告和美股 SEC 披露

复用 v0.1 的 `data/research.sqlite3` 即可，首次取数或查看披露会自动新增两张表，不覆盖自选和行情。升级前可备份数据库，不要用 ZIP 内的空目录替换自己的数据目录。查询只处理一个明确指定的标的，不会定时拉取。

### A 股：巨潮资讯（经 AKShare）

先按照上面的步骤安装或更新 AKShare。示例代码仅用于演示，不是推荐。

```bash
python stocklab.py add CN:000001 '平安银行'
python stocklab.py sync-disclosures CN:000001 --start 2025-01-01 --end 2025-01-31
python stocklab.py disclosures CN:000001 --limit 5
```

[巨潮资讯官方披露入口](https://www.cninfo.com.cn/new/commonUrl?url=disclosure%2Flist%2Fnotice)。展示标题、披露日期、来源提供的时间（中国时间 UTC+8）、原文页或 PDF 地址。只有日期时标为「仅日期」；标题匹配的「定期报告」是初筛，不是监管分类。不保证交易所全量覆盖。AKShare 1.20.70 通过其上游适配器取数；该适配器可能使用 HTTP。正式引用前请打开 HTTPS 原文核对。

### 美股：SEC EDGAR

无需额外安装 Python 包或申请 API 密钥。[SEC 要求程序请求标明联系信息](https://www.sec.gov/about/webmaster-frequently-asked-questions)。下方地址是占位符，请换成你自己的联系邮箱。程序只在 SEC HTTP User-Agent 中发送，不写入数据库，不打印邮箱。已知发行人 CIK 时可指定 `--cik`，省去下载代码映射表。

```bash
python3 stocklab.py add US:AAPL Apple
STOCKLAB_SEC_CONTACT='you@example.com' python3 stocklab.py sync-disclosures US:AAPL --cik 320193
python3 stocklab.py disclosures US:AAPL --limit 5
```

默认筛选 10-K、10-Q、8-K、20-F、40-F、6-K 及修订；用 `--all-forms` 改为读取 recent 批次的所有表格。展示申报日期、EDGAR 接受时间（如可用，UTC）、表格类型和 SEC 原文链接。由 [SEC Submissions API](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 取数；当前不读取旧归档分片，不能当成全历史库。接受时间不等于网站对公众展示的时间。

### 看缓存和新鲜度

```bash
python3 stocklab.py disclosures
python3 stocklab.py disclosures US:AAPL --since 2025-01-01 --limit 10
```

不指定标的时显示自选中的 A 股、美股；读取完全离线。每只标的显示最后一次同步的 UTC 时间、查询范围、结果及条数。同步失败保留旧结果；成功但返回 0 条不等于源站没有公告。每次同步默认向前 30 天，单次最多 90 天跨度。同一文件重复同步不会产生重复记录，也不会因为查了较窄范围而删除旧记录。历史缓存不是某个历史时点可用性的证明。

## A 股 / 美股自选日报（离线）

```bash
# 可选但建议安装；否则仍可看披露，行情无法确认相邻交易日。
python3 -m pip install exchange-calendars

# 只预览，不改数据库，不消耗披露记录
python3 stocklab.py daily-report

# 生成新文件并记录本次披露，之后同标的同源同文档不会重复
python3 stocklab.py daily-report --output "reports/$(date +%Y-%m-%d-%H%M%S).md"

# 使用自定义 CSV 来源、设置异动阈值为 3%
python3 stocklab.py daily-report --cn-source my-cn --us-source my-us --threshold 3
```

若升级时把新版解压到另一个目录，用 `python3 stocklab.py --db /原项目/data/research.sqlite3 daily-report` 指向原库，预览后再加 `--output`。第一次保存只新增日报跟踪表，不覆盖自选、行情或披露表。保存拒绝覆盖既有文件，需用本地支持硬链接的文件系统；写出失败不会推进已读进度。若文件已写出而数据库提交未确认，程序会提示，下一次可能重报（不会悄悄漏掉）。日报含本地自选名称，生成后保存在指定位置，不外发。

- **行情**：两市各用本地交易日历（含收盘后 90 分钟缓冲）。默认来源同 v0.3；两条收盘记录须相邻、同源、同口径、同币种。最新或前一交易日缺数据则不计算；不会用旧收盘替代。原始未复权波动绝对值达到 35% 时只列为待核对，不上榜。它不自动判断或调整拆股、分红，低于阈值的公司行动也仍可能影响未复权涨跌。
- **披露**：每只标的首次默认列近 7 个市场本地自然日（`--first-days 1–90`）；已缓存的旧披露作为去重基线。之后只列尚未写入过的披露，后同步到的旧披露会标注。SEC 官方申报日和接收时间分别显示；有接收时间的记录可能在官方申报日前已可见于缓存。可查看原文链接。
- **覆盖**：日报不联网。它区分从未同步、上次日报后未同步、同步失败、查询窗口未覆盖。本地没有新增记录不代表市场没披露。本期先手动运行已有的行情和披露同步命令，再生成日报。示例见 `examples/daily-report-synthetic.md`。

## 日线趋势回测 v0.5（仅研究模拟）

用随包合成样例跑通两市，不碰自选库：

```bash
python3 -m pip install exchange-calendars
work="$(mktemp -d)"
python3 stocklab.py --db "$work/demo.sqlite3" import-csv examples/backtest-synthetic.csv --source synthetic --basis raw
python3 stocklab.py --db "$work/demo.sqlite3" backtest US:IBM --source synthetic \
  --start 2025-07-01 --split 2025-07-08 --end 2025-07-11 --lookback 2 \
  --output "$work/us-result.json"
python3 stocklab.py --db "$work/demo.sqlite3" backtest CN:600519 --source synthetic \
  --start 2025-07-01 --split 2025-07-08 --end 2025-07-11 --lookback 2 \
  --blocks examples/backtest-blocks-cn.csv --output "$work/cn-result.json"
```

跑自己的数据时，指定已同步或已导入的未复权数据和真实日期范围，可省略 `--source` 选市场默认源。只读 SQLite，不需要先把股票加到自选；每次单标的单币种，不做跨市场组合或汇率换算。历史数据须覆盖整个区间，遇到缺日、跨币种或大幅未复权跳变（≥35%）直接停下，不用更早的价格凑成交。日历沿用上面的 XSHG/XSHE（不可用时提示沪市参考）和 XNYS；不支持的交易所或日历覆盖不足时不回测。

- **模型**：只做多或空仓。收盘价高于 N 日均线，尝试持有；否则尝试空仓。收盘后才生成信号，最多在下一交易日收盘模拟一次，未成则由下一收盘信号重新决定。该模型不用次日开盘价，也不在信号当日或同一天反手。买入持有在同一段均线首次可计算后才发出首次买入信号，使用同样的费用、滑点和阻挡条件。
- **样本外**：`--split` 及之后的首个交易日为样本外起点。双方每段重新以现金开始（不继承持仓或挂单），样本外可用更早已经发生的价格算均线。样本内至少 N+1 个交易日，样本外至少 2 个。程序不优化参数；反复看样本外再改参数会失去这一验证意义。
- **模拟成本**：默认资金 100,000 本币，A 股和美股的模拟整手分别假设 100 股、1 股，用 `--lot` 可改。默认手续费和滑点各 5 基点（0.05%），可设 `--fee-bps`、`--sell-fee-bps`、`--min-fee`、`--slippage-bps`。费用为「按成交额算的手续费与最低手续费取高者」再加卖出额外费用，按分向上取整。全部是模型参数，不代表券商费率、税率或交易所规则。
- **限制与输出**：可传 `--blocks` CSV（列 `date,buy,sell`，0 禁止、1 允许），例如指定有收盘价但当日不能买入或卖出。不传时假设下个收盘可交易；程序不会从收盘价推断涨跌停、停牌、卖空、成交量和流动性。无分红再投资、拆股自动处理或现金利息，不能当作总回报或实盘成交验证。期末按收盘估值，不强制卖出。终端显示收益、最大回撤和累计成交额/起始本金；JSON 增加逐日净值、费用、滑点估计、成交及被阻挡的尝试。金额在 JSON 中用字符串保存以保留精度；文件不会覆盖已有文件。

## 本地模拟交易账本 v0.6

```bash
python3 -m pip install exchange-calendars
bash scripts/paper-demo.sh   # 合成资金和价格，两市示例，结束后清理临时库
```

自己做模拟时，下面的命令把流水写进当前目录下独立的 `paper.sqlite3`，不动行情库。如果省略 `--paper-db`，默认用项目下的 `data/paper.sqlite3`。先初始化一次；已存在的文件不会覆盖。`--paper-db` 要放在 `paper` 后、具体操作前。

```bash
python3 stocklab.py paper --paper-db ./paper.sqlite3 init
python3 stocklab.py paper --paper-db ./paper.sqlite3 fund USD 1000 --request-id usd-funds
python3 stocklab.py paper --paper-db ./paper.sqlite3 order ex-1 US:IBM buy 10 \
  --limit 10 --fee-cap 2 --day 2026-09-30 --request-id ex-1-create
python3 stocklab.py paper --paper-db ./paper.sqlite3 fill ex-1 4 \
  --price 9.5 --fee 1 --day 2026-09-30 --request-id ex-1-fill-a
python3 stocklab.py paper --paper-db ./paper.sqlite3 cancel ex-1 \
  --day 2026-09-30 --request-id ex-1-cancel
python3 stocklab.py paper --paper-db ./paper.sqlite3 status --json
python3 stocklab.py paper --paper-db ./paper.sqlite3 reconcile
```

- **资金和限价单**：CNY 对应 A 股，USD 对应美股，不换汇、不透支、不裸卖空。买单按未成交数量×限价和剩余费用预算冻结资金，卖单冻结可卖股数。部分成交按输入的价、量、费用扣账，成交累计费用不能超过 `--fee-cap`；撤单只解除未成交部分，已成交部分不动。没有自动成交、券商凭证、真钱入金或订单发送。
- **重试与对账**：订单有独立编号，每次操作也需唯一的 `--request-id`。安全重试须用原编号和相同参数；同号不同参数会拒绝。SQLite 把流水和校验检查点一并提交。用 `events --limit 30` 看最近流水（整数金额为本币万分之一），用 `reconcile --expect snapshot.json` 对比独立预期的资金和仓位。快照可用 `examples/paper-expected-synthetic.json` 的格式，也接受完整的 `status --json` 输出。内部重放可发现流水被修改或尾部丢失，不是防恶意篡改证明，也不等同券商对账。
- **两市模拟日期**：各市场日期只能向前。订单、成交、撤销及 `advance CN --day YYYY-MM-DD --request-id 新编号` 需发行市场日历确认（深圳日历缺失时用沪市参考；美股用 XNYS 参考）。`advance` 推进模拟时钟但不产生交易。模型只锁定 A 股当日新增的股数，不锁旧仓；下一模拟交易日解锁。验收覆盖[上交所 2026 年国庆休市窗口](https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml)。美股不做同样的股数锁；[SEC 的现金账户示例](https://www.investor.gov/introduction-investing/general-resources/news-alerts/alerts-bulletins/investor-bulletins/updated-9)也区分全额现金购买证券和再使用未交割卖出资金的情况。本账本将模拟卖出款即时计入余额，**不模拟真实资金交割、账户限制、整手/最小报价、停牌或涨跌停**，不可当作券商规则校验。日历只做日期级参考，不判断实际盘中时段或个股可交易状态。

## 持仓成本、盈亏与 CSV 对账 v0.7

直接用 `--paper-db` 指向 v0.6 的原账本，无需迁移或重新入账。新版从已核对的原模拟成交重放成本；查询、核对和导出均只读账本。旧版 `reconciliation_snapshot` 与 `reconcile --expect` 格式仍可用。

```bash
python3 stocklab.py paper --paper-db ./paper.sqlite3 pnl
python3 stocklab.py paper --paper-db ./paper.sqlite3 export --table fills --output ./fills.csv
python3 stocklab.py paper --paper-db ./paper.sqlite3 export --output ./paper-audit.zip
python3 stocklab.py paper --paper-db ./paper.sqlite3 reconcile --expect ./expected.json
```

- **成本与盈亏**：按首次模拟成交入库顺序逐批 FIFO（先买先卖），买入费用入成本，卖出费用从收入扣除。部分卖出时按原批次成本累计按比例分摊到本币万分之一，余量随剩余仓位留存，最后卖完清零。每股成本是显示用的四位小数。已平仓标的仍保留已实现盈亏；人民币和美元分列，不折算。采用研究用口径，不是税务成本，不含分红、公司行动或未实现盈亏。
- **对账**：重放同时检查 FIFO 批次股数与持仓、以及各币种「现金 + 持仓成本 = 累计模拟入金 + 已实现盈亏」。独立预期文件可在原 `cash`、`positions` 上增加 `cost_basis`（标的到金额字符串）和 `realized_pnl`（CNY 与 USD，可为负）。格式见 `examples/paper-cost-expected-synthetic.json`。
- **导出**：整包含现金、持仓、订单、成交、未卖出批次、卖出与买入批次配对 6 张 UTF-8 CSV，另含标注流水序号、校验值与表行数的 `manifest.json`。单表用 `--table cash|positions|orders|fills|lots|matches` 输出 CSV，导出不会覆盖既有文件。`fills.csv` 中 `cost_basis` 为买入新增或卖出冲销的成本，`cash_change` 是带正负号的净现金变动，买入行的 `realized_pnl` 留空。用 `buy_seq`、`sell_seq` 在匹配表追溯原成交。仍是本地模拟，不连接券商。

用 `bash scripts/paper-cost-demo.sh` 可在临时账本体验两市的盈利、亏损、对账和导出（需要安装 `exchange-calendars`）。

## 模拟持仓估值与未实现盈亏 v0.8

```bash
# 用默认行情库与模拟账本
python3 stocklab.py paper value

# 自定义账本、行情库和行情来源；两库都只读，无需迁移
python3 stocklab.py paper --paper-db ./paper.sqlite3 value \
  --prices-db ./research.sqlite3 --cn-source akshare-tx --us-source alpha-vantage --json
```

- **价格口径**：当前模拟持仓按选定来源的未复权日线估值，一市场一来源。不会联网、混用其它来源、复权价格或币种。`--prices-db` 默认是项目行情库 `data/research.sqlite3`，默认库尚未创建也可看持仓成本；显式指定路径但不存在会报错。
- **报价新鲜度**：分交易所确定已收盘日，沿用收盘后 90 分钟的发布缓冲。假日和未完成的日线即使已缓存也不会拿来估值。报告显示应到日、报价所属日、来源和缓存写入时间；写入时间不等于官方发布时间。缺新价时可看最近 90 个自然日内的旧价作参考，但不计入估值。日历未知、币种不符、价格无效、相邻未复权日线跳变达 35%、报价早于最近一笔模拟成交等也不会计值。这个跳变检查不能确认拆股或检测所有公司行动。
- **金额与覆盖**：市值 = 股数 × 收盘价，四舍五入到本币万分之一；未实现盈亏 = 市值 − 剩余 FIFO 成本（已含模拟买入费用，不估算潜在卖出费用）。CNY、USD 各自统计。某币种只要有任一持仓未估价，就不出账户总值；仍显示未估价的账面成本及已估价持仓小计。没有把旧报价、缺报价或成本当成当前市值。
- **时点限制**：仅估当前模拟账本，不提供历史 `--as-of`。如果账本推进到了某市场未来日期，拒绝把未来仓位与今天价格混算。用 `--json` 可查看同一份结果的流水序号、哈希、覆盖和逐仓状态。与 v0.7 的对账及 CSV 输出互不影响。

可运行 `python3 scripts/paper-value-demo.py` 用临时库、合成报价和固定演示时间验证两市场景，需要安装 `exchange-calendars`。纽交所 2026 年感恩节次日提前收盘的回归参照 [NYSE 官方交易日历](https://www.nyse.com/trade/hours-calendars)。

## 只读风险概览 v0.9

```bash
python3 stocklab.py paper risk
python3 stocklab.py paper --paper-db ./paper.sqlite3 risk \
  --prices-db ./research.sqlite3 --cn-source akshare-tx --us-source alpha-vantage --top 5 --json
```

和 `paper value` 读同一个时点、同一份账本流水和行情规则。人民币和美元独立报告，不联网、不更改数据库、不下单、不触发通知。

- **现金**：列出余额、预留（未完成买单）和可用现金。估价完整且总值大于零时，才计算总现金和可用现金各占账户总值的比例。纯现金账户可显示 100%，空账户的分母为零则不显示比例。
- **集中度**：在该币种的持仓全部估价且股票市值大于零时，按单股市值列出前 N 只（默认 3，可设 1–20），每只各自占股票市值和占「现金 + 股票市值」的比例；排名并列时按代码排序。报价不全时不计算全账户集中度、现金比例或账户总值，只显示已估价持仓市值小计。
- **报价覆盖**：列出未估价标的、状态原因、报价日和应到日。未估价仓位占比按标的数算，未估价账面成本占比按 FIFO 账面成本算，**都不等于缺失的市值占比**。比例保留两位小数，分别四舍五入；没有分母时显示空值（JSON `null`）。

运行 `python3 scripts/paper-value-demo.py` 可一起验收估值和风险概览（需要 `exchange-calendars`），只用临时库和合成样例。

## 时间点研究快照与可复现回测 v0.10

先跑随包合成示例（需要 `exchange-calendars` 来冻结交易日，不联网）：

```bash
bash scripts/research-demo.sh
```

自己试跑：

```bash
work="$(mktemp -d)"
python3 stocklab.py research freeze --input examples/research-pit-synthetic.json \
  --instrument us-demo-01 --source synthetic --listing-source synthetic \
  --start 2025-07-01 --end 2025-07-11 --output "$work/snapshot.json"
python3 stocklab.py research inspect --snapshot "$work/snapshot.json" --day 2025-07-08 --at 2025-07-08T20:00:00Z
python3 stocklab.py research replay --snapshot "$work/snapshot.json" --split 2025-07-10 \
  --lookback 2 --output "$work/run.json"
python3 stocklab.py research verify-run --snapshot "$work/snapshot.json" --run "$work/run.json"
```

- **输入**：独立 JSON 研究数据，不读写原行情库或模拟账本。一个稳定证券 ID 对应可以变更的历史代码；每条历史代码、未复权日线、财务事实和公司行动都要有来源和带时区的 `available_at`，不是把报告期或下载日期假装成发布时间。代码有效区间左闭右开；更正保留新版本。现有 CSV 或披露缓存不会自动升级为可信历史时点数据。格式及字段见 `examples/research-pit-synthetic.json`。
- **不看未来**：冻结交易日及收盘时刻；每日只采用当日收盘到「收盘 + 90 分钟」之间已可用的最新报价版本。之后到的修订不会倒灌，也不回溯改写这条研究价格序列。财务事实与历史代码可以按 `inspect --at` 查看当时可见版本；当前均线策略不使用财务指标。缺日线、上市代码不唯一或跨退市缺口时拒跑，未对退市清算或历史指数成份建模。
- **公司行动**：从一个指定来源读拆股和每股现金分红（`--action-source` 默认同报价源）。除权后的总回报指数仅用于策略信号；模拟成交仍用下一交易日的未复权收盘价。拆股调整实际模拟股数；除息日用进场前持仓确认应收，派息日才进可用现金，未支付的应收计入估算净值。无碎股处理、税费或红利再投资；不猜测同日拆股和分红顺序，也拒绝除权日收盘后才可用的公司行动。
- **复跑与审计**：报告包含数据哈希、引擎版本及源码哈希、参数、逐日使用的报价及时间、成交、净值和公司行动流水。同一快照用同版代码可离线复跑，复跑无需再安装日历库；`verify-run` 对比完整结果。哈希是变更检测，不证明输入数据真实。样例验证的是软件行为，不是策略收益或实盘可执行性。

## 验收（Mac / Linux）

```bash
bash scripts/verify.sh
# 安装已验证版本的日历包并要求完整离线验收：
python3 -m pip install -r requirements-calendar.txt
bash scripts/verify.sh --require-calendars
# 使用已安装 AKShare 和 exchange-calendars 的 Python；真实请求须显式启用：
bash scripts/verify.sh --live-cn --live-us
# 设置 STOCKLAB_SEC_CONTACT 为自己的联系邮箱之后：
bash scripts/verify.sh --live-sec
```

v0.3 云端实测：腾讯返回 3 条贵州茅台日线、巨潮返回同一时间段的 24 条公告、Alpha Vantage 官方 demo 返回 100 条 IBM 日线。v0.4 日报离线验收不做真实接口请求；真实 SEC 调用、自有美股密钥及 MacBook 仍待验证。

验收脚本只使用临时数据库，不覆盖已有行情，不安装包，不接券商。离线脚本默认不发任何请求；测试使用 Mock，未装日历库时跳过真实交易日历用例。同步限流、SEC 403、巨潮超过 35 秒都会提示原因并保留缓存。模拟账本使用独立临时库验收，不接券商或下实盘订单。

完整离线验收覆盖单标的回测、旧组合计划和显式策略配置。GitHub Actions 在 Linux 检查 Python 3.10 标准库路径，并在 Linux 和 macOS 用 Python 3.12 运行完整离线验收。

## v0.11：A 股 / 美股多资产组合回放

v0.10 的单标的 `research` 不变。新的 `portfolio` 读取同样的时点数据格式（未复权价格、上市代码历史、公司行动），将组合参数和各市场本地交易日历一同冻结。在每个市场分别估值、生成调仓计划和模拟成交；同一市场多个标的共享现金，人民币和美元严格分账，没有隐式换汇或合并净值。

```bash
# 新建快照需要日历包，复跑和验证则只需 Python 标准库与冻结快照。
python3 -m pip install -r requirements-calendar.txt
bash scripts/portfolio-demo.sh

# 若需保留产物，改用这些命令，文件名须未被占用：
python3 stocklab.py portfolio freeze --input examples/portfolio-synthetic.json \
  --plan examples/portfolio-plan-synthetic.json --output my-portfolio.snapshot.json
python3 -S stocklab.py portfolio replay --snapshot my-portfolio.snapshot.json \
  --output my-portfolio.run.json
python3 -S stocklab.py portfolio verify-run --snapshot my-portfolio.snapshot.json \
  --run my-portfolio.run.json
```

- **参数：** `books.CN` / `books.US` 任选其一或两者。每个账本有起始资金、按证券稳定 ID 填写的目标权重（总和不超过 1）、每隔多少个本地交易日调仓、费用和滑点。未分配权重保留现金。`sma_lookback=0` 使用固定权重；填写 2–250 时，只有含已知公司行动的收益指数严格高于该均线的标的保留原权重。失去的权重不重新分给其他资产。
- **决策与成交：** 本地收盘后 90 分钟冻结可用行情，决策只使用该账本数据。固定目标股数按决策价生成；下一本地交易日才按该日收盘价加滑点模拟成交，卖出先处理、买入按稳定 ID 排序并受共同现金约束。禁止成交与资金不足的未成交部分到期，不自动续单；下一次调仓可产生新意图。用 `blocks` 明确标注某证券、某交易日、某方向禁止成交。缺少本地日线或有效历史代码时直接拒绝回放，不拿旧收盘价成交。
- **现金和持仓：** USD 模型只用已结算现金买入，卖出款先进入待结算并计入净值。可在 `settlement_days` 填经过核对的窗口内结算日期；留空（JSON `null`）时用下一冻结交易日作模型代理，不当作券商规则。窗口最后一次估值尚未结算或无法确认窗口内结算日的款项保留为应收。CNY 模型卖出所得立即计为模拟购买力，不代表可取现金。已持股拆股和现金分红可追溯；拆股使旧数量意图失效，碎股和不明确的公司行动拒绝估算。
- **验收和限制：** 输出含决策时点、标的权重/目标、行情版本 ID、成交/未成交原因、现金、待结算款、分红应收、持仓、净值、费用和最大回撤。使用简化整手（A 股 100、美股 1）；未建模完整交易所规则、涨跌停撮合、停牌状态来源、盘口流动性、券商真实购买力或税务。收盘价仅为模拟代理，不保证可成交。示例所有价格均为合成数据。没有券商接口或实盘下单；下一阶段为模拟订单生命周期、风控和对账。

### Strategy Framework V1

在每个市场的账本中用 `strategy` 替换 `sma_lookback`，即可按账本选择固定权重、单均线、双均线或动量。沿用 `weights` 定义标的和基础权重，未分配的部分留作现金。旧计划和旧冻结快照仍可读。运行方法、参数和自定义插件接口见[策略开发指南](docs/strategy-framework.md)，双市场配置见[合成示例](examples/portfolio-strategies-synthetic.json)。

### Strategy Evaluation V1

在同一份冻结快照上比较多种策略及固定权重基准。各市场按本地交易日做参数网格搜索、Walk-forward 验证和最终样本外评估，并生成带收益曲线的离线 HTML 报告。命令、合成配置和指标口径见[策略评估指南](docs/strategy-evaluation.md)。

### Single Stock Strategy Calibration V1

在 Web Console 打开 **单股校准**，选择已准入批次并粘贴独立保存的指纹，或单独运行合成演示。可逐折比较策略与最终保留期，导出 JSON、Markdown 和 HTML。[启动与使用说明](docs/web-console.md#single-stock-calibration)。

基于单股分析的 trend-review-v1 价格规则，比较组合规则、单项策略与 Buy & Hold。复用滚动训练/验证和独立保留期，报告收益、回撤、Sharpe、换手率及交易成本，并生成 Markdown 与带净值曲线的 HTML 报告。正式校准须先执行 `admit-mu`，并传入准入指纹。参见[研究数据准入与合成测试](docs/research-data-admission.md)。MU 示例、历史数据要求和财务数据局限见[单股策略校准指南](docs/single-stock-calibration.md)。

## v0.12：离线订单管理、风控和对账

```bash
python3 stocklab.py oms replay examples/oms-us-synthetic.json --require-matched
python3 stocklab.py oms replay examples/oms-cn-synthetic.json
bash scripts/verify.sh
```

美股样例：买入意图 100 股，先成交 40 股；申请撤单后再成交 20 股；终态取消剩余 40 股。两笔费用以不同顺序到达，最终 60 股，成交额 620.00 美元、含费成本 620.60 美元，释放未成交资金预留。A 股样例：期初 100 股可卖，当日新买 100 股后持仓 200 股，仍只有 100 股可卖，卖出 200 股的意图被阻止。两个例子都是合成数据。

### 输入边界和使用约定

- 每个日志只含一个账户、一个市场、一个交易日期。期初现金、持仓、可卖量是给定基线，不能包含尚未终结的跨日委托。使用美东/上海当地日期区分日志日，接收时间 `at` 按 UTC 秒、非递减顺序；同秒按文件顺序。只在该当地日期内接收新意图，不会校验开市、涨跌停、板块手数或券商权限。金额用十进制字符串，数量为整数股。
- `quote` 提供行情时间和价格，`intent` 仅做本地风控及资源预留，`status` 是外部状态证据；`execution` 才改变持仓和成交额。单笔/当日上限按通过风控的限价名义金额累计，撤单不返还当日额度；买入集中度以当前持仓加未完成买单测算。可卖量只从期初给定额度扣减，不把当日买入变成可卖。两市卖出款都不回补本日志购买力，不模拟跨日交收或实际券商购买力。
- 撤单待确认时保留余量，状态回报不代替成交回报。终态带累计成交量，必须与逐笔成交相符才释放剩余本金。冲突状态会保留为异常。相同意图 ID 的重放不会新增订单；即使原意图被阻止，重用该 ID 也不会重新提交。回放工具没有发送订单、撤单或自动重发能力。
- 成交修正由归一化来源显式提供 `family` 与递增整数 `revision`，不是从 ID 后缀自动猜测。最新版本替代原经济结果；旧版本保留供审计。费用用精确 `execution_id` 和本币匹配，旧版本费用不会转给修正版。费用未齐时 `net` 为 `null`，保留未用费用额度；币种、同 ID 数据或终态冲突不会自动覆盖或清除，应核实源数据。
- `link` 模拟断线/重连。重连不自动解除风控；`reconcile` 需要同账户同市场、覆盖期初至最新订单证据的独立快照，明确标出开放订单、已完成订单、逐笔成交、费用和账户快照是否齐全，并逐项比对。只拿到空订单列表不能解除未知状态；应把查明的正式回报追加到日志再对账。期末快照的现金应与输出 `cash_basis` 同口径，终态费用可能尚未齐备。历史对账在出现更新证据后标为 `STALE`。收集、确认覆盖声明和规范化外部数据仍由使用者负责。
- 输出包含逐事件审计、当前与被替代的成交、预留、对账差异和输入文件 SHA-256。默认返回 0 表示日志成功解析，不表示对账无差异；启用 `--require-matched` 后，未匹配、已过时或账户仍有全局风控锁返回 2；输入/读取失败返回 1。不会修改原日志、行情数据库或纸面交易账本。日志可能含账户和成交数据，请勿提交真实日志或报告到公开仓库。

这版不连接任何券商、不需要交易凭证，也不将 v0.11 的回测信号转换成可执行订单。下一节介绍模拟账户文件的离线核对；实际采集和账户验证仍需单独授权。

## v0.13：IBKR Paper 离线只读对账

```bash
python3 stocklab.py paper-observe ibkr \
  examples/oms-us-synthetic.json \
  examples/ibkr-paper-normalized-synthetic.json --require-match
```

这条命令比较两个分开的本地输入：v0.12 OMS 事件日志，以及一份独立采集并归一化的 IBKR Paper 快照。样例是合成文件，不是 IBKR 原生导出；该版本不采集回调、不读取原生 Flex/CSV、不装券商 SDK，也不联网、写数据库、下单或解除 OMS 的风控锁。限单账户、单个纽约日期、美股整股、USD 长仓限价单；A 股原有离线 OMS 保留，券商适配不在本版。

- **核对什么。** 用显式提供的一对一 `order_links` 连接本地订单号和 IBKR 的 `permId`；不按 API 客户端订单号、股票代码或成交数量猜。开放订单和已完成订单分开；确认终态才认撤单，`Inactive` 等未映射值列为异常。成交按完整 `execId` 比对订单、标的、方向、数量和价格；费用按完整 ID 和币种另行比对。必须保留完整成交 ID，不能截断后缀或把旧版费用移给新版；v0.15 可同时接收保留的历史版本。期末独立比对持仓、可卖量及同口径现金。
- **覆盖怎么填。** 见样例五个 `coverage` 区块。每个数据通道独立声明 `complete`、`partial` 或 `unavailable`；完整历史须从 OMS 期初覆盖到共同 `as_of`，账户快照须与该时间一致。任何采集空档、跨日历史不足或不确定费报都标不完整；不要把空快照当作零成交，也不要从不同采样时点填成同一时点。如果未能可靠获得 v0.12 使用的现金口径（期初已交收现金扣买入额及已知费用，不计卖出回款），请保留真实口径标签，工具会返回不完整，而不是假定券商购买力等同。
- **怎么看输出。** `MATCHED_OFFLINE` 仅说明声明覆盖范围内的两份文件一致；不认证来源、账户、覆盖或采样原子性，不代表实盘就绪。 `MISMATCH` 是完整性声明下仍有差异，`INCOMPLETE` 是至少一项证据不充分；两者都可附带差异字段。 `local_oms_interlock` 单列，文件比对永远不会解除它。加 `--require-match` 时，未匹配返回 2，格式或读入错误返回 1；两个输入 SHA-256 随结果输出。真实日志、账户标识及成交文件请只放在本地 `data/`，不要提交到公开仓库。

后续若获授权开发采集器，可从 [非绑定开放订单](https://www.interactivebrokers.com/docs/tws-api/doc/orders/modify-order)、[已完成订单](https://www.interactivebrokers.com/docs/tws-api/doc/order-management/completed-orders)、[逐笔历史与覆盖限制](https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details) 和 [独立费用回报](https://www.interactivebrokers.com/docs/tws-api/ref/commission-and-fees-report) 入手。不要用可能绑定手动订单的请求代替非绑定快照；成交历史受 TWS/IB Gateway 配置限制，需要实测。费用不能用成交回报结束来推定已齐。

## v0.14：IBKR Paper 回调采集与断线保护

先离线验证，不需要 IBKR 账户或 SDK：

~~~bash
mkdir -p data
python3 stocklab.py paper-collect replay examples/ibkr-paper-callback-staggered.json \
  > data/ibkr-observation.json
python3 stocklab.py paper-observe ibkr examples/oms-us-synthetic.json \
  data/ibkr-observation.json --require-match
# 样例预期：INCOMPLETE，退出码 2；余额和持仓早于后一笔成交，费用也未齐。
~~~

- 采集文件保留请求通道、ID、独立结束标记、回调接收时间与顺序。手续费可先到，等到精确成交 ID 可归属后才纳入对账；未知费用 ID 不显示。没有可靠累计成交量的订单不会默认填 0。
- 连接断开即截断本轮；后到回报和结束标记不会与旧回合合并。IBKR 的 1102 说明行情订阅恢复，不代表委托、成交或费用历史连续。本采集器不自动重连、补查或重发订单。
- 每个结束标记只代表相应初始通道结束，不覆盖其他通道。余额、持仓、费用不能拼成共同时间点；账户现金不是 OMS 的购买力口径。即使初始回调全齐，本采集包仍只标部分覆盖，且不写共同账户快照。要达到完整离线匹配，仍需另一份独立整理并确认覆盖及资金口径的 v0.13 快照；不得修改采集包来冒充完整证明。

### 可选：在自己的 Paper 会话中试采

此入口的传输层仅用模拟 SDK 测试过，未在真实 TWS / IB Gateway 上验收。确认自己已登录 **Paper**、在本机打开 API 并保持 **Read-Only API**，然后安装与本机版本匹配的 [官方 Python TWS API](https://www.interactivebrokers.com/docs/tws-api/doc/introduction)。在当前终端私下设置环境变量 **STOCKLAB_IBKR_PAPER_ACCOUNT**，值为实际 Paper 账户号，不要放在命令行参数、Git 或分享文件中：

~~~bash
# 7497 为 TWS Paper 默认端口；用 IB Gateway Paper 时改为 4002。
python3 stocklab.py paper-collect ibkr --port 7497 --client-id 91 \
  --account-alias my-paper --timeout 20 --confirm-paper-read-only \
  > data/ibkr-paper-private.json
~~~

连接固定为 127.0.0.1、默认 Paper 端口、非零客户端 ID；还要求握手报告与指定的单个 Paper 账户完全一致。端口和账户格式不是服务器只读设置的证明，请自己确认。仅请求非绑定开放委托、当天可见的已完成委托、逐笔成交、账户摘要和持仓；没有下单、撤单、绑定或交易权限写操作。仅接收识别到的 USD 美股整股记录。可用 `--order-links PATH` 提供本地订单号与 `permId` 的 JSON 映射。输出虽不写原始账户号，仍含成交/委托标识和金额，请只保存在本地 `data/`。A 股券商未接入。

IBKR 文档：[Paper 端口、只读选项](https://www.interactivebrokers.com/campus/trading-lessons/installing-configuring-tws-for-the-api/?retakeFinal=1)、[账户摘要](https://www.interactivebrokers.com/docs/tws-api/doc/accounts/summary)、[持仓回报](https://www.interactivebrokers.com/docs/tws-api/doc/accounts/positions)、[连接状态](https://www.interactivebrokers.com/docs/tws-api/doc/error/codes)。

## v0.15：IBKR Paper 成交更正与费用对账

- 在同一账户、同一纽约日期、单腿美股整股成交的前提下，按 [IBKR 的 ExecId 更正规则](https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details)，只把最后一个点后的数字当版本号。同组以最高数字版本参与对账，和到达顺序无关；其他部分成交独立保留。仅适用于该 IBKR 输入，通用 OMS 仍使用显式 `family` / `revision`。
- 采集包保留原始归一化回调和接收时点。输出的 `execution_revisions.superseded_by` 用完整 ID 说明替代关系；`unresolved_ids` 列出无法判定的记录。编号冲突（如 `.02` 与 `.2` 同时出现）、同 ID 内容冲突、订单/标的/方向不一致或无法解析的 ID 不猜测，返回 `INCOMPLETE`。
- 手续费仍只认当前版本的完整 ID，旧费用不继承；没有对应成交的费用不按组名推断。采集完成标记不代表覆盖齐全。本版未验证真实 Paper 连接，不支持组合单或将作废成交当成零股更正。
- 离线验证：`bash scripts/verify.sh`。回归用合成回报验证 `paper-observe ibkr … --require-match`：两笔有效部分成交合计 60 股，成交额 630.00 美元，含费成本 630.65 美元；缺少更正版本手续费时不能通过。

## v0.16：东财掘金 A 股仿真证据与只读对账

对应 **东财掘金量化终端的仿真账户**，不是东方财富 App 的普通模拟炒股，也不是 EMT 实盘。第一版只处理本地文件，不加载 SDK、不连接券商、不读密钥、不报撤单、不改账本。美股 IBKR Paper 流程不变。

### 离线验收

```bash
# 独立完整合成证据：持仓 200 股、可卖 100 股，现金同口径为 8995 元。
python3 stocklab.py paper-observe emgm examples/oms-cn-synthetic.json \
  examples/emgm-paper-normalized-synthetic.json --require-match

# 转换分时取得的 SDK 查询结果；本例预期 INCOMPLETE、退出码 2。
mkdir -p data
python3 stocklab.py paper-collect emgm-file examples/emgm-sdk-export-synthetic.json \
  > data/emgm-capture.json
python3 stocklab.py paper-observe emgm examples/oms-cn-synthetic.json \
  data/emgm-capture.json --require-match
```

### SDK 查询记录如何进工具

1. 将已在明确的**单一仿真账户**中取得的 SDK 查询结果装入样例的 JSON 外层。以 [交易查询](https://emt.18.cn/api/quant-help/python/trade_data.html) 和 [交易回报](https://emt.18.cn/api/quant-help/python/python_trade_event.html) 为字段参考，保留各通道实际接收时间 `received_at`（UTC）、原始 `account_id` 与柜台 `order_id`、完整 `exec_id`。`orders`、`executions`、`positions` 是列表，`cash` 是一个对象；没取到的通道不要填空来冒充已查询。原始 JSON 仅保存在本地，转换产物不复制账户号字段或账户名，但仍可能含成交标识和持仓，请勿上传真实记录到公开仓库。
2. 转换器将每个通道标为部分覆盖，保留查询接收时点和原文件 SHA-256。账号不一致或回报中缺失账号 ID 时拒绝转换，不按别名、策略名或持仓猜匹配；也不拼接跨上海日期的查询。金额使用可精确表示的十进制（最多六位小数），不任意四舍五入 SDK 浮点尾差；v0.17 对经核验的二进制浮点回编码有窄范围处理，见下文。订单映射 `order_links` 从本地订单 ID 到明确对应的柜台 `order_id`；不能用相同股票或数量代替。
3. 成交与费用按完整 ID 分开核对；不同分笔共用柜台订单号也不合并成一笔。撤单拒绝不是成交或撤单终态，待报或状态不清不当作成功，回报重复不重复计入；同 ID 内容冲突、证据过时或采集期间存在断线均不能报匹配。不会把 SDK 回报示例的 `commission=0` 当作费用已确认，也不会把柜台可用资金或未冻结仓位直接当作 OMS 现金或 T+1 可卖量。

独立规范化文件可按样例另行提供真正同口径的费用、现金和结算可卖数量，并按通道声明覆盖范围。只有同一上海日期、一个账户、沪深 A 股整股限价单在本版范围内；不验证实际证券主档、交易所撮合或真实手续费。即使 `MATCHED_OFFLINE`，也只能说明这两份本地文件一致，不证明券商会话或自动解除 OMS 风控。真实仿真终端的 SDK、账户权限、报文字段及 Mac/Windows 兼容性尚未验证。官方 `MODE_LIVE` 同时用于仿真和实盘，不能作为仿真身份判据；没有绑定证明时不打开直连入口。[仿真终端指南](https://emt.18.cn/api/quant-help/guide/guide.html) · [SDK 模式](https://emt.18.cn/api/quant-help/python/python_basic.html)。

## v0.17：在东财掘金终端一键采集仿真查询

v0.16 的文件流程不变。新增 [一键查询策略模板](examples/emgm_strategy_readonly.py)：由你在**已登录且只绑定一个 A 股仿真账户**的东财掘金终端运行。策略只请求日内委托与执行回报、指定账户持仓和可用资金，生成 v0.16 转换器直接可读的本地 JSON。不启动或登录终端，不需要在配置中填写密码或 token，也没有下单、撤单接口。

1. 在终端新建一个专用策略，切到 **仿真**，只绑定一个 A 股仿真账户，不要绑定实盘。复制模板到该策略入口，并将 `STOCKLAB_ROOT` 指向本地本仓库、`PRIVATE_CONFIG` 指向下面的配置文件。路径均用绝对路径；请使用终端支持的、项目兼容的 Python，并确保有 IANA 时区数据（Windows 上若缺失，可在该 Python 环境安装 `tzdata`）。
2. 在仓库之外的私有目录创建配置。用终端策略详情显示的仿真账户 ID 替换占位值（不是券商密码、不是普通炒股 App 账号）；`account_alias` 与 OMS 日志相同，可以先留空映射对象 `order_links: {}`，没有委托映射会显示未覆盖。请保证输出的父目录已存在，文件名未被占用。
   ```json
   {
     "confirmation": "single-emgm-paper-account-read-only",
     "account_id": "YOUR_PAPER_SDK_ACCOUNT_ID",
     "account_alias": "cn-paper",
     "output": "C:/YourPrivateFolder/emgm-capture-001.json",
     "order_links": {}
   }
   ```
3. 运行策略，看到 `StockLab read-only export saved` 后可在终端停止。每次运行最多尝试一次；若失败，排查仿真绑定，再手动重跑。将生成的文件放在本机私有目录，用下列命令处理（示例使用 Bash；不要把报告或账户文件提交到 GitHub）。
   ```bash
   python3 stocklab.py paper-collect emgm-file /private/path/emgm-capture-001.json > /private/path/normalized.json
   python3 stocklab.py paper-observe emgm /private/path/cn-oms.json /private/path/normalized.json --require-match
   ```

- **边界：** `MODE_LIVE` 只排除回测，不能证明仿真身份。工具要求你在终端确认单一仿真账户，并在每次查询前后检查相同账户 ID 和已登录状态、逐行核对账户 ID。行情或委托覆盖无法在 SDK 侧证明；委托和执行查询使用官方 Python 无参数版本，必须在专用单账户策略中运行。ID 缺失、账号不符、检测到登录中断、跨上海日期、时钟倒退或查询错误时拒绝生成文件；不会填空或覆盖已有输出。文件含精简后的真实账户 ID 和交易数据，仅本地保存；转换后的文件去掉原始账户号字段但仍含交易标识。
- **精度与验收：** 原始查询文件保留数值；转化时，对范围内的沪深股票报价仅恢复与分位价**精确二进制 float32 回编码**一致的 SDK 数值，例如 `5.579999923706055 → 5.58`，不按任意容差凑值。SDK 可用资金的十进制文本只作观察，不当作可比现金或 T+1 证据。查询非原子，输出仍预期为 `INCOMPLETE`，不会解除风控锁。本版仅用模拟 SDK 验证，未验证真实终端版本、真实仿真账户权限、委托可见范围或 Windows/Mac 实机。
- 官方参考：[订单与执行查询](https://emquant.18.cn/help/doc/python/python_trade_api.html) · [账户登录状态回报](https://emt.18.cn/api/quant-help/python/python_trade_event.html) · [仿真终端指南](https://emt.18.cn/api/quant-help/guide/guide.html)。

## v0.18：东财掘金仿真验收与脱敏报告

实际终端跑完上面的只读模板后，先检查原始查询文件，再做账户对账：

```bash
python3 stocklab.py paper-observe emgm-check /private/path/emgm-capture-001.json \
  --require-ready

# 可选：核对界面里已经看见的委托或成交，不需要为了检查而新下单。
python3 stocklab.py paper-observe emgm-check /private/path/emgm-capture-001.json \
  --witness /private/path/ui-witness.json --require-ready --require-witness
```

- 输出逐通道区分未采、空结果、不可用和有回报。空列表不证明没有交易。就绪需要四个查询可解析、至少一笔可关联的成交，且样本内委托累计量与分笔一致。即使显示 `READY_FOR_OFFLINE_REVIEW`，也只表示样本可用于进一步对账，不表示券商会话已认证或覆盖完整。
- 如果想确认某笔**手工委托**是否出现在策略查询里，在采集前，从**同一仿真账户**的终端界面私下记录一个已知样本，按 [合成参照](examples/emgm-ui-witness-synthetic.json) 写本地 JSON。用柜台 `order_id`，不要用客户端编号或按标的、数量猜；已知的完整 `exec_ids` 可选，未知时填空数组。记录 UTC 时间及账户别名，采集要晚于参照（至少跨一秒）。v0.18 新的采集模板记录起始时间；旧文件仍能检查结构，但无起始时间时不判定参照匹配。状态或累计量变化只报告观测不同，不自动判错。看到零成交撤单的订单行，不等于证明全部执行历史无成交。
- 报告不输出账户号、别名、路径、证券代码、原始时间、交易 ID、价格、金额或源文件哈希，只保留状态、错误分类与行数。行数也可能是敏感信息；需要排查时可以只贴故障状态，不要发原始 JSON 或凭证。
- 默认退出码 0 表示完成检查；启用相应 `--require-*` 后不满足条件返回 2；输入不可读或结构不合法返回 1。手续费、同口径现金、T+1 可卖量和券商历史覆盖仍需独立证据，不能靠这个检查验证。本版不联网、不启动终端、不改账本。真实终端尚未验收。

离线自测：用 `examples/emgm-sdk-export-synthetic.json` 和 `examples/emgm-ui-witness-synthetic.json` 替换上面两个路径，预期 `READY_FOR_OFFLINE_REVIEW`、`ORDER_AND_REQUESTED_FILLS_SEEN`，且 `complete_reconciliation` 仍是 `false`。

## Optional Web Console V1

A local React + FastAPI research interface is available as an optional add-on. It provides
a research overview, built-in strategy catalog, editable evaluation configuration,
point-in-time snapshot upload, walk-forward and holdout comparison, and verified HTML
report export. It does not connect to brokers or submit orders. See
[Web Console V1 setup and API](docs/web-console.md).
