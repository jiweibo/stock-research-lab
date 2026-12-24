# Raw MU history acquisition (756+ sessions)

The calibration input must be as-traded, unadjusted MU daily close, not Adj Close. The collector below uses Tiingo EOD because its daily response exposes both close and adjClose, plus divCash and splitFactor on the same daily records. It writes only close into the stocklab CSV; adjusted close is checked and discarded, and the audit manifest records action events. Tiingo's Starter plan lists 30+ years of EOD price history, which is sufficient for this 756-session request. The five-year figure on its pricing page applies to stock fundamental history, not EOD prices. Its EOD data license is for internal use only. See https://www.tiingo.com/documentation/end-of-day, https://www.tiingo.com/pricing, and https://www.tiingo.com/products/end-of-day-stock-price-data.

### Provider comparison

| Provider | Raw-price semantics | Corporate actions | Historical access | Assessment |
|---|---|---|---|---|
| Tiingo EOD | close is the raw close; adjClose is a separate adjusted field | divCash (ex-date) and splitFactor in the daily response | Starter: 30+ years of EOD prices; token required (the 5-year figure is for fundamentals) | Recommended; one feed provides raw close and action evidence |
| Alpha Vantage | TIME_SERIES_DAILY returns raw/as-traded OHLC | TIME_SERIES_DAILY_ADJUSTED includes raw OHLC, adjusted close, dividends and splits | compact is 100 rows; full requires Premium | Existing stocklab adapter is intentionally compact and cannot meet the requirement |
| Massive | Aggregate bars default to split-adjusted; pass adjusted=false for raw prices | Separate corporate-action endpoints | Basic: 2 years; Starter: 5 years | Technically suitable with a paid five-year plan; Basic is insufficient |
| Yahoo Finance / yfinance | auto_adjust and repair options alter returned OHLC; do not assume a strict as-traded guarantee | actions=True exposes dividends and splits | Multi-year history, but unofficial API behavior | Secondary sanity check only, not the canonical raw source |

Reference documentation: https://www.alphavantage.co/documentation/, https://massive.com/knowledge-base/article/is-massives-stock-data-adjusted-for-splits-or-dividends, https://massive.com/knowledge-base/article/how-much-historical-stock-data-does-massive-have, and https://ranaroussi.github.io/yfinance/reference/yfinance.price_history.html.

### Collect the data locally

No API token is stored in the repository, passed on the command line, or committed. Create a Tiingo account, then expose its token only in the local shell environment. On macOS zsh, for example:

    read -s "TIINGO_API_TOKEN?Tiingo API token: "
    export TIINGO_API_TOKEN
    printf '\n'

Install the exchange calendar dependency. The collector waits until 20:00 America/New_York because Tiingo says EOD corrections can arrive until 20:00 ET.

    python3 -m pip install -r requirements-calendar.txt
    python3 scripts/collect_mu_history.py collect \
      --sessions 756 \
      --csv data/import/mu-raw-daily.csv

The collector uses the XNYS reference calendar (the repository's existing US-market calendar convention), asks for a little date-range padding, then requires an exact one-to-one match between the expected completed sessions and returned MU rows. It refuses duplicate rows, missing sessions, non-session dates inside the requested window, non-positive prices, missing adjClose / divCash / splitFactor fields, and overwriting existing output files.

Outputs:

- data/import/mu-raw-daily.csv: exact symbol,date,close,currency header, US:MU, USD, raw close only.
- data/import/mu-raw-daily.csv.manifest.json: provider, retrieval time, date range, XNYS calendar, raw-vs-adjusted field declaration, SHA-256, and all non-zero dividend / non-unit split events.

The script deliberately does not commit market data. It requires a local token and preserves the provider's data license boundary.

### Validate before import

    python3 scripts/collect_mu_history.py validate \
      --csv data/import/mu-raw-daily.csv \
      --min-sessions 756

Validation checks the exact CSV schema, symbol/currency, ascending unique dates, minimum row count, exact XNYS session coverage, manifest consistency, SHA-256, action-event dates and counts, and unexplained raw-price jumps of 35% or more. A detected split event is a hard failure: PR #19's V1 simulator does not yet adjust share quantities for splits, so raw prices spanning a split must not be passed into this calibration as if the share count were unchanged.

The Tiingo daily response provides action fields, but a single vendor response is not an independent verification. For a full PASS, supply a separately sourced corporate-action reference CSV with this exact header and one row per event:

    date,dividend,split_factor

Example invocation (the file must contain real, independently sourced events; do not use example or synthetic values):

    python3 scripts/collect_mu_history.py validate \
      --csv data/import/mu-raw-daily.csv \
      --min-sessions 756 \
      --actions-reference data/import/mu-actions-independent.csv

Only a full PASS exits with code 0 for validate. Missing independent evidence, fewer than 756 sessions even with a reduced diagnostic minimum, or remaining warnings give BLOCKED and exit 2. Invalid inputs exit 1. A dividend cannot exempt a 35% raw-price gap. The validation report includes CSV, manifest and reference hashes. Verify the reference provenance separately as the tool can compare events but cannot certify who provided them. MU has a recurring quarterly cash dividend history, so a long sample with very few dividend events is also flagged for review. The validator does not infer missing actions from price drops or assume that a zero event count proves no corporate action occurred.

### Import and calibrate

Only after a full PASS on the exact files being imported. Direct import and calibration commands do not enforce this gate automatically.

    python3 stocklab.py import-csv data/import/mu-raw-daily.csv \
      --source mu-tiingo-eod --basis raw

    python3 stocklab.py calibrate MU \
      --source mu-tiingo-eod \
      --train-sessions 126 \
      --test-sessions 21 \
      --holdout-sessions 126 \
      --objective sharpe \
      --snapshot-output reports/mu-calibration.snapshot.json \
      --output reports/mu-calibration.json \
      --report reports/mu-calibration.md \
      --html-report reports/mu-calibration.html

This remains a price-only experiment. Dividends are recorded for data-quality review but are not added to the V1 price-return ledger; no historical fundamentals are backfilled. The final report must retain those limitations.
