# Scheduler ledger intake (#550)

Optional. The scheduler can take approved jobs from an external coordination ledger and write results
back to it. The feature is **off by default** and does nothing unless `scheduler.ledger.enabled` is `true`.
It adds no timer or polling: the caller's existing tick calls `scheduler.ledger_tick(...)` once per tick.

Code: `src/llm_router/ledger_intake.py` (ledger, claims, wake rule), `src/llm_router/lessons_jobs.py`
(lesson intake, optional, #541), and two thin entry points in `src/llm_router/scheduler.py`
(`ledger_tick`, `ledger_result`). Tests: `tests/test_ledger_intake_550.py`, `tests/test_lessons_jobs_541c.py`.

## Configuration (example, not enabled anywhere)

```json
{"scheduler": {"ledger": {"enabled": true, "path": "ledger/jobs.jsonl", "claims": "ledger/claims.json",
                          "approvers": ["owner-a"], "pickup_timeout_minutes": 30,
                          "lessons": {"enabled": false}}}}
```

`lessons.enabled` stays off unless an operator turns it on after review (#541). When enabled, each tick
ingests `lesson` ledger rows before the normal job intake pass.

Relative paths go under the router state directory. The approval signing material is passed in by the
caller (`key=`) and is never read from policy or stored in the repository.

## Behaviour

- **Lessons to jobs (#541).** A `lesson` record `{'type': 'lesson', 'id', 'rule', 'code_change', ...}`
  with `code_change: true` becomes a `job` row linked by `lesson_ref` and a stable `issue` id. Duplicate
  rules and lesson ids are skipped. `code_change: false` writes nothing. Sensitive or `held` lessons
  follow the same approval and hold rules as ordinary jobs (no auto-approval on sensitive rows). Safe rows
  can be signed like any other job when signing material and approvers are present. Worker assignment
  reuses `scheduler.assign`; lesson jobs also pick a distinct `reviewer` with the same capability and
  quota checks, never falling back to the first other owner. If no eligible reviewer exists, the job is
  not started. When no worker is eligible, a `waiting` event is written and, after
  `pickup_timeout_minutes`, a single `blocker` plus one `notify` with `phase: blocked`. `start` and
  `completion` each emit one idempotent `notify` event (`phase: started` / `finished`) addressed with
  `to` so `route` can wake or defer delivery.
- **Approval.** A job record needs `approval: {owner, revision, sig}` where `sig` is an HMAC-SHA256 over
  a canonical, type-preserving JSON encoding of the whole job record (everything except `approval`)
  plus the approver. The owner must be in `approvers` and the revision must match the record. Changing
  any field after signing, including the identifier type, breaks the approval. A `revoke` record
  withdraws it. Approval is checked again right before the worker starts; if it no longer holds, the
  claim is cancelled.
- **Holds.** A `hold` record or any job record marked `held: true` holds an issue, and a later record
  cannot clear that hold. Anything that `depends_on` a held issue is held too, transitively. Held items
  produce no job. Revoke, hold, pickup and claim checks compare issue and revision ids as strings, so
  `1` and `"1"` match.
- **Claims.** One durable claim per `issue@revision`, written atomically (lock + fsync + replace) before
  any worker starts, with a monotonically increasing fencing token. Once an issue has an active, running,
  finished or blocked claim it is not dispatched again, for any revision.
- **Restart.** Pass `known_jobs` (real job id -> `running|finished|failed`) on the first tick after a
  restart. In-flight claims with no matching job id become `unknown`, and `unknown` blocks the issue until
  a person resolves it.
- **Stale owners.** A record with an assigned `owner` is offered to that owner. Without a `pickup`
  record carrying the current token inside the timeout, it moves to one other available owner with a new
  token, and a `transfer` event is written. The old owner's token no longer passes `can_start`.
- **Write-back.** `start` (worker, job id, start time), `completion` (branch, commit, PR, tests),
  `failure` and `blocker` events are appended with stable ids (`kind:issue:revision:token`), so repeats
  are no-ops. Only allow-listed fields are written and every value goes through `security.redact`.
  Routine events go only to the ledger. Failures and blockers also raise a deduplicated router alert
  (`alerts.raise_alert`) for the existing runner owner.
- **Wake rule.** `route(event, bots)` wakes a bot only when the event is addressed to it. Ledger-only
  and shared-memory-only writes, and a bot's own writes, wake no one. Bots without instant notifications
  are deferred and read their events with `next_check` at their next scheduled check, which also covers
  a completion written while a bot was offline.

## Requirements questioned or removed

- **New scheduler loop.** Removed. `scheduler.py` only scores workers. The intake runs as one function
  the existing tick calls, so it adds no timer or daemon.
- **New notification channel.** Removed. Escalation reuses `alerts.raise_alert`, and routine results
  stay in the ledger.
- **Automatic retry of failed jobs.** Questioned and left out. A failed revision is not retried
  automatically; a new approved revision is needed. This keeps the "dispatch once" rule simple.
- **Resolving unknown state automatically.** Left out on purpose. Unknown claims block until a person
  resolves them.
- **Release-on-revoke for running jobs.** Out of scope. A revoke stops dispatch but does not stop a
  worker that has already started.
- **Live activation.** Not done. No live config was changed, and nothing calls `ledger_tick` until an
  operator wires it in.
