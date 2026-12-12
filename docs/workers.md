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

Only the personal Claude Pro account is allowed; an employer account is never used for routed jobs.
Before every Claude job (when `claude_account_check` is enabled), `claude_account.check()` inspects the
signed-in profile (`~/.claude.json`) against the configured personal allowlist (`personal_domains` or
exact `allowed_emails` outside the repo). Any mismatch, employer domain, or unreadable profile marks
`claude` ineligible for that job (`claude_account_<reason>`) and logs the reason. The check runs before
every job and is never cached across sessions.

That profile check is not enough on its own: the saved email can still look personal after the live
Claude Code login has expired. Anthropic's ordinary `/login` has a fixed end date, and using Claude
Code does not extend it. Before an overnight lane, run `llm-router preflight` and fix any
failure with the owner before the run starts. The command:

- checks each cloud worker's live sign-in with a cheap CLI call (Claude: `claude auth status --text`
  plus `claude -p 'say ok' --max-turns 1`; Codex: `codex login status`; Cursor: `cursor-agent status`;
  Grok Build: `grok -p 'say ok' --max-turns 1`, because that CLI has no status subcommand);
- confirms Claude is the personal account;
- fails if Claude's earlier `Sign-in ends` date is within 48 hours (UTC midnight of that date), or if
  the status says the login may have ended;
- prints the result in plain words and exits non-zero when any worker fails, so you can fix the
  sign-in once before bed.

`run-job` and `run-task` run the same check before assigning a worker and skip (or refuse, if you
forced that worker) anyone who fails.

### Durable Claude token

`claude setup-token` issues a one-year OAuth token for headless use. Store it only in the macOS
login keychain as a generic password, service `claude-code-oauth-token`, account = your Mac user.
Never put it in `config.json`, `repos.json`, `.env`, or chat. When that keychain item exists, the
Claude worker's headless subprocess receives `CLAUDE_CODE_OAUTH_TOKEN` in its environment only,
read with `security find-generic-password -s claude-code-oauth-token -w`. The value is never
logged, never placed on argv, and never written to disk. If the item is absent, Claude uses the
ordinary `/login`. The official `setup-token` token cannot be used with `--bare`, Remote Control,
or claude.ai connectors.

## 3. Local models and 16 GB RAM notes (Apple Silicon M4)

- **`aider-ollama`** (`src/llm_router/examples/workers/aider-ollama.json`): runs `aider` with
  `--model ollama_chat/qwen2.5-coder:14b` (~9 GB RAM); used for `mechanical` and `draft` tasks.
  On macOS 27, install with `scipy>=1.16` (`uv tool install --force aider-chat --with 'scipy>=1.16'`).
- **`nativ`** (`io.github.blaizzy.nativ`): local MLX server exposing OpenAI- and Anthropic-compatible
  endpoints (`/v1/models`, `/v1/chat/completions`), tested with
  `mlx-community/Qwen2.5-Coder-14B-Instruct-4bit` (~9 GB RAM).
- **`developer`**: built-in OpenAI-compatible HTTP draft worker (`developer.enabled` + `developer.endpoint`)
  for short draft text (`<= draft_max_chars`).
- **Single-model RAM guard:** on a 16 GB machine, only **one** `>=14B` local model may be loaded at a time
  (`concurrency: 1` across local workers). A second concurrent local job is refused/deferred with `local_busy`.
- **Hark (`com.harklabs.hark.mac`):** local dictation and meeting transcription (`hark-mcp`), used only as a
  task-input source plugin (#19 / #76), **never** as a coding LLM worker.

## Local models on Linux

For a small draft on a Linux machine without a GPU, try Aider with a local Ollama
model. No AI provider sign-in is needed for this route. This is separate from the
[deterministic quickstart](../README.md#quickstart-no-ai-account-needed), which
does not download or run a model. Nativ is for macOS on Apple Silicon, not Linux.

### Install and choose a model

1. Install DLR from the [README](../README.md#install) and keep its virtual
   environment active.
2. Install Ollama using the [official Linux instructions](https://docs.ollama.com/linux).
   Run `ollama list` to check that the server is reachable. If you did not start
   a service, run `ollama serve` in another terminal.
3. Install Aider in its own tool environment using the
   [Aider installation guide](https://aider.chat/docs/install.html). For example,
   with uv installed: `uv tool install --python 3.12 aider-chat`.
   Check that `aider --version` works in the same terminal as DLR.
4. Pull the small model first:

   ```sh
   ollama pull qwen2.5-coder:1.5b
   ```

   The [Ollama catalog](https://ollama.com/library/qwen2.5-coder) lists this
   download at about 1 GB. That is disk size, not a RAM or speed guarantee.
   `ollama pull qwen2.5-coder:14b` is the larger option (about 9 GB on disk)
   and matches the packaged Aider/Ollama preset without a model-name edit.

### Run one local draft

Use a fresh terminal so the temporary router settings do not replace your normal
ones. Start in the DLR source checkout with its virtual environment active.
The commands below use the small model. On a new machine, make sure Git can
create a commit with your configured name and email.

```sh
demo_dir="$(mktemp -d)"
unset LLM_ROUTER_CONFIG
export LLM_ROUTER_CONFIG_DIR="$demo_dir/router-config"
export LLM_ROUTER_STATE_DIR="$demo_dir/router-state"
export OLLAMA_API_BASE=http://127.0.0.1:11434

llm-router init --workers aider-ollama --non-interactive
python3 - "$LLM_ROUTER_CONFIG_DIR/config.json" <<'PY'
import json
from pathlib import Path
import sys

path = Path(sys.argv[1])
policy = json.loads(path.read_text())
command = policy["workers"]["aider-ollama"]["command"]
command[command.index("--model") + 1] = "ollama_chat/qwen2.5-coder:1.5b"
command.extend(["--no-analytics", "--no-check-update"])
path.write_text(json.dumps(policy, indent=2) + "\n")
PY
llm-router doctor
ollama list

sh examples/demo/setup.sh "$demo_dir/sample"
printf '%s\n' '.aider*' >> "$demo_dir/sample/.git/info/exclude"
llm-router run-job --repo "$demo_dir/sample" \
  --task-file "$demo_dir/sample/tasks/negate.md" --size draft \
  --test-cmd 'python3 -m unittest discover -s tests -v'
```

For 14B, change the model in the snippet to `ollama_chat/qwen2.5-coder:14b`;
leave the two Aider flags in place. If the first job works, expect a passing test
result and a local `router/*` commit. Keep Aider's local history out of the
commit using the sample's exclude rule above. A small model can fail to produce
the requested edit; inspect the job result and test output rather than assuming
success. First-run time depends on the download, model load and CPU. If DLR
reports `local_busy`, wait for the other local-model job to finish before retrying.

Inspect the diff and test output yourself. The local worker does not supply an
independent review; follow [Reviewing without Claude](#reviewing-without-claude)
where a recorded verdict is required. This example does not push anything.

Related work: [Aider/Ollama reliability](https://github.com/ovhirup/dynamic-llm-router/issues/14),
and issues [#16](https://github.com/ovhirup/dynamic-llm-router/issues/16),
[#17](https://github.com/ovhirup/dynamic-llm-router/issues/17) and
[#18](https://github.com/ovhirup/dynamic-llm-router/issues/18).

## 4. Packaged worker presets

- [aider](../src/llm_router/examples/workers/aider.json): `aider --yes-always --no-auto-commits --no-gitignore --message-file {prompt_file}`;
  file delivery, explicitly unmetered.
- [aider with Ollama](../src/llm_router/examples/workers/aider-ollama.json): adds `--model ollama_chat/qwen2.5-coder:14b`;
  allows parent `OLLAMA_API_BASE` plus essential environment variables, explicitly unmetered.
- [Nativ](../src/llm_router/examples/workers/nativ.json): aider against a local [Nativ](https://github.com/Blaizzy/nativ)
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

A 16 GB RAM machine cannot hold two >=14B local models at once, so the router never runs two local model
jobs concurrently. Local model workers are `developer`, `aider-ollama`, `nativ` and `local`, plus any worker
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
