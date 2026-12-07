# Bring any worker

You choose your own worker order. These config fragments are also packaged under
`src/llm_router/examples/workers/`; merge a fragment into `config.json` and add its worker to `worker_order`.
Flags must be checked against your installed CLI version before use.

## 1. Per-worker reference (meter source, cap, and class rank)

There is no default order: `worker_order` is empty until you set it (see the README's minimal config).
One example order, used by the maintainer, is
**Claude > Codex > Grok Build > Cursor > local (`nativ` / `aider-ollama`)**, with optional **Grok Bot**
as the last-resort orchestrator fallback. Grok Bot (`grok-bot`) means a human-operated Grok chat
assistant; no Grok chat account is required. Setup removes it from role lists when it is not enabled.

Claude has no supported meter today. Its experimental `/usage` reader (`llm_router.observers.claude:observe`)
is off by default and its screen layout is unverified, so list `claude` in `unmetered_workers` to route to
it (unpaced). A worker whose CLI is not installed reports `not installed (command '<name>' not found)`.

| Worker | Meter source | Default cap (`usage_threshold_percent`) | Concurrency cap | Class ranks (`feature` / `bugfix` / `review` / `mechanical` / `draft`) |
|---|---|---|---|---|
| `claude` | None supported today (experimental Claude Code `/usage` reader, off; use `unmetered_workers`) | 85% if the experimental reader is enabled (session & weekly; 5h < 80%) | 2–3 | 1st `feature`, 1st `bugfix`, 2nd `review`, 3rd `draft` |
| `codex` | ChatGPT Plus `codex app-server` `account/rateLimits/read` (`llm_router.observers.codex:observe`) | 85% (`primary` & `weekly`) | 2 | 4th `feature`, 3rd `bugfix`, 4th `review`, 2nd `mechanical` |
| `grok-build` | SuperGrok `grok dashboard` `/usage` + week-curve pacing (`llm_router.observers.grok_build:observe`) | 85% weekly (week-curve paced; 95% in last 24h) | 2 | 2nd `feature`, 2nd `bugfix`, 3rd `review`, 1st `mechanical` |
| `cursor` | Cursor Pro `cursor-agent` `/usage` (`llm_router.observers.cursor:observe`, `consult: "fallback"`) | 85% monthly (on-demand = $0) | 2 | 3rd `feature`, 4th `bugfix`, 3rd `mechanical` |
| `nativ` / `aider-ollama` / `developer` | Local server health (`/v1/models` or `/api/tags`) + RAM guard | Unmetered (local) | 1 (shared across all local models) | 4th `mechanical`, 1st `draft` (never `review`) |
| `grok-bot` | Manual/daily Settings -> Usage & Billing (`grok_bot.evidence`) | Week-curve paced, never banned | Serial fallback only (never in parallel pool) | 1st `review`, 2nd `draft`, last-resort fallback for all classes |

## Reviewing without Claude

You can use another configured worker to review the saved packet and explicitly record its verdict,
or review it yourself and record a human verdict. See the README's
[configuration snippets and commands](../README.md#reviewing-without-claude).
Automatic stronger-model review tries Claude then returns a manual packet labelled `grok-bot`;
role-based `judge` preferences below do not change that dispatch. A successful local `run-job`
returns `status: "committed"` and `review.status: "pending"` with exit 0 when no automatic reviewer
can run. Review is awaiting an explicit verdict; the process has finished, and push remains blocked.
`doctor` warns about missing automatic review using configuration, binaries and cached meters,
without probing sign-in. Human publication approval remains a separate gate for the exact commit.

## 2. Claude account safety rule and sign-in preflight

By default, sign-in preflight requires a personal Claude account. The job-time personal-account rule
is controlled separately by `claude_account_check.enabled` (opt-in).
Before every Claude job (when `claude_account_check` is enabled), `claude_account.check()` inspects the
signed-in profile (`~/.claude.json`) against the configured personal allowlist (`personal_domains` or
exact `personal_emails` outside the repo). Any mismatch or unreadable profile marks
`claude` ineligible for that job (`claude_account_<reason>`) and logs the reason. The check runs before
every job and is never cached across sessions.

For a personal account on a custom domain, merge this one-line configuration into your external router
configuration, replacing the synthetic address with your own:

```json
{"claude_account_check": {"personal_emails": ["me@personal.example"]}}
```

This exact-email allowlist applies to both checks; `claude_account_check.personal_domains` can allow
an entire personal domain instead. The usual personal domains (such as Gmail) remain allowed unless
you explicitly set `personal_domains`, which replaces the defaults (an empty list allows exact emails
only). Preserve any existing keys in `claude_account_check` when merging.

`claude_account_check.preflight` is a boolean that defaults to `true`, independently of `enabled`.
To disable only the preflight personal-account rule, merge this one-line configuration:

```json
{"claude_account_check": {"preflight": false}}
```

Live CLI sign-in and expiry checks still run. This option does not change the job-time account check:
when `enabled` is `true`, jobs still reject accounts outside the personal allowlist or unreadable profiles.

That profile check is not enough on its own: the saved email can still look personal after the live
Claude Code login has expired. Anthropic's ordinary `/login` has a fixed end date, and using Claude
Code does not extend it. Before an overnight lane, run `llm-router preflight` and fix any
failure using the reported guidance (or ask the human approver / repository admin for help)
before the run starts. The command:

- checks each cloud worker's live sign-in with a cheap CLI call (Claude: `claude auth status --text`
  plus `claude -p 'say ok' --max-turns 1`; Codex: `codex login status`; Cursor: `cursor-agent status`;
  Grok Build: `grok -p 'say ok' --max-turns 1`, because that CLI has no status subcommand);
- confirms Claude is on the personal allowlist unless `claude_account_check.preflight` is `false`;
- fails if Claude's earlier `Sign-in ends` date is within 48 hours (UTC midnight of that date), or if
  the status says the login may have ended;
- prints the result in plain words and exits non-zero when any worker fails, so you can fix the
  sign-in once before bed.

`run-job` and `run-task` run the same check before assigning a worker and skip (or refuse, if you
forced that worker) anyone who fails.

### Durable Claude token

`claude setup-token` issues a one-year OAuth token for headless use. Never put it in `config.json`,
`repos.json`, `.env`, a shell history, or chat. How you supply it depends on the operating system.

**macOS (keychain).** Store it in the login keychain as a generic password with service
`claude-code-oauth-token` and your Mac user as the account. When that keychain item exists, the
Claude worker's headless subprocess receives `CLAUDE_CODE_OAUTH_TOKEN` in its environment only,
read with `security find-generic-password -s claude-code-oauth-token -w`. The value is never
logged, never placed on argv, and never written to disk. If the item is absent, Claude uses the
ordinary `/login`.

**Linux and other Unix systems.** There is no keychain lookup; the router simply passes the variable
`CLAUDE_CODE_OAUTH_TOKEN` through to the Claude worker when it is already present in the environment the
router starts from (the default `claude` worker keeps `CLAUDE_`-prefixed variables; other workers have
them stripped). Pick one source for that variable:

- **A file readable only by you.** Save the token alone in a file outside every repository, for example
  under `~/.config/` in a directory of its own. Make the directory mode 700 and the file mode 600, owned
  by your user (`chmod 700` on the directory, then `chmod 600` on the file). In the shell or
  wrapper script that starts the router, export the variable with the file's contents as its value.
  A systemd `EnvironmentFile` cannot read that token-only file. It needs a separate file, also mode 600,
  with one line: the variable name, an equals sign, then the token.
- **A secret service.** On a desktop with GNOME Keyring or KWallet, store it with `secret-tool store`
  and have the wrapper export the output of `secret-tool lookup` at start time. A password manager CLI
  (`pass`, 1Password `op read`, and similar) works the same way.
- **An environment variable set by your CI or scheduler's secret store**, never written into a tracked file.

Do not put the export in a shared or world-readable profile file, and check that `ls -l` shows no group or
other permissions on the token file. When the variable is absent, Claude uses the ordinary `/login`.

The official `setup-token` token cannot be used with `--bare`, Remote Control, or claude.ai connectors.

## 3. Local models: example sizing (16 GB RAM, Apple Silicon M4)

The numbers below are **an example** from one 16 GB Apple Silicon M4 machine, not a requirement.
On a smaller machine (8 GB RAM) use a 7B or smaller model, for example `qwen2.5-coder:7b`
(about 5 GB) with `aider-ollama`, and keep `concurrency: 1`. Ollama and aider run on Linux and macOS;
steps marked **macOS only** do not apply elsewhere.

- **`aider-ollama`** (`src/llm_router/examples/workers/aider-ollama.json`): runs `aider` with
  `--model ollama_chat/qwen2.5-coder:14b` (~9 GB RAM); used for `mechanical` and `draft` tasks.
  **macOS only:** on macOS 27, install with `scipy>=1.16` (`uv tool install --force aider-chat --with 'scipy>=1.16'`).
- **`nativ`** (`io.github.blaizzy.nativ`), **macOS only (Apple Silicon)**: local MLX server exposing OpenAI- and Anthropic-compatible
  endpoints (`/v1/models`, `/v1/chat/completions`), tested with
  `mlx-community/Qwen2.5-Coder-14B-Instruct-4bit` (~9 GB RAM).
- **`developer`**: built-in OpenAI-compatible HTTP draft worker (`developer.enabled` + `developer.endpoint`)
  for short draft text (`<= draft_max_chars`).
- **Single-model RAM guard:** on the example 16 GB machine, only **one** `>=14B` local model may be loaded at a time
  (`concurrency: 1` across local workers). A second concurrent local job is refused/deferred with `local_busy`.
- **Hark (`com.harklabs.hark.mac`), macOS only:** local dictation and meeting transcription (`hark-mcp`), used only as a
  task-input source plugin (#19 / #76), **never** as a coding LLM worker.

## Local models on Linux

Ollama and aider provide a local coding path on Linux, including CPU-only machines with no GPU.
Start with **`qwen2.5-coder:1.5b` on 8 GB RAM or less**; its roughly 1 GB model download leaves
room for the OS and a short context. Keep other large applications closed, use small tasks and
`concurrency: 1`; available RAM and context length still limit what fits. CPU generation can be slow.
The 14B option needs about 9 GB for the model alone, so use at least 16 GB RAM for that option.
Nativ's preset is **macOS (Apple Silicon) only**; use `aider-ollama` on Linux.

### Install and choose a model

After installing DLR as described in the [README](../README.md#install), install Ollama and aider.
These commands download software; review the installers before running them. Install uv first if
you do not already have it, then install aider as an isolated tool:

```sh
curl -fsSL https://ollama.com/install.sh | sh
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install aider-chat
```

Open a new terminal if the installer added uv or aider to your shell path. Start the local server
with `ollama serve` in a separate terminal if the installer did not already start its service.
Pull the small default model:

```sh
ollama pull qwen2.5-coder:1.5b
```

Use the **small `aider-ollama` preset** below. `llm-router init --workers aider-ollama --non-interactive`
creates the packaged 14B preset in your external router configuration directory; for the small
model, replace its worker command with the following fragment. Merge the fragment into an existing
configuration rather than overwriting it. This local-only example disables automatic Claude execution
and leaves review to a human:

```json
{
  "worker_order": ["aider-ollama"],
  "never": ["claude"],
  "unmetered_workers": ["aider-ollama"],
  "workers": {
    "aider-ollama": {
      "command": ["aider", "--yes-always", "--no-auto-commits", "--no-gitignore",
                  "--model", "ollama_chat/qwen2.5-coder:1.5b", "--message-file", "{prompt_file}"],
      "prompt_delivery": "file"
    }
  },
  "run_task": {"concurrency": {"aider-ollama": 1}}
}
```

For a larger machine, pull the **14B option** instead:

```sh
ollama pull qwen2.5-coder:14b
```

Its matching preset is the packaged [aider-ollama.json](../src/llm_router/examples/workers/aider-ollama.json),
selected by the same init command. It uses `--model ollama_chat/qwen2.5-coder:14b`.
If you already applied the small preset, replace only that model argument to switch to 14B.
Do not load both models at once. No cloud sign-in is needed for either preset.

**Keep aider's history out of commits.** Aider writes its chat transcript and input history to
`.aider*` files in the job worktree, and both presets pass `--no-gitignore`, so aider does not ignore
them for you. `run-job` commits every untracked file that Git does not ignore. Before the first job in
any repository, add `.aider*` to its `.gitignore` (and commit that) or to its local
`.git/info/exclude`, which Git also applies to the router's job worktrees. The demo below does the latter.

Run `ollama list` and `llm-router doctor` before dispatch. Doctor reports an install hint when a
configured local worker's executable is missing. It also checks the Ollama endpoint (by default
`http://127.0.0.1:11434/api/tags`) and the model named by `--model`: `server_not_running` means
start Ollama with `ollama serve`; `model_not_present` means run the matching `ollama pull` above.
An explicit worker `base_url`, or the parent shell's `OLLAMA_API_BASE`, can select another endpoint.

### Run a local-only demo task

From the DLR checkout, create the demo's tiny calculator repository in a fresh temporary directory.
Use the normal setup mode below, which leaves the task for the real model to solve; the README's
`--quickstart` mode already solves it with a deterministic worker. Setup also creates disposable
local clones for the other demo examples; no cloud worker runs here. The second command keeps
aider's history files out of the job's commit.

```sh
sh examples/demo/setup.sh /tmp/dlr-linux-demo/sample
echo '.aider*' >> /tmp/dlr-linux-demo/sample/.git/info/exclude
llm-router doctor
llm-router run-job --repo /tmp/dlr-linux-demo/sample --task-file /tmp/dlr-linux-demo/sample/tasks/negate.md --worker aider-ollama --override-reason "local-only Linux demo" --size draft --test-cmd "python3 -m unittest discover -s tests -v"
```

The task asks the local model to add `negate(a)` and `test_negate`; `negate(3)` should return `-3`.
Expected successful job output is JSON with `status: "committed"`, `tests_status: "passed"`,
`leak_check.status: "clean"`, and a local `router/*` branch, commit and worktree path. Model output
varies: a test failure or refusal is not a completed demo. Nothing is pushed.

**Local output always requires review, so a reviewer must exist:** an independent configured
worker/model or a human. For this local-only route, you are the human reviewer. With Claude disabled,
a successful run exits 0 with `review_required: true` and `review.status: "pending"`; the process has
finished and the change awaits your verdict. Read `review.prompt_file`, inspect the diff in `worktree`
and the test evidence, then record your actual verdict using the
[Reviewing without Claude](../README.md#reviewing-without-claude) human-review commands. A pending
review does not permit publication; publication approval is a separate step.

Open work remains visible in [#14](https://github.com/ovhirup/dynamic-llm-router/issues/14),
[#16](https://github.com/ovhirup/dynamic-llm-router/issues/16),
[#17](https://github.com/ovhirup/dynamic-llm-router/issues/17) and
[#18](https://github.com/ovhirup/dynamic-llm-router/issues/18).

## 4. Packaged worker presets

- [aider](../src/llm_router/examples/workers/aider.json): `aider --yes-always --no-auto-commits --no-gitignore --message-file {prompt_file}`;
  file delivery, explicitly unmetered.
- [aider with Ollama](../src/llm_router/examples/workers/aider-ollama.json): adds `--model ollama_chat/qwen2.5-coder:14b`;
  allows parent `OLLAMA_API_BASE` plus essential environment variables, explicitly unmetered.
- [Nativ](../src/llm_router/examples/workers/nativ.json) (**macOS (Apple Silicon) only**): aider against a local [Nativ](https://github.com/Blaizzy/nativ)
  (`io.github.blaizzy.nativ` 0.4.3) MLX server through its OpenAI-compatible API:
  `aider ... --openai-api-base {base_url}/v1 --model openai/{model} --message-file {prompt_file}`;
  file delivery, `concurrency: 1`, explicitly unmetered. Worker fields:
  - `base_url` (default `http://127.0.0.1:8080`): an `http://` or `https://` URL; expands `{base_url}`.
  - `model` (default `mlx-community/Qwen2.5-Coder-14B-Instruct-4bit`): non-empty; expands `{model}`.

  Both are stored as `run_task.local_models.<name>`. Before a worker with a `base_url` is marked eligible,
  selection GETs `<base_url>/v1/models` (2 s timeout, no proxies, no redirects). An unreachable server,
  non-200 reply or invalid JSON gives reason `server_not_running`; a model missing from `data[].id`
  (exact or `/`-suffix match) gives `model_not_present`. Tested with
  `mlx-community/Qwen2.5-Coder-14B-Instruct-4bit`, which uses about 9 GB of RAM on a 16 GB M4 Mac;
  start Nativ and load the model before routing work to it.
- [opencode](../src/llm_router/examples/workers/opencode.json): `opencode run {prompt}`, explicit arg delivery.
  Warning: prompt passed in argv: visible to other local users in the process list.
- [custom quota command](../src/llm_router/examples/workers/custom-with-quota.json): made-up sample-worker usage command,
  named percent regex, monthly window, timeouts and freshness. Replace it with your own CLI.

## Role-based routing & direct Claude Code tips (#135)

DLR can split work by role (`--role {planner,coder,searcher,judge,advisor}`):
- `planner`, `judge`, and `advisor` route to the strongest available worker (`claude > grok-build > codex`).
- `coder` routes to the next worker with budget (`codex > grok-build > cursor > claude > aider-ollama`).
- `searcher` routes to local/cheaper workers first (`aider-ollama > developer > cursor`).
- When a `coder` hits repeated identical errors or a loop, DLR escalates a transcript summary to the `advisor` role and feeds its guidance back to the `coder`.
- For direct interactive Claude Code sessions, use `/model opusplan` (Opus plans, Sonnet executes), delegate file/codebase searches to a Haiku subagent (`CLAUDE_CODE_SUBAGENT_MODEL=haiku`), and keep autocompact enabled so long transcripts never burn Opus quota.

`llm-router init --workers aider,opencode --non-interactive` installs the selected presets and marks workers
without enabled meters unmetered (not paced). An installed Ollama CLI offers the `aider-ollama` preset;
it still requires `aider` and a configured local model. No detection step executes a CLI.

## Single local model guard (`local_busy`)

On the example 16 GB machine, two >=14B local models do not fit at once, so the router never runs two local model
jobs concurrently. Use a smaller model on a machine with less RAM (see the example sizing above). Local model workers are `developer`, `aider-ollama`, `nativ` and `local`, plus any worker
whose name starts with `aider-ollama` or `nativ`. Besides its own `run_task.concurrency` slot, every local
model job takes an exclusive, non-blocking flock on `local_model.lock` under `run_task.slot_dir` (shared
across all router processes, released when the job ends or its process exits).

If another local model job already holds that lock, the worker is skipped with the warning
`<worker> skipped: local_busy (another local model job is running)` and the run fails over to the next
eligible worker. If no other worker can run, the job is refused with
`local_busy: another local model job is already running` and reason `local_busy`. The wave runner defers
such units (`deferred_slot_full`). Remote workers are never affected.

See [configuration](configuration.md) for safe environment allowlists, cwd constraints, success checks,
command quota settings and forced-worker semantics. All workers retain denylist shims and leak checks.
