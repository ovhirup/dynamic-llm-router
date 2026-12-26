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

## Manual-transfer commit attribution (#545)

Manual transfers land commits with the repository owner as the git author. Supported **commit body**
metadata (not the git author name) records which worker wrote the code:

- `Router-Code-Worker: <worker>` — code author on manual-transfer commits.
- `Workers: a, b` — used only when the commit changed non-report paths; the last listed worker is
  treated as the coder. Report-only continuations that touch only `.lane/report.md` (or other
  `.lane/*` notes and `.llm-router-handoff.md`) do not add a code author.

`scheduler.commit_code_workers`, `scheduler.branch_code_authors`, `scheduler.choose_independent_reviewer`,
and `scheduler.independent_review_decision` implement this for reviewer selection. Unknown git author alone
does not block independent review when metadata names the real code author and another eligible
non-author reviewer remains.
