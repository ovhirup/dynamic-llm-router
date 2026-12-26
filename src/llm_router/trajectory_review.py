"""Local, deterministic trajectory review over saved trace JSONL files (#513).

Reads span files written by `traces.record_span` (one JSON object per line) and reports
three recurring failure patterns, each with trace id, span ids and worker:

- ``retry_loop``: the same worker attempts the same step under the same parent
  ``RETRY_LOOP_MIN_ATTEMPTS`` or more times, with at least ``RETRY_LOOP_MIN_FAILURES`` failures.
- ``wasted_handoff``: a span hands work to another worker (``outputs.handoff_to``) and the
  receiving worker never completes a later attempt in that trace (missing, or every one failed).
- ``reviewer_miss``: a ``judge`` span passes the work (``outputs.verdict`` in ``PASS_VERDICTS``)
  and a later ``test`` / ``test_run`` span under the same parent fails.

Files are opened read-only. No network access and no model calls. Empty, malformed or
truncated files are reported with ``status='invalid'`` and never count as clean. Spans with
unknown kinds are skipped and counted.
"""

import argparse
import json
import sys
from pathlib import Path

PATTERNS = ('retry_loop', 'wasted_handoff', 'reviewer_miss')
KNOWN_KINDS = frozenset(('job', 'wave', 'unit', 'worker_attempt', 'tool', 'test_run', 'judge',
                         'merge_queue', 'plan', 'dispatch', 'test', 'fix', 'approval_wait'))
ATTEMPT_KINDS = frozenset(('worker_attempt', 'fix'))
HANDOFF_KINDS = frozenset(('worker_attempt', 'fix', 'dispatch', 'plan'))
TEST_KINDS = frozenset(('test', 'test_run'))
PASS_VERDICTS = frozenset(('pass', 'approve', 'approved', 'ok', 'lgtm'))
OK_STATUSES = frozenset(('ok', 'passed', 'success'))
RETRY_LOOP_MIN_ATTEMPTS = 3
RETRY_LOOP_MIN_FAILURES = 2


def _is_ok(span):
    return str(span.get('status') or '').lower() in OK_STATUSES


def _is_failed(span):
    return not _is_ok(span)


def _worker(span):
    worker = span.get('worker')
    return str(worker) if worker not in (None, '') else 'unknown'


def _outputs(span):
    outputs = span.get('outputs')
    return outputs if isinstance(outputs, dict) else {}


def read_trace_file(path):
    """Parse one JSONL trace file without modifying it.

    Returns ``{'file', 'spans', 'errors', 'ignored_kinds'}``. ``spans`` keeps file order and
    holds only well-formed spans of known kinds; ``errors`` lists human-readable problems.
    """
    path = Path(path)
    result = {'file': str(path), 'spans': [], 'errors': [], 'ignored_kinds': {}}
    try:
        with open(path, 'rb') as handle:
            data = handle.read()
    except OSError as exc:
        result['errors'].append(f'unreadable: {exc.strerror or exc.__class__.__name__}')
        return result
    text = data.decode('utf-8', 'replace')
    if not text.strip():
        result['errors'].append('empty trace file')
        return result
    lines = text.split('\n')
    last_index = len(lines) - 1
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            span = json.loads(line)
        except json.JSONDecodeError:
            if number - 1 == last_index and not text.endswith('\n'):
                result['errors'].append(f'line {number}: truncated JSON at end of file')
            else:
                result['errors'].append(f'line {number}: malformed JSON')
            continue
        if not isinstance(span, dict):
            result['errors'].append(f'line {number}: span is not a JSON object')
            continue
        missing = [key for key in ('span_id', 'kind') if not isinstance(span.get(key), str) or not span.get(key)]
        if missing:
            result['errors'].append(f"line {number}: missing {', '.join(missing)}")
            continue
        kind = span['kind']
        if kind not in KNOWN_KINDS:
            result['ignored_kinds'][kind] = result['ignored_kinds'].get(kind, 0) + 1
            continue
        span = dict(span)
        span['_line'] = number
        result['spans'].append(span)
    if not result['spans'] and not result['errors']:
        result['errors'].append('no spans with known kinds')
    return result


def _finding(pattern, trace_id, spans, worker, detail):
    return {
        'pattern': pattern,
        'trace_id': trace_id,
        'span_ids': [s['span_id'] for s in spans],
        'worker': worker,
        'detail': detail,
    }


def find_retry_loops(trace_id, spans):
    groups = {}
    for span in spans:
        if span['kind'] in ATTEMPT_KINDS:
            key = (span.get('parent_span_id') or '', str(span.get('name') or ''), _worker(span))
            groups.setdefault(key, []).append(span)
    findings = []
    for (parent, name, worker), attempts in groups.items():
        failures = sum(1 for s in attempts if _is_failed(s))
        if len(attempts) >= RETRY_LOOP_MIN_ATTEMPTS and failures >= RETRY_LOOP_MIN_FAILURES:
            findings.append(_finding('retry_loop', trace_id, attempts, worker,
                                     f'{len(attempts)} attempts at {name!r} ({failures} failed)'))
    return findings


def find_wasted_handoffs(trace_id, spans):
    findings = []
    for index, span in enumerate(spans):
        if span['kind'] not in HANDOFF_KINDS:
            continue
        target = _outputs(span).get('handoff_to')
        if not isinstance(target, str) or not target:
            continue
        later = [s for s in spans[index + 1:] if s['kind'] in ATTEMPT_KINDS and _worker(s) == target]
        if any(_is_ok(s) for s in later):
            continue
        reason = 'receiver never attempted' if not later else 'every receiver attempt failed'
        findings.append(_finding('wasted_handoff', trace_id, [span] + later, _worker(span),
                                 f'handoff to {target!r}: {reason}'))
    return findings


def find_reviewer_misses(trace_id, spans):
    findings = []
    for index, span in enumerate(spans):
        if span['kind'] != 'judge' or not _is_ok(span):
            continue
        verdict = str(_outputs(span).get('verdict') or '').lower()
        if verdict not in PASS_VERDICTS:
            continue
        parent = span.get('parent_span_id')
        failed_tests = [s for s in spans[index + 1:]
                        if s['kind'] in TEST_KINDS and s.get('parent_span_id') == parent and _is_failed(s)]
        if failed_tests:
            findings.append(_finding('reviewer_miss', trace_id, [span, failed_tests[0]], _worker(span),
                                     f'judge verdict {verdict!r} followed by failed test'))
    return findings


def _sort_findings(findings):
    return sorted(findings, key=lambda f: (f['trace_id'], PATTERNS.index(f['pattern']), f['span_ids'], f['worker']))


def review_trace_file(path):
    """Review one file. Returns a report dict with ``status`` of ``clean``, ``findings`` or ``invalid``."""
    parsed = read_trace_file(path)
    by_trace = {}
    fallback = Path(path).stem
    for span in parsed['spans']:
        trace_id = str(span.get('trace_id') or fallback)
        by_trace.setdefault(trace_id, []).append(span)
    findings = []
    for trace_id, spans in by_trace.items():
        findings.extend(find_retry_loops(trace_id, spans))
        findings.extend(find_wasted_handoffs(trace_id, spans))
        findings.extend(find_reviewer_misses(trace_id, spans))
    findings = _sort_findings(findings)
    if parsed['errors']:
        status = 'invalid'
    elif findings:
        status = 'findings'
    else:
        status = 'clean'
    return {
        'file': parsed['file'],
        'status': status,
        'trace_ids': sorted(by_trace),
        'span_count': len(parsed['spans']),
        'errors': list(parsed['errors']),
        'ignored_kinds': dict(sorted(parsed['ignored_kinds'].items())),
        'findings': findings,
    }


def _ranked(counter):
    return [{'key': key, 'count': count} for key, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))]


def summarize(reports):
    """Count how often each pattern, worker and (pattern, worker) pair recurs. Deterministic order."""
    patterns = {p: 0 for p in PATTERNS}
    workers = {}
    pairs = {}
    for report in reports:
        for finding in report['findings']:
            patterns[finding['pattern']] += 1
            workers[finding['worker']] = workers.get(finding['worker'], 0) + 1
            pair = f"{finding['pattern']}:{finding['worker']}"
            pairs[pair] = pairs.get(pair, 0) + 1
    statuses = [r['status'] for r in reports]
    return {
        'files_reviewed': len(reports),
        'clean_files': statuses.count('clean'),
        'files_with_findings': statuses.count('findings'),
        'invalid_files': sorted(r['file'] for r in reports if r['status'] == 'invalid'),
        'patterns': [{'key': p, 'count': patterns[p]} for p in PATTERNS],
        'workers': _ranked(workers),
        'pattern_workers': _ranked(pairs),
    }


def review_traces(paths):
    """Review one or more trace JSONL files. Returns ``{'reports': [...], 'summary': {...}}``."""
    reports = [review_trace_file(p) for p in sorted(str(p) for p in paths)]
    return {'reports': reports, 'summary': summarize(reports)}


def format_review(result):
    lines = []
    for report in result['reports']:
        lines.append(f"{report['file']}: {report['status']}")
        for error in report['errors']:
            lines.append(f'  error: {error}')
        for kind, count in report['ignored_kinds'].items():
            lines.append(f'  ignored unknown kind {kind!r} x{count}')
        for f in report['findings']:
            lines.append(f"  {f['pattern']} trace={f['trace_id']} worker={f['worker']} "
                         f"spans={','.join(f['span_ids'])} ({f['detail']})")
    summary = result['summary']
    lines.append(f"summary: {summary['files_reviewed']} files, {summary['clean_files']} clean, "
                 f"{summary['files_with_findings']} with findings, {len(summary['invalid_files'])} invalid")
    for row in summary['patterns']:
        lines.append(f"  pattern {row['key']}: {row['count']}")
    for row in summary['workers']:
        lines.append(f"  worker {row['key']}: {row['count']}")
    for row in summary['pattern_workers']:
        lines.append(f"  pattern:worker {row['key']}: {row['count']}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m llm_router.trajectory_review',
                                     description='Review saved trace JSONL files for recurring failure patterns.')
    parser.add_argument('paths', nargs='+', help='trace .jsonl files')
    parser.add_argument('--json', action='store_true', help='emit JSON')
    args = parser.parse_args(argv)
    result = review_traces(args.paths)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else format_review(result))
    if result['summary']['invalid_files']:
        return 2
    return 1 if result['summary']['files_with_findings'] else 0


if __name__ == '__main__':
    sys.exit(main())
