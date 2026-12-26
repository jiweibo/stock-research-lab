# Web Console V1

The Web Console is an optional local interface over the existing Stock Research Lab
research engine. It adds a React/Vite frontend and a FastAPI adapter without replacing
the CLI, strategy plugins, point-in-time snapshots, portfolio evaluator, OMS, or SQLite
ledger.

## Safety boundary

- The API binds to loopback by default in the documented command.
- V1 exposes no broker connection, order submission, cancellation, or live-trading endpoint.
- The synthetic demo uses bundled synthetic prices and a weekday-only synthetic calendar;
  it is not exchange-calendar data and must not be interpreted as market history.
- User evaluations require a frozen snapshot. The API validates the snapshot using the
  same schema and SHA-256 checks as the CLI, evaluates in memory, and uses a temporary
  file only for the existing snapshot loader. It does not write to research or paper DBs.
- HTML export re-checks the evaluation SHA-256 before rendering.
- Custom Python strategy modules are not loaded through HTTP. Use only strategies already
  registered in the trusted local process; the initial catalog contains built-ins.

## Single-stock research

The new **单股分析** workspace reads a local raw-price series or runs an isolated synthetic example.
Real series require `python -m pip install -r requirements-calendar.txt`. To enable US provider
queries, configure `STOCKLAB_AV_KEY` privately and start the local server with
`STOCKLAB_WEB_QUOTES=1`. Only an explicit online request can contact Alpha Vantage.
There is no automatic refresh or broker connection. See the
[single-stock guide](stock-analysis.md) for inputs, thresholds and limitations.

## Single-stock calibration

Open **单股校准** for US:MU in USD. The default **正式研究** workspace lists receipts
in `data/research.sqlite3`. To use a different trusted database, set
`STOCKLAB_CALIBRATION_DB` to its absolute path when starting FastAPI. This setting
applies only to calibration. Keep the server on loopback.

1. Install `requirements-calendar.txt` and follow [admit-mu](research-data-admission.md)
   in the CLI. Save the returned SHA-256 separately. The web app cannot collect,
   upload, import or admit prices. A regular CSV import is insufficient.
2. Select the matching source, dates and action policy. Paste your saved 64-character
   digest. The list checks receipt integrity only. Each run uses the CLI engine to
   verify all three original files and the entire SQLite batch again, including days
   outside the chosen window. A missing or changed input stops the run.
3. Review the trailing window (756–3500 sessions for formal research), training,
   test and final holdout sizes. The last day is fixed. The engine needs 249 warm-up
   sessions, one training window, at least two test windows and the holdout.
   Raw mode blocks in-window actions. For dividends or splits use a separately
   admitted total-return batch with timed evidence. Signals use the total-return
   index, fills and valuation use raw closes.
4. Choose the training objective, RSI, exposure limits, reduction factors and
   simulated costs. The cap applies to the trend rules. Compare the seven
   candidates with the fixed-weight benchmark in the final holdout or a selected
   walk-forward fold. Reusing the holdout for tuning introduces selection bias.
5. Download the complete JSON, Markdown summary or standalone HTML from that same
   run. Changing inputs or switching modes clears the result. Use the CLI if you
   also need the frozen snapshot. The run is synchronous and stays offline.

**合成演示** creates fictional prices and weekdays in memory. It cannot accept
a source, admission or action policy. Its downloads carry the SYNTHETIC label.
Neither mode evaluates historical fundamentals or sends orders.

## Install and run

\`\`\`bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-web.txt
npm ci --prefix frontend
npm run dev --prefix frontend
\`\`\`

In another terminal, from the repository root:

\`\`\`bash
source .venv/bin/activate
python -m uvicorn webapp.api:app --host 127.0.0.1 --port 8000
\`\`\`

Open http://127.0.0.1:5173. The Vite development server proxies /api to the local
FastAPI process. API documentation is available at http://127.0.0.1:8000/docs.

For a single-process local deployment, build the frontend first and then start FastAPI:

\`\`\`bash
npm run build --prefix frontend
python -m uvicorn webapp.api:app --host 127.0.0.1 --port 8000
\`\`\`

FastAPI serves frontend/dist when the build exists.

## Strategy Lab workflow

1. Create a frozen point-in-time portfolio snapshot using the existing CLI, for example
   stocklab.py portfolio freeze as documented in docs/strategy-evaluation.md.
2. Prepare an evaluation config using the schema in examples/strategy-evaluation-synthetic.json
   and docs/strategy-evaluation.md.
3. In Strategy Lab, upload the snapshot JSON, edit the preloaded evaluation JSON config
   (or paste your own), then run the evaluation. Alternatively, run the bundled synthetic demo.
4. Inspect final holdout curves, candidate metrics, walk-forward summaries, and export
   a hash-verified standalone HTML report.

## API

- GET /api/health — local runtime and safety mode.
- GET /api/overview — read-only component and local database presence status.
- POST /api/analysis — single-stock research JSON. Send `{"symbol":"MU"}` for local data or
  `{"mode":"demo","symbol":"US:DEMO"}` for a synthetic report. Optional fields are `source`,
  `facts`, `current_weight_pct` and `max_weight_pct`. Online mode requires a loopback host,
  a matching browser origin, the server switch, and `X-StockLab-Quotes: once`. Custom
  sources and facts apply only to local data. Tiger Paper files are CLI-only.
- GET /api/calibration/admissions — read-only batch summaries and invalid receipt count.
  No original paths or price series are returned.
- POST /api/calibration/run — send `{"mode":"synthetic"}` or `{"mode":"formal",
  "source":"mu-tiingo-eod","admission":"<saved SHA-256>","corporate_actions":"total-return"}`.
  Window lengths and RSI period are integers. Costs, capital, ratios and the RSI threshold
  use decimal strings. The response includes `report`, `markdown` and `html`. There is
  no endpoint that accepts a client-supplied calibration result for export.
- GET /api/strategies — built-in strategy catalog and parameter metadata.
- GET /api/demo/inputs — bundled synthetic snapshot and evaluation config.
- GET /api/demo/evaluation — run the bundled synthetic evaluation.
- POST /api/evaluations — evaluate a snapshot and config JSON payload.
- POST /api/evaluations/report — render a verified evaluation result as HTML.

The existing scripts/verify.sh and CLI workflows remain independent of the optional web
requirements. Web-specific tests and the production frontend build run in the dedicated
Web Console verification GitHub Actions workflow.

## Frontend checks

Use Node 22 and the optional Python environment above. From the repository root:

```bash
python -m pip install -r requirements-calendar.txt
python -m unittest discover -s tests -p 'test_web*.py' -v
cd frontend
npm ci
npm audit
npm run build
npx playwright install --only-shell chromium
npx playwright install webkit
npm test
```

If you already have Chromium, set `CHROMIUM_PATH` to its executable and skip the
browser download. Playwright starts a temporary FastAPI server on 127.0.0.1:18763
and tests the built files with synthetic inputs. Its server creates a temporary
SQLite database with fictional raw and total-return receipts, six dividends and
one split for the total-return case. It uses the XNYS calendar offline. Rebuild after editing.
The overview and empty editor should load under 300 kB of minified JavaScript.
The first non-empty holdout loads the Chart.js line chart on demand. Keep the combined
additional JavaScript below 200 kB and each individual file below 500 kB. The overview,
empty editor and failed evaluations need no chart download. The comparison tables and
verified HTML export remain available during a slow download, after a failed import,
or if the canvas cannot draw the chart.
