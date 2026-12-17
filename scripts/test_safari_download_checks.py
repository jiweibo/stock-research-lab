"""Offline regression tests for Safari download acceptance helpers."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from safari_download_checks import inspect_blob_html, snapshot_downloads, validate_saved_download, wait_for_download


VALID = "<!doctype html><html><title>最终样本外累计净收益</title><body>momentum</body></html>"


class SafariDownloadChecksTest(unittest.TestCase):
    def test_snapshot_and_validate_new_file_identity_and_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            before = snapshot_downloads(directory)
            path = directory / "stocklab-evaluation-2026-12-17.html"
            path.write_text(VALID, encoding="utf-8")
            result = validate_saved_download(path, before)
            self.assertEqual(result["filename"], path.name)
            self.assertEqual(result["size"], len(VALID.encode("utf-8")))
            self.assertEqual(len(result["sha256"]), 64)

    def test_wait_for_download_uses_changed_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            before = snapshot_downloads(directory)
            path = directory / "stocklab-evaluation-2026-12-17.html"
            path.write_text(VALID, encoding="utf-8")
            self.assertEqual(wait_for_download(directory, before, timeout=2), path)

    def test_reject_unchanged_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / "stocklab-evaluation-2026-12-17.html"
            path.write_text(VALID, encoding="utf-8")
            before = snapshot_downloads(directory)
            with self.assertRaisesRegex(AssertionError, "identity did not change"):
                validate_saved_download(path, before)

    def test_reject_wrong_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wrong-name.html"
            path.write_text(VALID, encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "Unexpected downloaded filename"):
                validate_saved_download(path, {})

    def test_reject_corrupt_or_incomplete_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stocklab-evaluation-2026-12-17.html"
            path.write_text("<html>truncated", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "missing the expected"):
                validate_saved_download(path, {})

    def test_blob_diagnostic_checks_content_without_browser_url(self):
        result = inspect_blob_html(VALID, "text/html;charset=utf-8", len(VALID))
        self.assertTrue(result["valid_html"])
        self.assertTrue(result["has_title"])
        self.assertTrue(result["has_strategy"])
        self.assertEqual(result["size"], len(VALID))


if __name__ == "__main__":
    unittest.main()
