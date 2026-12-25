---
name: code-simplifier
description: Simplify settled code for clarity and reuse while preserving exact behavior.
when_not_to_use: ["review the diff for defects", "defect hunt", "scope-only review with no refactor"]
differs_from: ["code-review: improves structure and clarity; does not grade defects or test gaps"]
---
- Remove dead branches, duplicate helpers, and unnecessary indirection without changing public contracts.
- Re-run the test suite to confirm identical behavior.
