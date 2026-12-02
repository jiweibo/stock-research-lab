#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/stocklab-portfolio.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
py="${PYTHON:-python3}"
"$py" stocklab.py portfolio freeze --input examples/portfolio-synthetic.json \
  --plan examples/portfolio-plan-synthetic.json --output "$tmp/snapshot.json"
"$py" stocklab.py portfolio replay --snapshot "$tmp/snapshot.json" --output "$tmp/run.json"
"$py" -S stocklab.py portfolio replay --snapshot "$tmp/snapshot.json" --output "$tmp/independent.json"
cmp "$tmp/run.json" "$tmp/independent.json"
"$py" -S stocklab.py portfolio verify-run --snapshot "$tmp/snapshot.json" --run "$tmp/run.json"
