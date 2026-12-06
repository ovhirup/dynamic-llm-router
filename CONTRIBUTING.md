# Contributing

Thanks for helping. Small, focused pull requests are easiest to review.

## Contributor License Agreement

All contributions require agreeing to the [Contributor License Agreement](CLA.md) (CLA). You keep the copyright in
your work; the CLA gives the maintainer, Abhirup Banerjee, a broad licence to use, sublicense and relicense it, so
the project's licensing can stay flexible. The CLA is a template pending legal review.

To agree, tick the CLA box in the pull request template, or post this comment on your pull request from the
GitHub account that authored the commits:

> I have read the CLA and agree.

Pull requests without this statement will not be merged. Agreeing once covers later pull requests from the same
account unless the CLA changes. DLR is licensed under AGPL-3.0-only, see [LICENSE](LICENSE) and [COPYRIGHT](COPYRIGHT).

## Setup

```bash
python -m venv .venv
.venv/bin/pip install -e . pytest
source .venv/bin/activate
cd tests && python -m unittest discover -t . -s . -v
```

The last line is the exact command CI runs. Activate the venv first so `python` is the one with the editable install. `pytest` is installed alongside because the gate tests import it; without it the full suite fails with "No module named pytest" (CI installs `. pytest` too).

At this snapshot the macOS suite runs 1,534 tests in about 8 minutes and ends with plain `OK` and zero skipped. On Linux the same tree runs 1,533 tests, skips 1, and also takes about 8 minutes. The skipped test is the macOS-only `caffeinate` wrapper, and it is skipped on every platform other than macOS. That Linux skip is tracked separately and does not change the macOS gate.

Collecting that suite imports `test_check`, which clears inherited `GIT_*` variables that select a repository or inject Git config, before any test body runs. Importing the `tests` package clears the same variables at import. A test may still set Git variables inside a case. A one-module run that never imports `test_check` or the `tests` package is not covered by that scrub.

`llm-router check --review` refuses both kinds of override: repository-location variables such as `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE`, and every `GIT_CONFIG_*` variable, including numbered keys and values that Git's own list omits. The refusal names the variables and does not include their values. A check without `--review` still strips only Git's repository-local names from the commands it runs, so `GIT_CONFIG_GLOBAL` alone does not refuse the command. Clear the named variables before requesting a review.

No third-party runtime dependencies, please. Anything new should work with the Python 3.10 standard library.

## Ground rules

- **Tests use fakes only.** Never call a real agent CLI, a real model, GitHub or the network from a test.
  Use the fake worker scripts, fake `gh` and fixture screens in `tests/`.
- **Unknown, not wrong.** A quota observer that is unsure must return `status: "unknown"` with a reason code.
  Never invent or extrapolate a percentage.
- **No secrets, no personal data.** No real keys, account ids, emails, home paths or private project names in code,
  tests, fixtures or commit messages. Run `llm-router scan . --history` before opening a PR. Fixture
  screens must be scrubbed captures.
- **Safety defaults stay safe.** New workers and observers are off by default. Prompts never go in argv.
  Don't read credential files, keychains or cookies, and don't call undocumented billing endpoints.
- **Link issues honestly.** `Closes #N` only when the PR meets the issue's whole done-check; otherwise `Related: #N`.
- Keep the gate strict: no force push, `--admin`, `--auto` or branch deletion paths.

## Adding a worker

1. Add a command template under `run_task.commands.<worker>` and a `prompt_delivery` (`stdin`, `file` or `pointer`).
2. Add a timeout and stall entry.
3. Add a quota observer (or document that the worker must be listed in `unmetered_workers`).
4. Add tests with a fake binary.

## Adding a quota observer

Write a function `observe(config: dict) -> dict` returning
`{"evidence": {...} | None, "status": "ok" | "unknown", "reason": str | None, "cli_version": str | None}`.
Put any subprocess call behind `llm_router.observers.common.run_capture` / `capture_pty` so timeouts kill the
process group. Add a scrubbed fixture and parser tests, including a malformed-screen test that yields `unknown`.
See [docs/observers.md](docs/observers.md).

## Releases

Update `CHANGELOG.md` and `src/llm_router/__init__.py`, then tag `vX.Y.Z`.
