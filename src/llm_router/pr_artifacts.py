"""Optional GitHub PR evidence publishing, separate from local review commits.

No job invokes this automatically. Callers must explicitly enable publishing and
inspect the returned ``ok`` field; publishing never establishes a job/test pass.
The public-preview REST API is accessed through gh, without an extension.
"""
import json
import re
import subprocess

from . import security


def _result(status, reason, **fields):
    return {'ok': status == 'published', 'status': status, 'reason': reason, **fields}


def _full_sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value) is not None


def _api(method, endpoint, payload=None):
    argv = ['gh', 'api', '--hostname', 'github.com', '--method', method,
            '-H', 'Accept: application/vnd.github+json',
            '-H', 'X-GitHub-Api-Version: 2026-03-10']
    if payload is not None:
        argv += ['--input', '-']
    argv.append(endpoint)
    return subprocess.run(argv, input=json.dumps(payload) if payload is not None else '',
                          capture_output=True, text=True, errors='replace', timeout=30)


def _api_error(stage, done):
    detail = security.redact_lines((done.stderr or done.stdout or '').strip())[:300]
    return _result('error', f'PR artifact {stage} failed (gh exit {done.returncode}): '
                   f'{detail or "check authentication, permissions, and preview availability"}')


def publish_pr_artifact(*, github_repo, pr_number, head_sha, merge_brief,
                        check_output_tail, enabled=False):
    """Publish one Markdown artifact for the supplied, tested PR head SHA.

    All evidence comes from the caller; no job records, policy, caches, or PR
    bodies are changed. ``enabled is True`` is required even to query GitHub.
    Missing/invalid/mismatched SHA refuses before upload. Errors return a
    non-success result and do not propagate into a calling job. An artifact
    upload is confirmed only when the API response echoes the exact commit.

    Callers must mask any project-specific private terms before supplying the
    evidence. Credential shapes are redacted here as an additional safeguard.
    """
    if enabled is not True:
        return _result('disabled', 'PR artifact publishing is off; explicitly set enabled=True')
    if not _full_sha(head_sha):
        return _result('refused', 'A full 40-character lowercase head commit SHA is required')
    if (not isinstance(github_repo, str)
            or re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', github_repo) is None
            or any(part in {'.', '..'} for part in github_repo.split('/'))):
        return _result('refused', 'github_repo must be an explicit OWNER/REPO')
    if type(pr_number) is not int or pr_number <= 0:
        return _result('refused', 'pr_number must be a positive integer')
    if not isinstance(merge_brief, str) or not isinstance(check_output_tail, str):
        return _result('refused', 'Merge brief and check output tail must be strings')

    endpoint = f'/repos/{github_repo}/pulls/{pr_number}'
    stage = 'head lookup'
    try:
        done = _api('GET', endpoint)
        if done.returncode:
            return _api_error(stage, done)
        pr = json.loads(done.stdout)
        head = pr.get('head') if isinstance(pr, dict) else None
        actual_sha = head.get('sha') if isinstance(head, dict) else None
        if not _full_sha(actual_sha):
            return _result('refused', 'GitHub did not return a valid full PR head SHA')
        if actual_sha != head_sha:
            return _result('refused', 'Supplied SHA does not match the current PR head SHA; '
                           'no artifact was published')

        brief = security.redact_lines(merge_brief)
        tail = security.redact_lines(check_output_tail)
        # A log may itself contain Markdown fences. Keep the entire tail literal.
        fence = '`' * max(3, max((len(run) + 1 for run in re.findall(r'`+', tail)), default=3))
        body = (f'# DLR review evidence\n\nCommit: `{head_sha}`\n\n'
                f'## Merge brief\n\n{brief}\n\n'
                f'## Check output tail\n\n{fence}text\n{tail}\n{fence}\n')
        stage = 'publish'
        done = _api('PUT', endpoint + '/artifacts/dlr-review-evidence',
                    {'body': body, 'commit_oid': head_sha})
        if done.returncode:
            return _api_error(stage, done)
        stage = 'publish unconfirmed'
        artifact = json.loads(done.stdout)
        if not isinstance(artifact, dict) or artifact.get('commit_oid') != head_sha:
            return _result('error', 'PR artifact publish unconfirmed: response did not '
                           'confirm the exact commit SHA')
    except FileNotFoundError:
        return _result('error', f'PR artifact {stage} failed: gh is not installed or unavailable')
    except subprocess.TimeoutExpired:
        return _result('error', f'PR artifact {stage} timed out; publishing is not confirmed')
    except (OSError, subprocess.SubprocessError):
        return _result('error', f'PR artifact {stage} failed: could not execute gh')
    except (ValueError, TypeError):
        return _result('error', f'PR artifact {stage} failed: invalid API response')
    return _result('published', 'PR evidence artifact published; this is not a job or test verdict',
                   head_sha=head_sha, artifact_name='dlr-review-evidence')
