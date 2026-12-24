# Research Data Admission V1

本版覆盖 US:MU、USD、Tiingo EOD 原始收盘价与单股校准。其他分析、普通导入和通用组合研究继续使用原有接口，不能由此获得正式单股校准记录。默认只在本地工作。只有显式执行采集器的 collect 子命令才请求行情。

## 数据通过校验后，策略仍可能被阻止

```mermaid
flowchart TD
  A["CSV、采集清单和独立公司行动表"] --> B{"数据校验 PASS？"}
  B -->|否| C["停止，不导入"]
  B -->|是| D["同一事务写入行情与准入记录"]
  D --> E{"重验文件、准入指纹和整批 SQLite 行情"}
  E -->|不一致| F["停止，不生成校准报告"]
  E -->|一致| G{"指定窗口内有分红或拆股？"}
  G -->|有| K{"总收益模式且时点证据完整？"}
  K -->|否| F
  K -->|是| H
  G -->|无| H["冻结快照并执行滚动校准"]
  I["显式 --synthetic"] --> J["内存生成虚构行情，输出带测试标识的报告"]
```

| 阶段 | 规则 |
|---|---|
| 数据校验 | 接受 756–3500 个连续、已定稿的 XNYS 交易日。只接受原始 close。检查币种、精度、日期、缺口、重复、异常跳变、清单版本、来源、采集时间、事件明细和独立参照。原价模式下整批存在拆股时拒绝导入。 |
| 正式准入 | 复用采集器校验结果。缺少独立参照、事件不一致、仍有警告或校验失败时不授予准入。记录三个原文件的 SHA-256、规范化行情指纹、来源、日期、事件日期和校验结果。 |
| 校准 | 要求外部指定准入指纹。只读重验原文件和完整批次。以批次末日为截止日，严格取最后 N 个交易日，默认 N 为 756，且不得低于 756。拒绝超出批次的请求，不补齐、不移动末日、不自动缩短。 |
| 公司行动 | 对实际窗口全程检查，包含首尾、预热、训练、滚动验证和保留期。原价模式下窗口内有分红时停止。原始价格策略回放直接读取原始收盘价，并检查快照及已加载的行动，即使来源标签不符也拒绝窗口内的行动。其他策略沿用原有收益指数。 |
| 结果 | JSON 的 input.admission 保留整批证据与实际窗口指纹。准入 ID 作为快照 spec.action_source 绑定到快照与评估指纹。Markdown 和 HTML 显示 ID 或合成警告。全部仅供研究。 |

## 两种口径

| 参数 | 独立参照的 CSV 表头 | 信号与记账 |
|---|---|---|
| `--corporate-actions raw`（默认） | `date,dividend,split_factor` | #22 原始价格趋势策略保留精确收盘价比较。整批拆股或校准窗口内分红均阻断。 |
| `--corporate-actions total-return` | `date,dividend,split_factor,available_at,pay_day` | 单独注册 trend_review_total_return。趋势、均线和动量使用逐日总收益指数。全部候选、买入持有和基准按原始价格成交和估值，共用公司行动账本。 |

#21 要求长样本至少有 6 次分红。恰好 756 日的合格批次因此无法通过默认原价策略。需要研究这种批次时，准入和校准两步都显式选择 total-return。两个模式不共用准入凭据。输出中的 full_window_raw_price_policy 只表示整批原价策略的兼容性。它为 BLOCKED 时，总收益模式仍可在证据齐备时运行。不要删除事件或替换为复权价。

独立参照每次事件占一行，日期为除息日或拆股生效日，金额为每股税前美元，拆股因子为新股数除以旧股数。available_at 必须是带时区的证据可用时间，最晚为生效日收盘，禁止用采集时间倒填。现金分红必须给出 pay_day，不能早于除息日，窗口内须为交易日。拆股的 pay_day 留空。没有可信时点或派息日时停止，不猜测。

逐日信号指数从 100 开始。对相邻交易日，指数乘以 `(当日原价 × 拆股因子 + 每股分红) / 前日原价`。信号只取截至决策日已生效的事件，未来行动不会回调历史价格。策略仍只使用价格类指标，不包含基本面。原始成交价没有重复复权。

- 每折从空仓开始。除息日先按已有股数记应收，再执行前日订单。派息日应收转为可用现金，窗口外待支付的部分保留在净值中。未扣股息税，不强制自动再投资。
- 拆股按精确有理数调整股数，旧挂单失效。无法整除的碎股、同日拆股和分红、超过 10000 的最简分子或分母均拒绝处理。拆股无法解释的 35% 及以上异常跳变仍会被拦截。
- 每次校准在本地重新核验文件和数据库。快照保存完整事件。新增策略标识使已有 raw 策略在回放含行动的快照时仍然拒绝运行。合成演示不能申请总收益模式，相关回归只使用独立临时库和测试证据。

## 本地离线验收

在仓库根目录执行。Python 3.12 下标准库可运行合成演示。安装依赖可在有网络的环境中提前完成。完整可选测试还可安装 requirements-web.txt 和 requirements-tiger.txt。

```bash
python3 -S -m unittest discover -s tests -p 'test_research_admission.py' -v
python3 -m pip install -r requirements-calendar.txt
python3 -m unittest discover -s tests -p 'test_mu_history_collector.py' -q
python3 -m unittest discover -s tests -p 'test_research_admission.py' -v
bash scripts/verify.sh --require-calendars
```

标准库模式跳过依赖真实交易日历的测试。专项测试只使用临时库和虚构数据，包括模拟准入成功的用例。测试独立参照文件只验证比较逻辑。

```bash
out="$(mktemp -d)"
python3 -S stocklab.py --db "$out/unused.db" calibrate MU --synthetic \
  --snapshot-output "$out/snapshot.json" --output "$out/result.json" \
  --report "$out/report.md" --html-report "$out/report.html"
test ! -e "$out/unused.db" && grep -q SYNTHETIC "$out/report.md"
```

合成模式使用固定的虚构工作日和价格，不读取本地行情或准入记录，不能同时指定 --source 或 --admission。直接传入价格的 Python 辅助函数也只接受 synthetic。仅把普通导入的来源命名为 mu-tiingo-eod 不产生准入资格。

## 已拥有真实证据时

参考[采集与独立校验](mu-history.md)准备三个原文件。独立参照应覆盖本批次，以下示例使用五列的总收益参照。三列原价模式请同时去掉两条命令里的 --corporate-actions total-return 并使用三列参照。先人工核对出处、覆盖范围和单位。保留原文件，不在仓库中提交令牌、行情、数据库或报告。

```bash
work="$(mktemp -d)"
python3 stocklab.py --db "$work/research.db" admit-mu --corporate-actions total-return \
  --csv data/import/mu-raw-daily.csv \
  --actions-reference data/import/mu-actions-timed.csv \
  > "$work/admission.json" && cat "$work/admission.json"
```

只有上一步退出 0 后才继续。另存准入指纹到可信位置。若使用自定义 --source，两步必须一致。可用 --manifest 指定非默认清单路径。正式校准可能按上表阻断。

```bash
key="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["admission_sha256"])' "$work/admission.json")"
python3 stocklab.py --db "$work/research.db" calibrate MU --admission "$key" --corporate-actions total-return \
  --lookback-sessions 756 --snapshot-output "$work/snapshot.json" \
  --output "$work/result.json" --report "$work/report.md" --html-report "$work/report.html"
```

退出 0 表示该命令成功。退出 2 表示准入或策略阻断，也可能是命令参数缺失。退出 1 表示文件、数据、指纹或运行错误。校准拒绝时不写本次快照和报告。每次成功校准需要全新的输出路径。

SQLite 保存原文件的绝对路径，报告不公开这些路径。若文件迁移，保持名称、内容和来源不变重新准入可更新路径。相同输入可重复导入。后续导入若改变重叠行情，旧记录会在复核时失效。批次范围以外追加的数据不会自动进入历史实验。校验不依赖数据库导入时间，收盘价的历史可见性仍沿用收盘时可用的假设。

指纹用于对照可信的原始记录，无法证明供应商身份、参照的独立性、原始数据的真实性或历史修订状况。请只使用自己信任的本地数据库，单独保存准入指纹。若同时替换全部证据和可信指纹，程序无法鉴别。测试不验证真实市场表现。
