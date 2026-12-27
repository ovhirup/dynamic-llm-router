# Standing Decisions

Dated log of binding engineering and operational rules for Dynamic LLM Router (DLR).

- **2026-10-18 — Worktree isolation & human gate:** Every `run-job` runs in a fresh worktree on its own branch; `push` and `merge` need explicit human approval for the exact head SHA (`src/llm_router/pr_gate.py`).
- **2026-10-31 — Tests never skip:** Every job and PR must run the repository test suite (`cd tests && python -m unittest discover -t . -s . -v`), and skipped tests never count as passing.
- **2026-10-31 — Live-budget worker order & pacing:** Worker eligibility comes from fresh meter readings (`claude > codex > grok-build > cursor > local`); `grok-bot` is never in the parallel pool and acts only as last-resort fallback.
- **2026-10-31 — Zero secrets in repo or logs:** All worker outputs, handoff notes, and job summaries pass through `security.redact` and `security.leak_check`. Never read or modify `.env`, `~/.codex`, `~/.config/llm-router`, `config.json`, or `repos.json`.
- **2026-11-01 — Untracked pacing files untouched:** Leave untracked `docs/pacing.md`, `src/llm_router/pacing.py`, and `tests/test_pacing.py` untouched unless explicitly requested.
- **2026-11-01 — Dynamic orchestrator (#120):** Whoever receives the prompt orchestrates; DLR hands off when the active orchestrator's budget runs low without requiring manual strategy-doc edits.
- **2026-11-02 — Setup profile is separate and opt-in (#210):** `llm-router setup` writes only `<config dir>/setup.json` (backup first), layered over `config.json`, which it never edits. Setup chooses candidates and pins; #208 still orders them. Every override and orchestrator switch is logged with its reason, and a caller switch needs confirmation or a saved policy.
- **2026-11-05 — Structured outputs (#237):** Worker reports, judge verdicts, and live unit reviews share one JSON Schema (`structured_outputs`, v1). Invalid output gets one format repair, then fails; repair uses no product retry.
- **2026-11-13 — Deleted private-term paths still block check (#287):** Deleting a file whose name contains a private term still blocks `llm-router check`; deletions are scanned (no `--diff-filter=d`).
- **2026-11-04 — Judge isolation (#228):** Fail closed without containers: macOS `sandbox-exec` and Linux Landlock keep the private tree and verdict paths separate; only the runner reads the nonce-gated verdict after exit.

- **2026-11-28 — Independent review before merge:** Merge needs another worker's review, the full suite with 0 skips on the exact head, and SHA-bound owner approval. Workers never push, merge or approve. Config, secrets and irreversible actions need owner approval.
- **2026-12-05 — Overnight runs and refill windows (#339):** Headless `run-job` without `--worker` takes scoped Ready items, P1 bugs first. Dry-run default; live opt-in (#340/#353). Refill preference (#342); log worker, job id, issue, commit and tests, no secrets (#341).
- **2026-12-27 — Workflow cleanup (#593):** One open DLR PR per issue; revision runs reuse the open PR branch; opt-in open-PR cap off by default. PR CI ~6 jobs in `ci.yml`; full matrix in `ci-nightly.yml`. Reviewers get staged implementer evidence before `dispatch_review`. Staged FF-only pre-push: `scripts/pre-push-guard.staged` (rollback via `scripts/pre-push-guard.rollback` and a local hook backup kept outside the repo).
