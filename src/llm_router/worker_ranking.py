"""Dashboard worker ranking from attributed run records (Related: #549).

Reuses worker capacity rows from telemetry_metrics.compute_workers; does not re-derive meters.
Output is limited to public worker ids, counts, percentages, and timestamps for later sanitization.

``run_records`` must be an iterable of mapping records (see ``coerce_run_records``); a bare path
string is ignored so misconfiguration cannot crash selection.
"""
from collections import Counter, defaultdict
from datetime import timedelta
import re

from . import telemetry_metrics as metrics

MIN_ATTEMPTS = 5
RECENT_WINDOW_DAYS = 7
CODING_WEIGHT_SUCCESS = 0.6
CODING_WEIGHT_ZERO_SKIP = 0.4
FORMULA_DOC = 'worker-ranking.md'

INFRASTRUCTURE_KINDS = frozenset((
    'no_eligible_worker', 'invalid_dispatch', 'unsupported_class',
    'existing_branch', 'cancelled_ci', 'quota_hold',
))

WORKER_FAILURE_KINDS = frozenset((
    'no_change', 'failed_tests', 'builtin_rejection', 'independent_revise',
))

_REPO_PATH = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
_ABS_PATH = re.compile(r'(?:^|[\s"\'])/(?:Users|home|private|var)/')


def _clock(now):
    return metrics._clock(now)


def _iso(value):
    return metrics._iso(value)


def _time(value):
    return metrics._time(value)


def _name(value):
    return metrics._name(value)


def failure_class(record):
    """Return infrastructure, worker, or None when the row is not a failure."""
    explicit = record.get('failure_class')
    if explicit in ('infrastructure', 'worker'):
        return explicit
    kind = record.get('failure_kind')
    if kind in INFRASTRUCTURE_KINDS:
        return 'infrastructure'
    if kind in WORKER_FAILURE_KINDS:
        return 'worker'
    if record.get('outcome') in ('blocked', 'refused'):
        return 'infrastructure'
    if not _name(record.get('worker')) or record.get('worker') == 'unknown':
        return 'infrastructure'
    return None


def _role(record):
    role = record.get('role')
    return role if role in ('coding', 'review') else None


def _in_window(record, now, days):
    moment = _time(record.get('finished_at'))
    if moment is None:
        return False
    if days is None:
        return moment <= now
    cutoff = now - timedelta(days=days)
    return cutoff <= moment <= now


def _coding_success(record):
    if record.get('failure_class') == 'worker' or record.get('failure_kind') in WORKER_FAILURE_KINDS:
        return False
    if record.get('ok') is True:
        return True
    outcome = (record.get('outcome') or '').lower()
    if outcome in ('committed', 'finished', 'success', 'merged'):
        status = record.get('tests_status')
        skipped = record.get('tests_skipped')
        if status == 'failed':
            return False
        if status == 'passed' and type(skipped) is int and skipped != 0:
            return False
        return True
    return False


_REVISE_SUBJECT_KEYS = ('subject_worker', 'coded_by', 'change_worker', 'author_worker')


def coerce_run_records(value):
    """Return a tuple of record dicts; reject path strings and other non-list shapes."""
    if value is None:
        return ()
    if isinstance(value, str):
        return ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(item for item in value if isinstance(item, dict))


def _revise_subject(record):
    for key in _REVISE_SUBJECT_KEYS:
        name = _name(record.get(key))
        if name != 'unknown':
            return name
    return None


def _synthetic_revise_failure(review_record, subject):
    return dict(
        worker=subject,
        role='coding',
        job_id=review_record.get('job_id'),
        finished_at=review_record.get('finished_at'),
        failure_kind='independent_revise',
        failure_class='worker',
        ok=False,
    )


def _proof_row(record):
    row = {'job_id': _name(record.get('job_id'))}
    if record.get('pr_number') is not None:
        row['pr_number'] = record['pr_number']
    if record.get('review_verdict'):
        row['review_verdict'] = str(record['review_verdict']).lower()
    if record.get('tests_status'):
        row['tests_status'] = record['tests_status']
    if type(record.get('tests_skipped')) is int:
        row['tests_skipped'] = record['tests_skipped']
    if record.get('outcome'):
        row['outcome'] = record['outcome']
    if record.get('failure_kind'):
        row['failure_kind'] = record['failure_kind']
    return row


def _score_coding(rows):
    if not rows:
        return None, []
    successes = sum(_coding_success(row) for row in rows)
    tested = [row for row in rows if row.get('tests_status') == 'passed'
              and type(row.get('tests_skipped')) is int]
    zero_skip = sum(row['tests_skipped'] == 0 for row in tested)
    success_rate = successes / len(rows)
    gate_rate = zero_skip / len(tested) if tested else success_rate
    score = round(100.0 * (CODING_WEIGHT_SUCCESS * success_rate + CODING_WEIGHT_ZERO_SKIP * gate_rate), 2)
    proof = [_proof_row(row) for row in rows]
    return score, proof


def _verdict_bucket(verdict):
    value = (verdict or '').lower()
    if value in ('approve', 'approved'):
        return 'approve'
    if value == 'revise':
        return 'revise'
    if value in ('reject', 'rejected'):
        return 'reject'
    return 'other'


def _summarize_review(rows):
    mix = Counter()
    for row in rows:
        mix[_verdict_bucket(row.get('review_verdict'))] += 1
    return dict(sorted(mix.items())), [_proof_row(row) for row in rows]


def _review_entries(by_worker, min_attempts):
    summaries = []
    insufficient = []
    for worker in sorted(by_worker):
        rows = by_worker[worker]
        count = len(rows)
        if count < min_attempts:
            insufficient.append(dict(
                worker=worker,
                label='insufficient evidence',
                sample_size=count,
                proof=[_proof_row(row) for row in rows],
            ))
            continue
        verdict_mix, proof = _summarize_review(rows)
        summaries.append(dict(worker=worker, sample_size=count, verdict_mix=verdict_mix, proof=proof))
    return summaries, insufficient


def _rank_entries(by_worker, role, scorer, min_attempts):
    ranked = []
    insufficient = []
    for worker in sorted(by_worker):
        rows = by_worker[worker]
        count = len(rows)
        if count < min_attempts:
            insufficient.append(dict(
                worker=worker,
                label='insufficient evidence',
                sample_size=count,
                proof=[_proof_row(row) for row in rows],
            ))
            continue
        score, proof = scorer(rows)
        ranked.append(dict(worker=worker, score=score, sample_size=count, proof=proof))
    ranked.sort(key=lambda row: (-row['score'], row['worker']))
    for index, row in enumerate(ranked, 1):
        row['rank'] = index
    return ranked, insufficient


def _failure_totals(run_records, now, days):
    infra = worker = 0
    infra_kinds = defaultdict(int)
    worker_kinds = defaultdict(int)
    for record in run_records:
        if not _in_window(record, now, days):
            continue
        kind = failure_class(record)
        if kind == 'infrastructure':
            infra += 1
            key = record.get('failure_kind') or record.get('outcome') or 'infrastructure'
            infra_kinds[str(key)] += 1
        elif kind == 'worker':
            worker += 1
            key = record.get('failure_kind') or record.get('outcome') or 'worker'
            worker_kinds[str(key)] += 1
    return dict(
        infrastructure_count=infra,
        worker_caused_count=worker,
        infrastructure_kinds=dict(sorted(infra_kinds.items())),
        worker_failure_kinds=dict(sorted(worker_kinds.items())),
    )


def _attach_burn(rows, worker_rows):
    by_id = {row['id']: row for row in worker_rows}
    for entry in rows:
        meter = by_id.get(entry['worker'], {})
        used = meter.get('used_pct')
        remaining = meter.get('remaining_pct')
        status = meter.get('status')
        stale = status == 'stale' or remaining is None
        entry['burn'] = dict(
            status='missing' if not meter else ('stale' if stale else 'ok'),
            used_pct=used,
            remaining_pct=remaining,
            burn_rate_pct_per_hour=meter.get('burn_rate_pct_per_hour'),
            reset_at=meter.get('reset_at'),
            seconds_to_reset=meter.get('seconds_to_reset'),
        )


def disproportionate_burn(worker_rows):
    """Flag one worker only when fresh meters support it via remaining allowance vs reset."""
    fresh = []
    for row in worker_rows:
        if row.get('status') == 'stale':
            continue
        remaining = row.get('remaining_pct')
        reset = row.get('seconds_to_reset')
        burn = row.get('burn_rate_pct_per_hour')
        if not metrics._number(remaining) or not metrics._number(reset) or reset <= 0:
            continue
        if not metrics._number(burn) or burn <= 0:
            continue
        hours = max(reset / 3600.0, 0.25)
        runway = remaining / hours
        fresh.append((row['id'], runway, remaining, reset, burn))
    if len(fresh) < 2:
        return None
    median_runway = sorted(item[1] for item in fresh)[len(fresh) // 2]
    worst = min(fresh, key=lambda item: item[1])
    if worst[1] > median_runway * 0.5:
        return None
    worker, runway, remaining, reset, burn = worst
    return dict(
        worker=worker,
        evidence=(
            f'{worker} burn {burn:.2f}%/hr with {remaining:.1f}% remaining '
            f'and {int(reset)}s to reset (runway {runway:.2f} pct·hr⁻¹ vs median {median_runway:.2f})'
        ),
    )


def build_worker_ranking(run_records=(), worker_rows=(), *, now=None, min_attempts=MIN_ATTEMPTS,
                         recent_days=RECENT_WINDOW_DAYS):
    """Return dashboard-ready ranking for overall and recent windows."""
    now = _clock(now)
    run_records = list(coerce_run_records(run_records))
    worker_rows = list(worker_rows)
    windows = []
    for window_id, label, days in (
        ('overall', 'Overall', None),
        ('recent', f'Last {recent_days} days', recent_days),
    ):
        coding = defaultdict(list)
        review = defaultdict(list)
        for record in run_records:
            role = _role(record)
            if role is None or failure_class(record) == 'infrastructure':
                continue
            worker = _name(record.get('worker'))
            if worker == 'unknown':
                continue
            if not _in_window(record, now, days):
                continue
            if role == 'coding':
                coding[worker].append(record)
                continue
            review[worker].append(record)
            if _verdict_bucket(record.get('review_verdict')) == 'revise':
                subject = _revise_subject(record)
                if subject and subject != 'unknown':
                    coding[subject].append(_synthetic_revise_failure(record, subject))
        coding_ranked, coding_low = _rank_entries(coding, 'coding', _score_coding, min_attempts)
        review_summaries, review_low = _review_entries(review, min_attempts)
        for bucket in (coding_ranked, coding_low, review_summaries, review_low):
            _attach_burn(bucket, worker_rows)
        windows.append(dict(
            id=window_id,
            label=label,
            window_days=days,
            sample_floor=min_attempts,
            coding=dict(ranked=coding_ranked, insufficient_evidence=coding_low),
            review=dict(summaries=review_summaries, insufficient_evidence=review_low),
            failures=_failure_totals(run_records, now, days),
        ))
    return dict(
        schema_version='1.0',
        formula_doc=FORMULA_DOC,
        failure_legend=dict(
            infrastructure=sorted(INFRASTRUCTURE_KINDS),
            worker_caused=sorted(WORKER_FAILURE_KINDS),
            note=('Infrastructure and scheduler stops are excluded from worker scores. '
                  'Worker-caused failures count against the role score.'),
        ),
        windows=windows,
        disproportionate_burn=disproportionate_burn(worker_rows),
    )


def ranking_strength(ranking, role, worker, *, window_id='recent'):
    """Normalized [0,1] strength from a built ranking, or None when unranked."""
    if ranking is None:
        return None
    windows = {row['id']: row for row in ranking.get('windows') or ()}
    section = (windows.get(window_id) or {}).get(role) or {}
    for entry in section.get('ranked') or ():
        if entry.get('worker') == worker and metrics._number(entry.get('score')):
            return max(0.0, min(1.0, entry['score'] / 100.0))
    return None


def assert_public_shape(ranking):
    """Raise AssertionError when output may contain private paths or repo slugs."""
    text = repr(ranking)
    if _ABS_PATH.search(text):
        raise AssertionError('ranking output contains an absolute path')
    if _REPO_PATH.search(text):
        raise AssertionError('ranking output contains a repository slug')