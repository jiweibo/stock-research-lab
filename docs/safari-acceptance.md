# Native Safari local acceptance

This is a **macOS-only, local acceptance tool** for the Stock Lab Web Console. It drives the actual Safari application through Apple's built-in `safaridriver`; it is not a Playwright WebKit test. The patch does not change the React app, Chart.js, production dependencies, or CI workflow.

## Driver choice

| Approach | Advantages | Trade-offs | Decision |
|---|---|---|---|
| `safaridriver` + hand-written W3C WebDriver HTTP | No Python browser-automation package; uses Apple's native driver | The project must maintain session lifecycle, element lookup, pointer actions, script execution, waits, and protocol errors | Not selected |
| Selenium Python + Apple's `safaridriver` | Native Safari with concise element, pointer, wait, and lifecycle APIs | One optional Python package in a local test virtualenv | **Selected** |
| Playwright WebKit | Already runs in CI; useful for WebKit-engine regression coverage | It is not Safari.app on macOS | Keep as a separate CI layer |

SafariDriver is supplied by macOS at `/usr/bin/safaridriver`; Selenium does not download a separate Safari driver. The only added dependency is pinned in `requirements-safari.txt`. It is not added to `requirements-web.txt`, `frontend/package.json`, or the production bundle.

## What is checked

The suite uses the existing `/api/demo/evaluation` route and bundled synthetic portfolio fixtures. It does not duplicate fixtures or call market-data, broker, or order endpoints.

1. **Native Safari session** — verifies `browserName=safari` through Apple's driver.
2. **Retina Canvas** — compares `window.devicePixelRatio`, the canvas CSS box, and its backing-store dimensions. By default, DPR must be at least 1.5 and the backing store must scale with DPR. Run with the MacBook's built-in Retina display active; `--allow-non-retina` is an explicit escape hatch for an external non-Retina display.
3. **Tooltip** — moves the pointer over the canvas and checks the two known synthetic tooltip values already asserted by PR #14.
4. **Responsive resize** — resizes the Safari window from 1280 px to 980 px and back, checking CSS and backing-store dimensions.
5. **Repeated evaluation** — reloads the synthetic example twice, checks that one canvas remains, the lazy chart chunk is loaded once, and no page errors or unhandled rejections were observed.
6. **HTML download (native)** — clicks the actual Export HTML button with no instrumentation of `anchor.click()`, `URL.createObjectURL()`, or `URL.revokeObjectURL()`. It identifies the changed filesystem artifact and verifies its expected filename, non-empty HTML structure, report title, synthetic strategy, byte length, and SHA-256.
7. **Blob content diagnostic (separate run)** — `scripts/safari_blob_diagnostic.py` observes the Blob passed to `URL.createObjectURL()` and reads that Blob object with `FileReader`. It returns the original URL unchanged and never wraps `anchor.click()` or `URL.revokeObjectURL()`. This diagnostic is not counted as a native download PASS.

The native runner writes a Markdown report and a JSON report. Checks are marked `PASS`, `FAIL`, or `BLOCKED`. A blocked prerequisite is not reported as a Safari pass. The offline regression tests validate file identity, filename, HTML completeness, SHA-256 generation, and the separate Blob diagnostic helper.

## MacBook setup and execution

Run from the repository root on the MacBook. First check out the independent patch branch (or the commit containing the patch). Use Python 3.10+ and Node 22, matching the Web Console's existing local verification guidance.

```bash
git fetch origin
git checkout fix/safari-download-timing
git pull --ff-only

# Create an isolated local test environment outside the repository.
mkdir -p "$HOME/.venvs"
python3 -m venv "$HOME/.venvs/stocklab-safari"
source "$HOME/.venvs/stocklab-safari/bin/activate"
python -m pip install --upgrade pip
python -m pip install -r requirements-web.txt -r requirements-safari.txt

# 2. Build the same frontend bundle used by the browser regression tests.
npm ci --prefix frontend
npm run build --prefix frontend

# 3. Enable Apple's WebDriver once. macOS may request authorization.
safaridriver --enable
```

If the command is unavailable or remote automation is still disabled, open Safari's **Develop → Developer Settings… → Allow remote automation** and retry. On older macOS upgrades, the system may ask for elevated authorization; do not use `sudo` unless macOS explicitly requires it.

Start the local API in **Terminal A**:

```bash
source "$HOME/.venvs/stocklab-safari/bin/activate"
python -m uvicorn webapp.api:app --host 127.0.0.1 --port 18763
```

Run the Safari checks in **Terminal B**:

```bash
source "$HOME/.venvs/stocklab-safari/bin/activate"
python scripts/safari_acceptance.py

# Optional, separate diagnostic session; does not replace the native download check.
python scripts/safari_blob_diagnostic.py

# Offline helper regression tests (no Safari, server, or network required).
python -m unittest discover -s scripts -p 'test_safari_download_checks.py' -v
```

By default, the script connects only to `http://127.0.0.1:18763` and expects Safari's download directory to be `~/Downloads`. It does not start, stop, or modify the API process. If Safari uses another download directory, pass it explicitly:

```bash
python scripts/safari_acceptance.py --downloads-dir "$HOME/Some/Other/Downloads"
```

Other supported options:

```bash
# Connect to another already-running loopback Web Console.
python scripts/safari_acceptance.py --base-url http://127.0.0.1:18764

# Permit testing on a non-Retina external display; backing-store scaling is still checked.
python scripts/safari_acceptance.py --allow-non-retina

# Choose a durable Markdown report path; JSON is written beside it.
python scripts/safari_acceptance.py --report "$HOME/Desktop/stocklab-safari-acceptance.md"
```

The tool does not change Safari preferences. Safari WebDriver uses an isolated automation window; run only one Safari WebDriver session at a time and do not run another Safari automation job concurrently.

## Report interpretation

- **PASS** — all automated checks ran in the recorded native Safari version, including a saved HTML file check.
- **FAIL** — a check actually ran and did not meet its assertion. Inspect the recorded Safari version, DPR, tooltip, resize measurements, and downloaded file before changing application code.
- **BLOCKED** — macOS, SafariDriver, Selenium, the built frontend, the local API, or the download directory was unavailable. Native Safari compatibility was not tested.

Selenium's WebDriver API does not expose native browser download progress. Native acceptance therefore observes the configured local download directory after the unmodified production click and validates the saved artifact. It does not inspect the Blob in the native run. If the download check fails, verify Safari's **Settings → General → File download location** and rerun with `--downloads-dir`; the test never changes that setting automatically.

### JavaScript error observation boundary

The runner records uncaught `window`-level JavaScript exceptions and `unhandledrejection` events after the probe is installed. It intentionally excludes resource-element load errors (for example, a failed image request), console messages, handled/recovered promise rejections, and errors that occurred before instrumentation began. This is a bounded runtime signal, not a complete browser-console or network-error audit.

## Scope and non-goals

- No React, Chart.js, API, production dependency, npm lockfile, or CI workflow changes.
- No production bundle or resource-budget changes beyond the existing frontend build.
- No live market data, broker account, credentials, orders, or production environment.
- No automatic merge and no claim of Safari validation until this tool is actually run on the target MacBook.
- A local Safari PASS is specific to the recorded macOS/Safari version and display scale. It is not iOS Safari certification and does not replace Chromium/WebKit CI.
