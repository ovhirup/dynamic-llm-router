# Public telemetry dashboard

The local publisher writes a public-safe `metrics.json` beside a separately
provided `index.html`. It uses Python 3.10+ and the standard library, makes no
network requests, and invokes no LLM. A macOS LaunchAgent can repeat the local
publish every five minutes (`StartInterval` is 300 seconds), with zero LLM tokens
spent by the publisher. Collecting fresh metrics and deploying the public folder
are separate steps.

## Prepare the inputs

Use an installed DLR checkout in a Python environment. The publisher accepts the
canonical metrics.json v1.0 object; it does not import a metrics engine or depend
on dashboard assets being present. A local collector must refresh the input file
independently. The publisher preserves its `generated_at` timestamp, so an old
input remains visibly old rather than appearing freshly measured.

Keep the raw input and `private_terms.txt` **outside** the directory deployed to
the web. For example:

- `/opt/dlr-state/raw-metrics.json`: private canonical input.
- `/opt/dlr-state/private_terms.txt`: private denylist, one term per line; blank
  lines and lines starting with `#` are ignored. Matching is case insensitive.
- `/opt/dlr-site/index.html`: dashboard supplied separately.
- `/opt/dlr-site/metrics.json`: the only JSON produced for public hosting.

Populate the denylist with local usernames, email addresses, internal project
names, private issue/branch names, and any other identifiers that must never be
public. A missing or unreadable file refuses the operation. An explicitly reviewed
empty file is accepted, but provides no additional private-term protection.
The publisher never discovers or reads credential files.

### Collect raw metrics locally

The repository ships ``scripts/collect_publish.py`` for the five-minute workflow. At
the start of each run it appends new quota-cache readings to private
``state/usage_snapshots.jsonl`` through ``burn_down.record_snapshot`` (mode ``0600``,
source ``dashboard-collection``). A row already present with the same worker, window,
``collected_at``, percent used, and reset time is not written again. It then reads
quota observation caches and that history under your DLR state directory (one shared
history load for burn rate and reset windows), and
merges saved job logs with live running jobs from ``live_jobs_feed``. Only fresh,
healthy cached observations supply current utilization and worker status. Missing,
unreadable, malformed, expired or non-ok observations leave workers stale with
null utilization and burn rate even when usage history is recent. History never
replaces a current observation or adds current quota windows. Active jobs use
process-verified liveness for both lane jobs and direct manual runs; orphan
worktrees are excluded. When process information is unavailable,
work-in-progress and per-worker active-job counts are null, and workers that
would be active or idle are reported stale. It optionally queries ``gh`` for pull
requests and issue counts. Pull-request counts fetch open pull requests and pull
requests merged in the last 7 days; a full page is retried with a larger limit
instead of being treated as missing data, and counts stay null only if the list
still cannot be completed. When ``gh`` is unavailable, or an issue query cannot
establish completeness, the remaining flow and backlog counts remain null in the
raw metrics file rather than zero. The collector refuses
to run when ``private_terms.txt`` is missing, when ``--raw-output`` would write
private canonical JSON into the public ``--output-dir`` (including
``metrics.json`` there), or when publication would fail. It writes the private raw
JSON, then calls the same publisher as ``telemetry_publish publish``.

```sh
/path/to/checkout/.venv/bin/python /path/to/checkout/scripts/collect_publish.py \
  --raw-output /opt/dlr-state/raw-metrics.json \
  --output-dir /opt/dlr-site \
  --private-terms /opt/dlr-state/private_terms.txt \
  --github-repo ovhirup/dynamic-llm-router
```

Pass an empty ``--github-repo`` to skip network queries. The script does not modify
any installed LaunchAgent; replace the collector command in your own scheduling
setup only after review.

#### Switching an external collector to this script

If a Mac or other host already runs a copy of ``collect_publish.py`` from an older
checkout that records usage history inline, point the LaunchAgent (or cron job) at
this repository's ``scripts/collect_publish.py`` instead, using the same
``--raw-output``, ``--output-dir``, and ``--private-terms`` paths. Keep a single
collector per machine: do not run the legacy script and this one in parallel, or
history rows could duplicate when dedupe keys differ. The built-in recorder uses
the same dedupe key and ``dashboard-collection`` source as the legacy Mac draft, so
switching should not rewrite existing rows. Remove the duplicate
``record_usage_readings`` helper from the old checkout after cutover; no second
recorder install is required.

For the repository split, the collector identifies existing clones by their local
`remote.origin.url`. Only `ovhirup/dynamic-llm-router` on GitHub is public (scp,
SSH, and HTTPS forms, with or without `.git`). Other remote repositories stay
private even when their folder names resemble DLR. Local-path origins (including
`file://` with an empty or `localhost` host and paths ending in `/.git`) are followed
through at most four origin lookups, with cycle detection and one lookup per folder
per collection run. These reads use no network or writes, have a two-second timeout,
and never log or retain origin URLs in metrics or the lookup cache.
When origin evidence is unavailable, the last folder's name decides: exactly
`dynamic-llm-router`, `dlr-day-*`, `dlr-lane`, or `dlr-lane-<suffix>` is DLR/public;
other names are private. Missing folders and folders without their own `.git` use
the same fallback without consulting a parent repository.
Live jobs keep their saved record's repo and visibility when available. Otherwise,
the collector reads the absolute source repo from `jobs/clones/<job_id>/source`
(one plain job folder name, at most 4 KiB). Missing or invalid source metadata uses
the feed name's fallback; bare and relative names never resolve against the current
directory.

Run one local snapshot with your installed interpreter:

```sh
/opt/dlr/.venv/bin/python -m llm_router.telemetry_publish publish \
  --input /opt/dlr-state/raw-metrics.json \
  --private-terms /opt/dlr-state/private_terms.txt \
  --output-dir /opt/dlr-site
```

Success exits zero. Refusal exits nonzero with a generic message containing no
input values or paths. Python callers receive `PublicSnapshotError`; success
returns the destination `Path`:

```python
from llm_router.telemetry_publish import publish_snapshot

destination = publish_snapshot(
    metrics,
    "/opt/dlr-site",
    private_terms_path="/opt/dlr-state/private_terms.txt",
)
```

The library also accepts additional `private_terms`. The `private_repo_label`
keyword and CLI `--private-repo-label` accept only the fixed approved label
`"Private Repos"`; custom labels refuse publication.

## Public-safety boundary

`sanitize_metrics_for_public` builds a new object from the canonical v1.0
allowlist. It drops every unrecognized field at every level, including job
metadata, idea titles, issue titles, branches, paths, and email metadata. It does
not mutate the raw input. The `backlog` object exposes only ready/idea counts,
estimated runway, and health. Numeric fields, categories, and UTC
timestamps are validated; malformed data and unknown repository visibility
refuse publication.

Worker identifiers and labels come from a fixed mapping: `claude` (Claude),
`codex` (Codex), `cursor` (Cursor), `grok-build` (Grok Build), `grok-bot`
(Grok Bot), `developer` (Developer), and `local` (Local). Input worker labels
are discarded. Unknown workers are omitted from worker rows, reset history,
and allocation shares; repository totals still include their work.

Only `dynamic-llm-router` and `ovhirup/dynamic-llm-router` are approved public
repository identifiers. An approved name is published only when its visibility
is explicitly `"public"`. Every other repository, even one marked public,
joins a single `"Private Repos"` entry with summed `share_pct` and `jobs_count`.
Worker shares inside that bucket are recomputed from job counts per worker, not by
summing each private repo's percentages. Its visibility stays `"private"`;
original names and extra metadata are omitted. Unknown visibility still refuses
publication. Adding a public repository or worker requires reviewing the fixed
allowlists in `telemetry_publish.py`.

Private repository names are never used as automatic text patterns. Names such
as `jobs`, `review`, `private`, or `repos` therefore cannot block fixed schema
fields or enum values. Explicit denylist terms retain their case-insensitive
substring matching across the complete output, including approved labels.

Before creating an output file, `publish_snapshot` runs DLR's
`security.scan_text` engine (the same secret patterns and private-term matching
used by `security.leak_check`) against the **exact serialized JSON**, then every
decoded string and dictionary key. This also catches values hidden by JSON
escaping. Secret patterns, private-term hits, unavailable scanning, or unreadable
terms refuse publication. Errors never include matched text. An unsafe value
discarded by the allowlist cannot reach the published document.

After that gate passes, the publisher writes a uniquely named temporary file in
the destination directory, flushes and fsyncs it, then uses `os.replace` for an
atomic switch to `metrics.json`. The file is readable by the static server.
Readers see the previous complete snapshot or the new complete snapshot.
Refusal and failures before replacement leave any previous good file unchanged;
failed writes attempt to clean up their temporary file. Existing `index.html`
is untouched. Use a dedicated output directory owned by the publishing user.

## Generate the five-minute LaunchAgent

Generate XML to a review location; the command only prints a plist and does not
install or load anything:

```sh
/opt/dlr/.venv/bin/python -m llm_router.telemetry_publish launchagent \
  --python /opt/dlr/.venv/bin/python \
  --input /opt/dlr-state/raw-metrics.json \
  --output-dir /opt/dlr-site \
  --private-terms /opt/dlr-state/private_terms.txt \
  --working-directory /opt/dlr \
  --label org.example.dlr.snapshot > /opt/dlr-state/snapshot.plist
```

All paths must be absolute. The generated plist uses argument arrays rather than
a shell, safely quotes XML, sets `WorkingDirectory`, `RunAtLoad: true`, and
`StartInterval: 300`, and contains no credentials or environment overrides.
The same XML bytes are available from `generate_launchagent_plist(...)`.

After reviewing the paths and a successfully sanitized snapshot, a Mac owner can
place this plist in their user LaunchAgents directory (`~/Library/LaunchAgents`)
and register it with their user launchd domain. This task only generates the
template; it does not register an agent. launchd runs it at login/load and about
every five minutes while the user session is awake. Sleep or logout can delay
runs. The publisher neither refreshes the collector nor deploys remote files;
arrange those separately if needed. Monitor the process exit status and the
published `generated_at` for refused or stale snapshots.

## Static hosting

Deploy **only** the reviewed public folder containing `index.html`, the sanitized
`metrics.json`, and any public dashboard assets. Never deploy the checkout, raw
input, denylist, plist, or local logs. Configure short caching (at most 300
seconds) for `metrics.json` so browsers can see refreshed snapshots. Keep it on
the dashboard's origin to avoid unnecessary cross-origin configuration.

For a Cloudflare Worker with static assets, set its asset directory to this
public folder; serve the generated JSON as a static asset. For Netlify, select
this folder as the publish directory. For an existing static site, copy these
public files into its static output and use that site's normal deployment
process. A custom domain or subdomain can point to whichever host you choose.
These are deployment integration points, not operations performed by the local
publisher. A five-minute local timer alone does not update a remote host: use
your independently configured upload/deployment process after a successful
publish, retaining the remote last good snapshot when the local command fails.
No hosting credentials belong in JSON, dashboard HTML, command arguments, or the
generated plist.
