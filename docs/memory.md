# Reviewing repository memory

Run `llm-router memory curate --proposals proposals.json` from the repository
root. It reads the existing `AGENTS.md` and prints a unified diff to standard
output. The default preview writes nothing. Review the diff, then repeat with
`--apply` to write the permitted additions and Open moves to `AGENTS.md`.
There are no model calls, router configuration reads, or Git operations.

The proposals file is a JSON list:

```json
[
  {"kind": "decision", "text": "Require independent review.", "reason": "Team agreement"},
  {"kind": "open", "text": "Choose the release owner."}
]
```

Each object has `kind` (`decision` or `open`), nonempty `text`, and an optional
string `reason`. Reasons are checked for secret shapes but are not stored.
Text is collapsed to one line, stripped of a leading bullet or date, and dated
with today's local calendar date. The same inputs and date produce the same
diff. Deduplication ignores dates and case, including duplicates within a batch.
Secret-shaped text is rejected using the router's existing security helpers;
diagnostics identify proposal numbers without echoing input values. An existing
map containing secret shapes is refused rather than printed or rewritten.

Existing Decisions are preserved. This schema accepts additions only: mutation
kinds and extra fields (including edit/remove instructions such as `action` or
`replaces`) report **needs approval** and never modify an existing Decision,
even with `--apply`. Natural-language text is treated as a new entry, never as
an instruction to rewrite another entry. Make Decision edits through a separate
human-reviewed change.

A Decision proposal matching an Open line moves it into Decisions. An Open
proposal already settled in Decisions removes the matching Open duplicate while
keeping the original Decision, and reports the move. Every run also checks all
existing Open lines against Decisions and proposes removing settled duplicates,
even when the proposals list is empty or unrelated. Preview writes nothing;
`--apply` applies these moves while preserving the original Decisions.
Decisions take precedence within a batch. Missing memory sections are appended
when needed; the empty `Nothing open.` placeholder is removed when a real Open
entry is added. Other sections are preserved. Symlinked maps and duplicate memory
headings are refused.

Standard error contains move notices and rejection diagnostics. Exit zero means
all proposals were accepted or already present, exit one means some proposals
were rejected or need approval, and exit two means the input could not be read
or the map was unsafe. With `--apply`, permitted changes can still be written
when other proposals are blocked. No approval is granted by this command.
