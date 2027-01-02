# Dynamic LLM Router

[![CI](https://github.com/ovhirup/dynamic-llm-router/actions/workflows/ci.yml/badge.svg)](https://github.com/ovhirup/dynamic-llm-router/actions/workflows/ci.yml)

Dynamic LLM Router helps people with several AI coding subscriptions choose which assistant will work on a coding task. LLM means large language model, the type of AI these assistants use. It checks usage limits and tests completed work, so you spend less time watching limits and switching tools.

### Built

- **Routing by live quota.** Unknown, stale, or unparseable meters make that worker ineligible; the router never guesses a number.
- **Isolated jobs.** Every job runs headless in a throwaway worktree. Untested work is refused. The main checkout is never touched.
- **Leak gate.** Every run, commit, and push is scanned for secrets and your private terms.
- **SHA-bound approval.** Push and merge need a human approval tied to the exact commit. Approvals expire and are single-use.
- **Stronger-model review.** Review-required `run-job` outputs and queued units try Claude first, then return a review packet to the orchestrator; review stays pending until a verdict is recorded. See [Reviewing without Claude](#reviewing-without-claude).
- **Local MCP server.** The same CLI is available over local stdio. Default tools are read-only; this has been verified with Codex and Cursor. Approval, push, and merge stay in the CLI.
- **Local models.** An optional OpenAI-compatible `developer` worker can draft against a local endpoint. It is off by default.
- **Check-command gate.** `llm-router check` is an exit-code gate any tool can run (CI, a git hook, or an agent app).

### Coming

- An honest end-to-end demo recorded from real runs of shipped commands only.

> **Routing strategy:** see [docs/ROUTING_STRATEGY.md](docs/ROUTING_STRATEGY.md), the master architecture (worker order, selection, parallel dispatch, switching, Router Brain).
> Worker ranking and fallback rules: see [docs/STRATEGY_WORKERS_FALLBACK.md](docs/STRATEGY_WORKERS_FALLBACK.md).

![Architecture](docs/architecture.png)

## What it does

**Dynamic LLM Router is a trust and policy layer for AI coding agents.** It picks who does the work from live quota meters, supports review by a different model, and will not push or merge anything a human has not approved by exact commit. Review can remain pending; see [Reviewing without Claude](#reviewing-without-claude). It is not another multi-agent desktop dashboard; it is open source and headless, so any orchestrator, editor, or agent app can call it.

You choose and rank your workers; there is no default order. Built-in and config-defined adapters let you use any CLI. It is built for people who pay for several AI coding subscriptions and want to spend each pool evenly without babysitting terminals, and without leaking a private repo name or key into a public PR.

> Status: alpha (0.4). macOS and Linux. Python 3.10+, no third-party dependencies. Licensed under AGPL-3.0.
> Works with Codex, Grok, Cursor and Claude Code CLIs; not affiliated with or endorsed by any of them.

| Step | Command | What happens |
|------|---------|--------------|
| Pick | `llm-router select` | Walks `worker_order`, reads each meter (fresh cache first), returns the first worker with fresh evidence below its threshold. Unknown or stale = ineligible. |
| Run | `llm-router run-task` | Runs one task headless in a clean checkout: pacing (warn 70%, refuse full-size work at 85%), hard timeout + output-stall watchdog, one failover, log redaction, leak check. Never commits. |
| Job | `llm-router run-job` | Locks the repo, creates a worktree on a new `router/<slug>-<stamp>` branch, runs the task, runs your tests, retries once with the failure tail, re-scans what will be committed, commits locally. Your main checkout is never touched. |
| Meters | `llm-router quota refresh --once`, `status`, `alerts` | Background refresh (LaunchAgent / systemd / cron), 70% / 85% / stale / CLI-version alerts, a status table. |
| Gate | `review`, `approve`, `deny`, `push`, `ci`, `merge` | Evidence bundle, approvals bound to job + action + exact head SHA (expire, single use), push without force, draft PR, CI watch, merge only when the PR head is the approved SHA and required checks are green. |
| Publish check | `llm-router scan [path] [--history]` | Leak-scan a tree (and optionally its whole history) for secrets and your private terms before you publish it. |
| MCP | `llm-router mcp` | Exposes the same CLI over local stdio for MCP clients such as Codex and Cursor. Default tools are read-only. Approval, push and merge stay in the CLI. |

![Workflow](docs/workflow.png)

## Safety model

- **Unknown means no.** A meter that is missing, stale, malformed, future-dated or unparseable makes that
  worker ineligible; the router never guesses a number. A worker with no observer is ineligible unless you
  list it in `unmetered_workers` (it then runs unpaced, with a warning).
- **Private prompt delivery by default.** Task text goes to the worker on stdin (`codex exec -`), via a 0600 `--prompt-file`
  (grok) or as a short pointer to a 0600 file inside the checkout's `.git` dir (cursor-agent). Command templates
  are linted at load: `{prompt}` requires explicit `arg` delivery; credential flags and inline secrets are rejected. Arg delivery warns that the process list exposes task text.
- **Denylist with teeth.** Any CLI listed in `never` is refused as a worker *and* shadowed on the worker's PATH by
  a shim that logs and refuses the call, so a worker cannot spawn it either. Configured env prefixes
  (default `ANTHROPIC_`, `CLAUDE_`, `LITELLM_`) are stripped from worker environments; a worker can keep its
  own with `run_task.env_keep_prefixes` (default: `claude` keeps `ANTHROPIC_`/`CLAUDE_`), and
  `workers.<name>.env.allow` restricts a worker to an explicit allowlist.
- **Leak gate.** Every run, commit and push is scanned: vendor key shapes (OpenAI, Anthropic, xAI, GitHub,
  Slack, AWS, Google, JWT, PEM, bearer), `.env`-style secret assignments, quoted secret literals, and your
  private terms file. A hit blocks the commit/push and keeps the files for review; nothing is deleted.
  Public repos also get a full-file grep of every changed file and the branch name.
- **Low false positives.** Ordinary code is not a secret: JSX `key={…}`, `event.key`, Swift `forKey:`,
  `CodingKeys`, `let key = …` and unquoted type annotations are not flagged; untracked files that git ignores
  and vendor/build dirs (`node_modules`, `.venv`, `dist`, `Pods`, `DerivedData`, …) are skipped.
- **Never force, never bypass.** No force pushes, no `--admin`, no `--auto`, no branch deletion, never pushes
  the base branch. Only `router/*` branches are pushed or merged.
- **No credentials touched.** The router never reads auth/token files, keychains or cookies, never calls
  undocumented billing endpoints and never triggers paid top-ups. API keys (for the optional `developer` worker)
  come only from an env var you name.
- **Hang-proof meters.** Every observer runs in a child process in its own session with a hard wall-clock
  timeout; a hung CLI is killed with its whole process group and the reading becomes `unknown`.
- **Stronger-model review.** Review-required `run-job` outputs and queued units (`llm-router units review`) try Claude first, then return a review packet to the orchestrator. Another configured worker or a human can review that packet; see [Reviewing without Claude](#reviewing-without-claude).

See [SECURITY.md](SECURITY.md) for the threat model and how to report issues.

## Install

Prerequisites: **Python 3.10+**, **git**, and **pip or pipx**. On Linux, install
Python's venv support too if your distribution packages it separately.
The pip virtual environment path comes first; run these commands in a terminal:

```bash
git clone https://github.com/ovhirup/dynamic-llm-router.git
cd dynamic-llm-router
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

Alternatively, use `pipx install git+https://github.com/ovhirup/dynamic-llm-router`
for an isolated CLI install. The quickstart below uses files from the checkout,
so pipx users also need to clone it and enter its directory.

DLR is not yet on PyPI; install from the repository URL (a clone, or the `git+https://`
URL above). A **different project named
`llm-router` exists on PyPI**, and `pip install llm-router` installs that project,
not this one. Both projects install the Python package `llm_router`. Keep them in
**separate virtual environments**, or install DLR with **pipx** for an isolated CLI.
In DLR's own environment, `dlr` and `llm-router` run the same CLI.

The worker CLIs (`codex`, `grok`, `cursor-agent`, `claude`) are installed separately
and found on `PATH`, or pinned with `binaries` in the config. Installing DLR needs
no AI account. Continue below for a first job without any worker CLI.

## Quickstart (no AI account needed)

From the checkout directory after Install, with the virtual environment still
active, copy and paste this block. Allow about five minutes after prerequisites
are installed; no AI CLI, account, API key, model download, or network is needed
for this step:

```sh
sh examples/demo/setup.sh --quickstart /tmp/dlr-quickstart
```

Use a fresh directory if `/tmp/dlr-quickstart` already exists; setup refuses to
overwrite it. This creates a tiny calculator Git repository at
`/tmp/dlr-quickstart/sample` and a separate demo configuration and state directory.
It does not change your normal router settings or Git identity.

The script configures an explicitly **unmetered custom worker** called `demo`,
runs `doctor` and `preflight --worker demo`, then runs the same **`llm-router run-job`**
lifecycle as a real AI job on the committed `tasks/negate.md` task. The worker is a
deterministic Python script that adds `negate(3)` returning `-3` and a test. It
demonstrates the job lifecycle; it does not call an AI model or demonstrate quota
selection or cross-model review.

Success ends with “Committed locally” and a JSON job whose `status` is `committed`,
`tests_status` is `passed`, and `leak_check.status` is `clean`. Its `commit` identifies
the new commit on a `router/*` branch; `worktree` identifies the changed checkout.
The sample's `main` stays at its initial commit. Nothing is pushed. You have now
completed a tested, leak-checked, committed local job.

`paths`, `init`, `doctor`, `scan`, and this demo need **no signed-in worker CLI**.
`setup` is an interactive wizard for real worker configuration and smoke tests.
For real AI work, install and sign in to each chosen worker CLI first, then run
`llm-router setup` in a terminal, or use noninteractive
`llm-router init --workers codex --non-interactive` (choose your installed workers).
`init` only writes configuration; it does not sign you in. Normal `preflight`
checks live sign-in and can invoke a small worker probe; `run-task` and `run-job`
need the configured worker to be usable. Custom local workers such as `demo`
need no cloud sign-in. See the [demo guide](docs/demo.md) for details.

## What needs which account

Installing DLR needs **no AI account**. Each row below is what else a feature expects beyond that. See
[configuration](docs/configuration.md), [workers](docs/workers.md), and [observers](docs/observers.md).

| Feature | Account / sign-in | Optional or required |
|---------|-------------------|----------------------|
| [Zero-account quickstart](docs/demo.md#start-without-an-ai-account) | **No account** — `sh examples/demo/setup.sh --quickstart <dir>` runs the same `llm-router run-job` path with the deterministic `demo` worker only; no cloud worker CLI sign-in | Optional path (recommended first run) |
| [Routing](docs/ROUTING_STRATEGY.md) and [quota meters](docs/observers.md#enablement-and-defaults-matrix) | **ChatGPT Plus** — `codex` signed in; official `codex app-server` meter **on by default** (`consult: always`). **SuperGrok** — `grok` signed in; experimental `/usage` screen reader **opt in** (`quota.grok-build.enabled`, `consult: always`). **Cursor Pro** — `cursor-agent` signed in; experimental `/usage` screen reader **opt in** (`quota.cursor.enabled`, `consult: fallback`). **Claude Code** — no supported meter today; list `claude` in `unmetered_workers` (experimental reader off). Other workers in `unmetered_workers` need no meter | **Required** for paced automatic `select` on a metered worker; unmetered workers do not require a reading; forcing a worker does not bypass full-size pacing |
| [`run-job`](docs/demo.md) | Cloud workers (**Codex**, **Grok Build**, **Cursor**, **Claude**) need that worker's vendor CLI installed and signed in (`preflight` and per-job checks). Claude preflight always requires a personal profile (email/domain classification; rejects work or unknown); the job-time check runs only with `claude_account_check.enabled`. The recommended plan is personal Claude Pro; the classifier does not verify the plan. The quickstart uses the same `run-job` command via `setup.sh` with the local `demo` worker (no cloud sign-in) | **Required** vendor sign-in for real AI jobs; not required for the quickstart |
| [Cross-worker review](#reviewing-without-claude) | Automatic review tries **Claude Code** when allowed — the recommended setup is personal Claude Pro; Claude preflight rejects work or unknown profiles, and job-time account checks are conditional on `claude_account_check.enabled`. Otherwise an **independent configured worker** for manual `run-task` review, or **human** review with no model sign-in | Optional automatic review — `run-job` can return `committed` with review pending without any reviewer signed in |
| [Quota refresh](docs/scheduling.md) | No DLR account; refresh runs **enabled observers** against installed, signed-in worker CLIs (same as meters) | Optional scheduler — without a timer, `select` / `run-task` still read stale meters on demand |
| [Local models](docs/workers.md) (`developer`, `aider-ollama`, `nativ`) | No cloud subscription — local HTTP endpoint or Ollama; register local custom workers in `unmetered_workers` (`developer` is always unmetered) | Optional workers (`developer` off by default) |
| [Stackwich verification](#optional-stackwich-verification) | No separate sign-in — same worker CLI you already use for the job | Optional (`stackwich.enabled` and `supported` default false) |
| [Notch](docs/allocation-policy.md#dispatch-records-and-notch) / `jobs --live-feed` | **No sign-in** for DLR; Notch UI rendering is **not shipped** in this repo (feed fields only; see [demo](docs/demo.md)) | Optional external UI |

## Configuration

Packaged defaults ([`src/llm_router/default_policy.json`](src/llm_router/default_policy.json)) are deep-merged
with your config. Nothing personal ships in the package.

| What | Where (first match) |
|------|---------------------|
| Config file | `$LLM_ROUTER_CONFIG`, else `<config dir>/config.json` |
| Setup profile (from `llm-router setup`) | `<config dir>/setup.json`, layered over `config.json`; see [docs/setup.md](docs/setup.md) |
| Config dir | `$LLM_ROUTER_CONFIG_DIR`, else `$XDG_CONFIG_HOME/llm-router`, else `~/.config/llm-router` |
| State dir (caches, ledger, logs, worktrees) | `$LLM_ROUTER_STATE_DIR`, else `$XDG_STATE_HOME/llm-router`, else `~/.local/state/llm-router` |
| Per-repo settings (`test_cmd`, `allow_no_tests`, remote, required checks…) | `<config dir>/repos.json` |
| Private terms for the leak gate | `<config dir>/private_terms.txt` (one per line; keep it out of git) |

run-job never commits untested work: without `--test-cmd` or `test_cmd` it auto-detects Python/Node/Swift
tests, and a repo with none fails unless its `repos.json` entry sets `"allow_no_tests": true`. See
[docs/configuration.md](docs/configuration.md#tests-test_cmd-auto-detection-allow_no_tests).

Minimal `config.json`:

```json
{
  "worker_order": ["codex", "grok-build", "cursor", "claude"],
  "never": [],
  "quota": {
    "codex": {"enabled": true},
    "grok-build": {"enabled": true},
    "cursor": {"enabled": true}
  },
  "unmetered_workers": ["claude"],
  "timezone": "local"
}
```

There is no default order: `worker_order` is empty until you set it, and the order above is only an
example. This config meters `codex`, `grok-build` and `cursor`. Claude has no supported meter today
(its experimental `/usage` reader is off and unverified), so `claude` is listed in `unmetered_workers`.
If one of these three metered CLIs is not installed, `status`, `select --explain` and `ALERTS.md` say
`not installed (command 'codex' not found)` for it, it is not selected, and it raises no "meter unknown
or stale" alert; `llm-router doctor` reports the missing binary once.

**`unmetered_workers`** lists workers the router may pick without a meter reading. Use it for a worker
that has no reliable meter (Claude today, a local model, or a custom CLI) but that you still want to
route to. An unmetered worker is never paced: the router cannot see its quota, so it may run until the
vendor itself refuses, and each dispatch carries an "unpaced" warning. Leave a worker out of the list
when it has a working meter, so that an unknown or stale reading keeps it ineligible instead.

Examples: [`examples/config.example.json`](examples/config.example.json),
[`examples/repos.example.json`](examples/repos.example.json),
[`examples/private_terms.example.txt`](examples/private_terms.example.txt). Full reference:
[docs/configuration.md](docs/configuration.md).

## Reviewing without Claude

Grok Bot (`grok-bot`) is DLR's name for an optional human-operated Grok chat assistant used as an
orchestrator and manual review fallback, not an installed CLI worker or a required account.

Automatic stronger-model review currently tries Claude, then returns a manual packet labelled
`grok-bot`; that label does not require you to use Grok. A `role_order.judge` preference or setup judge
pin controls role-based work, not this automatic review dispatch. Supported alternatives are:

1. **Another configured worker as reviewer.** For example, merge this fragment into your configuration
   to use Codex with its live quota meter (install and sign in to Codex first):

   ```json
   {
     "worker_order": ["codex"],
     "quota": {"codex": {"enabled": true}}
   }
   ```

   Use a reviewer independent of the worker/model that produced the change. Read the job JSON's
   `review.prompt_file` and `worktree`, then substitute those paths below:

   ```sh
   llm-router run-task --worker codex --task-file /path/to/review-packet.md --cwd /path/to/job-worktree --allow-dirty --override-reason "independent review"
   llm-router jobs --job JOB_ID --verdict approve --reviewer codex --notes "Reviewed the diff and test evidence"
   ```

   Inspect the worker's verdict before recording it; use `reject` for defects. `run-task` does not
   record a job verdict automatically. If review changes the diff, re-run tests and re-queue the
   changed commit for review before recording a verdict on it.

2. **Human-only review and approval.** Keep your chosen coding workers and add this fragment to
   prevent automatic Claude execution (a setup profile must also enable your chosen workers):

   ```json
   {"never": ["claude"]}
   ```

   Inspect the saved packet, diff and test evidence yourself, then record your decision explicitly:

   ```sh
   llm-router jobs --job JOB_ID --verdict approve --reviewer human --notes "Reviewed the diff and test evidence"
   ```

   For a queued unit, record the out-of-band verdict with
   `llm-router units review --batch BATCH_ID --unit UNIT_ID --verdict approve`; this records reviewer
   `manual`. Use `reject` when appropriate. Publication still needs the separate human `approve`
   gate bound to the exact commit; recording a review never pushes or merges.

**When no automatic reviewer is available:** after successful tests and a local commit, `run-job`
returns JSON with `ok: true`, `status: "committed"`, `review_required: true`, and
`review.status: "pending"`, with no review verdict; the CLI exits 0. The packet path is in
`review.prompt_file`. This is a completed local job awaiting review, not a running or hung process.
Push remains blocked until an approving review is recorded. Queued units remain `needs_review`.
`llm-router doctor` warns when configured work needs review but Claude cannot run based on local
configuration, executable availability and cached meters; it does not probe reviewer sign-in.

The setup wizard removes disabled tools, including `grok-bot`, from worker, class and role lists.
There is no default worker order; choose only tools you have.

## Worker adapters

| Worker | Runs | Prompt delivery | Quota meter | Default |
|--------|------|-----------------|-------------|---------|
| `codex` | `codex exec -C <cwd> -s workspace-write -c approval_policy=never -c notify=[] -` | stdin | `codex app-server` `account/rateLimits/read` (official) | no default order; meter enabled |
| `grok-build` | `grok --prompt-file <0600 file> --cwd <cwd> --always-approve --no-subagents` | file | `/usage` screen of `grok dashboard` (experimental) | not ranked; meter off until enabled |
| `cursor` | `cursor-agent -p --force --trust --workspace <cwd> <pointer>` | pointer | `/usage` screen of `cursor-agent` (experimental, consulted only as fallback) | not ranked; meter off until enabled |
| `claude` | `claude -p --permission-mode acceptEdits` | stdin or pointer | none supported today (experimental `/usage` reader, unverified layout, off) | built-in, never auto-ranked; route to it via `unmetered_workers` |
| `developer` | POST to an OpenAI-compatible endpoint (e.g. local LiteLLM/Ollama) | request body | none | **off**: drafts only, `developer.enabled` + `endpoint` |

These flags give the worker autonomous write access inside the worktree. Review them in the config before
first use. Templates are plain argv lists in `run_task.commands`; placeholders are `{codex}`, `{grok}`,
`{cursor}`, `{claude}`, `{cwd}`, `{repo}`, `{prompt_file}`, `{prompt_pointer}`.
To block any CLI, list it in `never`. For example, `"never": ["claude"]` refuses `claude`, `claude-code` and custom workers whose executable basename is either, and shadows both on worker PATHs.

### Quota observers

An observer is any `module:function` returning
`{"evidence": {...} | null, "status": "ok" | "unknown", "reason": ..., "cli_version": ...}`; set it with
`quota.<worker>.observer`. The Grok Build and Cursor observers drive the vendor's **interactive usage screen**
in a pseudo-terminal (no prompt is sent, no model is called) and parse it strictly. They are opt-in and
labelled experimental: a UI change makes them return `unknown` (the worker becomes ineligible) rather than a wrong
number, and you are responsible for complying with each vendor's terms. Details:
[docs/observers.md](docs/observers.md).


## Local MCP server

Start `llm-router mcp` (or `dlr mcp`) to expose DLR over local stdio. It uses
the standard library and the same command paths as the CLI. The default tools are
`select_worker`, `quota_status`, `list_jobs`, `job_status`, `get_review`, `scan`,
`check`, and `list_pending_approvals`. Each returns `{ "exit_code": 0, "data": ... }`;
`data` is the command's JSON result, or the text table for `status`. Nonzero CLI
exits set MCP `isError`. Input/output JSON schemas are included in tool discovery.

This local stdio server has been verified with Codex and Cursor. Both connected,
listed the eight default read-only tools, did not expose `run_job`, `approve`,
`push`, or `merge`, and completed a read-only call. The Claude Code snippet
below is a setup example for the same command; that client has not been verified
yet.

Claude Code project configuration (`.mcp.json`):

```json
{
  "mcpServers": {
    "dlr": { "command": "llm-router", "args": ["mcp"] }
  }
}
```

Codex project configuration (`.codex/config.toml` in a trusted project). Do not
run `codex mcp add`, which writes to the global Codex config:

```toml
[mcp_servers.dlr]
command = "dlr"
args = ["mcp"]
```

Confirm the live connection with `/mcp` in the Codex TUI.

Cursor project configuration (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "dlr": { "command": "dlr", "args": ["mcp"] }
  }
}
```

If Cursor lists the server but shows no tools, enable the project `dlr` server
in Cursor's MCP settings.

Use an absolute executable path if the client does not inherit your shell's PATH.
To choose a DLR policy, put `--config` and `/absolute/path/to/policy.json` before
`mcp` in the args list.
Only the local policy can enable job execution:

```json
{ "mcp": { "enable_run_job": true } }
```

Without that boolean flag, `run_job` is absent and direct calls are refused.
When enabled, it retains CLI worker bans, pacing, quota evidence, worktree, test,
leak-scan and local-commit gates. Approval, push and merge are never exposed.
Pending approvals include a CLI command for a human to run; listing them cannot
record approval. `get_review` generates the CLI's evidence bundle and review cache
(including any configured screenshot command); `check` runs configured tests on
the gate's disposable copy, with stronger-model review only when requested.
These tools do not authorize publication. Every request is redacted and recorded
with the client/tool name in the existing `logs/setup-decisions.jsonl` decision log.

## Bring your own worker

Add a CLI using `workers.<name>`; explicitly list unmetered workers when there is no usage reader:

```json
{
  "worker_order": ["aider"],
  "workers": {"aider": {
    "command": ["aider", "--yes-always", "--no-auto-commits", "--no-gitignore", "--message-file", "{prompt_file}"],
    "prompt_delivery": "file"
  }},
  "unmetered_workers": ["aider"]
}
```

Check flags against your installed CLI version. See [worker examples](docs/workers.md) for aider,
aider with Ollama, opencode (argv privacy warning), and a custom quota command.

`llm-router init` detects binaries using PATH lookup only; it never runs them. In a terminal it asks for
preference order, explicit Claude opt-in (default No), and experimental meter opt-in (default No).
For scripts use `llm-router init --non-interactive --workers claude,codex,grok-build,cursor --meters claude,codex,grok-build,cursor`.
Without `--workers`, non-interactive init fails and lists detected CLIs. `--dry-run` prints configuration
without writes; `--force` backs up config.json to `config.json.bak-<timestamp>` before replacement.
Existing repos.json and private_terms.txt are always preserved. Workers without enabled meters are marked
unmetered and are not paced. Empty `worker_order` returns `worker: null`, `no_workers_configured`, with an init hint.

### `--worker` overrides

Applies equally to `run-task` and `run-job`; a forced worker has no failover.

| Rule | Forced `--worker X` behavior |
|------|-----------------------------|
| `worker_order`, `ineligible`, `consult: fallback` | Ignored; any defined worker can be forced, including outside the order. |
| `never`, including executable aliases | Refused, exit 3: `X is in never; remove it from never to use it`. |
| Full-size meter at `refuse_full_percent` | Refused; pacing cannot be overridden. |
| Unknown meter for full-size work | Refused unless X is in `unmetered_workers`. |
| Draft-size unknown meter | Allowed with an unpaced warning. |
| Forced worker fails | No failover to another worker. |
| Disabled in the setup profile | Refused, exit 2, before any work starts. |

Every `--worker` (and `run-job --orchestrator`) override is logged with `--override-reason` (or a default
reason) to `<state dir>/logs/setup-decisions.jsonl`, as are saved setup pins. See [docs/setup.md](docs/setup.md).

## Job flow

```bash
llm-router run-job --repo ~/code/my-app --task-file task.md      # worktree + branch + tests + local commit
llm-router review  my-app-20261018-101500                        # evidence bundle in <state>/logs/reviews/
llm-router approve my-app-20261018-101500 --action push  --sha 1a2b3c4d
llm-router push    my-app-20261018-101500                        # never force; opens a DRAFT PR
llm-router ci      my-app-20261018-101500 --watch
llm-router approve my-app-20261018-101500 --action merge --sha 1a2b3c4d
llm-router merge   my-app-20261018-101500                        # PR head must equal the approved SHA
llm-router jobs; llm-router cleanup --older-than 7d --dry-run
```

`run-task` exit codes: `0` ok, `1` worker/tests failed or leak-blocked, `3` refused before anything ran.
All commands print JSON.

Draft until a real run is recorded: [docs/demo.md](docs/demo.md).

## Quota pacing

- Each meter has a `usage_threshold_percent` (default 85): at or above it the worker is not selected.
- `run_task.pacing`: a warning at `warn_percent` (70) and a refusal of new **full-size** work at
  `refuse_full_percent` (85), including for a forced `--worker`. Draft-size runs may proceed with a warning.
- Cached readings are valid for `freshness_seconds`; `quota refresh` keeps them warm (codex every 5 min,
  grok every 15 min, cursor hourly by default) with exponential backoff on failures, and skips a pool at 100%
  until its reset. A forced worker reads only its own meter.
- Alerts (`<state>/logs/alerts.jsonl` + `ALERTS.md`): 70% warn, 85% stop, meter stale > 30 min, CLI version
  change, failed or leak-blocked job, CI result. They are deduplicated per meter, level and reset period.
  Optional macOS banner: `alerts.macos_notification`.

## Scheduling the quota refresh (optional)

- **macOS**: `llm-router install-agent` prints the LaunchAgent plist and the `launchctl` command (dry run);
  `install-agent --yes` writes and loads it. `uninstall-agent --yes` removes it.
- **Linux**: a systemd user timer ([contrib/systemd](contrib/systemd)) or cron:
  `*/5 * * * * llm-router quota refresh --once >/dev/null 2>&1`. See [docs/scheduling.md](docs/scheduling.md).

## Development

[Top-level task files](tasks/) record development work for this repository. The [vault](vault/)
is a template for router notes, not a required setup step. For the public tutorial use the separate
[sample tasks](examples/demo/tasks/) that the quickstart copies into its disposable repository.

```bash
python -m venv .venv && .venv/bin/pip install -e . pytest
source .venv/bin/activate
cd tests && python -m unittest discover -t . -s . -v
```

Tests use fake workers, fake `gh`, fixture screens and temp git repos only; they never call a real agent CLI
or the network. GitHub Actions (`.github/workflows/ci.yml`) runs `python -m unittest discover -t . -s . -v`
across Ubuntu and macOS (Python 3.10–3.13) plus a full-history `llm-router scan . --history` leak check on
every push and pull request with zero secrets required. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

Copyright (C) 2026 Abhirup Banerjee. Licensed under the GNU Affero General Public License v3.0 only
(AGPL-3.0-only), see [LICENSE](LICENSE) and [COPYRIGHT](COPYRIGHT). Contributions require agreeing to the
[Contributor License Agreement](CLA.md), see [CONTRIBUTING.md](CONTRIBUTING.md). Vendor CLIs are not bundled or
redistributed.

### Optional Stackwich verification

Any CLI worker can opt into the same in-session plan → execute → verify → review contract:

```json
{"workers": {"sample": {"command": ["sample-worker"], "stackwich": {"enabled": true, "supported": true}}}}
```

Both booleans default to false. Declare `supported` only for an adapter that can follow the
protocol. Enabled unsupported workers are marked `unsupported`, warn, and run normally.
Disabled workers receive no protocol prompt. Worker order and Claude Code enrollment remain opt-in.

A supported worker writes `.router-stackwich/report.json` with this structure:

```json
{"plan":{"files":["out.txt"],"steps":["Create out.txt"],"verification":[{"command":"test -f out.txt","expected":"exit 0"}]},"execute":{"changed_files":["out.txt"]},"verify":{"commands_run":[{"command":"test -f out.txt","exit_code":0}],"scope_check":"PASS","gate":"PASS"},"review":{"verdict":"APPROVE","items":[]},"cycles":1}
```

`run-job` requires PASS, APPROVE, exact planned/observed product paths, successful command evidence,
and a real configured router test command that passes. The router never executes report-provided
commands. Correction stays pinned to the same worker, with a maximum of two cycles regardless of
ordinary retry settings; `cycles` must match the current attempt. Unresolved failures become
`blocked_by_stackwich` and keep the worktree by default. Reports are excluded from commits and
retained in kept worktrees; other files in that directory remain subject to scope checks.

The final gate rejects changes to report evidence or product contents during router tests,
unexpected worker commits, and staged scope mismatches. Verified commits include
`Stackwich: verified`; summaries retain sanitized evidence and validation errors. These stages run
within the worker session, with independent router tests and scope checks; this is not independent
model review. Existing publication approvals still apply.
