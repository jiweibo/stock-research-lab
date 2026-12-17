#!/usr/bin/env python3
"""Separate Blob-content diagnostic for native Safari; never delays URL revocation."""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
import urllib.request

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from safari_download_checks import inspect_blob_html


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18763")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This diagnostic requires macOS and native Safari.")
    with urllib.request.urlopen(args.base_url.rstrip("/") + "/api/health", timeout=3) as response:
        health = json.loads(response.read())
    if health.get("mode") != "local-only" or health.get("broker_order_api") is not False:
        parser.error("Expected the local-only Web Console API.")
    driver = webdriver.Safari()
    try:
        driver.get(args.base_url)
        wait = WebDriverWait(driver, 35)
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".hero-button"))
        driver.find_element(By.CSS_SELECTOR, ".hero-button").click()
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".chart-panel canvas"))
        driver.execute_script("""
          (() => {
            const create0 = URL.createObjectURL.bind(URL);
            window.__stocklabBlobDiagnostic = {state: 'waiting'};
            URL.createObjectURL = function(blob) {
              const url = create0(blob);
              if (blob instanceof Blob) {
                const reader = new FileReader();
                reader.onload = () => {
                  const html = String(reader.result || '');
                  window.__stocklabBlobDiagnostic = {
                    state: 'ready', type: blob.type, size: blob.size, html
                  };
                };
                reader.onerror = () => window.__stocklabBlobDiagnostic = {
                  state: 'error', error: String(reader.error || 'FileReader error')
                };
                reader.readAsText(blob);
              }
              return url;
            };
          })();
        """)
        button = next(b for b in driver.find_elements(By.TAG_NAME, "button") if "导出 HTML" in b.text)
        button.click()
        wait.until(lambda d: d.execute_script(
            "return window.__stocklabBlobDiagnostic?.state === 'ready' || window.__stocklabBlobDiagnostic?.state === 'error'"
        ))
        result = driver.execute_script("return window.__stocklabBlobDiagnostic")
        if result["state"] != "ready":
            raise RuntimeError(result)
        checks = inspect_blob_html(result["html"], result["type"], result["size"])
        if not checks["type"].lower().startswith("text/html") or not all(
            checks[k] for k in ("valid_html", "has_title", "has_strategy")
        ):
            raise AssertionError(checks)
        print(json.dumps({k: v for k, v in checks.items()}, ensure_ascii=False, indent=2))
        print("PASS: Blob diagnostic only; native download timing was not used as an acceptance result.")
        return 0
    finally:
        driver.quit()


if __name__ == "__main__":
    raise SystemExit(main())
