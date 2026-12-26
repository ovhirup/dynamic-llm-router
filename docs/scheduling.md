# Scheduling the quota refresh

`llm-router quota refresh --once` does one serial pass. It refreshes only the meters that are due
(`quota_refresh.interval_seconds`), backs off on failure, skips a pool at 100% until its reset, and raises
alerts. It holds a lock, so overlapping runs are harmless. Run it every `quota_refresh.agent_period_seconds`
(default 5 min). Without a scheduler the router still works: `select`/`run-task` read a stale meter live once.

Only enabled collectors are refreshed. See the per-collector defaults in
[observers](observers.md#enablement-and-defaults-matrix).

## Quota refresh is not burn-down history

This schedule keeps routing meters fresh. It does not collect history. Each pass replaces a meter's cached
reading and appends nothing to the burn-down series. There is currently **no automatic burn-down snapshot** at
any cadence. `burn_down.record_snapshot` exists, but it has no production caller, so `llm-router usage` reports
an unknown burn rate until history recording is wired in. That is a follow-up in
[burn-down gaps](burn-down-gaps-128.md) (#128). Do not shorten `quota_refresh.interval_seconds` expecting a finer
burn-down. It only makes more meter reads.

## macOS (LaunchAgent)

```bash
llm-router install-agent          # dry run: prints the plist and the launchctl commands
llm-router install-agent --yes    # writes ~/Library/LaunchAgents/dev.llm-router.quota.plist and bootstraps it
llm-router uninstall-agent --yes
```

The label is `launch_agent.label` (default `dev.llm-router.quota`). The plist records the resolved `llm-router`
path, a PATH that finds the worker CLIs, and any `LLM_ROUTER_*` / `XDG_*` variables set at install time.
`install-agent` refuses to overwrite an existing plist. Long jobs use `caffeinate -i` on macOS
(`run_job.caffeinate`).

## Linux (systemd user timer)

```bash
mkdir -p ~/.config/systemd/user
cp contrib/systemd/llm-router-quota.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now llm-router-quota.timer
journalctl --user -u llm-router-quota.service -n 20
```

Edit `ExecStart` and `PATH` in the service if `llm-router` or the worker CLIs live elsewhere. For timers to
run while you are logged out: `loginctl enable-linger $USER`.

## cron (any Unix)

```cron
*/5 * * * * PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin llm-router quota refresh --once >/dev/null 2>&1
```

## Checking

```bash
llm-router status     # meters, age, resets, eligibility, open alerts
llm-router alerts     # list; `llm-router alerts ack --id <id>` to acknowledge
```

## Runner handoff events (#543)

`handoff_events.notify_job_result(result, policy=policy, job_id=job_id, unit_id=unit_id)` is the
best-effort terminal-result hook. It appends a JSON line immediately for blocked, failed, refused,
or missing results, including an exit without result JSON (such as return code 3). Each line has
`schema`, `event`, UTC `ts`, `source`, `job_id`, `unit_id`, `exit_code`, `status`, `reason`, and
`retry_allowed`. Unknown exit codes are JSON null. Exit codes and failure reasons also come from
the last worker attempt when the wrapper has no top-level exit code. Reasons pass through
`security.redact`, absolute local paths are replaced, and whitespace and length are bounded.

The default file is `<state>/logs/handoff-events.jsonl`; `run_job.handoff_events_file` or the
hook's explicit `path` overrides it. Writes use append mode with one write per JSON line and
owner-only permissions for new files. External coordinators can follow it using `tail -F` or
filesystem notifications instead of polling job summaries. `tail_events(path, offset)` is also
available for resuming at a byte offset; it leaves an unfinished final line for the next read.
Repeated hook calls append repeated observations, so consumers should deduplicate using job,
unit and lifecycle event identifiers when replaying results.

`wave_runner` emits before tracing and merge-queue work. `overnight_runner` emits before GitHub
run-log publication, including when there is no GitHub transport, using the same default file;
its `events_path` argument can override the destination. PID-only launches remain pending.
Asynchronous completion still requires the coordinator to call `record_job_result` with the
saved final result; observing a PID alone does not detect a later child exit.

`emit_completion(path, kind, job_id=..., unit_id=..., pr_number=..., head_sha=..., url=...)`
is the completion hook for `pr_opened`, `ci_green`, and `pr_merged`. Call it immediately after
the corresponding lifecycle operation succeeds, using the same event path. These are explicit
notifications, with no GitHub polling or publication in the event module. Unsupported kinds
raise `ValueError`; file and serialization failures return None and never change a job result.

Integration boundary: #545 must call `notify_job_result` from the final job-dispatch path and
from its subprocess-exit/no-result path, supplying the real job id, unit id and exit code even
when no saved result exists. PR/CI lifecycle owners must invoke `emit_completion` at their
success boundaries; the reserved dispatch and PR/CI modules are not modified by this unit.
`retry_allowed(result)` is false for safety, permission and leak-check refusals (including
`blocked_by_leak_check`), blocks and successes. Coordinators must honor this before scheduling
any retry; these runners do not retry a refused unit.

## Runner health helpers (#543)

`runner_health.find_orphan_commits(checkout, threshold_minutes=30)` inspects local branches and
cached remote refs without fetching. It reports feature branches with commits absent from the
selected remote, including the oldest unpushed SHA, count and age. Main, master, and local
`preserve/*` snapshot branches are excluded. When the selected remote has no cached refs yet,
nothing is reported as orphaned.
Use `orphan_report_text(report)` for an actionable summary. Publishing is off by default;
`auto_publish=True` additionally requires an explicit `publish(branch)` callback. The helper
itself never pushes or opens a PR.

`preflight_workers({worker: version_argv}, min_versions={worker: minimum})` runs each CLI version
probe with a two-second timeout. Missing, hung, failing, unparseable, or below-minimum CLIs are
unhealthy with a redacted repair reason. `wave_runner.run_batch` checks assigned real workers
before worktree creation, caches each worker's result for the batch, and checks newly assigned
workers after allocation refresh. It resolves binary placeholders using the existing policy;
`run_job.worker_cli_min_versions` supplies optional minimum versions. Unhealthy workers are
reported as `blocked_cli_health` without starting a task or consuming retries. Custom unit
runners bypass real CLI probes; pass `cli_run` to exercise this boundary with a fake transport.

`idle_refresh(checkout, running_jobs=0, enabled=True)` is an explicit opt-in operation for a
dedicated runner checkout. The default is disabled. The scheduler must hold its dispatch lock
while counting active jobs and calling this function, and must resume dispatch only after it
returns. The function refuses any count other than integer zero, tracked dirt, divergence,
incoming settings/profile/secret/trigger changes, or collisions with untracked and ignored
files. It fetches `origin/main` by default, saves the old HEAD under
`refs/llm-router/backup/<timestamp>`, and performs a fast-forward with git hooks disabled.

After refresh, a separate isolated Python process compiles tracked source in memory and imports
top-level source packages. It does not traverse local settings or write bytecode. A failed or
raised smoke check automatically resets with `--keep` to the saved commit; the result explicitly
distinguishes `rolled_back` from `rollback_failed`. Local settings, profiles, secrets and trigger
files are never rewritten or cleaned. The helper does not install packages, change routing
settings, publish changes, or restart running jobs. Tests use temporary repositories and
synthetic remote refs, with fetch mocked and no network access.
