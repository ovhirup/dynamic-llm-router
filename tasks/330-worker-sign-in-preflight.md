# Task: Overnight pre-flight for worker sign-ins, and a durable Claude Code login

Issue: https://github.com/ovhirup/dynamic-llm-router/issues/330
Related: #22 (personal-account check). Not a duplicate of #131.

Base: origin/main c91987a6c568e43c2c14a7be3884ead92a5a94fb
Branch: feat/330-worker-sign-in-preflight-20261129

## Done-check

- [ ] A documented pre-flight, run before an overnight lane and before each Claude job, that checks live sign-in (for Claude: `claude auth status --text` plus a cheap `claude -p` or equivalent), never tokens, and confirms the personal account only.
- [ ] If a worker’s sign-in has expired, or Claude’s earlier “Sign-in ends” date is within 48 hours, the lane does not assign that worker and asks the owner once before the run.
- [ ] A preflight command (e.g. `llm-router preflight`) that checks each worker’s live sign-in with a cheap call plus the personal-account check, flags Claude’s sign-in end within 48h (from `claude auth status --text`), and exits non-zero with plain-words output. The overnight lane / `run-job` should call it before assigning a worker and skip any worker that fails.
- [ ] When a keychain item `claude-code-oauth-token` exists, the Claude worker’s headless subprocess gets `CLAUDE_CODE_OAUTH_TOKEN`, read via `security find-generic-password -s claude-code-oauth-token -w` and injected only into that child env. It is never logged, never in argv, and never written to disk. Fall back to the normal login when the item is absent.
- [ ] Optional durable path: support Anthropic’s `claude setup-token` one-year token, stored only in the macOS keychain or the existing private secret store, never printed, never written to `config.json` / `repos.json` / `.env`.
- [ ] Tests with fakes, 0 skipped; no secrets in logs or fixtures.
- [ ] Related: #22. Not a duplicate of #131.

## Constraints

- Never read, print, or log token values. Tests use fakes only; never call real `security ... -w` against a live item in tests.
- Do not edit config.json, repos.json, .env, docs/pacing.md, src/llm_router/pacing.py, tests/test_pacing.py.
- Personal Claude account only (reuse `claude_account.check()`).
- No helper scripts, no *.orig or *.rej.
- Full suite on the Mac: Python 3.12, plain OK, 0 skipped.

## Notes for the author

Existing `claude_account.check()` only reads email/org from `~/.claude.json` and can still say "personal" after the live OAuth session has expired. Preflight must do a live check.

`claude auth status --text` looks like:

    Login method: Claude Pro account
    Organization: Example
    Email: user@example.com
    Sign-in ends: between 2026-12-24 and 2026-12-27 (2026-12-27T02:18:14.144Z)

Treat the earlier date as the end to warn against. "any day now" / "may have ended" / expired errors fail the Claude worker.

Keychain read command (never log stdout): `security find-generic-password -s claude-code-oauth-token -w`
