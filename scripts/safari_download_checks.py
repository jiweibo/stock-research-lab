"""Pure helpers for native Safari download acceptance; no browser hooks."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

DOWNLOAD_PREFIX = "stocklab-evaluation-"
EXPECTED_TITLE = "最终样本外累计净收益"
FILENAME_RE = re.compile(r"stocklab-evaluation-\d{4}-\d{2}-\d{2}(?: \(\d+\))?\.html")


def file_identity(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def snapshot_downloads(directory: Path) -> dict[Path, tuple[int, int, int, int]]:
    snapshot = {}
    for path in directory.glob(f"{DOWNLOAD_PREFIX}*.html"):
        try:
            snapshot[path.resolve()] = file_identity(path)
        except OSError:
            continue
    return snapshot


def wait_for_download(directory: Path, before: dict[Path, tuple[int, int, int, int]], timeout: int = 30) -> Path:
    """Wait for a new or replaced matching download and require stable identity."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        candidates = []
        for path in directory.glob(f"{DOWNLOAD_PREFIX}*.html"):
            try:
                current = file_identity(path)
            except OSError:
                continue
            if before.get(path.resolve()) != current and current[2] > 0:
                candidates.append(path)
        if candidates:
            path = max(candidates, key=lambda item: item.stat().st_mtime_ns)
            first = file_identity(path)
            time.sleep(0.4)
            try:
                second = file_identity(path)
            except OSError:
                continue
            if first == second:
                return path
        time.sleep(0.25)
    raise AssertionError(f"No new or replaced {DOWNLOAD_PREFIX}*.html appeared in {directory}; check Safari download location.")

def validate_saved_download(path: Path, before: dict[Path, tuple[int, int, int, int]]) -> dict[str, Any]:
    resolved = path.resolve()
    identity = file_identity(resolved)
    if before.get(resolved) == identity:
        raise AssertionError(f"Downloaded file identity did not change: {resolved.name}")
    if not FILENAME_RE.fullmatch(resolved.name):
        raise AssertionError(f"Unexpected downloaded filename: {resolved.name}")
    content = resolved.read_bytes()
    if not content:
        raise AssertionError("Downloaded HTML is empty")
    html = content.decode("utf-8", errors="strict")
    if not re.search(r"<!doctype html|<html", html, re.IGNORECASE):
        raise AssertionError("Downloaded file is not an HTML document")
    if EXPECTED_TITLE not in html or "momentum" not in html:
        raise AssertionError("Downloaded HTML is missing the expected report title or synthetic strategy")
    return {
        "filename": resolved.name,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "identity": identity,
    }


def inspect_blob_html(html: str, content_type: str, size: int) -> dict[str, Any]:
    return {
        "type": content_type,
        "size": size,
        "valid_html": bool(re.search(r"<!doctype html|<html", html, re.IGNORECASE)),
        "has_title": EXPECTED_TITLE in html,
        "has_strategy": "momentum" in html,
    }
