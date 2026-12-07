#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/stocklab-portfolio.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
py="${PYTHON:-python3}"
for plan in plan strategies; do
  snapshot="$tmp/$plan.snapshot.json"
  run="$tmp/$plan.run.json"
  independent="$tmp/$plan.independent.json"
  "$py" stocklab.py portfolio freeze --input examples/portfolio-synthetic.json \
    --plan "examples/portfolio-$plan-synthetic.json" --output "$snapshot"
  "$py" stocklab.py portfolio replay --snapshot "$snapshot" --output "$run"
  "$py" -S stocklab.py portfolio replay --snapshot "$snapshot" --output "$independent"
  cmp "$run" "$independent"
  "$py" -S stocklab.py portfolio verify-run --snapshot "$snapshot" --run "$run"
done
