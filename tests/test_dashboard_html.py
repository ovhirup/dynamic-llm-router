"""Static telemetry dashboard contract tests (#528). Offline only."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD = ROOT / "dashboard"
INDEX = DASHBOARD / "index.html"
SAMPLE = DASHBOARD / "sample_metrics.json"

V1_TOP_LEVEL_KEYS = (
    "schema_version",
    "generated_at",
    "refresh_interval_seconds",
    "optimization_score",
    "workers",
    "resets",
    "repo_allocation",
    "flow",
    "backlog",
)

FORBIDDEN_PATTERNS = (
    re.compile(r"@[a-zA-Z0-9._-]+\.[a-zA-Z]{2,}"),  # emails
    re.compile(r"/Users/"),
    re.compile(r"ovhirup/"),
    re.compile(r"-----BEGIN"),
    re.compile(r"api[_-]?key", re.I),
    re.compile(r"sk-[a-zA-Z0-9]{20,}"),
)


class DashboardHtmlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX.read_text(encoding="utf-8") if INDEX.is_file() else ""
        cls.sample = json.loads(SAMPLE.read_text(encoding="utf-8")) if SAMPLE.is_file() else {}

    def test_index_html_exists(self) -> None:
        self.assertTrue(INDEX.is_file(), "dashboard/index.html must exist")

    def test_references_metrics_json(self) -> None:
        self.assertIn("./metrics.json", self.html)

    def test_five_minute_polling(self) -> None:
        self.assertRegex(self.html, r"300\s*\*\s*1000|300000|refresh.*300|300\s*seconds", re.I)

    def test_no_forbidden_leaks_in_html(self) -> None:
        for pattern in FORBIDDEN_PATTERNS:
            self.assertIsNone(pattern.search(self.html), f"forbidden pattern {pattern.pattern}")

    def test_sample_metrics_has_v1_top_level_keys(self) -> None:
        for key in V1_TOP_LEVEL_KEYS:
            self.assertIn(key, self.sample, f"missing top-level key {key!r}")

    def test_sample_schema_version(self) -> None:
        self.assertEqual(self.sample.get("schema_version"), "1.0")

    def test_sample_refresh_interval(self) -> None:
        self.assertEqual(self.sample.get("refresh_interval_seconds"), 300)

    def test_sample_no_forbidden_leaks(self) -> None:
        blob = SAMPLE.read_text(encoding="utf-8") if SAMPLE.is_file() else ""
        for pattern in FORBIDDEN_PATTERNS:
            self.assertIsNone(pattern.search(blob), f"forbidden pattern {pattern.pattern}")

    def test_demo_fallback_resets_banner_not_error(self) -> None:
        """Failed metrics.json fetch must not leave error text in #demo-banner after sample fallback."""
        self.assertIn('id="demo-banner"', self.html)
        self.assertIn("Demo / Sample Data", self.html)
        # Error copy must target a separate element, not demo-banner.
        self.assertRegex(
            self.html,
            r"id=[\"']load-error[\"']|id=[\"']fetch-error[\"']",
        )
        # Applying demo/sample data must explicitly set the banner demo message.
        self.assertRegex(
            self.html,
            r"demo-banner[\s\S]{0,400}Demo\s*/\s*Sample\s*Data",
            re.I,
        )
        self.assertNotRegex(
            self.html,
            r"getElementById\([\"']demo-banner[\"']\)[\s\S]{0,120}(?:error|failed|unavailable)",
            re.I,
        )


if __name__ == "__main__":
    unittest.main()