# Policy diff and approval gate

Agents may *propose* changes to DLR governance files, such as repos.json, routing and pacing
thresholds, `protected_paths` and gate settings. They may never *apply* them alone. A proposal
is a full proposed copy of one JSON file. The module `llm_router.policy_diff` turns it into a
single structural diff. A human approves that exact diff, and only then can it be written.

## Workflow

1. **Diff (read-only).** `python -m llm_router.policy_diff diff CURRENT PROPOSED [--json]`
   prints every changed leaf under three headings: **Added**, **Changed** and **Removed**. Leaves
   are named by JSON-pointer paths such as `/routing/threshold`, and paths are sorted.
   Objects are compared key by key. Lists and scalars are compared as whole values. The output
   includes `diff_sha256`, a SHA-256 of the canonical (sorted-key, compact) JSON of the
   unredacted diff, so key order and whitespace do not change it.
2. **Approve (human).** After reading the diff, a person runs
   `python -m llm_router.policy_diff approve CURRENT PROPOSED --sha <diff_sha256> --approver <name> --out APPROVAL`.
   The command recomputes the diff and refuses if the hash no longer matches. Otherwise it
   writes a single-use approval record: hash, approver, `created_at` and `expires_at`
   (default 15 minutes, at most 24 hours), and `used: false`.
3. **Apply.** `python -m llm_router.policy_diff apply CURRENT PROPOSED --approval APPROVAL`
   refuses with a stable reason code (`missing`, `invalid`, `used`, `expired`,
   `hash_mismatch`, `no_changes`) unless the record is unused, unexpired and matches the
   diff recomputed from the files on disk. If either file changed after approval, apply
   refuses. On success it marks the approval used first, so it can never be replayed. Then it
   copies the current file to `<name>.<YYYYmmddTHHMMSSZ>.bak`, writes the exact proposed bytes
   to a temp file in the same folder (fsynced), and replaces the current file with
   `os.replace`.

The same steps are available as functions: `diff_files`, `render_human`, `render_json`,
`create_approval`, `write_approval` and `apply_proposal`. There is no top-level `llm-router`
subcommand yet.

## Trust boundary

The approval record is a plain JSON file, not a signed credential. Apply rejects records that
are malformed, used, expired, for a different resolved target path, or older than the 24-hour
lifetime cap, checked again at apply time. Even so, anyone who can write the record file can
forge one. Store approval records where the proposing agent cannot write, such as a folder
owned by another OS user, and run `apply` from the human or `run-job` side, never from the agent.
Signing approvals with a key held outside the agent's environment is a planned follow-up. It
needs key handling and a crypto dependency that are outside this unit.

## Redaction

Human and JSON output never show secret values:

- A value whose key segment names a credential is replaced with `[REDACTED]`. This covers
  `token`, `secret`, `password`, `auth`, `key`, `api_key`, `private_key`, `credentials`,
  `private_terms` and similar names. This applies anywhere along the path, and to nested
  objects inside list values. Counting fields such as `max_tokens` stay visible.
- Strings are passed through `security.redact`, which masks vendor keys, bearer tokens and JWTs.
- Private terms passed in through `terms=` are masked as `[REDACTED]`.
- Sensitive files are refused before they are read. This covers `private_terms*`, `.env*`,
  `*.pem`, `*.key`, `id_rsa` and similar, and `credentials`.

The paths of sensitive fields stay visible, so a reviewer can still see *that* a credential
changed. The hash is computed over the unredacted diff, so a change to a hidden value still
changes `diff_sha256` and requires a fresh approval.
