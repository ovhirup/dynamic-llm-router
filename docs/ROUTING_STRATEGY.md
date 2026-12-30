# Dynamic LLM Router: master routing strategy

Status as of 7 Dec 2026. This is the single source of truth for how DLR picks, runs, switches and learns. Detail docs:
[STRATEGY_WORKERS_FALLBACK.md](STRATEGY_WORKERS_FALLBACK.md) (worker ranking and fallback rules), `ROUTER_BRAIN.md`, `workers.md` and `configuration.md`.

Legend: **[Shipped]** is on main. **[In review]** has a pull request or branch awaiting approval. **[Planned]** is an open issue. The working backlog is issue #34; the board is the [DLR Roadmap](https://github.com/users/ovhirup/projects/2).

```mermaid
flowchart LR
  T[Task] --> O[Grok Bot: orchestrator]
  O --> C{Classify + split}
  C --> M[Read meters]
  M --> E{Eligible workers}
  E --> W1[Claude] & W2[Codex] & W3[Grok Build] & W4[Cursor] & W5[Local MLX/Ollama]
  W1 & W2 & W3 & W4 & W5 --> G[Tests + leak check + review]
  G --> H[Human gate: approve exact SHA]
  G -. outcomes .-> B[(Router Brain)]
  B -. scores .-> E
```

## 1. Worker order (user-confirmed 31 Oct 2026)

**Claude (personal Claude Pro) > Codex > Grok Build > Cursor > local models (Nativ MLX / Ollama).**
Grok Bot is the orchestrator: it classifies and splits tasks, dispatches, reviews, and is the last-resort fallback. It does the work itself only when no worker is eligible.

- [Shipped 0.4.0] `worker_order` in config. There is no built-in default; the user ranks workers.
- [Shipped #22 / #330] Claude is used only when a personal-account check passes (`claude_account_check`). `llm-router preflight` confirms live sign-in before an unattended wave and skips a worker that fails.
- [Shipped #14 / #369] When local aider-ollama fails, the job JSON records `failure_reason` and a named `failure_cause` when recognised. The scipy repo-map crash is avoided by disabling the aider repo map unless the command explicitly configures it.

## 2. Selection rules

| Rule | Status |
|---|---|
| Fresh meters only. Unknown or stale = ineligible; the router never guesses a number | Shipped 0.4.0; stale meters are not trusted for routing (#324 / #328) |
| Normalised `MeterRecord` (worker, window, percent, reset_at, read_at, source) | Shipped (#21) |
| Warn at 70%; 85% stops full-size work (drafts are still allowed) | Shipped 0.4.0 |
| Alerts at 70% / 85% / stale, plus a daily summary | Shipped (#24) |
| Quota refresh during `run-job` (not batch or eval) | Shipped (#334 / #338); refresh-thread join is bounded |
| One failover per job, then stop and report | Shipped 0.4.0 |
| Selection consumes MeterRecords from every source | Planned |

## 3. Parallel dispatch [CLI shipped under #35; desktop dispatch not planned]

- Every eligible worker that has tokens gets work. No capable model sits idle while the queue is non-empty.
- [Shipped under #35] CLI parallel dispatch: a task DAG of independent units with explicit file scopes, per-unit worktrees, a merge queue, and a wave runner. Visible desktop-app dispatch (#254) is closed as not planned; unattended work uses headless `run-job` (#339).
- Jobs are decomposed into a task DAG of independent units with explicit file scopes (#36). Units run in separate worktrees and are merged by the orchestrator.
- Task class to worker matching: feature/bugfix go to strong workers; mechanical work goes to Codex, Cursor or local; drafts go to local; review goes to Grok Bot or Claude. A `design` class with design plugins comes later (#90).
- A worker that is ahead of its weekly pace drops a rank rather than being banned.
- **Refill windows first (Related: #342, #339).** Set `allocation.reset_rule.name` to
  `recommend_before_expiry` and `allocation.reset_rule.within_hours` to the desired
  positive cutoff (for example, 6 hours). Selection and unit scheduling first
  prefer an already eligible, capable worker with fresh required 5-hour, weekly
  or monthly allowance remaining and a known reset inside that cutoff. The
  earliest reset wins; equal deadlines retain the existing ranking. Selection
  uses the merged provider and routed pool evidence, including reserve gates.
  Scheduler ties use its existing capability, headroom and pace score. This
  explicit priority takes precedence over soft role-fit and pacing preferences,
  while role exclusions, capability exclusions, thresholds and reserves remain
  gates. Primary/session windows count as 5-hour allowances; included/auto/api
  windows count as monthly. Missing reset times and unknown window kinds earn no
  refill priority. A passed reset requires new evidence, never an assumed refill.
  Without the rule, or when no window qualifies, existing ordering is preserved;
  other workers retain their relative order. Grok Bot remains the serial fallback.
  This uses fresh headroom and reset deadlines, not a guessed consumption rate.
- **Grok Bot is not in the parallel pool.** Only the workers (Claude, Codex, Grok Build, Cursor, local) are dispatched in parallel. Grok Bot orchestrates, merges and reviews, and is selected as a worker for a unit only when no worker is both capable of that unit and has enough tokens left. When several units have no eligible worker, Grok Bot takes them one at a time.

```mermaid
flowchart TB
  J[Job] --> D[DAG: units + file scopes]
  D --> U1[unit A -> Claude]
  D --> U2[unit B -> Codex]
  D --> U3[unit C -> local]
  D -. no capable worker with tokens .-> G[unit D -> Grok Bot fallback]
  U1 & U2 & U3 & G --> R[Orchestrator merges + reviews]
```

## 4. Token optimisation [Partly shipped; refill-window preference shipped #342]

- Decision ladder per step: **rules in code (no model)**, then **cheap tier** for search, sort, triage, extraction and pass/fail, then **strong tier** for planning and hard bugs, then **human** for anything irreversible.
- [Shipped #128 / #329] `llm-router usage` (alias `burn-down`) shows a live table and JSON for each worker. Refill-window preference is shipped (#342); remaining acceptance gaps are in `docs/burn-down-gaps-128.md`.
- [Shipped #135 / #326 / #333 / #336] Role-based routing (`planner`, `coder`, `searcher`, `judge`, `advisor`) can pin a unit role. `units run --role` reports overrides, and `units create --role` saves the pin in manifests.
- [Shipped #342] With refill-window preference configured, prefer an eligible, capable worker whose known 5-hour, weekly, or monthly allowance reset is inside the cutoff. The existing configured handoff threshold switches before exhaustion; window-aware burn-rate and richer handoff-budget inputs remain gaps.
- Claude prompts default to **medium effort**; high effort only for hard tasks. Context is fenced and "think step by step" filler is dropped (#92).
- A **100K-token prompt guard**: larger prompts are split or summarised before dispatch.
- **Cost per task** is logged (worker, tier, tokens, meter delta) and feeds the Router Brain.

## 5. Switching logic [Shipped #41–#45; proactive switch shipped #329]

Triggers: running worker meter reaches the configured handoff threshold (default 80%), quota hit (429 or limit), failure, timeout, output stall, low confidence (the worker says it is unsure, or tests fail twice).

```mermaid
sequenceDiagram
  participant W as Worker A
  participant R as Router
  participant N as Worker B (next eligible)
  W->>R: meter threshold / quota / fail / timeout / stall / low confidence
  R->>R: write handoff note, cooldown A until reset_at
  R->>N: same worktree + handoff note
  N->>R: continue, then tests + leak check
```

- [Shipped 0.4.0] Hard timeout, stall watchdog, and one failover that retries with the failure tail.
- [Shipped #41–#45] **Handoff note** (`src/llm_router/handoff.py`): goal, files touched, current diff summary, test status and last failure, decisions made, next steps, gotchas, meter, and the switch reason. Every worker is told to keep `.llm-router-handoff.md` at the checkout root; the router collects it (never committed) into `<state>/handoffs/<job_id>/<UTC-ts>-<worker>.md`, validates it against the diff, and writes a `source: router` note from git state when it is missing or invalid. A note is written before every failover hop and when the worker's meter reaches `run_job.handoff_threshold_percent` (default 80; a configured value wins). During a unit the bounded runner checks that worker's own cached meter at most once every `run_job.handoff_poll_interval_seconds` (default 3 seconds), using a monotonic clock; a failed read counts as no reading. It attaches this monitor only after confirming an untried, non-cooled, protocol-compatible replacement within the three-worker cap. At the threshold it stops the worker with the existing termination grace, preserves the worktree, validates or synthesises a checkpoint, and records a cooldown through the meter's reset time (one-hour fallback when unknown). Only the remainder goes to the next eligible worker, without spending a correction retry; protocol requirements and the three-worker cap still apply. The next worker runs in the same worktree and branch with the latest note in its prompt. With no eligible replacement the current worker finishes; a normally completed run only writes the threshold note and receives no cooldown. The default handoff threshold is 80%; an older test pinned 85% and was corrected to match.
- Reroute goes to the next *eligible* worker in order. If none is eligible, Grok Bot finishes the job or reports it.

### Mined handoff & token-saver patterns (#97)

Diffed against `grok-bot-token-saver`, `crew-contract`, and `grok-bot-profiles`:

| Source / Pattern | Adopted in DLR (`handoff.py` & routing) | Skipped (and why) |
|---|---|---|
| `grok-bot-token-saver`: compact role cards + handoffs instead of full transcript replay | **Adopted:** `handoff.render_for_prompt` injects only the validated handoff note (and `TAIL_CHARS = 2000` test tail), never replaying full worker transcripts; scorecards replace history. | Installing external token-saver wrappers or specialist bots (DLR already strips transcripts in `handoff.py`). |
| `crew-contract`: mission fields, evidence-based handoff, definition of done, stopping rules | **Adopted:** `Goal` (mission), `Files touched` + `Diff summary` (diff-verified evidence), `Test status` (definition of done: `passed` with 0 skipped), `Switch reason` + `MAX_WORKERS = 3` / `handoff_threshold_percent = 80` (stopping rules), plus optional `Definition of done` / `Stopping rules` metadata. | Standalone crew-contract YAML runner (DLR uses markdown frontmatter + sections in `<state>/handoffs/`). |
| `grok-bot-profiles`: separate Spec / Implement / Verify roles | **Adopted:** maps directly to DLR's planner / coder / judge split (`unit_review.py` stronger-model review and Stackwich `plan -> execute -> verify -> review` contract). | Adding new specialist bot accounts; template catalogs (`awesome-*`, `rosterroom`, `botteams`), GTM/trading packs, and alternate platforms (`akeru`, `guaca`). |

## 6. Router Brain [Planned #46, #93, #67, #61]

- **Verified-notes wiki (#93):** `raw/` holds immutable job logs, handoffs and research. `wiki/` holds maintained notes. There are three steps: collect, update, and a **nightly audit** that expires stale or unverified facts. Routing reads only verified notes.
- **Self-learning (#67):** per class × worker outcome scores (pass rate, retries, cost, time) adjust ranks within the user's order. There is no fine-tuning.
- **Evaluation harness (#61):** a fixed task set that every routing or prompt change must pass before it ships. It ranks above self-learning.
- **Model news (#52) and plugins (#73):** new models or tools enter only through the eval harness.

## 7. Human gates (unchanged) [Shipped 0.4.0; #81 Planned]

- Workers never push, merge or approve. Every job ends as a local commit on a `router/*` branch.
- Push and merge need an approval bound to job + action + exact head SHA (single use, expiring). Merge also needs green required checks.
- Notch actionable approvals (#81) add a faster way to say yes; the binding rules stay the same.

## 8. Overnight runner [Shipped; #340 / #353, live opt-in]

Unattended waves should keep work moving without a human pasting prompts, and without leaving refill windows unused (#339). Dispatch (#340), the run-log writer (#341), and refill-window preference (#342) are on main. Overnight waves retain dispatch metadata and provide completion recording as described below.

- `src/llm_router/overnight_runner.py` reads the roadmap board without changing it. It keeps open, well-scoped issues whose status is Ready: each needs a title and body, and must not carry an epic, needs-design or blocked label. P1 bugs come first, then the rest by priority.
- An issue that is In progress anywhere on the board is never started or reassigned.
- `llm-router preflight` runs once before the wave. A worker whose sign-in fails is skipped and its slot is dropped. If no worker passes, nothing starts.
- Each job starts as `llm-router run-job --repo <repo> --task-file <file>` with no `--worker` flag, so run-job still chooses the worker.
- The runner never pushes and never opens a PR. Every gate in section 7 still applies, along with the zero-skip suite and review by a different worker.
- The overnight CLI defaults to a dry run; `--dry-run` prints the plan without starting anything. Explicit `--live` opt-in starts the planned jobs for the supplied repository map (#353).

## 9. Per-run GitHub log [Standalone module; Related: #341, #339]

`run_log.write_run_log(repository, title, entry, github, private_terms=())` records a
`RunEntry` with start time, worker, job id, issue references, commit, test result,
outcome (`finished`, `failed` or `blocked`), optional finish time and required reason.
Use a stable title per night or run. The logger finds an exact match across all
issue states, ignoring pull requests, or creates an issue whose body is the first
entry. Later entries become comments; a closed matching issue is reused.

The caller supplies `github(method, path, **kwargs)`, returning decoded GitHub REST
JSON: GET issue lists receive `params` with state, page and per_page; POST issue
creation and comments receive `json`. There is no built-in transport, credential
lookup in the writer. Callers must serialize concurrent writers for a
title because GitHub cannot atomically look up and create an issue by title.

Title and entry fields pass through router credential redaction, then email,
path and personal setup clause redaction. Supply additional private names and
setup identifiers via `private_terms`; only structured run metadata and a concise
outcome reason belong in the entry. The final sanitized title and body pass through
`security.scan_text` before any GitHub request. A hit raises `RunLogBlocked` with a
fixed safe message and blocks publication. Failed and blocked jobs still record
their sanitized reason when the privacy gate passes. Transport errors propagate
to the caller rather than reporting a successful post.

### Overnight result recording (Related: #339)

`overnight_runner.run_wave(..., github=transport, run_log_title=title)` sends
terminal job results through the writer. The default live CLI starts jobs
asynchronously, so its plan retains each issue, dispatch start time, PID and a
`pending` run-log status, plus a stable `run_log_title` for completion. Dispatch
does not publish a terminal entry. Dry plans never call the log transport.

After run-job saves its final result JSON, the caller decodes it and calls
`overnight_runner.record_job_result(result, repository=repository, title=title,
issues=issues, github=transport, private_terms=())`, using the repository, issue
number and log title retained in the plan. This explicit completion function
requires no board read or live worker invocation. It maps a committed job to
`finished`, preserves failed and blocked outcomes and reasons, and records the
selected worker, job id, start time, commit and test status. Missing commits or
tests are recorded as `none` or `not run`; worker selection that never occurred
is recorded as `not selected`.

The result object is unchanged. The function returns the log issue number on
success or a separate `blocked` publication status with a fixed safe reason
when the privacy scan refuses the entry. It never returns finding text.
Redaction and scanning remain in the writer. Callers must serialize completion
writes and avoid replaying a result, since repeated calls append another entry.
