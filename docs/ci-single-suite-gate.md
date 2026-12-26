# GitHub CI as the single full-suite gate (#553)

Related: #553, #542, #539

The complete test suite runs once per PR head, on GitHub CI. Workers run only the tests that matter
for their change. The merge gate checks GitHub's full-suite count for the exact PR head before it merges.

## Flow

1. **Worker (local):** runs the focused tests for the change, then the unchanged leak and scope checks.
   `run-job` commits the job and ends it. The worker slot is freed at that point.
2. **Push + draft PR:** `pr_gate.push` needs the existing exact-head push approval. It does not wait for
   a local full suite.
3. **Review while CI runs:** the independent non-author review (`pr_gate.review` plus the human merge
   approval) works on the pushed head while GitHub CI runs. Waiting for CI holds no worker slot:
   `pr_gate.ci` and `pr_gate.merge` are separate router commands.
4. **CI evidence:** the `test` job in `.github/workflows/ci.yml` saves the unittest output and runs
   `python -m llm_router.ci_suite_evidence <log> --head <PR head sha>`. That prints one line, also
   written to the job summary:

   `DLR-SUITE head=<sha> tests=<n> skipped=<n> failures=<n> errors=<n> result=<ok|failed>`

   The step exits non-zero if the summary is missing or has zero tests, any skip or any failure.
5. **Merge:** `pr_gate.merge` keeps every existing check: exact-head merge approval, tested-head match,
   all required checks green, PR open, `gh pr merge --match-head-commit` (no admin bypass, so the merge
   must be clean). If the repo entry sets `ci_full_suite_workflow`, it then reads the newest run of that
   workflow for the exact head (`gh run list --commit`) and its `DLR-SUITE` lines (`gh run view --log`).
   The merge is blocked when the result is:

   | status | meaning |
   | --- | --- |
   | `missing` | no run for the head, or `gh` could not list runs |
   | `stale` | runs, or evidence lines, exist only for another head (a SHA prefix is never accepted) |
   | `incomplete` | the run has not completed, or its log has no test-count line |
   | `failed` | the run did not succeed, or a line reports failures or errors |
   | `cancelled` | the run was cancelled |
   | `skipped` | the run was skipped, or any line reports skipped tests |
   | `zero_tests` | a line reports zero tests |

   The result is stored in the job's gate record under `full_suite`.
6. **Lead time:** on merge, `gate['merged']['lead_time_seconds']` is computed from the job summary's
   existing `started_at` and the merge time. No new records or test infrastructure are added.

The workflow change only records the counts. The split between PR CI and nightly CI belongs to #542.

## Apply to the active runner (operator steps)

Do these steps by hand after this PR is reviewed and merged. Nothing here was applied automatically.

1. **Preserve work.** In the active runner checkout, run `git status --short` and `git stash list`.
   Do not continue while there are uncommitted or unpushed changes that belong to running jobs. Wait for
   active jobs to finish (`llm-router` status/queue commands), or pause the scheduler using its usual
   pause control.
2. **Back up.** Record the current commit: `git rev-parse HEAD > ../runner-pre-553.sha`. Copy the
   repo settings file that holds this repo's entry (the router's `repos.json`) to a dated backup next to
   it, for example `repos.json.pre-553`. Copy the open gate records directory (`pr_gate.gate_dir`)
   the same way.
3. **Update code.** `git fetch origin`, then `git merge --ff-only origin/main` in the runner checkout.
   If fast-forward is refused, stop and resolve by hand. Never reset over local work.
4. **Opt in.** In the DLR entry of the repo settings file, add `"ci_full_suite_workflow": "CI"`. Keep
   `required_checks` listing at least one `test (...)` matrix job, because those jobs run the
   complete suite. Leave every other key unchanged.
5. **Verify.** Run the focused modules from the runner checkout:
   `python -m unittest discover -t tests -s tests -p 'test_ci_suite_evidence_553.py' -v` and
   `python -m unittest discover -t tests -s tests -p 'test_pr_gate.py' -v`. Both must end with `OK` and
   no skips. Then, on one open PR with green CI, run `llm-router` CI status and check that the gate
   record shows `full_suite.status` = `passed` only after a merge attempt.
6. **Resume** the scheduler.

## Rollback

1. Pause the scheduler as in step 1.
2. Remove `ci_full_suite_workflow` from the DLR repo entry, or restore `repos.json.pre-553`. The merge
   gate then behaves exactly as before. This alone is a full functional rollback.
3. If the code must go back too: `git checkout <sha from runner-pre-553.sha>` on a new local branch.
   Never force-push or rewrite `main`. Gate records with an extra `full_suite` key are harmless to the
   older code.
4. Resume the scheduler.
