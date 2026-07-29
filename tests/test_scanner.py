from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rf_log_mcp.scanner import scan_result_directory
from rf_log_mcp.views import decode_cursor


def result_xml(status: str, fail_messages: int = 0) -> str:
    messages = "".join(
        '<msg time="2026-01-01T00:00:00.000000" level="FAIL">probe failed</msg>'
        for _ in range(fail_messages)
    )
    return (
        '<robot generator="Robot 7.4.2 (Python 3.11 on win32)" '
        'generated="2026-01-01T00:00:00.000000" schemaversion="5">'
        f'<suite id="s1" name="x"><test id="s1-t1" name="t">{messages}'
        f'<status status="{status}" start="2026-01-01T00:00:00.000000" '
        'elapsed="0.1"/></test><status status="PASS" '
        'start="2026-01-01T00:00:00.000000" elapsed="0.1"/></suite>'
        '<statistics><total><stat pass="1" fail="0" skip="0">All Tests</stat>'
        '</total><tag/><suite/></statistics><errors/></robot>'
    )


class ScannerTests(unittest.TestCase):
    def test_scans_statuses_and_internal_failures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pass.xml").write_text(result_xml("PASS", 2), encoding="utf-8")
            (root / "fail.xml").write_text(result_xml("FAIL"), encoding="utf-8")
            (root / "bad.xml").write_text("", encoding="utf-8")
            (root / "empty.xml").write_text(
                '<robot generator="Robot 7.4.2" schemaversion="5"/>',
                encoding="utf-8",
            )

            payload = scan_result_directory(root, budget=3000)

            self.assertEqual(payload["scan"]["files"], 4)
            self.assertEqual(payload["scan"]["failed_tests"], 1)
            self.assertEqual(payload["scan"]["malformed_files"], 1)
            self.assertEqual(payload["scan"]["empty_result_files"], 1)
            self.assertEqual(payload["scan"]["pass_with_internal_fail_files"], 1)

    def test_budget_cursor_does_not_skip_removed_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(12):
                subdir = root / f"group-{index}"
                subdir.mkdir()
                (subdir / f"output-{index}.xml").write_text(
                    result_xml("FAIL", 2), encoding="utf-8"
                )

            payload = scan_result_directory(root, budget=900, page_size=10)

            self.assertTrue(payload["files"])
            self.assertEqual(decode_cursor(payload["next_cursor"]), len(payload["files"]))
            self.assertLessEqual(payload["estimated_tokens"], 900)


if __name__ == "__main__":
    unittest.main()
