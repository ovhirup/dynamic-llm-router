# Setup wizard, overrides and orchestrator switching (#210)

## Automatic meter freshness (Related: #324, #20)

`llm-router status` shows each configured worker's reading age and attempts one refresh of each
stale or missing enabled meter before display, using the current state directory. Each real observer
runs in isolation with its configured hard timeout; refreshes run serially, without retries. A busy
refresh lock or failed observer leaves the cached reading visible with a reason. Fresh caches are
reused, and exhausted pools remain held until reset. Internal meter summaries remain cache-only.

Selection refreshes a stale or expired meter before use (subject to fallback-only consultation and
`--cached-only`). Evidence at or beyond its expiry is ineligible. Each worker also has
`quota.<worker>.max_age_seconds`, default 1800 (30 minutes) while a run is active. A reading older
than that cap is stale in `is_fresh`, status, and selection even when `expires_at` is still inside
`freshness_seconds`, so a long freshness window cannot hide it. Selection never uses that reading.

Every saved observation writes `read_at` on the observation and on each window. `llm-router status`
and the select result's `explain` text show that read_at age. When the age exceeds the cap they also
include the stale reason (exceeds `max_age_seconds`).

While a run is active, `refresh_during_run` repeats a bounded refresh cycle. The period is the
shorter of the worker's refresh interval and its max age, and a failure waits out its backoff
(`next_due_at`) instead of being forced. `run-job` runs it on a background thread for the life of
the job body when the router picks workers from its meters (no forced `--worker`); it stops as soon
as the body ends, and a refresher failure is a job warning, never a job failure. The result is in
the job summary's `meter_refresh`. Batch overnight runs and eval harness live cases pass
`meter_refresh=False` so they never start a live refresher. When the body ends, `run-job` waits for
an in-flight refresh cycle for at most the longest per-worker observer hard timeout plus a
10-second grace (`quota_service.during_run_join_timeout`). With no metered worker, the hard-timeout
term is 50 seconds, the observer fallback when that setting is absent. A refresher that is still
running after the bound is left on its daemon thread, already told to stop, and the job returns with
`meter_refresh.status` set to `timeout` and a warning naming the bound. The background quota refresher
keeps its own per-worker intervals. The stale-alert age is the minimum of
`quota_refresh.stale_alert_minutes`, the worker's
`max_age_seconds`, and its `freshness_seconds`. Cursor's default 3960-second window therefore still
warns once a reading passes the 30-minute cap.

Cursor's opt-in reader uses the `cursor-agent /usage` display. Once enabled, selection, status and
the background refresher can refresh it automatically. An `expected_cli_version` mismatch is a
visible warning in status and selection explanations; a successfully parsed reading remains usable.
Refresh failures log their cause (for example `parse_failed` or an auth failure), and
background/status refresh retains the latest failure reason for status.

When a meter's CLI is not installed, status, `select --explain` and `ALERTS.md` show the plain reason
`not installed (command 'cursor-agent' not found)`, never an exception name. That worker raises no
"meter unknown or stale" alert (any earlier one is acknowledged); `llm-router doctor` reports the
missing binary once instead.

Claude has no supported meter today. Its experimental `/usage` reader is disabled and has no verified
supported fixture. Status and `select --explain` report **no supported read path** for that disabled
reader. It stays disabled; no Claude collector is enabled or added here. To route to Claude anyway,
list it in `unmetered_workers` (it then runs unpaced). Meter readers use CLI displays, never credentials,
`config.json`, `.env`, or tokens. A missing or failed meter remains ineligible for selection.

`llm-router setup` lets you choose which tools DLR may use as **workers** and which may act as
**orchestrator**. There is no built-in default order: without a setup profile, `worker_order` is empty
until you set it. With a setup profile, the budget-aware allocation from [#208](allocation-policy.md)
orders your chosen candidates from their live budgets; your choices only say which tools are
candidates, plus any pins you explicitly add.

## Install route and the `llm-router` name clash (Related: #361)

DLR is not yet on PyPI; install from the repository URL: a clone with `python -m pip install -e .`,
or `pipx install git+https://github.com/ovhirup/dynamic-llm-router`.
A different project named `llm-router` exists on PyPI. Both projects install the Python
package `llm_router`. Keep them in **separate virtual environments**, or install DLR with
**pipx** for an isolated CLI. In DLR's own environment, `dlr` and `llm-router` run the same CLI.

## Run the wizard

Grok Bot (`grok-bot`) is an optional human-operated Grok chat assistant for orchestration and manual
review, not a CLI or a required account. Answer no to its worker and orchestrator prompts if you do
not use it; disabled tools are removed from every role list. For another configured worker as reviewer
or human-only review, see [Reviewing without Claude](../README.md#reviewing-without-claude).
Automatic review tries Claude; a judge role pin does not replace that dispatch. Without a runnable
reviewer, a successful `run-job` returns a committed job with review pending instead of waiting.

```sh
llm-router setup              # interactive; writes <config dir>/setup.json (backed up first)
llm-router setup --dry-run    # detect and smoke-test, but write nothing
llm-router setup --output ~/dlr/setup.json
```

The wizard only runs in a terminal and only writes when you run it. For each tool it:

1. **Detects** it: `claude`, `codex`, `grok` (Grok Build), `cursor-agent` (Cursor), `ollama` + `aider`
   (local), and asks whether Grok Bot is reachable in chat. Finding a binary is *not* treated as signed in.
2. Shows the **rationale and recommended default** next to it, for example:

   ```
   grok-bot: Recommended orchestrator for chat, phone and approvals convenience; last-resort worker only
             because of its small shared weekly budget.
   grok-bot: recommended orchestrator yes, worker last resort (you can override either).
   codex: recommended worker yes, orchestrator no (you can override either).
   ```

3. Asks separately whether to enable it as a **worker** and/or as an **orchestrator**.
4. For each enabled tool, asks consent and runs a **tiny smoke test**: a fixed "reply exactly
   `DLR_SETUP_OK`" prompt in a throwaway git repo, bounded to 30 seconds. Grok Bot is checked by pasting
   its chat reply. The smoke only sets verification status: a tool you enabled stays enabled whether
   its smoke passes (`passed`), fails (`failed`) or is declined or skipped (`unverified`). Live quota
   and auth checks still gate every dispatch.
5. Asks for per-tool **reserve** percentages (default 15%; the 85% hard pacing gate never changes), the
   **preferred orchestrator**, the **switch policy**, and optional default/per-role **pins**, each with a
   required reason.

`cli` (the local terminal) can also be enabled as an orchestrator; it is never a worker.

## What gets written

Only the setup profile (default `<config dir>/setup.json`, mode 0600). If one exists, a private
timestamped backup (`setup.json.backup-<UTC stamp>-<id>.json`) is written first, then the new file
replaces it atomically. The wizard refuses `config.json`, `repos.json`, `.env*`, secrets/token/credential
names, anything under `~/.codex`, and symlinked destinations.

When `setup.json` exists and neither `--config` nor `$LLM_ROUTER_CONFIG` is set, DLR loads
`defaults <- config.json <- setup.json`: your existing `config.json` (binaries, timezone, custom
settings) still applies, and is never modified; the setup profile decides worker candidates,
explicit routing overrides, reserves and orchestrator preferences. Three things from `config.json` always win: tools in
`never` are dropped from every list, a meter you set to `"enabled": false` stays off, and your
`unmetered_workers` are kept alongside the setup ones. With an explicit `--config`/`$LLM_ROUTER_CONFIG`, that
file is used alone, as before. Without a setup profile nothing changes.

## Automatic order, explicit overrides

New setup profiles use version 2. They save worker permissions and explicit pins, but leave
`role_order` and `class_order` empty unless a caller explicitly supplies overrides. An omitted
list inherits current routing defaults (or the user's existing config override), filtered by setup's
enabled workers. A saved role list is an explicit override, including an empty list: it does not
gain workers or a Grok Bot fallback when defaults change. Pressing Enter at a reserve prompt
also inherits the current default; entering a number saves that explicit reserve.

Version 1 profiles remain supported. Their saved role/class lists have **unknown origin**: DLR
cannot tell a copied setup snapshot from an intentional exclusion. They continue to apply and
are never automatically rewritten or dropped, even when they match today's defaults.

Inspect a specifically chosen profile and preview a selective migration:

```sh
python -m llm_router.setup_health health --profile /path/to/setup.json
python -m llm_router.setup_health migrate --profile /path/to/setup.json --inherit-role judge
# After checking the preview, explicitly approve replacing only that saved list:
python -m llm_router.setup_health migrate --profile /path/to/setup.json --inherit-role judge --apply
```

Migration is dry-run by default. Repeat `--inherit-role` or `--inherit-class` to select further
lists; no list is guessed or removed automatically. Applying removes only the selected saved
lists and first writes a private exact-byte backup using the same guarded atomic writer as setup.
Unselected lists, worker permissions, pins, reserves and orchestrator preferences remain intact.
Remaining version 1 entries keep their unknown-origin label. No other config file is read or changed.
An empty class list still uses the existing class-router fallback; migration removes a saved class
list so it inherits the caller's current class defaults.

Runner/refresh integrations can call `setup_health.routing_health(policy, saved_profile=fragment,
eligible=eligible_workers, meters=meters, exclude=excluded_workers, author_worker=producer)`
with their already merged policy and current observations. It reports every role's saved/default
differences, provenance, pin, effective configured workers, and eligible workers. Configuration
capability and current availability are separate: a saved judge list excluding Cursor never reports
Cursor as enabled for reviews. The module command shows only the named profile plus packaged
defaults; it does not discover or merge other personal settings or probe live meters.

`roles.select_for_role(..., exclude=excluded_workers, author_worker=producer)` returns
`status: blocked`, `reason: no_eligible_worker` and `explain` immediately if the pool is empty.
Its diagnostics include saved lists/pins, exclusions, the producer, bans, enabled workers and
per-worker rejection reasons. A review author cannot be selected for judge/advisor work, even
through a saved pin or Grok Bot fallback. Queue and refresh callers must consume these callable
reports; their integration is separate from this setup change.

Dispatch keeps the #208 automatic order. Only enabled workers are candidates; disabled tools (including
an auto-appended Grok Bot fallback) are filtered from every worker, class and role list.

Overrides, all logged with their reason to `<state dir>/logs/setup-decisions.jsonl`:

| Override | How | Logged source |
|----------|-----|---------------|
| Per job | `run-task` / `run-job` / `bot-dispatch --worker codex --override-reason "needs sandbox"` | `explicit_flag` |
| Per role | wizard role pin, e.g. coder -> claude | `role_pin` |
| Default | wizard default worker pin | `default_pin` |
| Orchestrator per job | `run-job` / `units run --orchestrator cli --override-reason "..."` | `explicit_flag` (event `orchestrator_override`) |

A pinned or explicit worker still passes every hard gate (bans, quota, reserve, pacing). A worker that
is disabled in setup is refused before any work starts. A pin to Grok Bot is a manual handoff, not a CLI
launch, so automatic allocation still runs. Grok Bot always sorts last among enabled workers; to use it
earlier, pin it for a role.

`units run` honours the same pins. Units are allocated as `coder` work, so the coder pin (else the default
pin) is applied to every automatically allocated unit, both when the batch is planned and when each unit
is re-planned before it runs. A pinned worker that fails a gate leaves its unit deferred with
`pinned worker X not eligible: <reason>`; it never falls back to another worker. An explicit assignment
(`--assign-file` or an inline `assign`) wins over the pin. The pin is logged once per batch, after the
units and assignment checks pass. A coder orchestrator pin applies to the batch's orchestrator.

A per-job `--orchestrator` applies to that job only: it is logged, but does not change the saved current
orchestrator (use `orchestrator switch` for that). `cli` and `aider-ollama` as orchestrators need a setup
profile.

## Orchestrator switching

Whichever app calls DLR (Claude, Codex, Cursor, Grok Build, Grok Bot, or `cli`) is detected as the
**caller**. What happens next depends on the saved switch policy:

| Policy | Behaviour |
|--------|-----------|
| `always_ask` (default) | Propose the caller and ask: `yes` / `keep current` / `use recommended`. |
| `always_accept_caller` | Switch to the caller if it is an enabled orchestrator. |
| `always_use` + target | Always use that orchestrator. |

Before asking, DLR prints the current and proposed orchestrator and a **recommendation** built from the
live #208 usage snapshot: remaining percentage per window, reset times and banked resets (shown as
"not live capacity"). The question is written to stderr (stdout stays JSON) and only asked when both stdin and stderr are a
terminal; otherwise, or if you press Ctrl-D/Ctrl-C, the current orchestrator is kept and the proposal is
recorded as pending. Every decision, switched or not, is
appended to the decision log with its reason, and the job summary keeps an `orchestrator_decision`.
For `run-job` and `units run` the question is asked up front, but the decision is logged only after the
repo, task, branch and units checks pass, so a refused job never records a switch.

Change it any time:

```sh
llm-router orchestrator status                                   # current, caller, recommendation
llm-router orchestrator switch codex --reason "grok weekly low"  # asks to confirm; --yes to skip
llm-router orchestrator prefer --mode always_accept_caller        # saved to setup.json (backed up)
llm-router orchestrator prefer --mode always_use --target cli
llm-router orchestrator prefer --mode always_ask --preferred claude
```

`prefer` needs an existing setup profile (run `llm-router setup` first) and rewrites only that file.

## Dry-run explain

```sh
llm-router plan --explain
llm-router plan --explain --worker codex --override-reason "bulk refactor"
llm-router plan --snapshot usage-snapshot.json --explain     # fully offline replay
```

`plan --explain` adds to the normal order and exclusions: the preferred orchestrator and its rationale,
tools disabled per capability, reserve floors, every captured window's remaining percentage and reset,
banked resets, any pin with its reason, and the orchestrator preview (current, proposed,
recommendation). It runs no worker and writes no decision log.
