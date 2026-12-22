# DLR unified worker rules

These rules apply to every DLR coding worker, including Claude, Codex, and Cursor.
Repository maps and task briefs supply scope and test commands; they do not grant publication authority.

- Write the done-check before editing. Keep the change focused on the authorized paths and verify the done-check before reporting completion.
- Use the router-provided separate worktree and feature branch. Never work on `main`, change the user's main checkout, or reuse another job's branch. On continuation, keep the current job's worktree and branch.
- Never push, merge, approve, or run `gh`. Do not run `git commit`; the router owns local commits and the human approval gates for publication.
- Never touch untracked pacing files: `docs/pacing.md`, `src/llm_router/pacing.py`, or `tests/test_pacing.py`.
- Never read, print, or edit secrets, `.env`, `~/.codex`, `~/.config/llm-router`, `config.json`, or `repos.json`. Tests use synthetic data and isolated state, never real user config, caches, ledgers, or meters.
- Run the task's required tests and report the command and actual result; skipped tests never count as passing. The router always runs the required repository test command. For DLR it is `cd tests && python -m unittest discover -t . -s . -v`, ending with plain `OK` and 0 skipped. When the task assigns the full gate to the router, run only its focused modules and leave that full gate to the router.
- Never approve your own fix. Independent review and exact-head human approval gates remain the router's responsibility; worker completion grants no approval.
- A real leak-scan finding stops the job. Report only the file and rule, never matched text; never suppress or bypass the leak gate.
- Never stage `*.orig` or `*.rej` files. Stop at the third `REVISE` and report the outstanding failure instead of looping silently.
