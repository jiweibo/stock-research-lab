#!/usr/bin/env bash
# All cash, orders and fills below are hypothetical.
set -eu
cd "$(dirname "$0")/.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/stocklab-paper.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
run() { "${PYTHON:-python3}" stocklab.py paper --paper-db "$tmp/paper.sqlite3" "$@"; }
run init
run fund CNY 10000 --request-id cn-funds
run fund USD 1000 --request-id us-funds
run order cn-buy CN:600519 buy 200 --limit 10 --fee-cap 5 --day 2026-09-30 --request-id cn-order
run fill cn-buy 100 --price 9.5 --fee 2 --day 2026-09-30 --request-id cn-fill
run fill cn-buy 100 --price 9.50 --fee 2.00 --day 2026-09-30 --request-id cn-fill
run cancel cn-buy --day 2026-09-30 --request-id cn-cancel
run advance CN --day 2026-10-08 --request-id cn-next
run order us-buy US:IBM buy 5 --limit 10 --day 2026-09-30 --request-id us-order
run fill us-buy 5 --price 9 --day 2026-09-30 --request-id us-fill
run status
run reconcile --expect examples/paper-expected-synthetic.json
