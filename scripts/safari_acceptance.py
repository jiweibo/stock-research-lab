#!/usr/bin/env python3
"""Run native macOS Safari acceptance checks for the Stock Lab Web Console."""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import platform
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DOWNLOAD_PREFIX = "stocklab-evaluation-"
EXPECTED_TITLE = "最终样本外累计净收益"


class BlockedError(RuntimeError):
    """A local prerequisite prevented the native Safari checks from running."""


def loopback_url(value: str) -> bool:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password:
        return False
    if parsed.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return False


def local_app_ready(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(base_url + "/api/health", timeout=3) as response:
            health = json.loads(response.read().decode("utf-8"))
        with urllib.request.urlopen(base_url + "/", timeout=3) as response:
            html = response.read().decode("utf-8", errors="replace")
            content_type = response.headers.get("Content-Type", "")
        return (
            health.get("mode") == "local-only"
            and health.get("broker_order_api") is False
            and "text/html" in content_type.lower()
            and 'id="root"' in html
        )
    except (OSError, ValueError, urllib.error.URLError):
        return False


def canvas_metrics(driver: Any) -> dict[str, float]:
    result = driver.execute_script(
        """
        const canvas = document.querySelector('.chart-panel canvas');
        if (!canvas) return null;
        const rect = canvas.getBoundingClientRect();
        return {dpr: devicePixelRatio, cssWidth: rect.width, cssHeight: rect.height,
                pixelWidth: canvas.width, pixelHeight: canvas.height};
        """
    )
    if not result:
        raise AssertionError(".chart-panel canvas not found")
    return result


def hover_canvas(driver: Any, canvas: Any, x: float, y: float, action_chains: Any) -> None:
    """Move to a canvas point expressed from its top-left corner.

    Selenium's move_to_element_with_offset uses the element's in-view center as
    its origin, unlike Playwright's canvas.hover(position=...) API.
    """
    box = driver.execute_script(
        "const r = arguments[0].getBoundingClientRect(); return {width: r.width, height: r.height};",
        canvas,
    )
    action_chains.move_to_element_with_offset(
        canvas, round(x - box["width"] / 2), round(y - box["height"] / 2)
    ).perform()


def download_snapshot(directory: Path) -> dict[Path, tuple[int, int]]:
    result = {}
    for path in directory.glob(f"{DOWNLOAD_PREFIX}*.html"):
        try:
            stat = path.stat()
            result[path.resolve()] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            pass
    return result


def wait_for_download(directory: Path, before: dict[Path, tuple[int, int]], started: float, timeout: int = 30) -> Path:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        candidates = []
        for path in directory.glob(f"{DOWNLOAD_PREFIX}*.html"):
            try:
                stat = path.stat()
            except OSError:
                continue
            old = before.get(path.resolve())
            if stat.st_size and stat.st_mtime >= started - 2 and (old is None or old != (stat.st_size, stat.st_mtime_ns)):
                candidates.append(path)
        if candidates:
            path = max(candidates, key=lambda item: item.stat().st_mtime_ns)
            size = path.stat().st_size
            time.sleep(0.35)
            if path.exists() and path.stat().st_size == size and size:
                return path
        time.sleep(0.25)
    raise AssertionError(
        f"No new {DOWNLOAD_PREFIX}*.html appeared in {directory}; check Safari's download location "
        "or pass --downloads-dir."
    )


def write_report(report: dict[str, Any], path: Path | None) -> tuple[Path, Path]:
    if path is None:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = Path("/tmp") / f"stocklab-safari-acceptance-{stamp}.md"
    md = path.expanduser().resolve()
    js = md.with_suffix(".json")
    md.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Stock Research Lab — Native Safari Acceptance", "",
        f"- Generated: `{report['generated_at']}`",
        f"- Host: `{report['host']}`",
        f"- Base URL: `{report['base_url']}`",
        f"- Overall: **{report['overall']}**",
    ]
    if report.get("browser"):
        browser = report["browser"]
        lines.extend([
            f"- Browser: `{browser.get('browserName')} {browser.get('browserVersion')}`",
            f"- Platform: `{browser.get('platformName')}`",
            f"- DPR: `{browser.get('devicePixelRatio', 'not measured')}`",
        ])
    lines.extend(["", "## Checks", "", "| Check | Status | Details |", "|---|---|---|"])
    for item in report["checks"]:
        details = str(item["details"]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {item['name']} | **{item['status']}** | {details} |")
    lines.extend(["", "## Boundaries", ""])
    lines.extend(f"- {item}" for item in report["limitations"])
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    js.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return md, js


def main() -> int:
    parser = argparse.ArgumentParser(description="Native Safari acceptance for Stock Lab Web Console (macOS only).")
    parser.add_argument("--base-url", default="http://127.0.0.1:18763", help="Loopback Web Console URL")
    parser.add_argument("--downloads-dir", type=Path, default=Path.home() / "Downloads")
    parser.add_argument("--report", type=Path, help="Markdown report path; a JSON report is written beside it")
    parser.add_argument("--allow-non-retina", action="store_true", help="Allow DPR < 1.5 (still checks backing-store scaling)")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    report: dict[str, Any] = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "host": platform.platform(), "base_url": base_url, "browser": None,
        "overall": "BLOCKED", "checks": [],
        "limitations": [
            "Only the repository's bundled synthetic demo evaluation is used; no market data, broker account, credential, or order API is accessed.",
            "The HTML download check validates the Blob, the native Safari download click, and the saved file in the configured local download directory.",
            "This report is specific to the recorded macOS and Safari versions; it does not certify iOS Safari or other Safari versions.",
        ],
    }

    def check(name: str, status: str, details: str) -> None:
        report["checks"].append({"name": name, "status": status, "details": details})
        print(f"[{status}] {name}: {details}")

    def finish(code: int) -> int:
        md, js = write_report(report, args.report)
        print(f"\nOverall: {report['overall']}\nMarkdown report: {md}\nJSON report: {js}")
        return code

    if sys.platform != "darwin":
        check("macOS host", "BLOCKED", "Native Safari cannot be run from this host; no Safari test was executed.")
        return finish(2)
    check("macOS host", "PASS", platform.mac_ver()[0] or platform.platform())

    driver_path = shutil.which("safaridriver")
    if not driver_path:
        check("SafariDriver", "BLOCKED", "Apple's /usr/bin/safaridriver was not found.")
        return finish(2)
    check("SafariDriver", "PASS", driver_path)

    try:
        import selenium
        from selenium import webdriver
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
    except ImportError as exc:
        check("Selenium", "BLOCKED", f"{exc}; install requirements-safari.txt in a local virtualenv.")
        return finish(2)
    check("Selenium", "PASS", f"selenium {selenium.__version__}; local test-only dependency")

    if not loopback_url(base_url):
        check("Loopback safety", "BLOCKED", "Only http://localhost or a loopback IP is accepted.")
        return finish(2)
    if not local_app_ready(base_url):
        check("Local Web Console", "BLOCKED", f"No healthy built Web Console at {base_url}; see docs/safari-acceptance.md.")
        return finish(2)
    check("Local Web Console", "PASS", "Built SPA and local-only API are reachable on loopback.")

    download_dir = args.downloads_dir.expanduser().resolve()
    if not download_dir.is_dir():
        check("Download directory", "BLOCKED", f"Directory does not exist: {download_dir}")
        return finish(2)

    driver = None
    current = "Native Safari session"
    try:
        try:
            driver = webdriver.Safari()
        except Exception as exc:
            raise BlockedError(f"Could not create Safari session: {exc}. Run `safaridriver --enable`.") from exc
        driver.set_window_rect(width=1280, height=900)
        driver.set_script_timeout(20)
        caps = driver.capabilities
        report["browser"] = {
            "browserName": caps.get("browserName"),
            "browserVersion": caps.get("browserVersion"),
            "platformName": caps.get("platformName"),
        }
        if str(caps.get("browserName", "")).lower() != "safari":
            raise AssertionError(f"Expected browserName=safari, got {caps.get('browserName')!r}")
        check("Native Safari session", "PASS", f"{caps.get('browserName')} {caps.get('browserVersion')} / {caps.get('platformName')}")

        wait = WebDriverWait(driver, 35)
        current = "Synthetic evaluation"
        driver.get(base_url)
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".hero-button"))
        driver.execute_script(
            """
            window.__stocklabLabels = [];
            window.__stocklabErrors = [];
            const fill = CanvasRenderingContext2D.prototype.fillText;
            CanvasRenderingContext2D.prototype.fillText = function(text, ...args) {
              const result = fill.call(this, text, ...args);
              if (this.canvas && this.canvas.closest('.chart-panel')) window.__stocklabLabels.push(String(text));
              return result;
            };
            addEventListener('error', e => window.__stocklabErrors.push(String(e.message || 'error')));
            addEventListener('unhandledrejection', e => window.__stocklabErrors.push(String(e.reason || 'rejection')));
            window.__stocklabDemoFetches = {done: 0};
            const fetch0 = window.fetch.bind(window);
            window.fetch = (input, ...rest) => {
              const url = typeof input === 'string' ? input : String(input && input.url || input);
              if (!url.includes('/api/demo/evaluation')) return fetch0(input, ...rest);
              return fetch0(input, ...rest).finally(() => window.__stocklabDemoFetches.done++);
            };
            """
        )
        driver.find_element(By.CSS_SELECTOR, ".hero-button").click()
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".chart-panel canvas") and d.find_element(By.CSS_SELECTOR, ".chart-panel canvas").is_displayed())
        wait.until(lambda d: d.execute_script("return (window.__stocklabLabels || []).includes('固定权重基准')"))
        check("Synthetic evaluation", "PASS", "Bundled synthetic demo rendered the Chart.js canvas in Safari.")

        current = "Retina Canvas"
        metrics = canvas_metrics(driver)
        report["browser"]["devicePixelRatio"] = metrics["dpr"]
        scale_x = metrics["pixelWidth"] / max(metrics["cssWidth"], 1)
        scale_y = metrics["pixelHeight"] / max(metrics["cssHeight"], 1)
        if metrics["dpr"] < 1.5 and not args.allow_non_retina:
            raise AssertionError(f"DPR={metrics['dpr']}; move Safari to the MacBook Retina display or pass --allow-non-retina.")
        if abs(scale_x - metrics["dpr"]) > 0.15 or abs(scale_y - metrics["dpr"]) > 0.15:
            raise AssertionError(f"Canvas bitmap scale {scale_x:.2f}x{scale_y:.2f} does not match DPR {metrics['dpr']}.")
        check("Retina Canvas", "PASS", f"DPR={metrics['dpr']}; CSS={metrics['cssWidth']:.1f}x{metrics['cssHeight']:.1f}; bitmap={metrics['pixelWidth']}x{metrics['pixelHeight']}.")

        current = "Canvas Tooltip"
        canvas = driver.find_element(By.CSS_SELECTOR, ".chart-panel canvas")
        actions = ActionChains(driver)
        hover_canvas(driver, canvas, 100, 130, actions)
        wait.until(lambda d: d.execute_script("return (window.__stocklabLabels || []).includes('固定权重基准：0.00%')"))
        hover_canvas(driver, canvas, max(20, metrics["cssWidth"] - 75), 130, actions)
        wait.until(lambda d: d.execute_script("return (window.__stocklabLabels || []).includes('固定权重基准：-0.02%')"))
        check("Canvas Tooltip", "PASS", "Both known synthetic tooltip values were painted on Canvas after native Safari pointer moves.")

        current = "Responsive resize"
        initial = canvas_metrics(driver)
        driver.set_window_rect(width=980, height=900)
        wait.until(lambda d: canvas_metrics(d)["cssWidth"] < initial["cssWidth"] - 80)
        compact = canvas_metrics(driver)
        if compact["pixelWidth"] >= initial["pixelWidth"]:
            raise AssertionError("Canvas backing-store width did not shrink with the Safari viewport.")
        driver.set_window_rect(width=1280, height=900)
        wait.until(lambda d: abs(canvas_metrics(d)["cssWidth"] - initial["cssWidth"]) < 20)
        restored = canvas_metrics(driver)
        if abs(restored["pixelWidth"] - initial["pixelWidth"]) > 20:
            raise AssertionError("Canvas backing-store width did not recover after resizing back.")
        check("Responsive resize", "PASS", f"CSS width {initial['cssWidth']:.0f} → {compact['cssWidth']:.0f} → {restored['cssWidth']:.0f}; bitmap width {initial['pixelWidth']} → {compact['pixelWidth']} → {restored['pixelWidth']}.")

        current = "Repeated evaluation"
        for _ in range(2):
            target = driver.execute_script("return window.__stocklabDemoFetches.done + 1")
            previous_paints = driver.execute_script("return window.__stocklabLabels.length")
            button = next(b for b in driver.find_elements(By.TAG_NAME, "button") if "载入合成示例" in b.text)
            button.click()
            wait.until(lambda d: d.execute_script("return window.__stocklabDemoFetches.done >= arguments[0]", target))
            wait.until(lambda d: d.execute_script("return window.__stocklabLabels.length > arguments[0]", previous_paints))
            wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, ".chart-panel canvas")) == 1)
            wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, ".results-column tbody tr")) >= 4)
        chunks = driver.execute_script("return performance.getEntriesByType('resource').filter(e => e.name.includes('HoldoutChart-')).length")
        errors = driver.execute_script("return window.__stocklabErrors || []")
        if chunks != 1 or errors:
            raise AssertionError(f"chart chunk count={chunks}; runtime errors={errors}")
        check("Repeated evaluation", "PASS", "Two reloads; one canvas; lazy chart chunk loaded once; no page errors or unhandled rejections.")

        current = "HTML download"
        before = download_snapshot(download_dir)
        started = time.time()
        driver.execute_script(
            """
            (() => {
              const click0 = HTMLAnchorElement.prototype.click;
              const revoke0 = URL.revokeObjectURL.bind(URL);
              let blobUrl = null, revokePending = false;
              window.__stocklabDownload = {state: 'waiting'};
              URL.revokeObjectURL = url => {
                if (url === blobUrl) { revokePending = true; return; }
                revoke0(url);
              };
              HTMLAnchorElement.prototype.click = function() {
                if (this.download && this.href.startsWith('blob:')) {
                  const href = this.href, filename = this.download;
                  blobUrl = href;
                  window.__stocklabDownload = {state: 'capturing', filename};
                  fetch(href).then(r => r.blob()).then(async blob => {
                    const html = await blob.text();
                    window.__stocklabDownload = {state: 'ready', filename, type: blob.type, size: blob.size,
                      validHtml: /<!doctype html|<html/i.test(html), hasTitle: html.includes('最终样本外累计净收益'), hasStrategy: html.includes('momentum')};
                  }).catch(e => window.__stocklabDownload = {state: 'error', error: String(e)}).finally(() => {
                    if (revokePending) revoke0(href);
                  });
                }
                return click0.call(this);
              };
            })();
            """
        )
        export_button = next(b for b in driver.find_elements(By.TAG_NAME, "button") if "导出 HTML" in b.text)
        export_button.click()
        wait.until(lambda d: d.execute_script("return window.__stocklabDownload?.state === 'ready'"))
        probe = driver.execute_script("return window.__stocklabDownload")
        if not probe["filename"].endswith(".html") or not str(probe["type"]).lower().startswith("text/html"):
            raise AssertionError(f"Unexpected download metadata: {probe}")
        if not all(probe.get(key) for key in ("validHtml", "hasTitle", "hasStrategy")):
            raise AssertionError(f"Generated HTML Blob content check failed: {probe}")
        saved = wait_for_download(download_dir, before, started)
        content = saved.read_text(encoding="utf-8", errors="replace")
        if "<html" not in content.lower() or EXPECTED_TITLE not in content or "momentum" not in content:
            raise AssertionError(f"Saved HTML file content check failed: {saved.name}")
        check("HTML download", "PASS", f"Blob {probe['type']} ({probe['size']} bytes); Safari saved and verified `{saved.name}` ({saved.stat().st_size} bytes).")

        current = "Post-export runtime errors"
        errors = driver.execute_script("return window.__stocklabErrors || []")
        if errors:
            raise AssertionError(f"Runtime errors after export: {errors}")
        check("Post-export runtime errors", "PASS", "No window errors or unhandled rejections were observed.")
        report["overall"] = "PASS"
        report["limitations"].append(f"Safari saved the report in `{download_dir}`; no Safari download preference was modified.")
        return_code = 0
    except BlockedError as exc:
        check(current, "BLOCKED", str(exc))
        report["overall"] = "BLOCKED"
        report["limitations"].append("Native Safari assertions were not completed because Safari remote automation was unavailable.")
        return_code = 2
    except Exception as exc:
        check(current, "FAIL", f"{type(exc).__name__}: {exc}")
        report["overall"] = "FAIL"
        report["limitations"].append("Checks after the first failure were not run; inspect Safari and rerun after resolving the reported issue.")
        return_code = 1
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception as exc:
                print(f"[WARN] Safari session cleanup failed: {exc}")
    return finish(return_code)


if __name__ == "__main__":
    raise SystemExit(main())
