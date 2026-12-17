# Single Stock Strategy Calibration V1

This command calibrates the MU single-stock rules with the rolling validation and untouched holdout structure in [Strategy Evaluation V1](strategy-evaluation.md). It is offline and read-only. It does not create orders and every report has executable=false.

## Data requirements

The default experiment uses:

- 250 observations of common warm-up history (the combined rule needs RSI14 and the three default trend tests).
- 126 sessions per training window, followed by a non-overlapping 21-session validation window.
- A final 126-session holdout, never used to select parameters.
- At least 543 complete sessions to obtain one full rolling fold and the final holdout. The default requests up to 756 sessions for a more useful walk-forward sample.

The existing Alpha Vantage compact daily endpoint returns at most 100 observations, which is not enough for this experiment. Import a multi-year, unadjusted close CSV instead. The CSV format is the existing symbol,date,close,currency format:

    python3 stocklab.py import-csv mu-raw-daily.csv --source mu-history --basis raw

Install the exchange calendar dependency, then run the calibration. Output files must be new and have distinct paths:

    python3 -m pip install -r requirements-calendar.txt

    python3 stocklab.py calibrate MU \
      --source mu-history \
      --train-sessions 126 \
      --test-sessions 21 \
      --holdout-sessions 126 \
      --objective sharpe \
      --snapshot-output reports/mu-calibration.snapshot.json \
      --output reports/mu-calibration.json \
      --report reports/mu-calibration.md \
      --html-report reports/mu-calibration.html

To pin the holdout boundary across runs, pass --holdout-start YYYY-MM-DD. It must be a local US trading session in the input data. The default boundary is the first session of the final --holdout-sessions observations.

## Strategies and calibration

The experiment compares:

| Candidate | Rule |
|---|---|
| trend-review-v1-price-only | All three default price trend votes for a flat entry, plus RSI14 below 75; held positions sell on zero votes, halve current exposure on every one-vote decision, and otherwise hold |
| SMA | Search lookbacks 10, 20, 40 and 60 on training windows |
| Dual SMA | Fast 5; search slow windows 20, 40 and 60 |
| Momentum | Search lookbacks 10, 20, 40 and 60 |
| Buy & Hold | Buy on the first decision and retain the position |

The framework's fixed-weight benchmark is also retained as a reference. Single-strategy parameters are selected independently in each training window using the configured objective (sharpe by default); the following 21-session window evaluates only those selected parameters. The final parameters are selected from the last training window before the holdout. The report includes the selected parameters, fold-level results, compounded walk-forward returns, holdout NAV, maximum drawdown, Sharpe, turnover and trading costs.
The default ledger starts with USD 100,000, charges 5 bps on buys, 0 bps on sells and 5 bps slippage (all configurable). Sharpe is annualized from daily NAV returns with 252 sessions and a zero risk-free rate. The combined votes and RSI14 are delegated to the existing registered price strategies and indicator implementation to avoid a second, drifting definition of those rules.

The combined rule needs the portfolio's current exposure to distinguish flat WAIT from held REDUCE/HOLD. The strategy context now carries an optional exposures mapping, preserving compatibility with existing strategies that do not use it.
The single-stock book uses a 100% NAV base weight. The zero-cap override and user-selected lower position caps from the interactive review scenario are not swept in V1; this is stated in the JSON assumptions.
The current scenario function applies REDUCE on every one-vote evaluation, so consecutive one-vote sessions repeatedly halve the remaining position. The replay preserves that literal behavior rather than introducing a one-shot latch.

## Explicit limitations

This is deliberately a price-only validation of trend-review-v1, not a validation of the complete fundamental checklist:

1. There is no historical point-in-time feed for earnings dates, EPS, forward PE, revenue/EPS growth, gross margin or historical PE rank. These fields are not populated from current values and are not used in historical entry decisions.
2. The local bars table stores import time, not the provider's original publication time or revision history. For the frozen evaluation only, each daily close is assumed available at the exchange close. This prevents same-close execution but cannot prove the original vendor's historical availability.
3. No point-in-time split/dividend events or historical listing-state events are loaded from this local price cache. Returns are price-only; dividends and corporate-action adjustments are excluded, and the current MU symbol mapping is assumed valid throughout the sample. Large unexplained price jumps are already rejected by the existing single-stock data checks.
4. Simulated decisions are made after the close and execute no earlier than the next local session close. Fees, slippage and US sale settlement use the existing portfolio simulator. Market impact, partial fills, borrow, taxes and broker-specific constraints are not certified.

A result may therefore support or reject the price-rule hypothesis under these assumptions, but it must not be described as evidence that the full financial-and-event-aware trend-review-v1 rule is effective. To validate the complete rule, first add timestamped historical fundamentals and corporate actions to the frozen research dataset, then run a new untouched holdout.

## Verification

Run the focused offline tests and the repository verification:

    python3 -S -m unittest discover -s tests -p 'test_single_stock_calibration.py' -v
    python3 -S -m unittest discover -s tests -p 'test_portfolio.py' -v
    bash scripts/verify.sh --require-calendars

Tests use deterministic synthetic prices to verify the mechanics only. Synthetic test metrics are never presented as MU performance.


## Raw MU history acquisition (756+ sessions)

The calibration input must be as-traded, unadjusted MU daily close, not Adj Close. The collector below uses Tiingo EOD because its daily response exposes both close and adjClose, plus divCash and splitFactor on the same daily records. It writes only close into the stocklab CSV; adjusted close and action events remain in the audit manifest. Tiingo's Starter plan lists 30+ years of EOD price history, which is sufficient for this 756-session request. The five-year figure on its pricing page applies to stock fundamental history, not EOD prices. Its EOD data license is for internal use only. See https://www.tiingo.com/documentation/end-of-day, https://www.tiingo.com/pricing, and https://www.tiingo.com/products/end-of-day-stock-price-data.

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

Without that second-source file, a structurally valid dataset is reported as PASS_WITH_LIMITATION, not an unqualified pass. MU has a recurring quarterly cash dividend history, so a long sample with very few dividend events is also flagged for review. The validator does not infer missing actions from price drops or assume that a zero event count proves no corporate action occurred.

### Import and calibrate

Only after validation:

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
