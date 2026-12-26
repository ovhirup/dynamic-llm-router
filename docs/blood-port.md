# Blood routing scorer experiment

Related: #547. This is a side-by-side experiment, with no production routing
integration. `src/llm_router/scheduler.py` remains the reference implementation.
The port lives in `experimental/blood/routing_scorer/` and uses Blood v0.0.23
without external packages. All policies and evidence in the experiment are
synthetic; the harness does not read user configuration or meter state.

## Boundary

The Python adapter in `differential.py` calls the original `scheduler.pool`,
`scheduler.capability`, `config.quota_cfg`, `config.blocked_worker`,
`selection.evidence_reason`, `quota_service.max_age_seconds`,
`quota_service.over_max_age`, `selection._timestamp`, and
`selection.refill_deadline`. Those resolve policy lookups, capability sources
(including an already-resolved adaptive weight), eligibility, evidence validity
and freshness, timestamp parsing, and the allowance reset rule. They are not
reimplemented in Blood. The expected result comes directly from
`scheduler.assign` on the same policy, evidence, and fixed UTC clock.

Each ordered Blood `Worker` receives these explicit inputs:

| Input | Meaning |
| --- | --- |
| `name`, position | Already-eligible pool worker and original pool order; fallback excluded |
| `capability` | Resolved capability; for an explicit non-adaptive policy entry, its raw numeric value is retained to exercise Blood's clamp; non-numeric entries become zero |
| `unmetered` | No quota configuration and explicitly listed as unmetered |
| `available` | A quota configuration exists, evidence is available and within maximum age, and no required reset has passed |
| `limit`, `used` | Configured threshold (default 85) and maximum usage across required windows; usage is immaterial when unavailable |
| `weekly_known`, `weekly_used` | Whether the original weekly reading has usage and a parseable reset, plus that usage; independent of headroom validity |
| `week_fraction_left` | Parsed reset minus fixed clock, divided by seven days, before clamping |
| `has_deadline`, `deadline` | Original reset-rule result and seconds relative to the same fixed clock; only required windows participate |
| Case `fallback_allowed` | Fallback configured, eligible, and unblocked according to Python |

Blood clamps capability to `[0, 1]`. Headroom is one for explicit unmetered
workers, otherwise zero without available evidence or with `limit <= 0`, and
otherwise `clamp((limit - used) / limit, 0, 1)`. Weekly fraction is clamped to
`[0, 1]`; pace is one without a known weekly reset or when no time remains,
otherwise `clamp((100 - weekly_used) / (100 * fraction), 0, 2)`.

The score is the product of the three factors. A positive-score worker with an
expiring allowance takes priority: earliest deadline, then highest score, then
input order. Otherwise the highest positive score wins, retaining input order
on ties. Only when no pool score is positive can the allowed fallback win.
The output contains every pool worker's factors and score, the selected worker,
and the original reason string. An empty selected name represents Python
`None`. Fallback never appears in the score rows. Reset timestamps in Python's
`refill_at` metadata are resolved inputs, not part of the output wire format.

This boundary deliberately leaves configuration loading, evidence acquisition,
adaptive learning, and clock interpretation in Python. The finite numeric
domain matches validated quota evidence; NaN and infinities are not supported
protocol inputs. JSON is a batch of ordered cases on stdin and a batch of
assignments on stdout. The executable has only the Stdio capability.

## Run locally

Use the real Blood executable; no dependencies need installing. From the
repository root:

```sh
cd experimental/blood/routing_scorer
/Users/abhirupbanerjee/.local/bin/blood --version
/Users/abhirupbanerjee/.local/bin/blood --db .blood/store check
/Users/abhirupbanerjee/.local/bin/blood --db .blood/store test
/Users/abhirupbanerjee/.local/bin/blood --db .blood/store lint
```

Then, from the repository root:

```sh
/Users/abhirupbanerjee/dev/dynamic-llm-router/.venv/bin/python experimental/blood/routing_scorer/differential.py --blood /Users/abhirupbanerjee/.local/bin/blood
PYTHONPATH=src /Users/abhirupbanerjee/dev/dynamic-llm-router/.venv/bin/python -m unittest discover -t tests -s tests -p 'test_blood_routing_scorer_547.py' -v
```

On another machine, substitute the paths to Python and Blood. The harness
inserts this checkout's `src/` before importing the reference, so an editable
install pointing to another checkout cannot silently change the oracle. The
focused unittest command uses `PYTHONPATH=src` for the same reason.

The harness builds `routing_scorer.main` into a temporary directory inside
`.blood/`, executes it once for the complete batch, then removes the temporary
executable. `--executable /absolute/path/to/scorer` accepts a prebuilt program
instead. The explicit store remains in `.blood/store`; all Blood artifacts must
stay untracked. No workflow file or existing test is changed.

## Coverage and validation

The corpus contains named edge cases and 256 deterministic mixed cases seeded
with 547. It covers zero/negative limits, usage at/above threshold, capability
boundaries, missing/stale/future/incomplete/exhausted evidence, past resets,
multiple required windows, unmetered workers, no quota configuration, missing
capability entries, stable score/deadline ties, deadline score tie-breaking,
reset cutoffs and monthly/weekly resets, blocked/ineligible workers, empty and
all-zero pools with/without fallback, missing/invalid weekly resets, pace above
one, pace capped at two, and resets more than a week away.

Selection, reason, row count, and row order compare exactly. All four numeric
fields compare with absolute and relative tolerance **1e-10**, and non-finite
outputs are rejected. A mismatch exits with status 1; build/execution/protocol
failures also fail the run. The JSON summary reports case and mismatch counts.

`tests/test_blood_routing_scorer_547.py` tests the original Python reference,
resolved inputs, repeatability, comparison sensitivity/tolerance, and an
injected subprocess runner. It never invokes Blood and contains no skips, so
CI machines without Blood still exercise the plumbing. The real Blood gates
and native differential run are local experiment checks. The full Python suite
is reserved for run-job; this experiment does not claim that gate before the
router runs it.

Compiler diagnostics and surprising CLI behaviour are recorded locally in
`experimental/blood/compiler-feedback-draft.md`. Exact final commands, observed
counts, and the full file inventory are recorded in the lane report.

Observed on the task checkout with
`blood 0.0.23 (#d1b78d0b, store vintage #ce5d0f30)`:

| Check | Result |
| --- | --- |
| `blood --db .blood/store check` | `ok: check`, exit 0 |
| `blood --db .blood/store test` | 7 executed, 7 passed, 0 failed/skipped/refused |
| `blood --db .blood/store lint` | `ok: 0 lint findings`, exit 0 |
| Harness native build | `ok: built routing_scorer.main`, exit 0 |
| Native differential comparison | **368 cases, 0 mismatches**, abs/rel tolerance `1e-10` |
| Blood-independent Python module | 13 tests, `OK`, 0 skipped |
| Existing scheduler / allocation modules | 10 / 8 tests, both `OK`, 0 skipped |

The final harness summary was:

```json
{"absolute_tolerance": 1e-10, "cases": 368, "details": [], "mismatches": 0, "relative_tolerance": 1e-10}
```
