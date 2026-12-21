# 老虎证券 Paper 只读采集

在单股研究中，用老虎模拟持仓估算仓位。当前只支持一个指定的个人模拟账户、单只美股多头、USD 计价的证券分段。只读观察不改变本地账本，不生成委托。Web Console 不接收文件路径、账户配置或原始金额。

## 先跑离线示例

在仓库根目录运行。三步都无需安装 SDK、配置账户或访问网络。

```bash
demo_dir="$(mktemp -d)"
sample="$demo_dir/demo.tiger-paper.json"
python3 -S stocklab.py paper-collect tiger --demo --output "$sample"
python3 -S stocklab.py paper-observe tiger "$sample" --show-amounts
python3 -S stocklab.py analyze --demo --tiger-paper "$sample"
```

合成样例为 US:DEMO。证券净资产 10,000 美元，持有 10 股，平均成本 90 美元，估值价 92.75 美元，市值 927.50 美元，未实现盈亏 27.50 美元。研究仓位为 927.50 ÷ 10,000 × 100% = **9.275%**。这些数值与美光的实际行情无关。

## 查询与校验

```mermaid
flowchart TD
    A["显式选择 Paper 只读采集"] --> B{"账户唯一且为 PAPER"}
    B -->|否| X["停止查询，不写文件"]
    B -->|是| C["查询 USD 证券资产"]
    C --> D["查询指定美股持仓"]
    D --> E["再次查询证券资产"]
    E --> F{"金额稳定、股数和市值一致"}
    F -->|否| G["记录缺项，停止仓位计算"]
    F -->|是| H["保存本地观察文件"]
    H --> I{"交易时段和本地收盘价匹配"}
    I -->|否| J["拒绝导入仓位"]
    I -->|是| K["仅传入仓位百分比"]
```

只有带完整 `--confirm-paper-read-only` 的采集命令会启动 SDK 子进程。子进程锁定 SDK 版本，关闭动态域名、重试、令牌自动刷新和 HTTP 跳转。它只允许向该 SDK 的默认服务地址或美国服务地址发送三类查询。成功路径一共四次请求。

| 调用顺序 | SDK 方法 | 校验或记录 |
| --- | --- | --- |
| 1 | `get_managed_accounts` | 指定账户必须唯一匹配，类型为 PAPER，状态为 Open 或 Funded |
| 2、4 | `get_prime_assets` | 显式请求不合并的 S 证券分段、USD、常规交易时段 RTH。记录更新时间、净清算值、现金余额、交易可用现金 |
| 3 | `get_positions` | 指定账户、美股代码、STK、US、USD、RTH。记录股数、平均成本、估值价、市值、未实现盈亏和延迟行情标记 |

实际股数由 `position_qty` 给出，交叉检查 `quantity × 10^(-position_scale)`。股数乘估值价与持仓市值最多相差 0.01 美元。成本和未实现盈亏保留券商返回值。分母使用证券分段的净清算值，交易可用现金单列，不用于算仓位。

两次资产金额相同仍可能漏掉期间的交易。RTH 表示行情口径，持仓接口没有提供可证明与资产完全同步的时间戳。所有采集文件都标记 `atomic=false`、`executable=false`。SHA-256 只用于检查文件变化，无法认证来源。此版本未采集成交、订单或费用，不提供完整对账。

## 用自己的模拟账户验证 MU

**先确认模拟账户权限和数据权限。** 下列步骤涉及本地私密配置。仅在自己的受信终端操作，避免把配置、私钥、账号或采集文件放入聊天、版本库、CI、截图或共享日志。

1. 准备独立虚拟环境，建议 Python 3.12。SDK 是可选依赖，仓库默认安装和 Web 服务均无需它。
2. 将老虎个人模拟账户专用的 `tiger_openapi_config.properties` 放在仓库外的私有目录。配置文件应含 Tiger ID、签名私钥和指定模拟账号。不要使用实盘配置、软链接、第三方服务地址或共享配置目录。
3. 在本机设置 `STOCKLAB_TIGER_CONFIG_DIR` 为上述目录的绝对路径，`STOCKLAB_TIGER_PAPER_ACCOUNT` 为同一模拟账号。本版仅接受 17 位纯数字，仍须通过服务端账户类型校验。子进程不继承其他券商或 `TIGEROPEN_*` 环境配置。
4. 先准备 [MU 本地未复权日线](stock-analysis.md#查询-mu)，确保至少 21 个连续交易日。默认使用本地 Alpha Vantage 缓存。自有 CSV 要在分析时加对应的 `--source`。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-calendar.txt -r requirements-tiger.txt

# 以下第一条 stocklab 命令会向老虎发出模拟账户查询。后两条只读本地文件。
capture="data/mu-$(date -u +%Y%m%dT%H%M%SZ).tiger-paper.json"
python stocklab.py paper-collect tiger MU --confirm-paper-read-only --output "$capture"
python stocklab.py paper-observe tiger "$capture"
python stocklab.py analyze MU --tiger-paper "$capture"
```

在私有终端为 `paper-observe tiger` 加 `--show-amounts` 可查看第二次资产读数和持仓明细。缺失金额显示“未提供”。观察文件不含账号、私钥或签名，但包含资产金额和时间。请按敏感文件保管，使用被 Git 忽略的 `data/` 或 `*.tiger-paper.json`。创建时使用私有临时文件并拒绝覆盖已有路径。分析报告保留仓位比例、来源和提示，无券商原始明细。

## 何时可用于单股研究

| 结果 | 含义 | 处理方式 |
| --- | --- | --- |
| `OBSERVED`，退出码 0 | 采集结构和一致性检查通过 | 继续离线核对交易日与收盘价 |
| `INCOMPLETE`，退出码 2 | 已写入观察记录，缺少必要证据或数字不一致 | 检查原因，重新采集到新文件。不会推断空仓 |
| 查询或文件校验错误，退出码 1 | 如账户不匹配、配置错误、超时、重复字段或内容被修改 | 不导入仓位。查询失败不会用旧文件补齐 |
| 命令参数错误，退出码 2 | 例如缺少模式或同时指定两种模式 | 按命令帮助修正，无新文件 |

常见缺项包括 `POSITION_NOT_OBSERVED`（未返回该股持仓）、`ASSETS_CHANGED`（两次资产不一致）、`VALUE_MISMATCH`（持仓市值与股数及估值价不符）、`DELAYED_QUOTE` 或 `UNKNOWN_QUOTE_STATUS`（延迟行情或标记缺失）。无法确认同步时，可去掉 `--tiger-paper` 查看两种研究情景，系统不会选择其中一种。

`analyze` 会重新校验文件。采集最长 30 秒，须在目标交易日实际收盘 90 分钟后开始，采集和分析均须早于下一次常规开盘。两份资产时间不能早于收盘或晚于接收时间。使用 XNYS 日历处理休市、半日市和夏令时。估值价必须等于本地最新完整交易日的未复权收盘价。跨标的、混用合成数据、`--online` 或手填 `--weight` 均被拒绝。

旧版 [V1 规范化文件](../examples/tiger-paper-position-synthetic.json) 继续由 `analyze --tiger-paper` 读取。该格式依赖提供者自行核对收盘日和仓位，缺少上述采集证据。`paper-observe tiger` 只检查 V2 文件。

## 复验与待验证项

```bash
python3 -S -m unittest discover -s tests -p 'test_tiger*.py' -v
# 在装有交易日历和 SDK 的虚拟环境中执行
python -m unittest discover -s tests -p 'test_tiger*.py' -v
bash scripts/verify.sh --require-calendars
```

未安装可选依赖时，相应的 SDK 和交易日历测试跳过。安装 [tigeropen 3.9.5](https://pypi.org/project/tigeropen/3.9.5/) 后，测试进程生成一次性测试密钥，调用 SDK 的签名、请求序列化和响应解析代码，用本地模拟传输替代网络。无需真实账户。

接入前仍需在老虎模拟环境逐项核对账户权限、持仓数量与成本、行情权限、时间戳、证券分段和终端显示。实盘交易、报撤单、自动调仓和 OMS 解锁均未开放。

参考 [账户与持仓查询](https://docs.itigerup.com/docs/accounts) · [老虎账户类型](https://docs.itigerup.com/docs/account-type)。
