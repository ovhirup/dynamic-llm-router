"""Background quota refresh, cached-or-live meter reads, alerts evaluation, status table, LaunchAgent.

Observers and loaders are injectable so tests never touch a real CLI. Real observers always run
isolated with a hard timeout (see observers.observe_isolated), so one hung CLI cannot block a refresh.
"""
from datetime import datetime, timedelta, timezone
import fcntl
from importlib import resources
import json
import logging
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

from . import alerts, config, observers, security
from .observers import common


def cache_path(worker):
    return config.state_dir() / 'state' / f'{worker}_quota_observation.json'


def default_io(policy=None, only=None):
    """Real observers (isolated, hard timeout) and caches for every configured quota worker."""
    names = ([only] if only and config.quota_cfg(policy, only) and config.quota_cfg(policy, only).get('enabled', True) else
             [] if only else config.metered_workers(policy) if policy else [])
    io = {}
    for name in names:
        io[name] = {'observe': (lambda pol, _n=name: observers.observe_isolated(pol, _n)),
                    'load': (lambda _n=name: common.load_cache(cache_path(_n))),
                    'save': (lambda obs, _n=name: common.save_cache(obs, cache_path(_n)))}
    return io


def workers(policy):
    return config.metered_workers(policy)


def threshold(policy, worker):
    return (config.quota_cfg(policy, worker) or {}).get('usage_threshold_percent', 85)


def _parse(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def _utcnow(now=None):
    return now or datetime.now(timezone.utc)


def evidence_of(observation):
    return observation.get('evidence') if isinstance(observation, dict) else None


def unsupported_reason(policy, worker):
    quota = config.quota_cfg(policy, worker) or {}
    if worker == 'claude' and not quota.get('enabled', True) and quota.get('experimental'):
        return 'no supported read path (Claude /usage reader is disabled and unverified)'
    return None


def failure_reason(observation):
    reason = observation.get('reason') if isinstance(observation, dict) else None
    return security.redact(str(reason or 'observer_error'))


def not_installed(policy, worker, state=None):
    """True when the worker's latest meter attempt found its CLI missing (#356)."""
    entry = (state if state is not None else load_state(policy)).get(worker) or {}
    return common.is_not_installed(entry.get('last_failure_reason'))


# Default cap while a run is active. A longer freshness window must not hide this age.
DEFAULT_MAX_AGE_SECONDS = 1800


def max_age_seconds(policy, worker):
    quota = config.quota_cfg(policy, worker) or {}
    value = quota.get('max_age_seconds', DEFAULT_MAX_AGE_SECONDS)
    if type(value) not in (int, float) or value < 0:
        return DEFAULT_MAX_AGE_SECONDS
    return value


def _window_rows(evidence):
    if not isinstance(evidence, dict):
        return []
    return [row for row in (evidence.get('windows') or {}).values() if isinstance(row, dict)]


def reading_clock(evidence, observation=None):
    """(moment, kind). read_at wins over observed_at when a saved reading has one."""
    if isinstance(observation, dict):
        moment = _parse(observation.get('read_at'))
        if moment is not None:
            return moment, 'read_at'
    read_ats = [moment for moment in (_parse(row.get('read_at')) for row in _window_rows(evidence)) if moment]
    if read_ats:
        return min(read_ats), 'read_at'
    observed = [moment for moment in (_parse(row.get('observed_at')) for row in _window_rows(evidence)) if moment]
    if observed:
        return max(observed), 'observed_at'
    return None, None


def age_seconds(evidence, now, observation=None):
    moment, _kind = reading_clock(evidence, observation)
    if moment is None:
        return None
    return (_utcnow(now) - moment).total_seconds()


def over_max_age(evidence, now, limit, observation=None):
    age = age_seconds(evidence, now, observation)
    return age is not None and age > limit


def age_phrase(evidence, now, policy, worker, observation=None):
    """read_at age for status and select --explain, plus the stale reason when over the cap.

    A meter whose CLI is not installed explains that plainly instead (#356)."""
    if evidence is None and isinstance(observation, dict) and common.is_not_installed(observation.get('reason')):
        return failure_reason(observation)
    moment, kind = reading_clock(evidence, observation)
    if moment is None or kind != 'read_at':
        return None
    minutes = max(0, int((_utcnow(now) - moment).total_seconds() // 60))
    limit = max_age_seconds(policy, worker)
    text = f'read_at age {minutes}m'
    if over_max_age(evidence, now, limit, observation):
        shown = int(limit) if limit == int(limit) else limit
        text += f' exceeds max_age_seconds {shown}'
    return text


def stale_alert_after(policy, worker):
    """The tightest of the global alert, the freshness window, and the max age.

    min, not max: a long freshness window must not hide a reading already past max age.
    """
    quota = config.quota_cfg(policy, worker) or {}
    bounds = [policy['quota_refresh']['stale_alert_minutes'] * 60, max_age_seconds(policy, worker)]
    freshness = quota.get('freshness_seconds') or 0
    if type(freshness) in (int, float) and freshness > 0:
        bounds.append(freshness)
    return timedelta(seconds=min(bounds))


def stamp_read_at(observation, now):
    """Write read_at on a saved observation and each of its windows."""
    if not isinstance(observation, dict):
        return observation
    stamp = _utcnow(now).isoformat().replace('+00:00', 'Z')
    observation['read_at'] = stamp
    evidence = evidence_of(observation)
    if isinstance(evidence, dict):
        for row in (evidence.get('windows') or {}).values():
            if isinstance(row, dict):
                row['read_at'] = stamp
    return observation


def observe_meter(policy, worker, io, now=None):
    """One bounded observer attempt; log causes without exposing exception text."""
    try:
        observation = io[worker]['observe'](policy)
    except FileNotFoundError:
        # Only an injected observe callable can raise here: the real isolated observer reports a missing
        # CLI itself as `not installed (command '...' not found)`.
        observation = common.unknown('cli_missing')
    except PermissionError:
        observation = common.unknown('auth_failed')
    except Exception:
        observation = common.unknown('observer_error')
    if evidence_of(observation) is None:
        logging.getLogger(__name__).warning('%s meter refresh failed: %s', worker, failure_reason(observation))
    elif isinstance(observation, dict):
        stamp_read_at(observation, _utcnow(now))
    return observation


def is_fresh(evidence, now=None, max_age_seconds=None, observation=None):
    if not isinstance(evidence, dict) or not evidence.get('windows'):
        return False
    now = _utcnow(now)
    if max_age_seconds is not None and over_max_age(evidence, now, max_age_seconds, observation):
        return False
    expiries = [_parse(row.get('expires_at')) for row in evidence['windows'].values()]
    return all(e is not None and e > now for e in expiries)


def peak(evidence):
    """(percent, window name, reset_at) of the most-used window, or (None, None, None)."""
    if not isinstance(evidence, dict):
        return None, None, None
    best = None
    for name, row in (evidence.get('windows') or {}).items():
        value = row.get('percent_used')
        if type(value) in (int, float) and (best is None or value > best[0]):
            best = (value, name, row.get('reset_at'))
    return best or (None, None, None)


def exhausted_until(evidence, now=None):
    """Earliest reset among windows at 100% that is still in the future, else None."""
    if not isinstance(evidence, dict):
        return None
    resets = [_parse(row.get('reset_at')) for row in (evidence.get('windows') or {}).values()
              if type(row.get('percent_used')) in (int, float) and row['percent_used'] >= 100]
    resets = [r for r in resets if r is not None and r > _utcnow(now)]
    return min(resets) if resets else None


def interval(policy, worker):
    return (policy['quota_refresh'].get('interval_seconds') or {}).get(worker, 900)


def validate(policy):
    """Freshness must cover the refresh interval plus one agent period, or cached reads go stale."""
    options = policy['quota_refresh']
    for worker in workers(policy):
        need = interval(policy, worker) + options['agent_period_seconds']
        have = config.quota_cfg(policy, worker).get('freshness_seconds', 0)
        if have < need:
            raise ValueError(f'{worker} freshness_seconds {have} < refresh interval + agent period ({need})')
    return True


def _state_path(policy, key, default):
    return config.policy_path(policy, 'quota_refresh', key, default)


def load_state(policy):
    try:
        return json.loads(_state_path(policy, 'state_file', 'state/quota_refresh.json').read_text())
    except (OSError, ValueError):
        return {}


def save_state(policy, state):
    path = _state_path(policy, 'state_file', 'state/quota_refresh.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


class AlreadyRunning(Exception):
    pass


class RefreshLock:
    def __init__(self, path):
        self.path, self.handle = path, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, 'a+')
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            raise AlreadyRunning('quota refresh already running')
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def refresh(policy, once=True, worker=None, now=None, io=None, clock=None, sleep=None, max_cycles=None):
    """Refresh due observers serially. Returns a report of what ran, was skipped or backed off."""
    validate(policy)
    io = io or default_io(policy)
    options = policy['quota_refresh']
    if worker and worker not in io:
        raise ValueError(f'{worker} has no enabled quota observer')
    names = [worker] if worker else [w for w in workers(policy) if w in io]
    cycles = 0
    with RefreshLock(_state_path(policy, 'lock_file', 'state/quota_refresh.lock')):
        while True:
            current = clock() if clock else _utcnow(now)
            report = _refresh_cycle(policy, names, current, io, forced=bool(worker))
            cycles += 1
            if once or (max_cycles and cycles >= max_cycles):
                return report
            (sleep or __import__('time').sleep)(options['agent_period_seconds'])


def _run_period_seconds(policy, names):
    """While a run is active, wake on the shorter of each worker's interval and max age."""
    if not names:
        return DEFAULT_MAX_AGE_SECONDS
    return min(min(interval(policy, name), max_age_seconds(policy, name)) for name in names)


DURING_RUN_JOIN_GRACE_SECONDS = 10


def during_run_join_timeout(policy):
    """How long run-job waits for the during-run refresher to stop once the job body ends (#338).

    The refresher checks `running()` before each worker, so after the stop signal at most one observer
    call is still in flight. Each real observer is killed at its hard timeout, so the bound is the
    longest hard timeout among metered workers plus a short grace for the lock and cache write.
    With no metered worker, that hard timeout is 50 seconds: the observer fallback of 30 seconds
    plus 20 when a worker has no hard timeout."""
    names = workers(policy) if policy else []
    longest = max((float(observers.hard_timeout(policy, name)) for name in names), default=50.0)
    return longest + DURING_RUN_JOIN_GRACE_SECONDS


def refresh_during_run(policy, running, io=None, clock=None, sleep=None, max_cycles=None, now=None):
    """Bounded refresh loop for the life of one run. Failure backoff is not forced through."""
    validate(policy)
    io = io or default_io(policy)
    names = [worker for worker in workers(policy) if worker in io]
    cycles = 0
    report = {'cycles': 0, 'workers': {}}
    sleeper = sleep or __import__('time').sleep
    while running() and (max_cycles is None or cycles < max_cycles):
        current = clock() if clock else _utcnow(now)
        try:
            with RefreshLock(_state_path(policy, 'lock_file', 'state/quota_refresh.lock')):
                report = _refresh_cycle(policy, names, current, io, forced=False, during_run=True,
                                        running=running)
        except AlreadyRunning:
            report = {'at': current.isoformat(), 'workers': {
                name: {'action': 'skipped', 'why': 'quota refresh already running'} for name in names}}
        cycles += 1
        if not running() or (max_cycles is not None and cycles >= max_cycles):
            break
        sleeper(_run_period_seconds(policy, names))
    report = dict(report, cycles=cycles)
    return report


def _refresh_cycle(policy, names, now, io, forced, during_run=False, running=None):
    options = policy['quota_refresh']
    state = load_state(policy)
    zone = config.tz(policy)
    report = {'at': now.astimezone(zone).isoformat(timespec='seconds'), 'workers': {}}
    for name in names:
        if during_run and running is not None and not running():
            break
        entry = state.setdefault(name, {})
        cached = io[name]['load']()
        until = exhausted_until(evidence_of(cached), now)
        if until is not None:
            report['workers'][name] = {'action': 'skipped', 'why': 'exhausted until ' + _local(until, zone)}
            continue
        due = _parse(entry.get('next_due_at'))
        if not forced and due is not None and due > now:
            report['workers'][name] = {'action': 'not_due', 'next_due': _local(due, zone)}
            continue
        entry['last_attempt_at'] = now.isoformat()
        observation = observe_meter(policy, name, io, now=now)
        evidence = evidence_of(observation)
        if evidence is not None:
            io[name]['save'](observation)
            gap = interval(policy, name)
            if during_run:
                gap = min(gap, max_age_seconds(policy, name))
            entry.update(failures=0, last_success_at=now.isoformat(),
                         next_due_at=(now + timedelta(seconds=gap)).isoformat())
            entry.pop('last_failure_reason', None)
            previous = entry.get('cli_version')
            version = observation.get('cli_version')
            if version:
                if previous and version != previous:
                    alerts.raise_alert(policy, f'{name}:version:{version}', 'cli_version',
                                       f'{name} CLI version changed {previous} -> {version}; check the observer',
                                       worker=name, level='warn', now=now)
                entry['cli_version'] = version
            if observation.get('version_warning'):
                alerts.raise_alert(policy, f'{name}:version_warning:{version}', 'cli_version',
                                   observation['version_warning'], worker=name, level='warn', now=now)
            percent, window, reset = peak(evidence)
            report['workers'][name] = {'action': 'refreshed', 'percent_used': percent, 'window': window}
        else:
            failures = entry.get('failures', 0) + 1
            delay = min(options['backoff']['base_seconds'] * 2 ** (failures - 1), options['backoff']['max_seconds'])
            entry.update(failures=failures, next_due_at=(now + timedelta(seconds=delay)).isoformat(),
                         last_failure_reason=failure_reason(observation))
            report['workers'][name] = {'action': 'failed', 'failures': failures, 'retry_in_seconds': delay,
                                       'reason': (observation or {}).get('reason') if isinstance(observation, dict)
                                       else 'observer_error'}
    save_state(policy, state)
    evaluate_alerts(policy, now=now, io=io, state=state)
    alerts.write_summary(policy, status_rows(policy, now=now, io=io), now=now)
    return report


def evaluate_alerts(policy, now=None, io=None, state=None):
    """Threshold, stale/unknown alerts from cached readings (deduped per meter/threshold/reset)."""
    io = io or default_io(policy)
    state = load_state(policy) if state is None else state
    now = _utcnow(now)
    zone = config.tz(policy)
    warn = policy['run_task']['pacing']['warn_percent']
    stop = policy['run_task']['pacing']['refuse_full_percent']
    raised = []
    for name in workers(policy):
        if name not in io:
            continue
        stale_after = stale_alert_after(policy, name)
        loaded = io[name]['load']()
        evidence = evidence_of(loaded)
        percent, window, reset = peak(evidence)
        if percent is not None:
            for level, limit, what in (('stop', stop, 'stop new full-size work'), ('warn', warn, 'warn')):
                if percent >= limit:
                    record = alerts.raise_alert(
                        policy, f'{name}:{level}:{reset_period(reset)}', 'threshold',
                        f'{name} {window} at {percent}% (>= {limit}%: {what}); resets {_local(_parse(reset), zone)}',
                        worker=name, level=level, now=now)
                    raised += [record] if record else []
                    break  # the higher level implies the lower one
        if exhausted_until(evidence, now):
            continue  # a known-exhausted pool is not "stale"
        if not_installed(policy, name, state):
            # A missing CLI is a setup fact that doctor reports once, not a persistent meter alert (#356).
            alerts.resolve(policy, name, 'stale', now=now)
            continue
        last = _parse((state.get(name) or {}).get('last_success_at'))
        moment, _kind = reading_clock(evidence, loaded if isinstance(loaded, dict) else None)
        newest = max([t for t in (last, moment) if t], default=None)
        if newest is None or now - newest > stale_after:
            since = newest.isoformat() if newest else 'never'
            record = alerts.raise_alert(policy, f'{name}:stale:{since}', 'stale',
                                        f'{name} meter unknown or stale (last good reading {_local(newest, zone)})',
                                        worker=name, level='warn', now=now)
            raised += [record] if record else []
    return raised


def reset_period(reset):
    """Dedupe id for a reset: nearest hour, so readings whose reset jitters by seconds share one alert."""
    moment = _parse(reset)
    if moment is None:
        return str(reset)
    return (moment + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0).strftime('%Y-%m-%dT%H:00Z')


def _local(value, zone=None):
    if value is None:
        return 'never'
    moment = value.astimezone(zone) if zone else value.astimezone()
    return moment.strftime('%d %b %H:%M %Z').strip()


def read_meter(policy, worker, now=None, io=None):
    """One worker's meter: fresh cache first, else one live read of that worker only."""
    io = io if io is not None else default_io(policy, only=worker)
    if worker not in io:
        unmetered = worker == 'developer' or worker in (policy.get('unmetered_workers') or [])
        return {'meters': {}, 'eligible': [worker] if unmetered else [],
                'reason': 'unmetered' if unmetered else 'no_meter', 'source': None}
    clock_injected = now is not None
    now = _utcnow(now)
    cached = io[worker]['load']()
    evidence, source = evidence_of(cached), 'cache'
    limit = max_age_seconds(policy, worker)
    if exhausted_until(evidence, now) is None and not is_fresh(
            evidence, now, max_age_seconds=limit, observation=cached if isinstance(cached, dict) else None):
        observation = observe_meter(policy, worker, io, now=now)
        evidence, source = evidence_of(observation), 'live'
        if not clock_injected:
            now = _utcnow()
        if evidence is not None:
            io[worker]['save'](observation)
    from . import selection
    reason = selection.evidence_reason(worker, evidence, now)
    percent, _, _ = peak(evidence)
    limit = threshold(policy, worker)
    usable = reason in ('quota_available', 'quota_exhausted')
    if reason == 'quota_expired' and exhausted_until(evidence, now) is not None:
        usable = True
    ok = usable and percent is not None and percent < limit
    return {'meters': {worker: percent if usable else None}, 'eligible': [worker] if ok else [],
            'reason': 'quota_available' if ok else 'quota_exhausted_or_over_threshold' if usable else 'quota_unknown',
            'source': source}


def _refresh_stale_for_status(policy, now, io):
    """At most one serial pass, using isolated observer deadlines and a nonblocking lock."""
    names = []
    for name in workers(policy):
        if name not in io:
            continue
        cached = io[name]['load']()
        evidence = evidence_of(cached)
        if not is_fresh(evidence, now, max_age_seconds=max_age_seconds(policy, name),
                        observation=cached if isinstance(cached, dict) else None) \
                and not exhausted_until(evidence, now):
            names.append(name)
    if not names:
        return {}
    try:
        with RefreshLock(_state_path(policy, 'lock_file', 'state/quota_refresh.lock')):
            # Explicit status refresh ignores the background schedule, including backoff.
            _refresh_cycle(policy, names, now, io, forced=True)
    except AlreadyRunning:
        return {name: 'quota refresh already running' for name in names}
    except Exception as error:
        reason = 'status_refresh_failed:' + type(error).__name__
        logging.getLogger(__name__).warning('%s', reason)
        return {name: reason for name in names}
    return {}


def status_rows(policy, now=None, io=None, refresh_stale=False):
    """Cache-only by default (including refresh summaries); status opts into one refresh pass."""
    io = io or default_io(policy)
    clock_injected = now is not None
    now = _utcnow(now)
    refresh_errors = _refresh_stale_for_status(policy, now, io) if refresh_stale else {}
    if refresh_stale and not clock_injected:
        now = _utcnow()
    zone = config.tz(policy)
    state = load_state(policy)
    rows = []
    for name in [w for w in policy['worker_order'] if config.quota_cfg(policy, w) is not None]:
        observation = io[name]['load']() if name in io else None
        evidence = evidence_of(observation)
        percent, window, reset = peak(evidence)
        moment, _kind = reading_clock(evidence, observation if isinstance(observation, dict) else None)
        age = f'{max(0, int((now - moment).total_seconds() // 60))}m' if moment else '-'
        fresh = is_fresh(evidence, now, max_age_seconds=max_age_seconds(policy, name),
                         observation=observation if isinstance(observation, dict) else None)
        until = exhausted_until(evidence, now)
        limit = threshold(policy, name)
        quota = config.quota_cfg(policy, name)
        unavailable = unsupported_reason(policy, name)
        if (not quota.get('enabled', True) or name not in io) and name in (policy.get('unmetered_workers') or []):
            eligible = 'yes (unmetered)'
        elif not quota.get('enabled', True) or name not in io:
            eligible = 'no (observer disabled)'
        elif until:
            eligible = 'no (exhausted)'
        elif not fresh and common.is_not_installed((state.get(name) or {}).get('last_failure_reason')):
            eligible = 'no (not installed)'
        elif not fresh:
            eligible = 'no (stale)' if evidence else 'no (unknown)'
        else:
            eligible = 'yes' if percent is not None and percent < limit else f'no (>= {limit}%)'
        windows = ', '.join(f'{w} {r.get("percent_used")}%' for w, r in ((evidence or {}).get('windows') or {}).items())
        entry = state.get(name) or {}
        bits = [value for value in (unavailable, refresh_errors.get(name), entry.get('last_failure_reason')) if value]
        warning = observation.get('version_warning') if isinstance(observation, dict) else None
        note = age_phrase(evidence, now, policy, name, observation if isinstance(observation, dict) else None)
        if note and note not in bits:
            bits.append(note)
        if warning:
            bits.append(warning)
        if not bits and isinstance(observation, dict) and evidence is None:
            bits.append(failure_reason(observation))
        if not bits and not quota.get('enabled', True):
            bits.append('observer_disabled')
        rows.append({'worker': name, 'used': f'{percent}%' if percent is not None else '?',
                     'windows': windows or '-',
                     'freshness': f'{"fresh" if fresh else "held (exhausted)" if until else "stale"} ({age})',
                     'resets': _local(_parse(reset), zone) if reset else '-', 'eligible': eligible,
                     'failures': entry.get('failures', 0),
                     'reason': '; '.join(str(value) for value in bits) or '-'})
    return rows


def status_table(policy, now=None, io=None):
    rows = status_rows(policy, now=now, io=io, refresh_stale=True)
    headers = ('worker', 'used', 'windows', 'freshness', 'resets', 'eligible', 'reason')
    widths = {h: max([len(h)] + [len(str(r[h])) for r in rows]) for h in headers}
    lines = ['  '.join(h.ljust(widths[h]) for h in headers)]
    lines += ['  '.join(str(r[h]).ljust(widths[h]) for h in headers) for r in rows]
    pending = alerts.open_alerts(policy)
    lines += ['', f'open alerts: {len(pending)}']
    lines += [f'  {a["id"]}  {a["level"]:<4}  {a["message"]}' for a in pending]
    return '\n'.join(lines)


# ---- LaunchAgent (rendered here; loading it is the user's call) ----------------------

def program_path():
    """The installed `llm-router` console script, else `python -m llm_router`."""
    found = shutil.which('llm-router')
    return [found] if found else [sys.executable, '-m', 'llm_router']


def render_agent(policy, program=None):
    options = policy['launch_agent']
    template = resources.files('llm_router').joinpath('templates/launchd.plist').read_text()
    from xml.sax.saxutils import escape
    argv = program or program_path()
    args = ''.join(f'\n    <string>{escape(a)}</string>' for a in argv + ['quota', 'refresh', '--once'])
    # launchd starts with a minimal PATH; carry the PATH the user installed from so CLIs resolve,
    # plus any explicit llm-router / XDG location overrides.
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin:/usr/sbin:/sbin')}
    env.update({k: v for k, v in os.environ.items() if k.startswith('LLM_ROUTER_') or
                k in ('XDG_CONFIG_HOME', 'XDG_STATE_HOME')})
    environment = ''.join(f'\n    <key>{escape(k)}</key>\n    <string>{escape(v)}</string>' for k, v in sorted(env.items()))
    logs = config.state_dir() / 'logs'
    text = (template.replace('__PROGRAM_ARGUMENTS__', args).replace('__ENVIRONMENT__', environment)
            .replace('__STATE_DIR__', str(config.state_dir()))
            .replace('__LOG_DIR__', str(logs))
            .replace('__INTERVAL__', str(int(policy['quota_refresh']['agent_period_seconds'])))
            .replace('__LABEL__', options['label']))
    plistlib.loads(text.encode())  # must be a valid plist
    return text


def agent_commands(policy):
    options = policy['launch_agent']
    target = Path(options['target_dir']).expanduser() / f'{options["label"]}.plist'
    uid = os.getuid()
    return {'plist': str(target),
            'install': ['launchctl', 'bootstrap', f'gui/{uid}', str(target)],
            'uninstall': ['launchctl', 'bootout', f'gui/{uid}/{options["label"]}']}


def install_agent(policy, yes=False, runner=subprocess.run, program=None):
    """Without --yes: print the plist path and exact commands only (nothing written or loaded)."""
    if sys.platform != 'darwin' and not program:
        return {'dry_run': True, 'note': 'LaunchAgents are macOS only; see docs/scheduling.md for systemd/cron'}
    commands = agent_commands(policy)
    text = render_agent(policy, program=program)
    if not yes:
        return {'dry_run': True, 'would_write': commands['plist'], 'would_run': ' '.join(commands['install']),
                'plist': text, 'note': 'Loading a LaunchAgent is an install: rerun with --yes when you mean it.'}
    target = Path(commands['plist'])
    if target.exists():
        return {'dry_run': False, 'refused': f'{target} already exists; uninstall it first'}
    target.parent.mkdir(parents=True, exist_ok=True)
    (config.state_dir() / 'logs').mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    os.chmod(target, 0o644)
    done = runner(commands['install'], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return {'dry_run': False, 'wrote': str(target), 'ran': ' '.join(commands['install']),
            'returncode': done.returncode}


def uninstall_agent(policy, yes=False, runner=subprocess.run):
    commands = agent_commands(policy)
    if not yes:
        return {'dry_run': True, 'would_run': ' '.join(commands['uninstall']), 'would_remove': commands['plist']}
    done = runner(commands['uninstall'], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    Path(commands['plist']).unlink(missing_ok=True)
    return {'dry_run': False, 'ran': ' '.join(commands['uninstall']), 'returncode': done.returncode,
            'removed': commands['plist']}
