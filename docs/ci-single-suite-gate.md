# GitHub CI as the single full-suite gate (#553)

Related: #553. The PR/nightly split is deferred to #542.

## Dispatch and publication

For the DLR checkout, the pinned base workflow's `llm_router.ci_suite_evidence` step identifies
GitHub ownership of the full suite. A configured `ci_full_suite_workflow` also selects this flow.
This does not depend on the operator having updated the runner settings first. Other repositories
without this workflow retain their existing local test/review behavior.

1. `run-job` uses an explicit focused `--test-cmd`, a repo `focused_test_cmd`, or named test modules
   from the task's allowed paths in the pinned base. It ignores the legacy repo `test_cmd` on this
   path and replaces unscoped Python discovery with scoped tests. A task with no focused command or
   identifiable scoped tests stops before spending a worker run; `allow_no_tests` cannot bypass it.
   Include existing relevant test modules in scope, or provide a focused command when adding new
   modules or writing a review artifact. Implementation and review jobs use the same selection.
2. Workers and the router run those relevant tests. Existing scope, leak and security gates remain
   in place. `run-job` commits locally and records stronger review as pending for the exact commit.
   It returns and releases the worker slot and job lock; it never polls CI or runs that model review.
   Verdict-only review artifacts retain their existing exemption from recursive model review.
3. Generate the evidence bundle with `llm-router review JOB`, then obtain the existing exact-head
   human push approval and use `llm-router push JOB` to open the draft PR. Pending stronger review
   does not prevent push approval on this path. No local full suite is required.
4. Run `llm-router review JOB` again after push. It dispatches the stronger non-author model review
   from a separate local checkout of the exact pushed commit, even if the original job worktree was
   pruned. It does not poll or wait for GitHub CI. Reviewer patches and handoff packets stay in that
   review checkout for inspection. A Grok Bot handoff is recorded with the existing
   `llm-router jobs --job JOB --verdict approve --reviewer grok-bot --notes '...'` command.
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
suite matrix check, for example `test (ubuntu-latest, 3.12)`, in `required_checks` and repository branch
protection. Preserve all other required checks. The gate reads the newest run for the exact head,
then reads a successful **required job's own log** with `gh run view --job ... --log`. An optional job's
count cannot satisfy it. The whole workflow must have completed successfully too.

Missing configuration, missing required jobs/counts, zero tests, skipped tests/jobs, failure,
cancellation, incomplete runs/logs, stale heads and unavailable GitHub responses block merging.
The gate stores `full_suite.status`, `head`, `run`, `job` and `evidence` in the existing gate record.
Deleting the workflow setting never disables enforcement.

## Active runner rollout (operator only)

None of these steps is applied by this change. Do them after the reviewed fix has merged to `main`.
Do not alter the live scheduler or suite-lock script. Use the active runner's existing pause control;
this repository does not define a portable scheduler pause command.

1. Pause **new admissions** using that control; let existing workers finish. Record the scheduler's
   prior running/paused state. Run `llm-router jobs --limit 100` and inspect the existing running-job
   records; do not proceed until no worker remains active. Record `llm-router paths` privately to
   identify the active installation, state root and repo settings location. Do not paste config or
   credentials into task reports.
2. Set operator variables to the actual paths and merged commit. `RUNNER_CHECKOUT` is the active
   code checkout; `RUNNER_ENV` is its dedicated Python environment; `REPO_SETTINGS` is the settings
   file; `ROUTER_STATE` includes the existing job, gate, approval, trace and handoff records.
   `BACKUP` and `CANDIDATE` must be new sibling directories outside preserved job worktrees.
   Inventory and back up **before** changing installation or settings:

   ```sh
   cd "$RUNNER_CHECKOUT"
   git status --short
   git stash list
   git log --branches --not --remotes --oneline
   mkdir -m 700 "$BACKUP"
   git rev-parse HEAD > "$BACKUP/runner.sha"
   git status --porcelain=v1 > "$BACKUP/status.txt"
   git diff --binary > "$BACKUP/worktree.patch"
   git diff --cached --binary > "$BACKUP/index.patch"
   git bundle create "$BACKUP/refs.bundle" --all
   cp -a "$RUNNER_CHECKOUT" "$BACKUP/checkout"
   cp -a "$RUNNER_ENV" "$BACKUP/environment"
   cp -a "$REPO_SETTINGS" "$BACKUP/repo-settings"
   cp -a "$ROUTER_STATE" "$BACKUP/state"
   "$RUNNER_ENV/bin/python" -m pip freeze > "$BACKUP/packages.txt"
   ```

   The full checkout copy preserves untracked/ignored work too; a patch or stash alone does not.
   Preserve any configured job/gate/worktree directories outside `ROUTER_STATE` in separate copies
   as well. Never clean, reset, prune, drop stashes or remove old worktrees during rollout.
3. Stage code separately, without moving the active checkout's HEAD or modifying PR #560's branch:

   ```sh
   git clone --no-hardlinks --no-checkout -- "$RUNNER_CHECKOUT" "$CANDIDATE"
   git -C "$CANDIDATE" remote set-url origin "$(git -C "$RUNNER_CHECKOUT" remote get-url origin)"
   git -C "$CANDIDATE" fetch origin main
   git -C "$CANDIDATE" checkout --detach "$MERGED_FIX_SHA"
   git -C "$CANDIDATE" merge-base --is-ancestor "$MERGED_FIX_SHA" origin/main
   "$RUNNER_ENV/bin/python" -m pip install --no-deps "$CANDIDATE"
   "$RUNNER_ENV/bin/python" -c 'import llm_router; print(llm_router.__file__)'
   ```

   `MERGED_FIX_SHA` must be the reviewed fix integrated into `main`, with green exact-head GitHub
   full-suite evidence. Stop if the ancestry check or installation fails. The scheduler still uses
   its existing executable/environment; only the installed package changes. Retain `CANDIDATE` for
   diagnosis. If the runner launches a different environment or imports source through PYTHONPATH,
   stop and resolve that installation mismatch before resuming.
4. Edit only the DLR entry in the active settings: set `"ci_full_suite_workflow": "CI"`, preserve
   existing `required_checks` and add `"test (ubuntu-latest, 3.12)"` if absent. Require that same job
   in GitHub branch protection through the normal owner process. Include focused existing test
   paths in each task brief or pass its focused `--test-cmd`; remove any launcher argument that
   forces full local discovery. Do not replace every task with one generic focused command.
5. From `CANDIDATE`, activate `RUNNER_ENV` and run the focused modules:

   ```sh
   python -m unittest discover -t tests -s tests -p 'test_ci_suite_evidence_553.py' -v
   python -m unittest discover -t tests -s tests -p 'test_pr_gate.py' -v
   python -m unittest discover -t tests -s tests -p 'test_job_dispatch.py' -v
   ```

   Require plain `OK`, zero skips. Do not run the local full DLR suite. On an existing PR, use
   `llm-router ci JOB` and inspect `pr_gate.full_suite_evidence` through a read-only operator check;
   do not trigger a merge as a diagnostic. Confirm the workflow, exact head, required job and
   >0/zero-skip evidence. Exercise one normally authorized task: its job must finish before model
   review/CI, and the post-push review must run while CI is pending. Publication still requires its
   normal approvals.
6. Resume the previous scheduler admission state only after those checks. Record installation SHA,
   backup paths, gate evidence and the operator's rollout time in the existing operations record.

## Rollback without losing preserved work

Pause admissions and drain again. Preserve a second copy of current state/settings before rollback,
because jobs and approvals may have advanced since rollout. Reinstall the backed-up pre-change code
with the same runner Python (or restore the environment at its original path while drained):

```sh
"$RUNNER_ENV/bin/python" -m pip install --no-deps "$BACKUP/checkout"
cp -a "$REPO_SETTINGS" "$BACKUP/repo-settings-after-rollout"
cp -a "$REPO_SETTINGS" "$REPO_SETTINGS.before-rollback"
cp -a "$BACKUP/repo-settings" "$REPO_SETTINGS"
```

If the preserved checkout contained uncommitted source changes, use that complete backup rather than
resetting to its recorded SHA. Restore package/dependency versions from the environment backup if
needed. Confirm the runner imports the restored installation, then restore its prior admission state.
Do not overwrite current job/gate/approval records with old snapshots or delete new worktrees;
reconcile records individually if necessary. Removing `ci_full_suite_workflow` while new code remains
installed blocks merges and is not a rollback.

## Job start to merge time

The existing job `started_at` and gate `merged.at` produce
`gate['merged']['lead_time_seconds']` at successful merge. Missing/invalid timestamps yield `null`;
no synthetic timings are invented. Compare that field across existing jobs to assess the rollout.
No extra benchmark, scheduler, lock or parallel test infrastructure is introduced.
