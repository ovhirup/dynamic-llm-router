# Lessons learned scheduling

When `scheduler.ledger.lessons.enabled` is true, constraint lessons that need a safe code change are
turned into ledger jobs during the same `ledger_tick` pass as approved intake (#550). See
`docs/scheduler-ledger.md` for record shapes and notification rules. The feature is **off by default**.