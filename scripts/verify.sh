#!/usr/bin/env bash
# Offline by default. Explicitly enabled probes use a throwaway database.
set -u
cd "$(dirname "$0")/.." || exit 1
py="${PYTHON:-python3}"
cn=0; us=0; sec=0; require_calendars=0; failures=0
for flag in "$@"; do
  case "$flag" in
    --live-cn) cn=1 ;;
    --live-us) us=1 ;;
    --live-sec) sec=1 ;;
    --require-calendars) require_calendars=1 ;;
    *) printf '%s\n' "Usage: bash scripts/verify.sh [--require-calendars] [--live-cn] [--live-us] [--live-sec]" >&2; exit 2 ;;
  esac
done
tmp="$(mktemp -d "${TMPDIR:-/tmp}/stocklab-check.XXXXXX")" || exit 1
trap 'rm -rf -- "$tmp"' EXIT
db="$tmp/verify.sqlite3"
run() { "$py" stocklab.py --db "$db" "$@"; }
check() {
  local name="$1"; shift
  if "$@"; then printf '%s\n' "PASS $name"; else printf '%s\n' "FAIL $name"; failures=$((failures+1)); fi
}
skip() { printf '%s\n' "SKIP $1"; }
has() {
  "$py" - "$db" "$1" "$2" <<'PY'
import sqlite3,sys
db, table, ticker = sys.argv[1:]
query = {'bars':'SELECT 1 FROM bars WHERE symbol=? LIMIT 1',
         'disclosures':'SELECT 1 FROM disclosures WHERE symbol=? LIMIT 1'}[table]
with sqlite3.connect(db) as conn:
    raise SystemExit(0 if conn.execute(query, (ticker,)).fetchone() else 1)
PY
}
check '离线演示' run demo
daily() {
  local out="$tmp/watchlist.md"
  run add CN:600519 'A 股验收样例' &&
  run add US:IBM '美股验收样例' &&
  run daily-report --output "$out" &&
  grep -q '## A 股' "$out" && grep -q '## 美股' "$out" &&
  grep -q '从未同步' "$out" &&
  ! run daily-report --output "$out" >/dev/null 2>&1
}
check '离线日报生成及防覆盖' daily
check '自动测试' "$py" -m unittest discover -s tests -q
oms_samples() {
  "$py" stocklab.py oms replay examples/oms-us-synthetic.json --require-matched > "$tmp/oms-us.json" &&
  "$py" stocklab.py oms replay examples/oms-cn-synthetic.json > "$tmp/oms-cn.json" &&
  "$py" - "$tmp/oms-us.json" "$tmp/oms-cn.json" <<'PY_CHECK'
import json
import sys
with open(sys.argv[1]) as f:
    us = json.load(f)
with open(sys.argv[2]) as f:
    cn = json.load(f)
assert us["reconciliation"]["status"] == "MATCHED"
assert us["orders"]["o1"]["filled_qty"] == 60 and us["orders"]["o1"]["net"] == "620.60"
assert cn["audit"][-1]["reasons"] == ["SELLABLE_LIMIT"]
PY_CHECK
}
check '离线订单撤单、手续费、对账和可卖量风控' oms_samples
check 'IBKR Paper 归一化合成快照只读核对' "$py" stocklab.py paper-observe ibkr \
  examples/oms-us-synthetic.json examples/ibkr-paper-normalized-synthetic.json --require-match
collector_sample() {
  "$py" stocklab.py paper-collect replay examples/ibkr-paper-callback-staggered.json > "$tmp/capture.json" || return 1
  local rc=0
  "$py" stocklab.py paper-observe ibkr examples/oms-us-synthetic.json "$tmp/capture.json" \
    --require-match > "$tmp/collector-reconcile.json" || rc=$?
  test "$rc" -eq 2 && grep -q '"status": "INCOMPLETE"' "$tmp/collector-reconcile.json"
}
check 'IBKR Paper 异步回调只读采集、覆盖不足不通过' collector_sample
check '东财掘金 A 股仿真合成证据对账' "$py" stocklab.py paper-observe emgm \
  examples/oms-cn-synthetic.json examples/emgm-paper-normalized-synthetic.json --require-match
emgm_sample() {
  "$py" stocklab.py paper-collect emgm-file examples/emgm-sdk-export-synthetic.json \
    > "$tmp/emgm.json" || return 1
  local rc=0
  "$py" stocklab.py paper-observe emgm examples/oms-cn-synthetic.json "$tmp/emgm.json" \
    --require-match > "$tmp/emgm-reconcile.json" || rc=$?
  test "$rc" -eq 2 && grep -q '"status": "INCOMPLETE"' "$tmp/emgm-reconcile.json"
}
check '东财掘金 SDK 查询文件只读转换、覆盖不足不通过' emgm_sample
check '东财掘金终端脱敏验收与独立参照' "$py" stocklab.py paper-observe emgm-check \
  examples/emgm-sdk-export-synthetic.json --witness examples/emgm-ui-witness-synthetic.json \
  --require-ready --require-witness
if ! calendar_error=$("$py" -c 'import exchange_calendars' 2>&1); then
  if [ "$require_calendars" -eq 1 ]; then
    printf '%s\n' 'FAIL 交易日历依赖' "$calendar_error" >&2
    failures=$((failures+1))
  else
    skip '依赖交易日历的离线验收（exchange-calendars 不可用）'
  fi
else
  backtest_sample() {
    run import-csv examples/backtest-synthetic.csv --source synthetic --basis raw &&
    run backtest CN:600519 --source synthetic --lookback 2 --start 2025-07-01 --split 2025-07-08 \
      --end 2025-07-11 --blocks examples/backtest-blocks-cn.csv --output "$tmp/cn.json" &&
    run backtest US:IBM --source synthetic --lookback 2 --start 2025-07-01 --split 2025-07-08 \
      --end 2025-07-11 --output "$tmp/us.json" &&
    grep -q '"BLOCKED"' "$tmp/cn.json" && grep -q '"out_of_sample"' "$tmp/us.json"
  }
  check '两市合成回测与成交限制' backtest_sample
  check '两市模拟流水、部分成交及对账' env PYTHON="$py" bash scripts/paper-demo.sh
  check '两市 FIFO 盈亏及 CSV 导出' env PYTHON="$py" bash scripts/paper-cost-demo.sh
  check '两市持仓估值、风险概览和报价缺失' "$py" scripts/paper-value-demo.py
  check '两市时点数据冻结及回测复现' env PYTHON="$py" bash scripts/research-demo.sh
  check '两市组合回放与策略配置复验' env PYTHON="$py" bash scripts/portfolio-demo.sh
fi
if [ "$cn" -eq 1 ]; then
  cn_prices() { run fetch-a CN:600519 --start 2026-04-16 --end 2026-04-20 && has bars CN:600519; }
  cn_docs() { run sync-disclosures CN:600519 --start 2026-04-16 --end 2026-04-20 && has disclosures CN:600519; }
  check 'A 股真实日线' cn_prices
  check '巨潮真实公告' cn_docs
else
  skip 'A 股真实日线及巨潮公告（未启用）'
fi
if [ "$us" -eq 1 ]; then
  us_prices() { STOCKLAB_AV_KEY="${STOCKLAB_AV_KEY:-demo}" run fetch-us US:IBM && has bars US:IBM; }
  check '美股真实日线（IBM）' us_prices
else
  skip '美股真实日线（未启用）'
fi
if [ "$sec" -eq 1 ]; then
  sec_docs() {
    local start
    start="$("$py" -c 'from datetime import date,timedelta; print(date.today()-timedelta(days=89))')" || return 1
    run sync-disclosures US:AAPL --cik 320193 --start "$start" && has disclosures US:AAPL
  }
  if [ -z "${STOCKLAB_SEC_CONTACT:-}" ]; then
    printf '%s\n' 'FAIL SEC 实测已启用，但 STOCKLAB_SEC_CONTACT 未设置。'
    failures=$((failures+1))
  else
    check '真实 SEC EDGAR' sec_docs
  fi
else
  skip 'SEC EDGAR 真实请求（未启用）'
fi
[ "$failures" -eq 0 ]
