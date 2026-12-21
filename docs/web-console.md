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
cd frontend
npm ci
npm audit
npm run build
npx playwright install --only-shell chromium
npm test
```

If you already have Chromium, set `CHROMIUM_PATH` to its executable and skip the
browser download. Playwright starts a temporary FastAPI server on 127.0.0.1:18763
and tests the built files with the bundled synthetic inputs. Rebuild after editing.
The overview and empty editor should load under 300 kB of minified JavaScript.
The first non-empty holdout loads the Chart.js line chart on demand. Keep the combined
additional JavaScript below 200 kB and each individual file below 500 kB. The overview,
empty editor and failed evaluations need no chart download. The comparison tables and
verified HTML export remain available during a slow download, after a failed import,
or if the canvas cannot draw the chart.
