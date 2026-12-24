# Single Stock Strategy Calibration V1

This command calibrates the MU single-stock rules with the rolling validation and untouched holdout structure in [Strategy Evaluation V1](strategy-evaluation.md). It is offline and read-only. It does not create orders and every report has executable=false.

## Data requirements

The default experiment uses:

- 250 observations of common warm-up history (the combined rule needs RSI14 and the three default trend tests). Transition Once derives the previous session's vote state from the same trailing price history; it does not keep mutable state between replay calls.
- 126 sessions per training window, followed by a non-overlapping 21-session validation window.
- A final 126-session holdout, never used to select parameters.
- At least 543 complete sessions to obtain one full rolling fold and the final holdout. The default requests up to 756 sessions for a more useful walk-forward sample.

The 543-session figure is the algorithmic minimum. Formal MU calibration requires at least 756 sessions, an independent corporate-action reference and the SHA-256 returned by admit-mu. Use [Research Data Admission V1](research-data-admission.md) for local acceptance, evidence requirements and commands. The window ends at the admitted batch end. An import-csv alone cannot qualify a batch. A dividend in the requested window blocks raw calibration. With independent event timestamps and pay dates, use --corporate-actions total-return on both commands. For a fictional test run use calibrate MU --synthetic with four new output files.

To pin the holdout boundary across runs, pass --holdout-start YYYY-MM-DD. It must be a local US trading session in the input data. The default boundary is the first session of the final --holdout-sessions observations.

## Strategies and calibration

The experiment compares:

| Candidate | Rule |
|---|---|
| trend-review-v1-price-only | Legacy control: all three default price trend votes plus RSI14 below 75 for entry; held positions sell on zero votes and halve current exposure on every one-vote decision |
| trend-review-v1-transition-once | Same entry/exit rules; reduce once when the vote count transitions into the one-vote weak-signal state, then hold while that state persists |
| trend-review-v1-fixed-target | Same entry/exit rules; on a one-vote decision, reduce to min(current exposure, configured fixed target), never increasing an already smaller position |
| SMA | Search lookbacks 10, 20, 40 and 60 on training windows |
| Dual SMA | Fast 5; search slow windows 20, 40 and 60 |
| Momentum | Search lookbacks 10, 20, 40 and 60 |
| Buy & Hold | Buy on the first decision and retain the position |

The framework's fixed-weight benchmark is also retained as a reference. Single-strategy parameters are selected independently in each training window using the configured objective (sharpe by default); the following 21-session window evaluates only those selected parameters. The final parameters are selected from the last training window before the holdout. The report includes the selected parameters, fold-level results, compounded walk-forward returns, holdout NAV, maximum drawdown, Sharpe, turnover and trading costs.
The default ledger starts with USD 100,000, charges 5 bps on both sides, an additional 0 bps on sales and 5 bps slippage (all configurable). Sharpe is annualized from daily NAV returns with 252 sessions and a zero risk-free rate. The combined votes and RSI14 are delegated to the existing registered price strategies and indicator implementation to avoid a second, drifting definition of those rules.

The combined rule needs the portfolio's current exposure to distinguish flat WAIT from held REDUCE/HOLD. The strategy context now carries an optional exposures mapping, preserving compatibility with existing strategies that do not use it.
The single-stock book uses a 100% NAV base weight. Use `--max-exposure 0.1` for a 10% cap on the three trend candidates. A zero cap prevents entry. Independent baselines retain their own sizing. The equivalent analysis flags are `--scope price_only --cap 10`. When comparing inputs, use the same price window, portfolio weight and RSI settings.

The shared [trend policy](stock-analysis.md#策略设置) accepts `--rsi-period 14 --rsi-max 75`. Each decision uses at most 250 completed raw closes. The calibration JSON records the normalized policy configurations, versions and source hashes. To replay a trend specification through the portfolio CLI use `--strategy-module single_stock_calibration` with the trusted local module. The frozen calibration snapshot itself uses fixed weight as the benchmark. Evaluating a candidate requires its exact strategy specification from the report. Raw-price strategies reject snapshots containing corporate actions instead of silently ignoring those events.

All three reduction modes are evaluated side by side. The original `legacy_half` mode remains the control and preserves the historical 80% → 40% → 20% behavior. `transition_once` reduces only on entry into the one-vote state; whether the previous session was already in that state is recomputed from the prior price window using the same canonical SMA / Dual SMA / Momentum implementations. This keeps the strategy deterministic and makes rolling research and direct portfolio replay agree without a mutable latch. `fixed_target` is reduce-only: each one-vote decision targets `min(current_exposure, fixed_target_exposure)` rather than multiplying the remaining position again. With unchanged prices and holdings the target is idempotent; market movement, fees and lot rounding can still require small adjustments toward that same target. A position already below the target is never increased.

The CLI exposes the comparison parameters:

    --legacy-reduce-factor 0.5
    --transition-reduce-factor 0.5
    --fixed-target-exposure 0.5

The first two values are multipliers applied to current exposure when their respective mode triggers. The fixed target is an exposure multiple of the configured base weight. All three are validated in the inclusive range 0–1.

## Explicit limitations

This is deliberately a price-only validation of trend-review-v1, not a validation of the complete fundamental checklist:

1. There is no historical point-in-time feed for earnings dates, EPS, forward PE, revenue/EPS growth, gross margin or historical PE rank. These fields are not populated from current values and are not used in historical entry decisions.
2. The local bars table stores import time, not the provider's original publication time or revision history. For the frozen evaluation only, each daily close is assumed available at the exchange close. This prevents same-close execution but cannot prove the original vendor's historical availability.
3. Raw mode rejects splits in the batch and dividends in the evaluation window including warm-up. Total-return mode uses a separate trend_review_total_return strategy on the point-in-time index. The simulator executes on raw closes, records dividends as receivables until payment and updates holdings for splits. Both modes assume the current MU symbol mapping throughout the sample.
4. Simulated decisions are made after the close and execute no earlier than the next local session close. Fees, slippage and US sale settlement use the existing portfolio simulator. Market impact, partial fills, borrow, taxes and broker-specific constraints are not certified.

A result may therefore support or reject the price-rule hypothesis under these assumptions, but it must not be described as evidence that the full financial-and-event-aware trend-review-v1 rule is effective. To validate the complete rule, first add timestamped historical fundamentals and corporate actions to the frozen research dataset, then run a new untouched holdout.

## Verification

Run the focused offline tests and the repository verification:

    python3 -S -m unittest discover -s tests -p 'test_single_stock_calibration.py' -v
    python3 -S -m unittest discover -s tests -p 'test_portfolio.py' -v
    bash scripts/verify.sh --require-calendars

Tests use deterministic synthetic prices to verify the mechanics only, including consecutive weak-signal days, fixed-target idempotence, legacy compatibility, and matching reduction-state decisions when the evaluated candidate configuration is replayed through the portfolio engine. Synthetic test metrics are never presented as MU performance.
