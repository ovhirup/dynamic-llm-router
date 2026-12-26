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

## Unit lane pacing (#545)

When several DAG units share a lane, `scheduler.unit_lane_tick` (also exposed as
`job_dispatch.dispatch_unit_lane_tick`) starts at most one unit per caller tick. Policy keys live under
`scheduler.lane`:

| Key | Default | Meaning |
|-----|---------|---------|
| `start_slots` | 1 | Maximum in-flight unit starts |
| `start_interval_seconds` | 0 | Minimum seconds between starts that actually dispatch |

A queued unit whose allowed workers are all excluded (ineligible, restricted, no quota headroom, or zero
capability) is parked with reason `no_eligible_worker`. It is not passed to the launch callback, does not
consume a start slot, and does not advance the start interval. Units that still have at least one eligible
allowed worker start as before.

`run-job` retries on an existing branch start a fresh job id when a prior job record for the same
repository exists, the saved worktree directory is gone, the branch tip is ahead of base, and that prior
record has no recorded review verdict. A second `run-job` while the worktree is still present, or after a
prior run with a recorded verdict, refuses with `already exists`. Worker validation compares HEAD to the
resumed branch tip; aggregate diffs and commits still measure from the original job base.
Dispatch-only failures (`refused`, `handoff_to_orchestrator` with no worker run) release the output-stamp
claim so a later retry is not blocked (#545).
