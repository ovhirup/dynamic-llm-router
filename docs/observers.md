# Quota observers

The selector only routes to a worker whose meter has **fresh, valid evidence below its threshold**. An observer
produces that evidence. Every observer is run by `llm_router.observers.observe_isolated`: a child Python
process in its own session with a hard wall-clock timeout (`quota.<worker>.hard_timeout_seconds`). If it
hangs, the whole process group is killed and the reading is `unknown` with reason `hard_timeout`. A quota
refresh never blocks on a meter.

## Contract

```python
def observe(config: dict) -> dict:
    return {
        "status": "ok" | "unknown",
        "reason": None | "short_reason_code",
        "evidence": None | {"windows": {...}, "observed_at": "...", "expires_at": "...", ...},
        "cli_version": None | "1.2.3",
        "version_warning": None | "...",
    }
```

`config` is the merged policy. Register a plugin with `"quota": {"<worker>": {"observer": "my_pkg.mod:observe",
"enabled": true, "freshness_seconds": 900, "usage_threshold_percent": 85}}`. Results are normalised: a missing or
malformed field becomes `unknown`, and `unknown` is never eligible.

## Built-in observers

| Worker | Source | Status | Notes |
|--------|--------|--------|-------|
| `codex` | `codex app-server` JSON-RPC `account/rateLimits/read` | official, on | 5-hour (`primary`) and weekly windows; both must be fresh. |
| `grok-build` | interactive `grok --no-auto-update dashboard` → `/usage` screen, read in a pty | experimental, `enabled: false` | Parses exactly one `Weekly limit (<plan>) <bar> NN% Resets: <Month> <d>, HH:MM` line; the reset must be in the next 8 days. |
| `cursor` | interactive `cursor-agent --mode ask` → `/usage` screen in an empty scratch workspace | experimental, `enabled: false`, `consult: "fallback"` | Parses the Included / Auto / API "% used" rows and the reset date. In ordinary selection, live reads are fallback-only; scheduled refresh is independent (see matrix below). |

### Why screen reading, and its limits

At the time of writing neither the Grok CLI nor the Cursor CLI exposes a usage API, so the experimental observers
open each CLI's own usage screen exactly as you would, type `/usage` and read the text. They send no prompt, call
no model and read no credential file. Each run is bounded by `capture_timeout_seconds` plus the hard timeout.

These parsers are deliberately strict. A vendor UI change, an unexpected update prompt, a different plan label
layout or any doubt produces `status: "unknown"` with a reason code (`cli_missing_or_no_version`,
`capture_failed:<why>`, `parse_failed`, `hard_timeout`, …), never a guessed number. `llm-router status` shows the
reason, and `quota refresh` raises a stale alert after `stale_alert_minutes`. Pin `expected_cli_version` to get a
`version_warning` alert when the CLI changes.

Check the vendor's terms before enabling a screen-reading observer. Replace it with an official API observer
when one exists. The plugin hook is there for exactly that.

### Fixtures

`tests/fixtures/*.bin` are scrubbed raw pty captures used by the parser tests. When a CLI changes its screen,
add a new scrubbed capture and a test, and keep the old one if the old format can still appear.

## Claude Code (experimental, disabled)

`llm_router.observers.claude:observe` opens interactive `claude` on a pty and types `/usage` under a hard
deadline. Both named rows are required: `Current session ... NN% used` (`session`) and
`Current week (all models) ... NN% used` (`weekly`). Exactly one of each, 0–100, is accepted.
The screen layout is **unverified**. If it differs, the observer returns `unknown(parse_failed)`.
Tests use synthetic fixture text and a fake TUI only. Claude is never automatically ranked by init.

## Configured command observer

`llm_router.observers.command:observe` uses bounded `common.run_capture` with the configured timeout,
inside the normal isolated hard deadline. `workers.<name>.quota` registers it automatically.
The regex must match exactly once and contain `(?P<percent>...)`; values must be 0–100.
`percent_is: remaining` converts to used. A named `(?P<reset>...)` must be an ISO timestamp with timezone
in the future; expiry is capped at reset. Evidence uses the normal required_windows/windows shape.
Timeouts, command failure, no match, multiple matches, bad resets or out-of-range values return unknown
with a reason. See [worker examples](workers.md).

## Enablement and defaults matrix

Values come from `src/llm_router/default_policy.json`. For built-in collectors, opt in or out with
`quota.<worker>.enabled` in your own policy. For configured command collectors, set
`workers.<name>.quota.enabled` to false to opt out (or true to opt in). The nested quota block replaces the
top-level `quota.<worker>` entry when configuration is materialised; a top-level `quota.<worker>.enabled` override does not disable
a configured command collector if its nested block omits `enabled`. A disabled collector is
never refreshed or read live, and `llm-router status` shows `no (observer disabled)` for it. Enabling a collector
does not route work to that worker by itself. Routing order comes from `worker_order` (empty in the defaults) or
from your setup profile.

| Collector | Default | Consult | Freshness | Refresh interval | How to enable / notes |
|-----------|---------|---------|-----------|------------------|-----------------------|
| `codex` | `enabled: true` (on) | `consult: always` | 660 s | 300 s | Official app-server read. On by default, so nothing to enable. Both `primary` and `weekly` windows are required. |
| `grok-build` | `enabled: false` (off) | `consult: always` | 1260 s | 900 s | Experimental screen reader. Opt in by setting `quota.grok-build.enabled` to true after checking the vendor terms. |
| `cursor` | `enabled: false` (off) | `consult: fallback` | 3960 s | 3600 s | Experimental screen reader. Opt in the same way. In ordinary selection, live reads are fallback-only unless explicitly requested with `consult_all` or `consult_cursor`. A fresh cached reading is used at any rank. |
| `claude` | `enabled: false` (off) | `consult: always` | 1800 s | 900 s | Experimental and unverified. The policy sets no `consult` key, so the selector's default `always` applies. Claude has no `quota_refresh.interval_seconds` entry, so the refresh default of 900 s applies. While disabled, the selector reports "no supported read path". |
| `workers.<name>.quota` | `enabled: true` (on) | `consult: always` | 1800 s | 900 s | The configured command observer. Adding a `quota` block to a `workers.<name>` entry registers it with these defaults. Opt out with `workers.<name>.quota.enabled` set to false. Every field can be overridden in the nested block. |
| local / unmetered | no observer | not applicable | not applicable | not refreshed | A worker with no `quota` block, such as a local model defined with `base_url` and `model`, must be listed in `unmetered_workers` before it can appear in a routing order. Otherwise config validation fails. `unmetered_workers` is empty by default. Unmetered workers are eligible without any meter reading and are never paced. |
| `developer` | `developer.enabled: false` (off) | not applicable | not applicable | not refreshed | The optional draft endpoint. It is always treated as unmetered. It needs `enabled` set to true and an `endpoint`, and it takes only draft-size tasks of at most `draft_max_chars` (4000) characters. |

Scheduled refresh still reads enabled Cursor when due, even when an earlier worker is available. The
`consult: fallback` setting limits ordinary selection's live reads, not scheduled refresh; normal refresh
cadence, failure backoff and exhausted-until-reset rules still apply.

Every metered collector uses `usage_threshold_percent` 85 by default. While a run is active, a reading older than
`max_age_seconds` (1800 by default) is treated as stale, whatever its freshness window. Unknown, stale or
disabled meters are never eligible.

## Quota refresh is not burn-down history

`llm-router quota refresh` and its scheduler (see [scheduling](scheduling.md)) only update each meter's latest
cached reading so the selector can route. They do not append to the burn-down time series. Quota refresh is therefore
not a history cadence.

`burn_down.record_snapshot` appends to private `state/usage_snapshots.jsonl` (mode `0600`). The dashboard collector
[`scripts/collect_publish.py`](../scripts/collect_publish.py) calls it at the start of each local metrics run: it
saves the latest cached observation per metered worker and window, skips rows already on disk with the same worker,
window, `collected_at`, percent used, and reset time, and never backfills or invents reset times. Raw history stays
in the state folder and is not published. See [dashboard](dashboard.md#collect-raw-metrics-locally). `llm-router usage`
(alias `burn-down`) reads the same file. Without at least one earlier snapshot for a worker, burn rate and projected
days stay unknown, even with a fresh meter. Related follow-ups remain in [burn-down gaps](burn-down-gaps-128.md) (#128).
