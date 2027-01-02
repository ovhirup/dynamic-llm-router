# Configuration reference

The packaged defaults live in [`src/llm_router/default_policy.json`](../src/llm_router/default_policy.json).
Your `config.json` is deep-merged on top: objects merge key by key, and lists and scalars replace. Keys starting
with `_why` are comments. Run `llm-router doctor` after editing.

## Locations

| Variable | Meaning |
|----------|---------|
| `LLM_ROUTER_CONFIG` | Config file path (else `<config dir>/config.json`; a missing file means "defaults only"). |
| `LLM_ROUTER_CONFIG_DIR` | Config dir (else `$XDG_CONFIG_HOME/llm-router`, else `~/.config/llm-router`). |
| `LLM_ROUTER_STATE_DIR` | Caches, ledger, logs, approvals, worktrees (else `$XDG_STATE_HOME/llm-router`, else `~/.local/state/llm-router`). |

When `<config dir>/setup.json` exists (written by `llm-router setup`) and `LLM_ROUTER_CONFIG`/`--config` is not
set, it is deep-merged over `config.json`: defaults, then `config.json`, then the setup profile. See
[setup.md](setup.md).

Relative paths in the config resolve against the **state dir**, except `run_task.private_terms_file` and
`run_job.repo_config`, which resolve against the **config dir**. `~` is expanded.

## Top-level keys

| Key | Default | Meaning |
|-----|---------|---------|
| `timezone` | `"local"` | IANA zone (e.g. `"Europe/Berlin"`) for display, quota resets and screen parsing. |
| `worker_order` | `[]` | User-chosen preference order; empty means no workers configured. Run `llm-router init`. Without a `--role`, eligible workers with fresh meters are ranked by lowest % used (in 5-point bands), then soonest reset, then this order among unpaced metered workers. Workers without a fresh meter, grok-family workers (placed by the week curve) and the orchestrator keep their places. When no candidate has a usable fresh meter but workers are still eligible (for example `unmetered_workers`), selection keeps this order with `routing.mode` `worker_order` and no invented percentages. Stale or unknown metered workers stay excluded under quota safety; the run is deterministic (`no_eligible_worker` when nobody is eligible) and does not crash. A refill deadline from `allocation.reset_rule` still comes first. Role selection (`--role`) keeps its role score. `select` output includes `routing`: the chosen worker, each candidate's `percent_used` and `reset_at` (or `unknown`), and why that worker won. When grok-family pacing leaves a pool member later despite lower usage, `routing.why` names pacing and `worker_order`, not lowest-percent usage. |
| `class_order.<class>` | unset | Per-class order for `feature`, `bugfix`, `review`, `mechanical`, `draft`, used when `select`, `run-task` or `run-job` gets `--class`. A class without an entry uses `worker_order`. `grok-bot` (the orchestrator) is always appended last, is never quota-gated, and may only appear last. When every other worker in the class is out, the run returns `status: handoff_to_orchestrator` with `task_file` (exit 0) instead of refusing. Without `--class` the flat `worker_order` behaviour is unchanged. |
| `never` | `[]` | CLIs that must never run. They are refused as workers and shadowed by refusing PATH shims inside worker environments. |
| `ineligible` | `{}` | `{"worker": "reason"}`: temporarily take a worker out without editing the order. |
| `unmetered_workers` | `[]` | Workers allowed without a quota observer (run unpaced, with a warning). |
| `binaries` | all `null` | Absolute paths for `codex`, `grok`, `cursor`, `claude`; `null` uses `PATH`. |

## `quota.<worker>`

`observer` (`module:function`), `enabled`, `experimental`, `freshness_seconds`, `usage_threshold_percent`,
`hard_timeout_seconds`, `capture_timeout_seconds` / `app_server_timeout_seconds`, `consult`
(`always` | `fallback`), `meter` (display name), `expected_cli_version`, and for codex `required_windows`.

## `run_task`

| Key | Meaning |
|-----|---------|
| `commands.<worker>` | argv template. Placeholders: `{codex} {grok} {cursor} {claude} {cwd} {prompt_file} {prompt_pointer}`. Also `{repo}` (checkout root); `{prompt}` requires explicit `arg` delivery. |
| `prompt_delivery.<worker>` | `stdin`, `file` (0600 temp file), explicit `arg` (task exposed in process list), or `pointer` (argv carries only a pointer to a 0600 file). |
| `timeouts_seconds`, `stall_seconds`, `kill_grace_seconds` | Wall-clock limit, no-output watchdog and SIGTERM→SIGKILL grace. |
| `pacing.warn_percent` / `pacing.refuse_full_percent` | 70 / 85 by default. |
| `max_prompt_chars` | Maximum assembled prompt length in characters, default 100000. Checked before each worker launch, including Claude continuations; counts the brief, task, prefix, router extra text and Stackwich tail. Oversized prompts are refused before delivery or execution. |
| `concurrency.<worker>` | Max simultaneous runs of that worker across all router processes (`null` or absent = uncapped; custom workers may set `workers.<name>.concurrency`). Default `developer: 1`: local runs are serialized to limit memory contention; a 16 GB machine is an illustrative setup, not a requirement. A smaller local model or remote workers without a local model are alternatives. A capped worker that is full is skipped for the next eligible worker; if none is free the run is refused before anything starts. Slots are `flock`ed files under `slot_dir` (state dir, default `state/slots`) and free themselves when the run ends or the process dies. |
| `prompt_prefix` | Text prepended to ordinary worker tasks; for Claude, included outside the fenced task after its effort, file-reading, checklist and time brief. Sentences demanding written reasoning are stripped from the Claude handoff; the rest of the line is kept. |
| `claude_continuations` | Automatic fresh Claude invocations for open final checkboxes: default 2, hard cap 3, sharing its wall-clock budget. No checklist means no retry. |
| `claude_allow_raised_effort` | Default false. Claude uses `--effort low` for draft and `--effort medium` for full, overwriting existing flags. True permits explicit `xhigh` or `max` in the argv template; `{claude_effort}` expands to the selected effort. |
| `quota_error_pattern` | Regex that marks worker output as a quota failure (triggers the one failover). |
| `protect_paths.<worker>` | Files restored after that worker runs (e.g. a hand-written `HANDOFF.md`). |
| `private_terms_file` | Your private names for the leak gate (config dir). |
| `strip_env_prefixes` | Env var prefixes removed from worker environments. |
| `ledger`, `extra_ledgers`, `output_dir`, `shim_dir`, `block_log` | Output locations (state dir). |

## `leak_check`

`skip_untracked_dirs` (vendor/build dirs never scanned when untracked), `allow_regexes` (suppress **only** the
name-based rules such as `.env` assignments and quoted secret literals, never vendor key shapes or private
terms), `max_file_bytes`.

## `run_job`

`worktree_root`, `branch_prefix` (`router/`), `lock_dir`, `jobs_dir`, `repo_config` (`repos.json`),
`test_timeout_seconds`, `test_stall_seconds`, `test_output_tail_chars`, `max_retries` (1), `commit_identity`,
`caffeinate` (macOS only), `handoffs_dir` (`handoffs`, under the state dir: one folder of handoff notes per
job), `handoff_threshold_percent` (85: a worker's meter at or above it gets a handoff note written).

### `repos.json`

Keyed by absolute repo path or by repo directory name:

```json
{
  "my-app": {
    "test_cmd": "npm test --silent",
    "test_timeout_seconds": 600,
    "screenshot_cmd": "a headless command that writes PNGs into $SCREENSHOT_DIR",
    "remote": "origin",
    "base": "main",
    "github_repo": "your-org/my-app",
    "visibility": "private",
    "merge_method": "squash",
    "required_checks": ["build", "test"]
  }
}
```

#### Tests: `test_cmd`, auto-detection, `allow_no_tests`

run-job never commits untested work. The test command comes from `--test-cmd` (source `cli`), else `test_cmd`
here (`config`), else it is auto-detected in the job worktree at the base commit (`auto`):

- Python: `pytest.ini`, `[tool.pytest…]` in `pyproject.toml` or `[tool:pytest]` in `setup.cfg` -> `python -m pytest`;
  otherwise a `tests/` dir -> `python -m unittest discover -s tests` (prefixed `PYTHONPATH=src` when `src/` exists).
  `python` is the source repo's `.venv/bin/python` when present, else the router's interpreter.
- Node: `package.json` with a real `test` script -> `npm test --silent`.
- Swift: `Package.swift` -> `swift test`.

The job JSON records `test_command` and `test_command_source`. If nothing is found the tests status is
`no_tests`, and the job fails (`ok: false`, `reason: "no test command configured or detected"`, branch and
worktree kept, no worker run) unless the repo opts in with `"allow_no_tests": true`.

`visibility: "public"` also greps every changed file and the branch name for private terms, and refuses if the
terms file is missing.

## `quota_refresh`, `alerts`, `launch_agent`, `pr_gate`, `developer`

See the inline `_why` notes in the defaults file. Notable: `pr_gate.approval_ttl_hours` (24),
`alerts.macos_notification` (false), `launch_agent.label` (`dev.llm-router.quota`), and
`developer.api_key_env` (the **name** of an env var; the key itself is never stored in config).

## `scheduler`

`scheduler.assign` scores each parallel worker for a unit as capability × quota headroom × week-curve pace
and picks the highest score; ties keep `worker_order`. `scheduler.capabilities.<worker>.<unit kind>` is
a number from 0 to 1. A worker with no entry can take any kind; a listed worker takes only the kinds it lists.
Headroom is the remaining share of `usage_threshold_percent`, and unmetered workers get 1. Pace compares
the weekly window's remaining quota with a linear week curve up to `reset_at`, giving a value from 0 to 2.
A worker behind the curve scores higher. `grok-bot` is never in the parallel pool. It is chosen only when
no pool worker is both capable and has quota headroom left.

## `workers.<name>`

Names match `[a-z][a-z0-9_-]{0,31}`. Built-in names override adapter settings. At load, definitions
materialise into the existing run_task maps and quota configuration.

| Field | Default / behavior |
|-------|--------------------|
| `command` | Required argv list for a new worker. argv[0] is a bare PATH name or absolute executable. |
| `prompt_delivery` | `stdin`; also `file`, `pointer`, `arg`. `{prompt}` only works with explicit `arg`. |
| `cwd` | `.`; relative checkout subdirectory. Absolute paths, `..` components and symlink escapes are refused. |
| `env` | Without `allow`, inherit today's environment after prefix filtering. See below. |
| `timeout_seconds` / `stall_seconds` | 900 / 300. |
| `success` | `{"exit_codes": [0], "require_regex": null, "fail_regex": null, "require_changes": false}`. |
| `quota` | Optional command observer settings below. Without a meter, auto-selection requires `unmetered_workers`. |

Placeholders: `{cwd}`, `{repo}`, `{prompt_file}`, `{prompt_pointer}`, built-in binary placeholders,
and `{prompt}` for arg delivery only. Files are owner-only and removed after each attempt. Every arg-delivery
run and doctor report warns: "prompt passed in argv: visible to other local users in the process list".

`env.allow` is a list of exact names or fnmatch globs. When present, only matching variables and essentials
(PATH, HOME, USER, LOGNAME, SHELL, LANG, LC_*, TERM, TMPDIR) pass through. Refusing shims remain first on PATH.
`env.set` supplies literal non-secret settings; secret-looking names or values are rejected at load.
Pass secrets from the parent environment through `allow`, never literal config. Global
`run_task.strip_env_prefixes` still applies; `run_task.env_keep_prefixes.<worker>` can retain prefixes.
Default: `{"claude": ["ANTHROPIC_", "CLAUDE_"]}`; other workers strip these plus LITELLM_.

Success checks inspect stdout+stderr. Attempts record `success_check`: `exit_code`, `fail_regex`,
`require_regex_missing`, `no_changes`, or null on success. Claude also records `quota`, `refusal`,
`stream_error`, or `checklist_open`; quota counts broad limit wording only on a non-zero exit or stream error,
and at exit 0 only Claude's own limit messages (hit your … limit, usage limit reached, N-hour limit reached,
out of extra usage). A quota failure allows one paced eligible failover; from a Stackwich-required attempt the
replacement must also be Stackwich-capable, otherwise there is no failover and the job ends
`blocked_by_stackwich`. Refusals never fail over; forced Claude never fails over. Changes are compared before/after each attempt,
including when an allowed dirty checkout already contains changes. Timeouts remain failures.

A command quota block has `command` (argv), `regex` (exactly one match with named `percent` group),
`window` (`monthly`), `percent_is` (`used` or `remaining`), `timeout_seconds` (20),
`hard_timeout_seconds` (40), `freshness_seconds` (1800), `usage_threshold_percent` (85), and `enabled` (true).
Optional named `reset` is an ISO timestamp with a timezone. Readings outside 0–100 or ambiguous output are unknown.
See [examples](workers.md) and [observers](observers.md).

## Forced workers

| Condition | `run-task --worker X` / `run-job --worker X` |
|-----------|--------------------------------------------|
| Order, `ineligible`, fallback consult | Ignored; defined workers outside order work too. |
| `never` or blocked executable basename | Exit 3: `X is in never; remove it from never to use it`. |
| Full-size at refuse threshold | Refused; pacing still applies. |
| Full-size unknown meter | Refused unless explicitly unmetered. |
| Draft-size unknown meter | Allowed with warning. |
| Failure | No failover. |

`"never": ["claude"]` also blocks `claude-code`, custom workers running either basename, and installs
refusing shims for both. Quota refresh only considers workers in your order; forced workers read only their own meter on demand.

## Init

`llm-router init` prints a table of worker CLIs (missing, unauthenticated, or ready). Cloud workers get a
live sign-in probe; binaries are never read for secrets. Interactive mode asks for worker order after the
table. Claude is excluded from the default; its explicit opt-in and experimental meter prompts default No.

`llm-router init --auto` is non-interactive: it enables every ready worker (Claude only when no other cloud
worker is ready), writes a minimal config when none exists, and prints an exact `run-task` next command.
Re-running init without `--force` leaves an existing config.json unchanged (idempotent).

`--workers codex,aider --non-interactive` explicitly chooses order. `--never claude`, `--meters codex,cursor`,
`--dry-run` and `--force` are supported. Non-interactive init without `--workers` or `--auto` exits 2.
Force makes an owner-only timestamped config backup; repos.json and private_terms.txt are written only when missing.

### Agent setup prompt

Hand any coding agent this one-liner to bootstrap DLR in a checkout (also returned as `agent_prompt` from init):

> Set up Dynamic LLM Router (DLR) in this repository. Do not read, edit, or print secrets or personal config files. After DLR is installed (`pip install -e .` from the DLR checkout), run `llm-router init --auto` in the project root. If config already exists, leave it unchanged. Print the init table and the exact next command from the tool output.

## Open PR admission and reviewer evidence

Coding jobs for a linked issue are refused when an open router PR already exists; use class `revision`
to reuse its branch. If GitHub PR listing is unavailable (including repositories without remotes), local
job admission proceeds with a warning. Publishing fails closed: `push` refuses when it cannot list PRs
to check for duplicates. The optional scheduler open-PR cap also admits with a warning when listing fails.

Before review, the router stages complete reports and test logs under `.llm-router-review-evidence/`
and lists their worktree-relative paths in the prompt. This directory is excluded through local Git
metadata. Revision reviews automatically include earlier job records, review notes and retained evidence
for the same repository, branch and issue whose commits are ancestors of the revision base. Current job
evidence is retained under the jobs directory so pruning a worktree does not erase the next review's
inputs. Files in `revision-evidence/` and `WORKFLOW-*-report.md` are also discovered as previous evidence.
Missing referenced evidence or failed tests block reviewer invocation; a passing command with empty output
remains valid.
