# Lessons learned scheduling

When `scheduler.ledger.lessons.enabled` is true, constraint lessons that need a safe code change are
turned into ledger jobs during the same `ledger_tick` pass as approved intake (#550). Dedup uses a
stable `rule_fp` fingerprint of the full normalized rule (not the truncated redacted `rule` field).
Lesson-derived jobs may carry `depends_on` and follow the same transitive hold rules as other jobs.
See `docs/scheduler-ledger.md` for record shapes and notification rules. The feature is **off by default**.