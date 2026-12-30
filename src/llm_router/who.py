"""`llm-router who` (#601): compact read-only live worker status.

Reads `live_jobs_feed.build_live_jobs_feed()` and cached quota observations only. No worker calls, meter
refresh, heartbeat writes, or scheduler/watchdog mutation.
"""
from datetime import datetime, timezone
import re
import stat
import sys
from pathlib import Path

from . import config, live_jobs_feed, quota_service, task_dispatch as td, watchdog, worker_events

SCHEMA_VERSION = 1
DEFAULT_SILENT_SECONDS = 300
MIN_SILENT_SECONDS = 1
MAX_SILENT_SECONDS = 24 * 3600
MAX_TRUSTED_LOG_FILES = 40
MAX_HISTORY_WAITING = 50

_EVENT_KINDS = frozenset(worker_events.KINDS)
_TRUSTED_EVENTS_RE = re.compile(
    r'^(?P<stamp>\d{8}-\d{6}(?:-\d+)?)-a\d+-[a-z][a-z0-9_-]{0,31}\.events\.jsonl$')


def normalize_silent_seconds(value):
    """Positive bounded silence threshold (seconds)."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f'--silent-seconds must be an integer from {MIN_SILENT_SECONDS} to {MAX_SILENT_SECONDS}')
    if seconds < MIN_SILENT_SECONDS or seconds > MAX_SILENT_SECONDS:
        raise ValueError(
            f'--silent-seconds must be between {MIN_SILENT_SECONDS} and {MAX_SILENT_SECONDS}')
    return seconds


def _parse_ts(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _safe_branch(value):
    if not isinstance(value, str):
        return 'unknown'
    text = live_jobs_feed.normalize_text(value.strip())
    if not text or text.startswith('/') or '\\' in text or '..' in text.split('/'):
        return 'unknown'
    return text


def _safe_worktree_id(job_id):
    return job_id if isinstance(job_id, str) and live_jobs_feed._ID_RE.match(job_id) else 'unknown'


def _gate_state(gates, name):
    gate = (gates or {}).get(name) or {}
    return gate.get('state') if isinstance(gate, dict) else None


def _trusted_output_root(policy):
    out_dir = config.policy_path(policy, 'run_task', 'output_dir', 'logs/task-output')
    if not live_jobs_feed.dir_is_safe(out_dir):
        return None
    try:
        return Path(out_dir).resolve()
    except OSError:
        return None


def _output_stamp_from_job(job):
    log_path = job.get('log_path')
    if not isinstance(log_path, str) or not log_path.strip():
        return None
    parsed = live_jobs_feed.parse_output_log_name(Path(log_path).name)
    return parsed['stamp'] if parsed else None


def _trusted_attempt_from_name(name, stamp):
    if name.endswith('.events.jsonl'):
        match = _TRUSTED_EVENTS_RE.match(name)
        if not match or match.group('stamp') != stamp:
            return None
        attempt_match = re.search(r'-a(\d+)-', name)
        return int(attempt_match.group(1)) if attempt_match else None
    if name.endswith('.log'):
        parsed = live_jobs_feed.parse_output_log_name(name)
        if parsed and parsed['stamp'] == stamp:
            return parsed['attempt']
    return None


def _trusted_log_activity_moments(policy, job, zone):
    """Newest mtimes of regular, name-validated worker/test/events files under the trusted output dir."""
    root = _trusted_output_root(policy)
    stamp = _output_stamp_from_job(job)
    if root is None or not stamp:
        return ()
    candidates = []
    for path in root.glob(f'{stamp}-a*'):
        name = path.name
        attempt = _trusted_attempt_from_name(name, stamp)
        if attempt is None:
            continue
        try:
            info = path.lstat()
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        mtime = info.st_mtime
        candidates.append((attempt, mtime, datetime.fromtimestamp(mtime, tz=zone)))
    candidates.sort(key=lambda item: (-item[0], -item[1]))
    return tuple(moment for _, _, moment in candidates[:MAX_TRUSTED_LOG_FILES])


def _activity_timestamps(job, policy, read_heartbeat, zone):
    stamps = []
    for event in job.get('events') or ():
        moment = _parse_ts(event.get('ts'))
        if moment is not None:
            stamps.append(moment)
    heartbeat = read_heartbeat(policy, job.get('job_id')) if policy and job.get('job_id') else None
    if isinstance(heartbeat, dict):
        moment = _parse_ts(heartbeat.get('updated_at'))
        if moment is not None:
            stamps.append(moment)
    for moment in _trusted_log_activity_moments(policy, job, zone):
        stamps.append(moment)
    if not stamps:
        return None
    return max(stamps)


def _last_action(job, *, active):
    events = job.get('events') or ()
    if events:
        kind = events[-1].get('kind')
        if kind in _EVENT_KINDS:
            return {'kind': kind, 'source': 'event'}
    state = job.get('state')
    gates = job.get('gates') or {}
    if _gate_state(gates, 'review') == 'waiting':
        return {'kind': 'reviewing', 'source': 'phase'}
    if _gate_state(gates, 'approval') == 'waiting':
        return {'kind': 'waiting', 'source': 'phase'}
    if _gate_state(gates, 'review') == 'failed':
        return {'kind': 'failed', 'source': 'phase'}
    if active and state == 'testing':
        return {'kind': 'testing', 'source': 'phase'}
    if active and state in ('running', 'committing'):
        return {'kind': 'building', 'source': 'phase'}
    if state == 'done':
        return {'kind': 'done', 'source': 'phase'}
    if state == 'failed':
        return {'kind': 'failed', 'source': 'phase'}
    return {'kind': 'unknown', 'source': 'unknown'}


def _base_phase(job, *, active):
    gates = job.get('gates') or {}
    if _gate_state(gates, 'review') == 'waiting':
        return 'reviewing'
    if _gate_state(gates, 'approval') == 'waiting':
        return 'waiting'
    if _gate_state(gates, 'review') == 'failed':
        return 'failed'
    state = job.get('state')
    if active:
        if state == 'testing':
            return 'testing'
        if state in ('running', 'committing'):
            return 'building'
        return 'building'
    if state == 'done':
        return 'done'
    if state == 'failed':
        return 'failed'
    return 'done' if job.get('ok') else 'failed'


def _quota_for_worker(policy, worker, now, io):
    unknown = {'known': False, 'remaining_percent': None}
    if not isinstance(worker, str) or not worker:
        return unknown
    loader = io.get(worker, {}).get('load') if isinstance(io, dict) else None
    if loader is None:
        from .observers import common
        observation = common.load_cache(quota_service.cache_path(worker))
    else:
        observation = loader()
    evidence = quota_service.evidence_of(observation)
    observation_dict = observation if isinstance(observation, dict) else None
    if not quota_service.is_fresh(
            evidence, now, max_age_seconds=quota_service.max_age_seconds(policy, worker),
            observation=observation_dict):
        return unknown
    percent, _, _ = quota_service.peak(evidence)
    if type(percent) not in (int, float):
        return unknown
    return {'known': True, 'remaining_percent': round(max(0.0, 100.0 - float(percent)), 2)}


def _history_waiting_jobs(feed, seen_ids):
    """Finished jobs older than the recent window that still wait on human review or approval."""
    waiting = []
    for job in feed.get('history') or ():
        if len(waiting) >= MAX_HISTORY_WAITING:
            break
        job_id = job.get('job_id')
        if not job_id or job_id in seen_ids:
            continue
        gates = job.get('gates') or {}
        if _gate_state(gates, 'approval') == 'waiting' or _gate_state(gates, 'review') == 'waiting':
            waiting.append(job)
            seen_ids.add(job_id)
    return waiting


def _job_row(job, policy, now_dt, silent_seconds, zone, *, active, read_heartbeat, io):
    activity_at = _activity_timestamps(job, policy, read_heartbeat, zone)
    seconds_since = None
    activity_known = activity_at is not None
    if activity_at is not None:
        seconds_since = round(max(0.0, (now_dt - activity_at).total_seconds()), 1)
    silent = False
    silence_seconds = None
    if active and activity_known and seconds_since is not None and seconds_since > silent_seconds:
        silent = True
        silence_seconds = round(seconds_since, 1)
    phase = _base_phase(job, active=active)
    if silent and phase not in ('waiting', 'reviewing'):
        phase = 'silent'
    worker = job.get('worker')
    quota = _quota_for_worker(policy, worker, now_dt, io)
    return {
        'job_id': job.get('job_id') or 'unknown',
        'worker': worker or 'unknown',
        'branch': _safe_branch(job.get('branch')),
        'worktree_id': _safe_worktree_id(job.get('job_id')),
        'phase': phase,
        'active': active,
        'silent': silent,
        'silence_seconds': silence_seconds,
        'seconds_since_activity': seconds_since,
        'activity_known': activity_known,
        'last_action': _last_action(job, active=active),
        'quota_remaining_percent': quota['remaining_percent'],
        'quota_known': quota['known'],
    }


def build_who_report(policy=None, now=None, silent_seconds=DEFAULT_SILENT_SECONDS,
                     build=None, io=None, read_heartbeat=None):
    """Build the sanitized who report dict from live feed evidence and cached quota."""
    policy = policy or config.load_policy()
    silent_seconds = normalize_silent_seconds(silent_seconds)
    zone = config.tz(policy)
    now_dt = _parse_ts(now) or datetime.now(zone)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=zone)
    build = build or live_jobs_feed.build_live_jobs_feed
    read_heartbeat = read_heartbeat or watchdog.read_heartbeat
    io = io if io is not None else quota_service.default_io(policy)
    terms = tuple(td.private_terms(policy) or ())
    feed = live_jobs_feed.clean_obj(build(policy=policy, now=now_dt.isoformat(timespec='seconds')), terms)
    jobs = []
    seen_ids = set()
    for job in feed.get('running') or ():
        seen_ids.add(job.get('job_id'))
        jobs.append(_job_row(job, policy, now_dt, silent_seconds, zone, active=True,
                             read_heartbeat=read_heartbeat, io=io))
    for job in feed.get('recent') or ():
        seen_ids.add(job.get('job_id'))
        jobs.append(_job_row(job, policy, now_dt, silent_seconds, zone, active=False,
                             read_heartbeat=read_heartbeat, io=io))
    for job in _history_waiting_jobs(feed, seen_ids):
        jobs.append(_job_row(job, policy, now_dt, silent_seconds, zone, active=False,
                             read_heartbeat=read_heartbeat, io=io))
    return {
        'schema_version': SCHEMA_VERSION,
        'updated_at': feed.get('updated_at') or now_dt.isoformat(timespec='seconds'),
        'silent_seconds': silent_seconds,
        'jobs': jobs,
    }


def emit_who_json(report):
    """Stable JSON with secret-shaped values removed (private terms already cleaned in the feed)."""
    return live_jobs_feed.emit_feed_json(report, indent=2)


def _elapsed(seconds):
    if seconds is None:
        return 'unknown'
    seconds = int(seconds)
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}h{minutes:02d}m'
    return f'{minutes}m{secs:02d}s'


def render_table(report, terms=()):
    """Compact human-readable status lines."""
    jobs = report.get('jobs') or ()
    active = sum(1 for job in jobs if job.get('active'))
    recent = len(jobs) - active
    header = (f'DLR who · {report.get("updated_at")} · {active} active'
              f' · {recent} recent · silent > {report.get("silent_seconds")}s')
    lines = [live_jobs_feed.mask_text(header, terms), '']
    if not jobs:
        lines.append('No active or recent jobs.')
        return '\n'.join(live_jobs_feed.final_mask(line, terms) for line in lines)
    for job in jobs:
        action = job.get('last_action') or {}
        kind = action.get('kind') or 'unknown'
        quota = (f'{job["quota_remaining_percent"]}%' if job.get('quota_known') else 'unknown')
        parts = [
            str(job.get('worker') or 'unknown'),
            str(job.get('job_id') or 'unknown'),
            str(job.get('phase') or '?'),
            f'{kind} ({_elapsed(job.get("seconds_since_activity"))})',
            f'quota {quota}',
        ]
        if job.get('silent'):
            parts.append(f'silent {_elapsed(job.get("silence_seconds"))}')
        if job.get('phase') == 'waiting':
            parts.append('waiting on gate')
        line = '  '.join(parts)
        if job.get('branch') not in (None, 'unknown'):
            line += f'  branch {job["branch"]}'
        lines.append(live_jobs_feed.mask_text(line, terms))
    lines.append('')
    lines.append('Read-only: who never starts, stops, approves, or kills workers.')
    return '\n'.join(live_jobs_feed.final_mask(line, terms) for line in lines)


def run(policy=None, as_json=False, silent_seconds=DEFAULT_SILENT_SECONDS, stream=None, now=None, **kwargs):
    """Print the who view and return exit code 0, or 2 on bad --silent-seconds."""
    stream = stream or sys.stdout
    try:
        report = build_who_report(policy=policy, silent_seconds=silent_seconds, now=now, **kwargs)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    terms = tuple(td.private_terms(policy) or ()) if policy is not None else ()
    cleaned = live_jobs_feed.clean_obj(report, terms)
    if as_json:
        stream.write(emit_who_json(cleaned) + '\n')
    else:
        stream.write(render_table(cleaned, terms=terms) + '\n')
    return 0