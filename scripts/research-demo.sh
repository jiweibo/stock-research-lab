#!/usr/bin/env bash
# Synthetic evidence only; preserve user databases and files.
set -eu
cd "$(dirname "$0")/.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/stocklab-pit.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
py="${PYTHON:-python3}"
for target in cn-demo-01 us-demo-01; do
  snapshot="$tmp/$target.snapshot.json"
  run="$tmp/$target.run.json"
  "$py" stocklab.py research freeze --input examples/research-pit-synthetic.json --instrument "$target" \
    --source synthetic --listing-source synthetic --start 2025-07-01 --end 2025-07-11 --output "$snapshot"
  "$py" stocklab.py research replay --snapshot "$snapshot" --split 2025-07-10 --lookback 2 --output "$run"
  "$py" stocklab.py research verify-run --snapshot "$snapshot" --run "$run"
  "$py" stocklab.py research inspect --snapshot "$snapshot" --day 2025-07-08 --at 2025-07-08T20:00:00Z > "$tmp/known.json"
done
