"""Static telemetry dashboard contract tests (#528). Offline only."""
from __future__ import annotations

import json
import re
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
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

SCRIPT_BLOCK = re.compile(r"<script>\s*\(function\s*\(\)\s*\{([\s\S]*)\}\)\(\);\s*</script>", re.I)


def _extract_js_function(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for i in range(brace, len(source)):
        ch = source[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
    raise ValueError(f"unclosed function {name}")


def _remaining_reset_seconds(html: str, worker: dict, generated_at: str | None, now_ms: int) -> int | None:
    match = SCRIPT_BLOCK.search(html)
    if not match:
        raise AssertionError("dashboard script block not found")
    inner = match.group(1)
    parts = [_extract_js_function(inner, name) for name in ("parseIso", "remainingResetSeconds")]
    payload = json.dumps(worker, separators=(",", ":"))
    gen = json.dumps(generated_at)
    script = (
        "\n".join(parts) + "\n"
        f"const w = {payload};\n"
        f"const generatedAt = {gen};\n"
        f"const nowMs = {now_ms};\n"
        "process.stdout.write(String(remainingResetSeconds(w, generatedAt, nowMs)));\n"
    )
    out = subprocess.check_output(["node", "-e", script], text=True).strip()
    if out == "null":
        return None
    return int(out)


def _legacy_main_poll_remaining(seconds_to_reset: int, elapsed_since_render_sec: int) -> int:
    """Main 5549ce75 rewinds to seconds_to_reset on every renderWorkers call."""
    del elapsed_since_render_sec
    return seconds_to_reset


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

    def test_reset_countdown_uses_absolute_reset_time(self) -> None:
        self.assertIn("function remainingResetSeconds", self.html)
        self.assertIn("renderWorkers(data.workers, data.generated_at)", self.html)
        self.assertNotRegex(self.html, r"secondsOffsetByWorker\[w\.id\]\s*=\s*w\.seconds_to_reset")

    def test_repeated_poll_unchanged_snapshot_never_rewinds_countdown(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        generated = now - timedelta(minutes=10)
        reset_at = now + timedelta(seconds=3500)
        worker = {
            "id": "codex",
            "reset_at": reset_at.isoformat().replace("+00:00", "Z"),
            "seconds_to_reset": 3600,
        }
        gen_iso = generated.isoformat().replace("+00:00", "Z")
        t1 = int((now - timedelta(seconds=5)).timestamp() * 1000)
        t2 = int(now.timestamp() * 1000)
        first = _remaining_reset_seconds(self.html, worker, gen_iso, t1)
        second = _remaining_reset_seconds(self.html, worker, gen_iso, t2)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertLessEqual(second, first)
        self.assertEqual(second, 3500)
        rewound = _legacy_main_poll_remaining(worker["seconds_to_reset"], 5)
        self.assertGreater(rewound, first)
        self.assertNotEqual(second, rewound)

    def test_passed_reset_countdown_clamps_to_zero(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        generated = now - timedelta(hours=2)
        reset_at = now - timedelta(minutes=5)
        worker = {
            "id": "claude",
            "reset_at": reset_at.isoformat().replace("+00:00", "Z"),
            "seconds_to_reset": 7200,
        }
        gen_iso = generated.isoformat().replace("+00:00", "Z")
        now_ms = int(now.timestamp() * 1000)
        self.assertEqual(_remaining_reset_seconds(self.html, worker, gen_iso, now_ms), 0)

    def test_reset_countdown_without_reset_at_uses_snapshot_age(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        generated = now - timedelta(seconds=120)
        worker = {"id": "cursor", "seconds_to_reset": 600}
        gen_iso = generated.isoformat().replace("+00:00", "Z")
        now_ms = int(now.timestamp() * 1000)
        self.assertEqual(_remaining_reset_seconds(self.html, worker, gen_iso, now_ms), 480)


if __name__ == "__main__":
    unittest.main()