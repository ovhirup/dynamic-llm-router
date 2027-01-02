# Token burn-down acceptance audit

Related: #128, #120. Audited the supplied issue acceptance list against base
`d9e04bed19bb4595a94cc0463d1272deb1052bfb`, including `burn_down.py`,
`roles.py`, their callers and tests. Issue closure alone is not evidence that
every acceptance item shipped. No runtime changes are proposed by this audit.

Each numbered line below corresponds to one acceptance item. SHIPPED identifies
existing behavior and its test; GAP identifies incomplete behavior, the smallest
follow-up, affected files and a failing-first test idea. Test identifiers are
module-qualified. The focused verification passed 12 tests with zero skipped on
Python 3.12.15; the full-suite and final leak gates remain owned by run-job.

1. **FIXED — Explicit used / limit / unit display (smallest acceptance-1 gap); GAP — Automatic history and window-aware rates remain.** Re-verified against the local #128 acceptance text and base `8f7daf0448f58005eee8fc49e993b761a9e1bf8c`: `src/llm_router/burn_down.py` exposed percentages without explicit used/limit/unit fields. It now exposes collector readings as percentage units with a 100-percent limit in JSON and the human table, with explicit unknowns when no reading is available. These are percentage units, not inferred absolute token allowances. `tests.test_burn_down_gap_128.BurnDownAllowanceTests` fails on base and passes after the fix; it covers known and missing readings and verifies that the role usage log remains unchanged at mode `0600`. `src/llm_router/roles.py` logs role token counts without billing-window limits, so those totals are not treated as billing-window usage. Remaining acceptance-1 gaps: production quota refreshes still do not call snapshot recording; burn rates still compare oldest/newest history without window/reset boundaries or a recent-hours cutoff. Those require follow-up in `quota_service.py` and window/reset-aware history tests; acceptance 1 is not fully complete.
2. **SHIPPED — Human table plus machine-readable JSON.** `src/llm_router/cli.py:219` registers `usage`, its `burn-down` alias and `--json`; `src/llm_router/cli.py:701` dispatches to JSON or `src/llm_router/burn_down.py:151` table rendering. Test: `tests.test_burn_down.BurnDownTests.test_cli_usage_human_table_and_json` checks both usage formats and JSON worker/next-worker keys; the alias is registered but not separately exercised by that test.
3. **GAP — Missing or stale collectors show unknown without crashing routing.** Missing readings work: `tests.test_burn_down.BurnDownTests.test_usage_report_fails_soft_on_missing_collectors_and_picks_next_worker` checks unknown usage and ineligibility; `src/llm_router/selection.py:354` also suppresses expired meter values. However, `src/llm_router/burn_down.py:125` restores an expired percentage from `src/llm_router/quota_service.py:329`, then computes numeric remaining/rate despite stale status. A disposable synthetic probe produced stale usage 30%, remaining 70%, and ineligibility; routing was safe, but the displayed allowance was not unknown. Smallest fix: gate the report fallback on valid fresh evidence while preserving the explicit exhausted-until-reset state; files `src/llm_router/burn_down.py`, `tests/test_burn_down.py`. Failing-first test: use expired fake evidence and assert unknown usage, remaining and rate in both JSON and table, with the worker still ineligible; keep the existing missing-reading case.
4. **SHIPPED — Quota changes require no strategy-doc edits.** `src/llm_router/burn_down.py:117` uses live cached selection and status evidence; `src/llm_router/roles.py:76` obtains eligible workers/meters from the same selector and `src/llm_router/roles.py:95` applies the budget threshold. Tests: `tests.test_roles.RoleBasedRoutingTests.test_role_to_worker_choice_follows_live_budget_with_fallback` changes Claude usage from 20% to 90% and observes role fallback; `tests.test_quota_service.MeterTests.test_select_prefers_fresh_cache_only_with_real_observers` verifies cached selection and a threshold change without strategy edits. Fresh readings still require collector refresh; this is not an automatic snapshot-history guarantee.
5. **GAP — Clean dynamic-orchestrator / budget-aware handoff input.** Current percentages already feed handoff through `src/llm_router/orchestrator.py:146` and `src/llm_router/orchestrator.py:150`; `tests.test_orchestrator.DynamicOrchestratorTests.test_simulated_low_quota_produces_handoff_note_and_next_eligible_orchestrator` covers threshold-based transfer. However, the issue's requested remaining-budget plus burn-rate input is incomplete: `src/llm_router/orchestrator.py:87` accepts meters/eligibility, and `src/llm_router/orchestrator.py:130` returns no burn-rate/projection fields. `src/llm_router/burn_down.py:139` exposes those only to usage consumers; role selection/logging does not bridge them. Smallest fix: pass a shared read-only budget summary containing remaining percentage, rate and projection into the orchestrator status/handoff payload, preserving the existing threshold decision; files `src/llm_router/orchestrator.py`, `src/llm_router/burn_down.py`, `tests/test_orchestrator.py`. Failing-first test: supply synthetic two-point history and assert the same remaining/rate/projection in usage and handoff input, with unknowns for unavailable history and unchanged eligible-worker safeguards.
6. **SHIPPED — Offline tests without skips; secret-safe logging/fixtures in the audited paths.** `tests/test_burn_down.py:16` uses synthetic meter evidence, `tests/test_burn_down.py:34` uses disposable storage, and `tests/test_roles.py:54` isolates role logs. `src/llm_router/burn_down.py:52` and `src/llm_router/burn_down.py:142` redact snapshots/reports; `src/llm_router/roles.py:159` redacts role records, with private file creation at `src/llm_router/roles.py:168`. Tests: `tests.test_burn_down.BurnDownTests.test_snapshot_store_and_burn_rate_projection`, `tests.test_roles.RoleBasedRoutingTests.test_role_usage_logging_and_cli_select_role`, and `tests.test_security.RedactionTests.test_patterns` / `test_redact_obj`; all passed in the zero-skipped focused run. The first two tests do not directly assert redaction or file permissions, so those protections have source evidence plus generic redaction coverage, not dedicated writer regression coverage. This finding does not claim a full-suite pass or certify uninspected historical logs; run-job must complete its gates.
7. **GAP — Docs explain enabling every collector and snapshot frequency.** `docs/observers.md:22` describes the generic enabled observer hook, `docs/observers.md:30` lists Codex/Grok/Cursor defaults, `docs/observers.md:54` describes experimental Claude, and `docs/scheduling.md:3` documents quota refresh cadence. These do not provide a complete per-collector enablement walkthrough or distinguish refresh cadence from burn-down snapshot cadence; local/unmetered behavior also needs an explicit explanation. `scripts/collect_publish.py` calls `burn_down.record_snapshot` after dashboard quota reads, so usage history is appended on that collector cadence; per-collector enablement docs still need a clearer matrix. Smallest fix: add an enablement/defaults matrix and clearly document the existing snapshot limitation in `docs/observers.md` and `docs/scheduling.md`, with links to the history follow-up. Failing-first validation idea: walk a fresh disposable setup through the documented defaults and opt-ins using fake collectors, checking expected enabled worker sets and refresh intervals; after history recording is implemented, extend `tests/test_quota_service.py` to verify the documented snapshot cadence rather than assuming refresh writes history.

## Refill-window follow-up (Related: #342, #339)

U342 adds spending priority for known upcoming 5-hour, weekly and monthly resets
using fresh required-window evidence and the existing explicit
`allocation.reset_rule` cutoff. Selection retains provider/pool reserve and role
gates; scheduling retains capability and threshold gates and now rejects readings
older than the worker's maximum age or whose reset has passed. No burn-rate
estimate is needed for this deadline policy, and no reset is treated as proof of
replenishment. `tests.test_refill_windows_342` covers those gates and a running
worker handing off at its configured 92-percent threshold, before exhaustion.
The existing handoff monitor and its configured threshold are unchanged.

The following #128 gaps are explicitly deferred rather than assumed complete:

- **Window-aware burn rate (acceptance 1):** group history by worker, allowance
  window and reset boundary, then restrict estimation to a documented recent-hours
  interval. Never combine 5-hour, weekly and monthly percentages, or samples from
  different resets. Add synthetic mixed-window and reset-crossing tests in a
  follow-up involving `burn_down.py`; automatic refresh-to-history recording also
  needs `quota_service.py`, outside U342's allowed edits.
- **Handoff budget input (acceptance 5):** expose a shared read-only summary of
  fresh remaining allowance, window-specific rate and projection to the dynamic
  orchestrator/handoff payload. Keep missing or stale values unknown and preserve
  the configured percentage threshold as the early-switch guard. This needs
  `orchestrator.py` plus its tests, outside U342's allowed edits. Current handoff
  consumes the percentage meter and reset time, not that richer summary.
- **Stale dashboard fallback (acceptance 3):** the stale-percent restoration in
  `usage_report` remains a reporting gap. Deadline ranking reads validated
  selection evidence directly, never the dashboard fallback or historical rates.

Ranked follow-ups, smallest first (three priorities, not an exhaustive gap list):

1. Document per-collector opt-ins, local/unmetered behavior and the absence of automatic burn-down snapshots (acceptance 7); existing refresh scheduling must not be presented as history collection.
2. Keep stale report usage/remaining/rate unknown while retaining safe routing and held exhausted readings (acceptance 3).
3. Wire successful refreshes into window/reset-aware history, then expose that shared remaining/rate summary to handoff (acceptance 1 and 5); fail first with fake refreshes and a billing reset. Explicit used/limit/unit output remains a separate acceptance-1 gap.
