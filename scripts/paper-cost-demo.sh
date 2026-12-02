#!/usr/bin/env bash
# Hypothetical CNY profit and USD loss; all files use a temporary directory.
set -eu
cd "$(dirname "$0")/.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/stocklab-paper-cost.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
py="${PYTHON:-python3}"
run() { "$py" stocklab.py paper --paper-db "$tmp/paper.sqlite3" "$@"; }
run init
run fund CNY 10000 --request-id cn-fund
run fund USD 1000 --request-id us-fund
run order cn-buy CN:600519 buy 100 --limit 10 --fee-cap 2 --day 2026-09-30 --request-id cn-create
run fill cn-buy 100 --price 9.5 --fee 2 --day 2026-09-30 --request-id cn-buy-fill
run order cn-sale CN:600519 sell 40 --limit 10 --fee-cap 1 --day 2026-10-08 --request-id cn-sale-create
run fill cn-sale 40 --price 10 --fee 1 --day 2026-10-08 --request-id cn-sale-fill
run order us-buy US:IBM buy 5 --limit 10 --day 2026-09-30 --request-id us-create
run fill us-buy 5 --price 9 --day 2026-09-30 --request-id us-buy-fill
run order us-sale US:IBM sell 2 --limit 8 --fee-cap 0.5 --day 2026-09-30 --request-id us-sale-create
run fill us-sale 2 --price 8 --fee 0.5 --day 2026-09-30 --request-id us-sale-fill
run pnl
run reconcile --expect examples/paper-cost-expected-synthetic.json
run export --table fills --output "$tmp/fills.csv"
run export --output "$tmp/audit.zip"
"$py" - "$tmp/audit.zip" "$tmp/fills.csv" <<'PY'
from pathlib import Path
from zipfile import ZipFile
import json, sys
with ZipFile(sys.argv[1]) as z:
    assert z.testzip() is None
    assert json.loads(z.read('manifest.json'))['tables']['fills'] == 4
    assert z.read('fills.csv') == Path(sys.argv[2]).read_bytes()
print('PASS 独立 CSV 与整包成交一致')
PY
