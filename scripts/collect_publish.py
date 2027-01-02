#!/usr/bin/env python3
"""Collect local router state into raw metrics.json and publish a public snapshot.

Reads quota caches, usage history, scheduler running jobs, and job logs from the
configured DLR state directory. Optional ``gh`` queries supply PR and issue counts;
when ``gh`` is unavailable those fields stay null in the raw metrics contract.
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from llm_router import burn_down, config, live_jobs_feed, quota_service as qs
from llm_router.telemetry_metrics import (
    build_metrics,
    correct_optimization_score,
    classify_repo_path,
    issue_counts_from_github_json,
    job_record_from_running,
    job_record_from_stored,
    merge_job_records_for_metrics,
    pr_records_from_github_json,
    quota_snapshots_from_observation,
    quota_snapshots_from_usage_history,
    reset_history_from_usage_history,
)
from llm_router.telemetry_publish import publish_snapshot


def _metered_workers(policy):
    order = list(policy.get('worker_order') or ())
    names = list(qs.workers(policy) or ())
    return tuple(dict.fromkeys([*names, *order]))


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return None


def _gh_json(repo, args, *, timeout=45):
    if not repo:
        return None
    try:
        proc = subprocess.run(
            ['gh', *args, '-R', repo],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def load_quota_snapshots(state_root, workers, *, usage_history):
    rows = []
    for worker in workers:
        path = state_root / 'state' / f'{worker}_quota_observation.json'
        rows.extend(quota_snapshots_from_observation(worker, _read_json(path)))
    return rows + quota_snapshots_from_usage_history(usage_history)


_MAX_ORIGIN_LOOKUPS = 4


def _repo_origin(folder):
    """Return only an identity or local target; never cache/log origin URLs."""
    try:
        # Do not let git discover a parent repository or read included settings.
        if not folder.is_dir() or not (folder / '.git').exists():
            return 'unknown', None
        proc = subprocess.run(
            ['git', 'config', '--local', '--no-includes', '--get', 'remote.origin.url'],
            cwd=folder, capture_output=True, text=True, timeout=2,
            stdin=subprocess.DEVNULL,
            env={key: value for key, value in os.environ.items()
                 if not key.startswith('GIT_')},
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return 'unknown', None
        origin = proc.stdout.strip()
        if '://' in origin:
            try:
                remote = urlsplit(origin)
            except ValueError:
                return 'private', None
            if remote.scheme == 'file':
                if (remote.netloc.lower() not in ('', 'localhost')
                        or remote.query or remote.fragment):
                    return 'private', None
                target = Path(unquote(remote.path, errors='strict'))
                if not target.is_absolute():
                    return 'private', None
                if target.name == '.git':
                    target = target.parent
                return 'local', target.resolve()
            host, slug = remote.hostname, remote.path.lstrip('/')
            github = (remote.scheme in ('https', 'ssh') and host == 'github.com'
                      and not remote.query and not remote.fragment)
        elif ':' in origin and not origin.startswith(('/', './', '../', '~')):
            host, slug = origin.split(':', 1)
            github = host.rsplit('@', 1)[-1].lower() == 'github.com'
        else:
            target = Path(origin).expanduser()
            if target.name == '.git':
                target = target.parent
            return 'local', (folder / target).resolve()
        slug = slug.lower().rstrip('/')
        if slug.endswith('.git'):
            slug = slug[:-4]
        return ('public' if github and slug == 'ovhirup/dynamic-llm-router'
                else 'private'), None
    except (OSError, ValueError, RuntimeError, UnicodeError, subprocess.TimeoutExpired):
        return 'unknown', None


def _classify_repo(path, origins):
    """Resolve bounded local clone chains, sharing origin evidence for one run."""
    if not path:
        return classify_repo_path(path)
    try:
        folder = Path(str(path))
        if not folder.is_absolute():
            return classify_repo_path(path)
        folder = folder.resolve()
        visited = set()
        for _ in range(_MAX_ORIGIN_LOOKUPS):
            if folder in visited:
                break
            visited.add(folder)
            if folder not in origins:
                origins[folder] = _repo_origin(folder)
            kind, target = origins[folder]
            if kind == 'public':
                return 'dynamic-llm-router', 'public'
            if kind == 'private':
                # Keep a private namesake out of the public allocation bucket.
                name = folder.name
                return ('unknown' if name == 'dynamic-llm-router' else name), 'private'
            if kind != 'local':
                break
            folder = target
        return classify_repo_path(folder)
    except (OSError, ValueError, RuntimeError):
        return classify_repo_path(path)


def _job_source_repo(jobs_dir, job_id):
    """Read at most 4 KiB of router source metadata for one plain job folder."""
    if (not isinstance(job_id, str) or not job_id or job_id in ('.', '..')
            or any(char in job_id for char in ('/', '\\', '\0'))):
        return None
    try:
        with (jobs_dir / 'clones' / job_id / 'source').open('rb') as source:
            data = source.read(4097)
        if len(data) > 4096:
            return None
        path = data.decode('utf-8').strip()
        return path if '\0' not in path and Path(path).is_absolute() else None
    except (OSError, UnicodeError, ValueError):
        return None


def load_job_records(policy, now, *, with_liveness=False):
    jobs_dir = config.policy_path(policy, 'run_job', 'jobs_dir', 'logs/jobs')
    origins = {}
    saved = []
    if jobs_dir.is_dir():
        for path in sorted(jobs_dir.glob('*.json')):
            data = _read_json(path)
            if not isinstance(data, dict) or not data.get('job_id'):
                continue
            repo, visibility = _classify_repo(data.get('repo'), origins)
            row = job_record_from_stored(data, repo=repo, visibility=visibility)
            if row:
                saved.append({**row, 'job_id': data['job_id']})
    saved_by_id = {row['job_id']: row for row in saved}
    feed = live_jobs_feed.build_live_jobs_feed(policy, now=now, authoritative_only=True)
    running = []
    for item in feed.get('running') or ():
        if not isinstance(item, dict):
            continue
        stored = saved_by_id.get(item.get('job_id'))
        if stored is not None:
            repo, visibility = stored['repo'], stored['visibility']
        else:
            source = _job_source_repo(jobs_dir, item.get('job_id'))
            repo, visibility = _classify_repo(source or item.get('repo'), origins)
        row = job_record_from_running(item, repo=repo, visibility=visibility)
        if row:
            running.append({**row, 'job_id': item.get('job_id')})
    records = merge_job_records_for_metrics(saved, running)
    return (records, feed.get('liveness_available') is True) if with_liveness else records


_PR_LIST_LIMIT = 200
_PR_MAX_LIMIT = 12800
_ISSUE_LIST_LIMIT = 500


def _github_list_complete(items, limit):
    """None when the fetched page filled the query limit and completeness is unknown."""
    if not isinstance(items, list) or len(items) >= limit:
        return None
    return items


def load_pr_records(github_repo, *, now=None):
    # Fetch only the sets needed by the dashboard, rather than all closed PRs
    # ever created. A full page is retried, never mistaken for missing data or
    # silently counted as a complete result.
    from datetime import timedelta
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=7)).date().isoformat()
    records = []
    for state, search in (('open', []), ('merged', ['--search', f'merged:>={since}'])):
        limit = _PR_LIST_LIMIT
        while True:
            payload = _gh_json(
                github_repo,
                ['pr', 'list', '--state', state, '--limit', str(limit), *search,
                 '--json', 'state,mergedAt,statusCheckRollup'],
            )
            if not isinstance(payload, list):
                return None
            if len(payload) < limit:
                records.extend(pr_records_from_github_json(payload))
                break
            if limit >= _PR_MAX_LIMIT:
                return None
            limit *= 2
    return records


def load_issue_counts(github_repo):
    payload = _gh_json(
        github_repo,
        ['issue', 'list', '--state', 'open', '--limit', str(_ISSUE_LIST_LIMIT), '--json', 'labels'],
    )
    if payload is None:
        return None
    payload = _github_list_complete(payload, _ISSUE_LIST_LIMIT)
    if payload is None:
        return None
    ready = ideas = 0
    if not isinstance(payload, list):
        return None
    for issue in payload:
        if not isinstance(issue, dict):
            continue
        labels = {str(label.get('name') or '').lower()
                  for label in issue.get('labels') or () if isinstance(label, dict)}
        if labels & {'idea', 'ideas', 'backlog'}:
            ideas += 1
        else:
            ready += 1
    return issue_counts_from_github_json(
        dict(ready_issues_count=ready, ideas_backlog_count=ideas))


def record_usage_readings(policy, state_root, workers):
    """Append the latest cached quota readings to the private usage history.

    Writes only <state>/state/usage_snapshots.jsonl (mode 0600) through
    burn_down.record_snapshot. Each row keeps the reading's own read_at as
    collected_at, and a reading already saved (same worker, window, read time,
    percent used and reset time) is not written again, so an unchanged cache does
    not add rows every five minutes. Nothing earlier is backfilled, and no reset
    time is invented: a window without reset_at is saved with reset_at null.
    Returns the number of rows written. Never raises: collection continues.
    """
    try:
        rows = []
        for worker in workers:
            path = state_root / 'state' / f'{worker}_quota_observation.json'
            for row in quota_snapshots_from_observation(worker, _read_json(path)):
                used = row.get('percent_used')
                if type(used) not in (int, float) or isinstance(used, bool):
                    continue
                if not row.get('read_at'):
                    continue
                rows.append(dict(worker=worker, window=row.get('window') or 'weekly',
                                 percent_used=used, reset_at=row.get('reset_at'),
                                 source='dashboard-collection', collected_at=row.get('read_at')))
        if not rows:
            return 0
        saved = burn_down.load_snapshots(policy) or []

        def key(row):
            used = row.get('percent_used')
            return (row.get('worker'), row.get('window') or 'weekly', row.get('collected_at'),
                    float(used) if type(used) in (int, float) else None, row.get('reset_at'))

        seen = {key(row) for row in saved if isinstance(row, dict)}
        fresh = []
        for row in rows:
            if key(row) not in seen:
                seen.add(key(row))
                fresh.append(row)
        if not fresh:
            return 0
        return len(burn_down.record_snapshot(policy, fresh))
    except Exception:
        return 0


def _reject_raw_metrics_in_public_dir(raw_output, output_dir):
    """Refuse when private raw metrics would be written into the public deploy folder."""
    raw = Path(raw_output).resolve()
    public = Path(output_dir).resolve()
    public_metrics = (public / 'metrics.json').resolve()
    if raw == public_metrics or raw == public:
        raise SystemExit('Refusing to write private raw metrics into the public output folder')
    try:
        if raw.is_relative_to(public):
            raise SystemExit('Refusing to write private raw metrics into the public output folder')
    except AttributeError:
        if public in raw.parents:
            raise SystemExit('Refusing to write private raw metrics into the public output folder')


def collect_metrics(policy, *, now, github_repo):
    workers = _metered_workers(policy)
    state_root = config.state_dir()
    record_usage_readings(policy, state_root, workers)
    history = burn_down.load_snapshots(policy, unknown_on_error=True)
    jobs, liveness_available = load_job_records(policy, now, with_liveness=True)
    metrics = correct_optimization_score(build_metrics(
        load_quota_snapshots(state_root, workers, usage_history=history),
        jobs,
        reset_history_from_usage_history(history, now=now),
        load_issue_counts(github_repo),
        now=now,
        workers=workers,
        pr_records=load_pr_records(github_repo, now=now),
    ))
    if not liveness_available:
        metrics['flow']['wip_active_jobs'] = None
        for worker in metrics['workers']:
            worker['active_jobs'] = None
            if worker['status'] in ('active', 'idle'):
                worker['status'] = 'stale'
    return metrics


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw-output', type=Path, required=True,
                        help='private canonical metrics.json path')
    parser.add_argument('--output-dir', type=Path, required=True,
                        help='public directory for sanitized metrics.json')
    parser.add_argument('--private-terms', type=Path, required=True,
                        help='private denylist for publication')
    parser.add_argument('--github-repo', default='ovhirup/dynamic-llm-router',
                        help='repository slug for optional gh queries (empty disables)')
    args = parser.parse_args(argv)
    _reject_raw_metrics_in_public_dir(args.raw_output, args.output_dir)
    if not args.private_terms.is_file():
        raise SystemExit('Private terms file must exist and be readable before publication')
    policy = config.load_policy()
    now = datetime.now(timezone.utc)
    github_repo = (args.github_repo or '').strip() or None
    metrics = collect_metrics(policy, now=now, github_repo=github_repo)
    args.raw_output.parent.mkdir(parents=True, exist_ok=True)
    args.raw_output.write_text(json.dumps(metrics, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    os.chmod(args.raw_output, 0o600)
    destination = publish_snapshot(
        metrics,
        args.output_dir,
        private_terms_path=str(args.private_terms),
    )
    print(destination)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
