# Check an existing Git checkout

```sh
llm-router check [--repo PATH] [--base REF] [--review] [--json]
```

`--repo` defaults to the current directory. An explicit `--base` names the
comparison commit. Otherwise the command uses the merge base of HEAD and the
locally known default branch. It looks for `origin/HEAD`, then `main` or
`master` in the local and origin refs. Pass `--base` for other layouts or when
the checkout lacks the history needed to find a merge base.

The command runs the configured repository tests. Like `run-job`, it detects
the test command from the comparison base when none is configured and respects
`allow_no_tests`. Tests run in a disposable copy of the tracked and non-ignored
working files. Install the dependencies the test command needs in the calling
environment and use a test command that works from the copy.
The leak gate scans added lines in the committed, staged, and current working diffs
using the configured secret and private-term rules. Those diffs are generated with
`--no-textconv`, so a textconv driver cannot replace the stored bytes, and with
`--no-ext-diff`, so an external diff program cannot either. Deleting a file whose name
contains a private term still blocks the gate: the name remains in the diff and
in published history. A submodule that exists only at the base commit, because
the branch removed it, does not have to be initialized. A submodule still
recorded at HEAD and missing from the checkout refuses the check before tests
or review. A populated submodule whose commit recorded at the base is not in
that repository refuses the same way. Reported finding locations mask private
terms, including a submodule path and a file name inside it.
Re-adding a different repository at the same submodule path is accepted when
its history contains the recorded base commit. The check refuses such a re-add
only when that commit is missing from the repository.

Tests and leak scanning are the default gates. DLR makes no model or network
calls in this mode. Configured test commands run with their own normal
permissions. For an offline check, use tests that run offline.

For `--review`, put the acceptance criteria in `DONE_CHECK.md` at the repository
root. The existing live Claude reviewer evaluates the diff against that file
after the local gates pass. It requires a cached Claude meter and returns the
existing approve or reject verdict.

| Exit | Meaning |
| --- | --- |
| `0` | All requested gates passed. |
| `1` | Tests, the leak gate, or review failed. |
| `2` | The check was refused or could not run. |

Use `--json` to get a single result object on stdout. Leak findings identify
their file and rule without including the matching value.

When tests fail or time out, `tests.output_tail` contains the end of the test
log's output, limited to the last 80 lines and 8,000 bytes. Credential-shaped
values are redacted and configured private terms are masked. The same tail is
shown in human-readable output on failure. Passing and absent tests do not add
this field. The tail is read before the disposable check directory is removed.

## Optional GitHub PR evidence artifact

`llm_router.pr_artifacts.publish_pr_artifact` publishes a supplied job merge
brief and check output tail as one Markdown artifact named `dlr-review-evidence`
in a GitHub pull request's Artifacts tab. This helper is separate from DLR's
local verdict-only review commits under `reviews/`. It leaves the existing
merge brief in the PR body intact and never edits that body.

Publishing is off by default and is never invoked automatically by `check` or
`run-job`. An integration can explicitly request it after preparing its evidence:

```python
from llm_router.pr_artifacts import publish_pr_artifact

publication = publish_pr_artifact(
    github_repo="example/project",
    pr_number=17,
    head_sha=job["commit"],
    merge_brief=merge_brief,
    check_output_tail=check_output_tail,
    enabled=True,
)
if not publication["ok"]:
    print(publication["reason"])
```

Supply the full 40-character lowercase SHA of the commit the evidence describes.
The helper reads the current PR head and refuses to upload if that SHA is
missing, invalid, or different. The upload explicitly sets `commit_oid`; it
never defaults to whichever commit happens to be current later. A concurrent
head change can make evidence stale, but cannot associate it with a different
commit. The response must confirm the supplied commit before publishing counts
as successful. Repeated publishing updates the caller's artifact of the same name.

The helper uses authenticated `gh api` and GitHub's public-preview
[PR artifact REST API](https://docs.github.com/en/rest/pulls/artifacts), with
API version `2026-03-10`. No `gh pr-artifact` extension is required. GitHub must
make the preview available to the account, and authentication needs permission
to write pull request artifacts. The preview API may change. Missing `gh`,
authentication/permission errors, preview/API failures, invalid responses, and
timeouts return `ok: false` with a clear reason; they do not raise into the job.
Check the `ok` field, since the result object itself is always nonempty.

The result statuses are `disabled`, `refused`, `error`, and `published`. Even
`published` confirms only delivery of evidence: it never changes a job/check
verdict or establishes that tests passed. A failure after sending an upload
can leave its outcome unconfirmed; inspect GitHub before retrying.

Inputs must already have project-specific private terms masked. The helper
additionally redacts credential-shaped values from both evidence sections and
API error details, and reads no local policy, job logs, meters, or caches.

## GitHub Actions

Install DLR and the repository's test dependencies before the gate step.
For a pull request, check out the history needed to compare with its base.

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
# Install DLR and the project's test dependencies here.
- name: Run DLR gates
  env:
    BASE_BRANCH: ${{ github.base_ref }}
  run: |
    base=$(git merge-base HEAD "origin/$BASE_BRANCH")
    llm-router check --repo "$GITHUB_WORKSPACE" --base "$base" --json
```

## PR and nightly CI split

Related: #542. This repository's own workflows run a fast gate on pull requests and the full
matrix on push to `main`, on a nightly schedule (`cron: '17 3 * * *'`, UTC), and on manual
`workflow_dispatch`. Each workflow keeps the #539 per-PR `concurrency` group, so a new push to a
PR cancels only that PR's older run, while runs on `main` and scheduled runs are never cancelled.

| Workflow / job | Pull request | Push to `main`, nightly, `workflow_dispatch` |
| --- | --- | --- |
| CI / `test` (complete suite, zero skips, `DLR-SUITE` count for the exact head) | `test (ubuntu-latest, 3.11)`, `test (ubuntu-latest, 3.13)`, `test (macos-latest, 3.12)` | `test (<os>, <python>)` for ubuntu-latest and macos-latest × 3.10, 3.11, 3.12, 3.13 |
| CI / `dlr-check` | runs | runs |
| CI / `leak-scan` (history scan, home-directory paths) | runs | runs |
| Gate Ubuntu / `gate` | `gate (3.10)`, `gate (3.12)` | `gate (3.10)` to `gate (3.13)` |
| Hermetic Git config / `ambient-git-config` | runs | runs |
| Zero-account quickstart / `quickstart` | ubuntu-latest and macos-latest | ubuntu-latest and macos-latest |
| Wheel install / `wheel` | ubuntu-latest and macos-latest | ubuntu-latest and macos-latest |

Check names that no longer run on pull requests: `test (ubuntu-latest, 3.10)`,
`test (ubuntu-latest, 3.12)`, `test (macos-latest, 3.10)`, `test (macos-latest, 3.11)`,
`test (macos-latest, 3.13)`, `gate (3.11)` and `gate (3.13)`. Zero-account quickstart no longer runs
on push to a non-`main` branch; the same `quickstart (...)` checks still run on the pull request.
No check is renamed, and every check that runs on a pull request must still pass with zero skips.
Every PR still runs the complete suite on Ubuntu with every Python version from 3.10 to 3.13
(between `test` and `gate`), and once on macOS.

Branch protection rules and the router's `required_checks` setting were not changed.
The human maintainer must review the required checks and make sure they name only checks that
still run on pull requests, such as `test (ubuntu-latest, 3.11)`, `dlr-check` and `leak-scan`. If a required check names a job
dropped from PRs, that check never reports on a PR, and merge stays blocked until the setting is
updated.

## Git pre-push hook

Install this script as the executable `pre-push` in your Git hooks directory.
It checks pushes of the current checkout and requires a clean tree so the tests
run on the same content being pushed.

```sh
#!/bin/sh
set -eu
head=$(git rev-parse HEAD)
while read -r local_ref local_oid remote_ref remote_oid; do
    [ "$local_ref" = '(delete)' ] && continue
    if [ "$local_oid" != "$head" ] || [ -n "$(git --no-optional-locks status --porcelain)" ]; then
        echo 'DLR check requires the pushed commit to be checked out with a clean tree.' >&2
        exit 2
    fi
    if git cat-file -e "$remote_oid^{commit}" 2>/dev/null; then
        llm-router check --base "$remote_oid" </dev/null || exit $?
    else
        llm-router check </dev/null || exit $?
    fi
done
```

## Use as an app's check command

Set the app's check command to `llm-router check --json` and its working
directory to the branch or worktree the app wants checked. If the app runs the
command from elsewhere, pass that worktree with `--repo PATH`. Let the app use
the exit status to decide whether the check passed.
