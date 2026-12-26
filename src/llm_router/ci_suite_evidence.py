"""GitHub CI as the single full-suite gate (#553).

CI runs the complete unittest suite once per PR head and prints one evidence line:

    DLR-SUITE head=<sha> tests=<n> skipped=<n> failures=<n> errors=<n> result=<ok|failed>

The merge gate reads that line back from the run log of the exact PR head and refuses to merge
unless the run completed successfully with more than zero tests and zero skips. Standard library only.
"""

import argparse
import os
import re
import sys
from datetime import datetime

EVIDENCE_TAG = 'DLR-SUITE'
EVIDENCE_RE = re.compile(r'DLR-SUITE head=([0-9a-fA-F]{7,40}) tests=(\d+) skipped=(\d+) failures=(\d+) '
                         r'errors=(\d+) result=(ok|failed)\b')
_RAN_RE = re.compile(r'^Ran (\d+) tests? in ', re.M)
_RESULT_RE = re.compile(r'^(OK|FAILED)(?: \(([^)]*)\))?\s*$', re.M)
_COUNT_RE = re.compile(r'(failures|errors|skipped|expected failures|unexpected successes)=(\d+)')

READY = 'passed'
BLOCKED = ('missing', 'stale', 'incomplete', 'failed', 'skipped', 'cancelled', 'zero_tests')


def parse_unittest_summary(text):
    """Counts from the last unittest summary in `text`; None when no complete summary is present."""
    text = text or ''
    ran = list(_RAN_RE.finditer(text))
    if not ran:
        return None
    results = [m for m in _RESULT_RE.finditer(text) if m.start() > ran[-1].start()]
    if not results:
        return None
    result = results[0]
    counts = {key: int(value) for key, value in _COUNT_RE.findall(result.group(2) or '')}
    return {'tests': int(ran[-1].group(1)), 'skipped': counts.get('skipped', 0),
            'failures': counts.get('failures', 0), 'errors': counts.get('errors', 0),
            'ok': result.group(0).strip() == 'OK'}


def evidence_line(summary, head):
    """The single line CI prints; an unparsable log yields an explicit failed zero-test line."""
    summary = summary or {'tests': 0, 'skipped': 0, 'failures': 0, 'errors': 0, 'ok': False}
    return (f'{EVIDENCE_TAG} head={head} tests={summary["tests"]} skipped={summary["skipped"]} '
            f'failures={summary["failures"]} errors={summary["errors"]} '
            f'result={"ok" if summary["ok"] else "failed"}')


def parse_evidence(text):
    """Every evidence record in a run log (GitHub prefixes log lines; the tag is matched anywhere)."""
    records = []
    for match in EVIDENCE_RE.finditer(text or ''):
        head, tests, skipped, failures, errors, result = match.groups()
        records.append({'head': head.lower(), 'tests': int(tests), 'skipped': int(skipped),
                        'failures': int(failures), 'errors': int(errors), 'ok': result == 'ok'})
    return records


def _same_sha(left, right):
    """Exact match only: CI prints the full head SHA, so a prefix is never accepted."""
    left, right = (left or '').lower(), (right or '').lower()
    return bool(left) and left == right


def pick_run(runs, head):
    """Newest run whose headSha is exactly `head`; returns (run, status) where status is None or blocked."""
    runs = [run for run in (runs or []) if isinstance(run, dict)]
    exact = [run for run in runs if (run.get('headSha') or '').lower() == (head or '').lower()]
    if not exact:
        return None, ('stale' if runs else 'missing')
    exact.sort(key=lambda run: run.get('databaseId') or 0, reverse=True)
    return exact[0], None


def evaluate(head, run=None, log_text=None, run_status=None):
    """Merge readiness of the full-suite evidence for `head`: {'status': passed|<blocked>, 'why': ...}."""
    def out(status, why, record=None):
        return {'status': status, 'ready': status == READY, 'why': why, 'head': head, 'evidence': record,
                'run': (run or {}).get('databaseId')}
    if run_status:
        return out(run_status, f'no GitHub full-suite run for {str(head)[:10]}'
                   if run_status == 'missing' else f'GitHub runs are for another head, not {str(head)[:10]}')
    if run is None:
        return out('missing', f'no GitHub full-suite run for {str(head)[:10]}')
    if (run.get('headSha') or '').lower() != (head or '').lower():
        return out('stale', f'GitHub run is for {str(run.get("headSha"))[:10]}, not {str(head)[:10]}')
    state, conclusion = (run.get('status') or '').lower(), (run.get('conclusion') or '').lower()
    if state != 'completed':
        return out('incomplete', f'GitHub full-suite run is {state or "unknown"}')
    if conclusion == 'cancelled':
        return out('cancelled', 'GitHub full-suite run was cancelled')
    if conclusion == 'skipped':
        return out('skipped', 'GitHub full-suite run was skipped')
    if conclusion != 'success':
        return out('failed', f'GitHub full-suite run concluded {conclusion or "unknown"}')
    records = parse_evidence(log_text)
    if not records:
        return out('incomplete', 'GitHub run log has no full-suite test count')
    matching = [record for record in records if _same_sha(record['head'], head)]
    if not matching:
        return out('stale', 'full-suite test count was recorded for another head')
    for record in matching:
        if not record['ok'] or record['failures'] or record['errors']:
            return out('failed', 'GitHub full suite reported failures', record)
        if record['tests'] <= 0:
            return out('zero_tests', 'GitHub full suite ran zero tests', record)
        if record['skipped']:
            return out('skipped', f'GitHub full suite skipped {record["skipped"]} tests', record)
    best = max(matching, key=lambda record: record['tests'])
    return out(READY, f'GitHub full suite ran {best["tests"]} tests, 0 skipped', best)


def lead_time_seconds(started_at, merged_at):
    """Job start to merge from existing records (job summary started_at, gate merged.at); None if unknown."""
    try:
        start, end = datetime.fromisoformat(started_at), datetime.fromisoformat(merged_at)
    except (TypeError, ValueError):
        return None
    if (start.tzinfo is None) != (end.tzinfo is None):
        return None
    seconds = int((end - start).total_seconds())
    return seconds if seconds >= 0 else None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Record the full-suite test count for one PR head (#553).')
    parser.add_argument('log', help='unittest output captured by CI')
    parser.add_argument('--head', required=True, help='exact PR head SHA')
    parser.add_argument('--checkout', required=True, help='SHA from git rev-parse HEAD in the test checkout')
    args = parser.parse_args(argv)
    try:
        with open(args.log, encoding='utf-8', errors='replace') as handle:
            text = handle.read()
    except OSError:
        text = ''
    summary = parse_unittest_summary(text)
    # Never label a merge-ref checkout (or another commit) with the event's PR head.
    bound = bool(re.fullmatch(r'[0-9a-fA-F]{40}', args.checkout)) and _same_sha(args.checkout, args.head)
    if not bound and summary:
        summary = dict(summary, ok=False)
    line = evidence_line(summary, args.checkout)
    print(line)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write(f'`{line}`\n')
    if (not bound or not summary or not summary['ok'] or summary['tests'] <= 0 or summary['skipped']
            or summary['failures'] or summary['errors']):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
