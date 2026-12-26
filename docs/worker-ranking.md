# Worker ranking (dashboard)

Related: #549

The Flow dashboard ranks workers separately for **coding** and **review** using attributed scheduler run records. Infrastructure stops never enter either leaderboard.

## Time windows

- **Overall** — every attributed attempt with a valid `finished_at` not after the snapshot time.
- **Recent** — attempts in the last seven days (configurable in `build_worker_ranking`).

## Sample floor

Workers with fewer than five attributed attempts in a role and window are labeled **insufficient evidence** and receive no numeric rank.

## Failure accounting

| Class | Kinds (examples) |
|-------|------------------|
| Infrastructure (excluded from scores) | `no_eligible_worker`, `invalid_dispatch`, `unsupported_class`, `existing_branch`, `cancelled_ci`, `quota_hold` |
| Worker-caused (counts against score) | `no_change`, `failed_tests`, `builtin_rejection`, `independent_revise` |

## Coding score (0–100)

Let `success_rate` be committed or otherwise successful coding outcomes over attributed attempts, and `gate_rate` the share of attempts with `tests_status=passed` and `tests_skipped=0` among those with test evidence. When no test evidence exists, `gate_rate` defaults to `success_rate`.

```
coding_score = 100 × (0.6 × success_rate + 0.4 × gate_rate)
```

## Review activity (no numeric rank)

Reviewers are listed with **attempt counts and verdict mix** (`approve`, `revise`, `reject`, `other`). Approval rate is not scored because more approvals are not inherently better.

A `revise` verdict counts as a worker-caused **`independent_revise`** failure on the **coder** identified by `subject_worker` (or `coded_by`, `change_worker`, `author_worker` on the review record). It does not penalize the reviewer.

## Run records input

`run_job.run_results` and the `run_results` selection argument must be a **list of record mappings** (same fields as attributed scheduler runs). A bare filesystem path string is ignored until a loader exists.

## Proof bundle

Each ranked row lists the `job_id`, optional `pr_number`, review verdicts, and test fields that contributed to the score.

## Disproportionate burn

The dashboard may flag one worker when fresh quota rows show a burn rate and remaining allowance that imply materially shorter runway than peers (median runway comparison on `% remaining per hour until reset`).

## Capacity rebalancing

When run results are configured, selection may reorder eligible workers toward higher remaining capacity relative to reset, with a small nudge from **coding** ranking strength only (review summaries never affect reviewer selection). **Grok Build** is excluded from DLR jobs unless `run_job.allow_grok_build` is explicitly `true`; **Grok Bot** (`grok-bot`) is orchestrator handback only and is not a parallel reviewer/coder candidate. Missing meters leave the prior order unchanged.