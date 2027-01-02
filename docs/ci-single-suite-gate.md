# GitHub CI as the single full-suite gate (#553)

Related: #553. The PR/nightly matrix split is #542 ([check names](check.md#pr-and-nightly-ci-split)).

## Dispatch and publication

For the DLR checkout, the pinned base workflow's `llm_router.ci_suite_evidence` step identifies
GitHub ownership of the full suite. A configured `ci_full_suite_workflow` also selects this flow.
This does not depend on the operator having updated the runner settings first. Other repositories
without this workflow retain their existing local test/review behavior.

1. `run-job` picks the local test command in this order: an explicit focused `--test-cmd`; the test
   modules named in the task's allowed paths (existing in the pinned base, or an exact new
   `tests/test_<name>.py`); the repo's `focused_test_cmd`. All modules run in one unittest process, so
   one summary covers every skip. The legacy `test_cmd` is ignored, and a full-suite `--test-cmd` is
   replaced even when a wrapper script receives it as one quoted argument. With no focused command the
   job stops before spending a worker run; `allow_no_tests` cannot bypass it. Implementation jobs,
   review jobs and `units` waves use the same selection. `batch` is the exception: its combined staging
   branch never reaches GitHub, so it still runs its own suite locally. Do not use `batch` for DLR PRs.
2. Workers and the router run those relevant tests. Existing scope, leak and security gates remain
   in place. `run-job` commits locally and records stronger review as pending for the exact commit.
   It returns and releases the worker slot and job lock; it never polls CI or runs that model review.
   Verdict-only review artifacts retain their existing exemption from recursive model review.
3. Generate the evidence bundle with `llm-router review JOB`, then obtain the existing exact-head
   human push approval and use `llm-router push JOB` to open the draft PR. Pending stronger review
   does not prevent push approval on this path. No local full suite is required.
4. Run `llm-router review JOB` again right after push. It dispatches the stronger non-author model
   review from a separate local checkout of the exact pushed commit, even if the job worktree was
   pruned. It does not wait for GitHub CI and locks only this job's record, so other jobs keep running.
   A recorded verdict is kept for that head, not re-rolled. Reviewer patches stay in that checkout.
   A Grok Bot handoff is recorded with
   `llm-router jobs --job JOB --verdict approve --reviewer grok-bot --notes '...'`.
   Every producer, including earlier handoff workers, is excluded from approving its own output.
5. Obtain an independent GitHub PR approval on the exact head as well as the separate human merge
   approval. A missing identity, author approval, stale commit or dismissed approval does not count.
   Required stronger-model approvals are checked again at merge, against every producing worker.
6. `llm-router ci JOB` reads CI independently of the worker. `llm-router merge JOB` requires the
   tested/pushed/approved head, an open PR, all required checks green, `MERGEABLE`, and the suite
   evidence below. `gh pr merge --match-head-commit` remains the final exact-head guard, with no
   admin or automatic-merge bypass. Unknown mergeability blocks; retry after GitHub computes it.

## Required GitHub suite evidence

The existing `test` matrix in `.github/workflows/ci.yml` still runs the complete discovery command:

```sh
cd tests
python -m unittest discover -t . -s . -v
```

Its checkout explicitly selects `${{ github.event.pull_request.head.sha || github.sha }}`. The
count step receives both that expected head and the actual `git rev-parse HEAD`. A mismatch fails
and evidence names the actual checkout, so testing a synthetic merge commit cannot certify a PR head.
The log and job summary contain:

```text
DLR-SUITE head=<actual-full-sha> tests=<n> skipped=<n> failures=<n> errors=<n> result=<ok|failed>
```

Success requires more than zero tests, zero skips/failures/errors and an undecorated plain `OK`.
`OK (expected failures=1)`, `OK (skipped=0)` and unknown decorations all fail.

`ci_full_suite_workflow` is mandatory at merge. For DLR use `CI`, and keep at least one actual full
suite matrix check, for example `test (ubuntu-latest, 3.11)`, in `required_checks` and repository branch
protection. It must be a check that runs on pull requests; one that runs only nightly never reports
on a PR and blocks every merge. Preserve all other required checks. The gate reads the newest run for the exact head,
then reads a successful **required job's own log** with `gh run view --job ... --log`. An optional job's
count cannot satisfy it. The whole workflow must have completed successfully too.

Missing configuration, missing required jobs/counts, zero tests, skipped tests/jobs, failure,
cancellation, incomplete runs/logs, stale heads and unavailable GitHub responses block merging.
The gate stores `full_suite.status`, `head`, `run`, `job` and `evidence` in the existing gate record.
Deleting the workflow setting never disables enforcement.

## Active runner rollout (operator only)

Nothing here is applied by this change. Do it after the reviewed fix is in `main`, with the owner's
approval. The active runner is a lane directory with a scheduler (`scheduler.py`), a launcher
(`router-run-job.py`) that imports the router from a source path, and a `STOP` file that pauses new
starts. Installing a package does not change what that launcher imports; its source path does.

Set these first. `BACKUP` and `CANDIDATE` are new directories outside every job worktree and clone.
`REPO_SETTINGS` is the active `repos.json`; `ROUTER_STATE` is the state root (`llm-router paths`).

```sh
LANE=...  RUNNER_PY=...  LIVE_CHECKOUT=...  REPO_SETTINGS=...  ROUTER_STATE=...
BACKUP=...  CANDIDATE=...  MERGED_FIX_SHA=...
```

1. **Pause and drain.** Create `"$LANE/STOP"` if it is absent, and record whether it was there before.
   Wait until the scheduler has exited and no `run-job` is running. Do not kill a running job.
2. **Back up** before any edit. Copy, never clean, reset, prune, or drop stashes:

   ```sh
   mkdir -m 700 "$BACKUP"
   cp -p "$LANE/scheduler.py" "$LANE/router-run-job.py" "$LANE/units.json" "$LANE/state.json" "$BACKUP/"
   cp -p "$REPO_SETTINGS" "$BACKUP/repos.json"
   cp -a "$ROUTER_STATE" "$BACKUP/state"
   ```

   By default the state root holds the job worktrees, so their uncommitted work is copied too. This rollout never touches the lane
   clones, job worktrees or the live checkout.
3. **Stage the merged code** in its own directory. The current runner source stays in place for rollback:

   ```sh
   git clone --no-hardlinks --no-checkout -- "$LIVE_CHECKOUT" "$CANDIDATE"
   git -C "$CANDIDATE" remote set-url origin "$(git -C "$LIVE_CHECKOUT" remote get-url origin)"
   git -C "$CANDIDATE" fetch origin main
   git -C "$CANDIDATE" merge-base --is-ancestor "$MERGED_FIX_SHA" FETCH_HEAD
   git -C "$CANDIDATE" checkout --detach "$MERGED_FIX_SHA"
   ```

   Stop if any command fails.
4. **Edit the two lane scripts.** Each edit must match exactly the stated number of times, or nothing is written:

   ```sh
   "$RUNNER_PY" - "$LANE" "$CANDIDATE/src" <<'EOF'
   import re, sys
   from pathlib import Path
   lane, source = Path(sys.argv[1]), sys.argv[2]
   launcher, scheduler = lane / 'router-run-job.py', lane / 'scheduler.py'
   text = {path: path.read_text() for path in (launcher, scheduler)}

   def edit(path, pattern, new, count=1):
       text[path], found = re.subn(pattern, lambda match: new, text[path])
       if found != count:
           sys.exit(f'{path.name}: expected {count} of {pattern!r}, found {found}; nothing written')

   # Import the merged router; give review-only jobs a small relevant command.
   edit(launcher, r"sys\.path\.insert\(0, '[^']*'\)", f'sys.path.insert(0, {source!r})')
   edit(launcher, r"    settings\.setdefault\('test_cmd', LANE_TEST_CMD\)\n",
        "    settings.setdefault('focused_test_cmd',\n"
        "                        f'PYTHONPATH=src:tests {sys.executable} -m unittest -v test_agent_map')\n")
   # Start the non-author review while CI runs. A failed CI run still holds it.
   edit(scheduler, r"return u\.get\('ci'\) == 'green'", "return u.get('ci') in ('green', 'pending')")
   # Local results are focused tests. The prefix also stops the "full suite passed" evidence notes.
   edit(scheduler, r"tests_line = f\"\{res\.get\('tests_status'\)\}:", "tests_line = f\"focused {res.get('tests_status')}:", 2)
   edit(scheduler, r"Tests \(lane full suite\)", "Tests (local, focused; the full suite runs in GitHub CI)")
   for path, body in text.items():
       compile(body, path.name, 'exec')
   for path, body in text.items():
       path.write_text(body)
   EOF
   diff "$BACKUP/scheduler.py" "$LANE/scheduler.py"; diff "$BACKUP/router-run-job.py" "$LANE/router-run-job.py"
   LANE_WHERE=1 "$RUNNER_PY" "$LANE/router-run-job.py"   # must print a path inside $CANDIDATE
   ```

   The scheduler may keep passing its old `--test-cmd`; the router replaces it. Keep `PEERS` empty: the
   stacked-rebase path still runs a local full suite. Do not activate older staged `*.ci-gate-ready`
   scripts. They turn local tests off instead of focusing them.
5. **Settings.** In the DLR entry of `REPO_SETTINGS`, set `"ci_full_suite_workflow": "CI"`, keep the
   existing `required_checks`, and add `"test (ubuntu-latest, 3.11)"`, `"dlr-check"` and `"leak-scan"` if
   absent. Require the same checks in branch protection. Remove any check that no longer runs on PRs.
6. **Verify** from `CANDIDATE`, then ask the owner before resuming:

   ```sh
   cd "$CANDIDATE"
   PYTHONPATH=src:tests "$RUNNER_PY" -m unittest -v test_ci_suite_evidence_553 test_ci_split_542 \
     test_pr_gate test_merge_queue test_job_dispatch test_agent_map
   ```

   Require plain `OK` with zero skips. On owner approval, restore the admission state from step 1 and
   start the scheduler the usual way. Watch one normal unit: its job must end before CI does, and its
   review must start while CI is pending.

## Rollback without losing preserved work

Pause and drain as in step 1. Then restore only the scripts and settings:

```sh
mkdir "$BACKUP/after-rollout"
cp -p "$LANE/scheduler.py" "$LANE/router-run-job.py" "$REPO_SETTINGS" "$BACKUP/after-rollout/"
cp -p "$BACKUP/scheduler.py" "$BACKUP/router-run-job.py" "$LANE/"
cp -p "$BACKUP/repos.json" "$REPO_SETTINGS"
LANE_WHERE=1 "$RUNNER_PY" "$LANE/router-run-job.py"   # must print the previous runner source
```

Do not restore `units.json`, `state.json` or `ROUTER_STATE` over newer records; those copies are for
reference. Keep `CANDIDATE` and all worktrees. Removing `ci_full_suite_workflow` while the new code is
active blocks merges; it is not a rollback.

## Merge readiness for PRs the scheduler opened

`llm-router merge` handles only `router/*` job branches. For a PR the lane scheduler opened, the owner
checks the same conditions by hand on one head SHA:

```sh
gh pr view PR --json headRefOid,mergeable,author,reviews
gh pr checks PR --required
gh run list --commit HEAD_SHA --workflow CI --json databaseId,headSha,status,conclusion
gh run view RUN --json jobs
gh run view RUN --job REQUIRED_JOB --log | grep DLR-SUITE
```

Merge with `gh pr merge PR --match-head-commit HEAD_SHA` only when a non-author `APPROVED` review names
that commit, `mergeable` is `MERGEABLE`, every required check passed, and the line says that head,
more than zero tests, `skipped=0` and `result=ok`. The scheduler's review comment is not a GitHub
approval, and GitHub does not let a PR's author approve it, so the approval needs a second account.

## Job start to merge time

The existing job `started_at` and gate `merged.at` produce
`gate['merged']['lead_time_seconds']` at successful merge. Missing/invalid timestamps yield `null`;
no synthetic timings are invented. Compare that field across existing jobs to assess the rollout.
For a PR the lane scheduler opened, use the same `started_at` from the job named on the PR's
`Router-Job` line and the PR's `mergedAt`.
No extra benchmark, scheduler, lock or parallel test infrastructure is introduced.
