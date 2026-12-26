# Lessons learned

A living run-retrospective log for workers and contributors. Read before starting work;
add concrete lessons from successes, delays, and failures through the normal branch and
PR, within authorized scope, with non-author review and human merge approval. Record
observed causes, distinguish proposed prevention from shipped fixes, and link evidence.
Never include private terms, secrets, or local user paths. Existing review, test, leak,
scope, push and merge gates remain binding; see [standing decisions](decisions.md).

Entry format: **Date | Incident/Signal | Root Cause | Guardrail/Fix** (linked to PR/issue).
Append dated rows; the prompt loader selects five newest rows, with later rows first on
the same date. Keep incident and guardrail text short so the bounded worker excerpt is useful.

## Architecture & Settled Decisions

- **Deterministic code routes; LLMs execute inside each step.** CI concurrency/reruns,
  idle PR watchdogs, runner auto-refresh, orphan-commit checks and completion handoffs
  are state transitions in code, never LLM memory ([#539](https://github.com/ovhirup/dynamic-llm-router/issues/539), [#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)).
- **Inner loop vs outer loop.** Mechanical retries, test gates and cross-model revise
  rounds stay in the autonomous inner loop. Escalate to the human only for scope,
  tradeoffs, security/config gates or revise caps ([#541](https://github.com/ovhirup/dynamic-llm-router/issues/541)).
- **Scope-tuned ceremony.** A fast PR gate on every push; the full 21-job matrix
  nightly and on main ([#542](https://github.com/ovhirup/dynamic-llm-router/issues/542)).
- **Delete before optimizing.** Keep guardrails compact and evidence-based from real
  runs; skip heavy multi-stage bureaucracy. Every weekly Sunday audit reviews this
  log and proposes 1–2 concrete simplifications ([#541](https://github.com/ovhirup/dynamic-llm-router/issues/541)).

These record direction, not permission to bypass a gate or a claim that the linked work
has shipped. Keep binding rules in [docs/decisions.md](decisions.md); reconcile changes
through normal review instead of creating conflicting rules here.

## Run retrospectives

| Date | Incident/Signal | Root Cause | Guardrail/Fix |
| --- | --- | --- | --- |
| 2026-12-26 | Cross-PR Actions cancellations stalled 4-gate merges. | CI concurrency crossed PR boundaries. | Isolate concurrency; rerun automatically with backoff and a cap ([#539](https://github.com/ovhirup/dynamic-llm-router/issues/539)). |
| 2026-12-26 | Test fixture strings tripped private-term leak checks. | Fixtures reused sensitive vocabulary. | Use neutral synthetic fixtures; scan new tests without weakening leak rules ([#541](https://github.com/ovhirup/dynamic-llm-router/issues/541)). |
| 2026-12-26 | Non-author cross-model review caught core.hooksPath non-directory edge cases. | A single worker missed boundary behavior. | Preserve independent cross-model review and test reported edge cases ([#541](https://github.com/ovhirup/dynamic-llm-router/issues/541)). |
| 2026-12-26 | 21-job PR CI created 30–45 minute wave bottlenecks. | Four Python versions ran on slow macos-latest runners for every PR. | Keep PRs lean; move the full matrix to nightly/main ([#542](https://github.com/ovhirup/dynamic-llm-router/issues/542)). |
| 2026-12-26 | A stale lane runner silently excluded Cursor from judge order. | The runner stayed pinned to an old commit until manually refreshed. | Detect runner drift and auto-refresh before dispatch ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)). |
| 2026-12-26 | Completed worker commits for #513, #514 and #519 had no PR. | Orphaned local commits remained unpushed. | Check for orphan commits and surface them through authorized publication gates ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)). |
| 2026-12-26 | Codex CLI 0.165.0 had tool-host timeouts; 0.180.0 resolved them. | Worker CLI version drift. | Add a fast CLI health/version pre-flight ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)). |
| 2026-12-26 | Downstream orchestrators needed manual pings. | Cross-orchestrator completion handoffs were missing. | Emit structured completion events on PR open, CI green and merge ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)). |
| 2026-12-26 | #538 macOS Python 3.11 was cancelled again without a runner; attempt 5 reran at 23:57 IST. | CI cancellation could stall the review/merge wave without executing a job. | Use capped backoff reruns and a smaller PR gate ([#539](https://github.com/ovhirup/dynamic-llm-router/issues/539), [#542](https://github.com/ovhirup/dynamic-llm-router/issues/542)). |
| 2026-12-26 | U521H (#521), job dlr-day-1-20261226-213404, blocked at 21:49:59 IST with rc=3 and no result; noticed about two hours later. | Failure notification was delayed. | Send immediate completion/failure handoffs ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)); retain retry context ([#545](https://github.com/ovhirup/dynamic-llm-router/issues/545)). |
| 2026-12-27 | Dashboard countdown jumped backwards on repeated refreshes of an unchanged snapshot (#535). Codex and independent Claude review both caught it before public launch. | Refreshes reused the original seconds_to_reset. | Use absolute timestamps; test unchanged/stale refreshes. Track every deferred non-blocking review finding ([#544](https://github.com/ovhirup/dynamic-llm-router/issues/544)). |
| 2026-12-27 | Workers did not automatically read lessons before this log and its instruction references were merged. | Recording knowledge alone did not deliver it to workers. | Inject current lessons into implementation/review tasks; read first and improve from successes, delays and failures ([#541](https://github.com/ovhirup/dynamic-llm-router/issues/541)). |
| 2026-12-27 | Runner refresh still did not enable Cursor reviews. | A saved setup profile silently overrode new judge defaults. | Verify effective settings after refresh and detect stale overrides ([#546](https://github.com/ovhirup/dynamic-llm-router/issues/546)). |
| 2026-12-27 | A timed-out job retried on an existing branch failed with rc=3. | Retry did not resume the saved branch/worktree safely. | Save partial work and acceptance-check evidence so another worker can continue instead of restarting ([#545](https://github.com/ovhirup/dynamic-llm-router/issues/545)). |
| 2026-12-27 | U539, Codex job dlr-day-3-20261227-001057, stopped twice opening a command-service session; no changes or tests, same_failure_twice. Stacked #542 was held too. | Repeated worker tool-host infrastructure failure. | Switch to another paid worker; classify as infrastructure, not a code failure ([#539](https://github.com/ovhirup/dynamic-llm-router/issues/539)). |
| 2026-12-27 | U541 never started; class docs was rejected. | Unit class was not validated before dispatch. | Validate accepted classes: feature, bugfix, review, mechanical, draft, design ([#541](https://github.com/ovhirup/dynamic-llm-router/issues/541)). |
| 2026-12-27 | U543, Claude job dlr-day-4-20261227-001212, hit env_assignment on two tests/test_runner_health_543.py lines. | Ordinary git author/committer identity names in a test environment dictionary matched the uppercase-name rule. | Use git -c identity options or lowercase helpers and neutral synthetic data; scan new tests and rerun the normal gate. Repeated fixture rules must name prevention in the job report ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)). |
| 2026-12-27 | Routine bot updates hid actionable run signals. | Reporting lacked clear ownership and dispatch context. | Scheduler records routine results; bots report PR ready, failures or blocks, with worker, job id and start time IST ([#543](https://github.com/ovhirup/dynamic-llm-router/issues/543)). |
| 2026-12-27 | Worker strength and remaining capacity need continuous adjustment. | Large coding units increase timeout exposure; review capacity can sit idle. | Give Cursor more non-author reviews; split Codex coding tasks; keep Claude, Codex and Cursor busy by strength/capacity ([#549](https://github.com/ovhirup/dynamic-llm-router/issues/549)). |
| 2026-12-27 | Timeouts need transferable partial results. | A new worker otherwise repeats completed work. | Check acceptance criteria before handoff; save partial work for continuation ([#545](https://github.com/ovhirup/dynamic-llm-router/issues/545)). |
| 2026-12-27 | Worker policy needs explicit boundaries while adapting automatically. | Legacy workers and orchestration can be confused with execution. | Keep adjusting through [#549](https://github.com/ovhirup/dynamic-llm-router/issues/549); legacy Grok Build stays off, Grok Bot orchestrates only, and merge gates remain unchanged. |
