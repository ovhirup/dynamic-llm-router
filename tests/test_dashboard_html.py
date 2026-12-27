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
    names = ["parseIso", "remainingResetSeconds"]
    if "function resetTiming(" in inner:
        names.insert(1, "resetTiming")
    parts = [_extract_js_function(inner, name) for name in names]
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


def _render_dashboard(html: str, payload: dict, actions: list[dict]) -> list[dict]:
    """Run the complete dashboard in an offline DOM harness with controlled clocks.

    Exercise the real fetch, render, event and interval callbacks, and read the
    rendered countdown elements rather than extracting a countdown function.
    No browser packages or network access are required.
    """
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
let wall = Date.parse('2026-12-27T12:00:00Z');
let monotonic = 0;
let payload = input.payload;
let failLive = false;
let failSample = false;
const requests = [];
const timers = new Map();
let timerId = 0;

class Element {
  constructor() {
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.textContent = '';
    this.hidden = false;
  }
  set innerHTML(html) {
    this.children = [];
    this.html = html;
    for (const match of html.matchAll(/<strong data-reset-worker="([^"]*)">([^<]*)<\/strong>/g)) {
      const child = new Element();
      child.attributes['data-reset-worker'] = match[1];
      child.textContent = match[2];
      this.appendChild(child);
    }
  }
  get innerHTML() { return this.html || ''; }
  get firstChild() { return this.children[0]; }
  appendChild(child) { this.children.push(child); }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
}
const elements = new Map();
for (const match of input.html.split('<script>')[0].matchAll(/\bid="([^"]+)"/g)) {
  elements.set(match[1], new Element());
}
function resetElements() {
  return elements.get('workers-grid').children.flatMap(card => card.children);
}
const document = {
  getElementById: id => elements.get(id),
  createElement: () => new Element(),
  createElementNS: () => new Element(),
  querySelector: selector => {
    const match = selector.match(/^\[data-reset-worker="([^"]*)"\]$/);
    assert.ok(match, 'unexpected selector: ' + selector);
    return resetElements().find(el => el.attributes['data-reset-worker'] === match[1]) || null;
  }
};
class FakeDate extends Date {
  constructor(...args) { super(...(args.length ? args : [wall])); }
  static now() { return wall; }
}
const context = {
  document, Date: FakeDate, performance: { now: () => monotonic },
  setInterval: (callback, delay) => {
    const id = ++timerId;
    timers.set(id, {callback, delay});
    return id;
  },
  clearInterval: id => timers.delete(id),
  fetch: async url => {
    const path = url.split('?')[0];
    requests.push(path);
    const failed = path === './metrics.json' ? failLive : failSample;
    return {ok: !failed, status: failed ? 503 : 200,
            json: async () => JSON.parse(JSON.stringify(payload))};
  }
};
async function settle() {
  await new Promise(resolve => setImmediate(resolve));
}
async function fire(delay) {
  const matching = [...timers.values()].filter(timer => timer.delay === delay);
  assert.equal(matching.length, 1, 'exactly one active interval for ' + delay);
  await matching[0].callback();
  await settle();
}
function activeJobsFromCard(card) {
  const m = (card.html || '').match(/Active jobs: <strong>([^<]*)<\/strong>/);
  return m ? m[1] : null;
}
function capture() {
  return {
    resets: Object.fromEntries(resetElements().map(el =>
      [el.attributes['data-reset-worker'], el.textContent])),
    activeJobs: elements.get('workers-grid').children.map(activeJobsFromCard),
    utilization: elements.get('workers-grid').children.map(card => ({
      text: card.html.match(/Utilization <strong>([^<]*)<\/strong>/)[1],
      width: card.html.match(/<span style="width:([^"]*)">/)[1]
    })),
    bannerHidden: elements.get('demo-banner').hidden,
    banner: elements.get('demo-banner').textContent,
    error: elements.get('load-error').textContent,
    intervals: [...timers.values()].map(timer => timer.delay).sort((a, b) => a - b),
    requests: [...requests]
  };
}
(async () => {
  const script = input.html.match(/<script>([\s\S]*?)<\/script>/)[1];
  vm.runInNewContext(script, context);
  await settle();
  const observations = [capture()];
  for (const action of input.actions) {
    const elapsed = action.advance_ms || 0;
    monotonic += elapsed;
    wall = action.wall_ms == null ? wall + elapsed : action.wall_ms;
    if (action.payload) payload = action.payload;
    if (action.fail_live != null) failLive = action.fail_live;
    if (action.fail_sample != null) failSample = action.fail_sample;
    if (action.tick) await fire(1000);
    if (action.refresh === 'manual') {
      elements.get('refresh-now').listeners.click();
      await settle();
    }
    if (action.refresh === 'poll') await fire(300000);
    observations.push(capture());
  }
  process.stdout.write(JSON.stringify(observations));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        ["node", "-e", script],
        input=json.dumps({"html": html, "payload": payload, "actions": actions}),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    return json.loads(result.stdout)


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

    def test_null_active_jobs_renders_unknown_and_zero_stays_numeric(self) -> None:
        payload = {
            "generated_at": "2026-12-27T12:00:00Z",
            "workers": [
                {"id": "unknown-jobs", "status": "stale", "active_jobs": None},
                {"id": "zero-jobs", "status": "idle", "active_jobs": 0},
            ],
        }
        frames = _render_dashboard(self.html, payload, [])
        self.assertEqual(frames[0]["activeJobs"], ["—", "0"])

    def test_unknown_utilization_renders_dash_and_zero_stays_numeric(self) -> None:
        for usage, text, width in (
            ({"used_pct": None}, "—", "0%"),
            ({}, "—", "0%"),
            ({"used_pct": "invalid"}, "—", "0%"),
            ({"used_pct": "12"}, "—", "0%"),
            ({"used_pct": False}, "—", "0%"),
            ({"used_pct": 0}, "0.0%", "0%"),
            ({"used_pct": 42.5}, "42.5%", "42.5%"),
            ({"used_pct": 125}, "125.0%", "100%"),
        ):
            with self.subTest(usage=usage):
                payload = {"workers": [{"id": "usage", "status": "stale", **usage}]}
                frames = _render_dashboard(self.html, payload, [])
                self.assertEqual(frames[0]["utilization"], [{"text": text, "width": width}])

    def test_rendered_refresh_and_ticks_never_restore_original_duration(self) -> None:
        payload = {
            "generated_at": "2026-12-27T11:59:58Z",
            "workers": [
                {"id": "absolute", "reset_at": "2026-12-27T12:00:10Z", "seconds_to_reset": 12},
                {"id": "relative", "seconds_to_reset": 12},
            ],
        }
        frames = _render_dashboard(self.html, payload, [
            {"advance_ms": 4000, "tick": True},
            {"refresh": "manual"},
            {"advance_ms": 3000, "tick": True},
            {"refresh": "poll"},
            {"advance_ms": 4000, "tick": True},
            {"refresh": "manual"},
        ])
        for frame, expected in zip(frames, ["10s", "6s", "6s", "3s", "3s", "0s", "0s"]):
            self.assertEqual(frame["resets"], {"absolute": expected, "relative": expected})
            self.assertEqual(frame["intervals"], [1000, 300000])

    def test_rendered_clock_rollback_never_increases_or_resurrects_reset(self) -> None:
        now_ms = int(datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
        payload = {
            "generated_at": "2026-12-27T11:59:58Z",
            "workers": [
                {"id": "absolute", "reset_at": "2026-12-27T12:00:10Z"},
                {"id": "relative", "seconds_to_reset": 12},
            ],
        }
        new_payload = {
            "generated_at": "2026-12-27T12:00:03Z",
            "workers": [
                {"id": "absolute", "reset_at": "2026-12-27T12:00:23Z"},
                {"id": "relative", "seconds_to_reset": 20},
            ],
        }
        frames = _render_dashboard(self.html, payload, [
            {"advance_ms": 4000, "tick": True},
            {"wall_ms": now_ms - 60000, "tick": True, "refresh": "manual"},
            {"advance_ms": 3000, "tick": True, "refresh": "poll"},
            {"advance_ms": 4000, "tick": True},
            {"wall_ms": now_ms - 120000, "refresh": "manual"},
            {"advance_ms": 1000, "tick": True, "refresh": "poll"},
            {"wall_ms": now_ms + 3000, "payload": new_payload, "refresh": "manual"},
            {"advance_ms": 1000, "tick": True},
        ])
        expected_values = ["10s", "6s", "6s", "3s", "0s", "0s", "0s", "20s", "19s"]
        for frame, expected in zip(frames, expected_values):
            self.assertEqual(frame["resets"], {"absolute": expected, "relative": expected})

    def test_rendered_wall_deadline_expiry_survives_new_snapshot_and_rollback(self) -> None:
        now_ms = int(datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
        workers = [
            {"id": "absolute", "reset_at": "2026-12-27T12:00:10Z"},
            {"id": "relative", "seconds_to_reset": 12},
        ]
        payload = {"generated_at": "2026-12-27T11:59:58Z", "workers": workers}
        # A fresh snapshot can describe the same deadline with a shorter duration.
        fresh_payload = {
            "generated_at": "2026-12-27T12:00:02Z",
            "workers": [workers[0], {"id": "relative", "seconds_to_reset": 8}],
        }
        frames = _render_dashboard(self.html, payload, [
            {"advance_ms": 1000, "wall_ms": now_ms + 20000, "tick": True},
            {"wall_ms": now_ms + 2000, "payload": fresh_payload, "refresh": "manual"},
            {"advance_ms": 1000, "tick": True, "refresh": "poll"},
        ])
        self.assertEqual(frames[0]["resets"], {"absolute": "10s", "relative": "10s"})
        for frame in frames[1:]:
            self.assertEqual(frame["resets"], {"absolute": "0s", "relative": "0s"})

    def test_rendered_missing_or_invalid_timestamps_still_tick_across_refreshes(self) -> None:
        for timestamps in ({}, {"generated_at": "invalid"}):
            with self.subTest(timestamps=timestamps):
                payload = dict(timestamps, workers=[
                    {"id": "missing", "seconds_to_reset": 10},
                    {"id": "invalid", "reset_at": "invalid", "seconds_to_reset": 10},
                    {"id": "unavailable", "seconds_to_reset": "invalid"},
                ])
                frames = _render_dashboard(self.html, payload, [
                    {"advance_ms": 4000, "tick": True},
                    {"refresh": "manual"},
                    {"advance_ms": 7000, "tick": True},
                    {"refresh": "poll"},
                    {"wall_ms": 0, "tick": True, "refresh": "manual"},
                ])
                for worker in ("missing", "invalid"):
                    self.assertEqual(
                        [frame["resets"][worker] for frame in frames],
                        ["10s", "6s", "6s", "0s", "0s", "0s"],
                    )
                self.assertTrue(all(frame["resets"]["unavailable"] == "—" for frame in frames))

    def test_rendered_future_generated_at_never_inflates_countdown(self) -> None:
        payload = {
            "generated_at": "2026-12-27T13:00:00Z",
            "workers": [{"id": "future", "seconds_to_reset": 10}],
        }
        frames = _render_dashboard(self.html, payload, [
            {"advance_ms": 4000, "tick": True, "refresh": "manual"},
            {"advance_ms": 7000, "tick": True, "refresh": "poll"},
        ])
        self.assertEqual([frame["resets"]["future"] for frame in frames], ["10s", "6s", "0s"])

    def test_rendered_manual_refresh_poll_and_sample_fallback(self) -> None:
        payload = {"workers": []}
        frames = _render_dashboard(self.html, payload, [
            {"fail_live": True, "refresh": "manual"},
            {"fail_live": False, "refresh": "poll"},
            {"fail_live": True, "fail_sample": True, "refresh": "manual"},
        ])
        self.assertEqual(frames[0]["requests"], ["./metrics.json"])
        self.assertTrue(frames[0]["bannerHidden"])
        self.assertFalse(frames[1]["bannerHidden"])
        self.assertEqual(frames[1]["banner"], "Demo / Sample Data")
        self.assertEqual(frames[1]["requests"][-2:], ["./metrics.json", "./sample_metrics.json"])
        self.assertTrue(frames[2]["bannerHidden"])
        self.assertEqual(frames[2]["error"], "")
        self.assertEqual(frames[3]["error"], "Could not load live or sample metrics.")
        for frame in frames:
            self.assertEqual(frame["intervals"], [1000, 300000])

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
