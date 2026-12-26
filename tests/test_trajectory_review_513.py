"""Local deterministic trajectory review over saved trace JSONL fixtures (#513)."""
import contextlib
import io
import json
from pathlib import Path
import socket
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import trajectory_review as tr

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'trajectory_review_513'
POSITIVE = {
    'retry_loop': FIXTURES / 'retry_loop_positive.jsonl',
    'wasted_handoff': FIXTURES / 'wasted_handoff_positive.jsonl',
    'reviewer_miss': FIXTURES / 'reviewer_miss_positive.jsonl',
}
CLEAN = {
    'retry_loop': FIXTURES / 'retry_loop_clean.jsonl',
    'wasted_handoff': FIXTURES / 'wasted_handoff_clean.jsonl',
    'reviewer_miss': FIXTURES / 'reviewer_miss_clean.jsonl',
}
INVALID = ('empty.jsonl', 'malformed.jsonl', 'truncated.jsonl')


def _snapshot(paths):
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}


class TrajectoryReviewTests(unittest.TestCase):
    def test_fixtures_exist(self):
        for path in list(POSITIVE.values()) + list(CLEAN.values()):
            self.assertTrue(path.is_file(), path)
        for name in INVALID:
            self.assertTrue((FIXTURES / name).is_file(), name)

    def test_retry_loop_positive(self):
        report = tr.review_trace_file(POSITIVE['retry_loop'])
        self.assertEqual(report['status'], 'findings')
        self.assertEqual(report['findings'], [{
            'pattern': 'retry_loop', 'trace_id': 'tr-retry-pos', 'span_ids': ['a1', 'a2', 'a3'],
            'worker': 'codex', 'detail': "3 attempts at 'implement' (3 failed)",
        }])

    def test_wasted_handoff_positive(self):
        report = tr.review_trace_file(POSITIVE['wasted_handoff'])
        self.assertEqual(report['status'], 'findings')
        self.assertEqual(len(report['findings']), 1)
        finding = report['findings'][0]
        self.assertEqual(finding['pattern'], 'wasted_handoff')
        self.assertEqual(finding['trace_id'], 'tr-handoff-pos')
        self.assertEqual(finding['span_ids'], ['h1', 'h2'])
        self.assertEqual(finding['worker'], 'claude')
        self.assertIn("'cursor'", finding['detail'])

    def test_wasted_handoff_without_receiver_attempt(self):
        spans = [{'span_id': 'x1', 'kind': 'dispatch', 'status': 'ok', 'worker': 'claude',
                  'outputs': {'handoff_to': 'codex'}}]
        findings = tr.find_wasted_handoffs('t', spans)
        self.assertEqual([f['span_ids'] for f in findings], [['x1']])
        self.assertIn('never attempted', findings[0]['detail'])

    def test_reviewer_miss_positive(self):
        report = tr.review_trace_file(POSITIVE['reviewer_miss'])
        self.assertEqual(report['status'], 'findings')
        self.assertEqual(report['findings'], [{
            'pattern': 'reviewer_miss', 'trace_id': 'tr-review-pos', 'span_ids': ['r2', 'r3'],
            'worker': 'grok-build', 'detail': "judge verdict 'approve' followed by failed test",
        }])

    def test_clean_traces_produce_no_findings_for_any_pattern(self):
        for pattern, path in CLEAN.items():
            with self.subTest(pattern=pattern):
                report = tr.review_trace_file(path)
                self.assertEqual(report['errors'], [])
                self.assertEqual(report['findings'], [])
                self.assertEqual(report['status'], 'clean')

    def test_each_positive_fixture_triggers_only_its_pattern(self):
        for pattern, path in POSITIVE.items():
            with self.subTest(pattern=pattern):
                report = tr.review_trace_file(path)
                self.assertEqual({f['pattern'] for f in report['findings']}, {pattern})
                for finding in report['findings']:
                    self.assertTrue(finding['trace_id'])
                    self.assertTrue(finding['span_ids'])
                    self.assertTrue(finding['worker'])

    def test_empty_file_is_invalid_not_clean(self):
        report = tr.review_trace_file(FIXTURES / 'empty.jsonl')
        self.assertEqual(report['status'], 'invalid')
        self.assertEqual(report['errors'], ['empty trace file'])

    def test_malformed_file_is_invalid_with_line_errors(self):
        report = tr.review_trace_file(FIXTURES / 'malformed.jsonl')
        self.assertEqual(report['status'], 'invalid')
        self.assertEqual(report['errors'], [
            'line 2: malformed JSON',
            'line 3: span is not a JSON object',
            'line 4: missing span_id',
        ])
        self.assertEqual(report['span_count'], 2)

    def test_truncated_file_is_invalid(self):
        report = tr.review_trace_file(FIXTURES / 'truncated.jsonl')
        self.assertEqual(report['status'], 'invalid')
        self.assertEqual(report['errors'], ['line 2: truncated JSON at end of file'])

    def test_missing_file_is_invalid(self):
        report = tr.review_trace_file(FIXTURES / 'does_not_exist.jsonl')
        self.assertEqual(report['status'], 'invalid')
        self.assertTrue(report['errors'][0].startswith('unreadable'))

    def test_unknown_span_kinds_ignored_safely(self):
        report = tr.review_trace_file(FIXTURES / 'unknown_kind_clean.jsonl')
        self.assertEqual(report['status'], 'clean')
        self.assertEqual(report['ignored_kinds'], {'telepathy': 1})
        self.assertEqual(report['findings'], [])

    def test_only_unknown_kinds_is_not_clean(self):
        spans = tr.read_trace_file(FIXTURES / 'unknown_kind_clean.jsonl')
        self.assertEqual(spans['errors'], [])
        with mock.patch.object(tr, 'KNOWN_KINDS', frozenset()):
            report = tr.review_trace_file(FIXTURES / 'unknown_kind_clean.jsonl')
        self.assertEqual(report['status'], 'invalid')
        self.assertEqual(report['errors'], ['no spans with known kinds'])

    def test_summary_counts_patterns_and_workers_deterministically(self):
        paths = list(POSITIVE.values()) + list(CLEAN.values()) + [FIXTURES / n for n in INVALID]
        first = tr.review_traces(paths)
        second = tr.review_traces(list(reversed(paths)) + [POSITIVE['retry_loop']])
        summary = first['summary']
        self.assertEqual(summary['files_reviewed'], 9)
        self.assertEqual(summary['clean_files'], 3)
        self.assertEqual(summary['files_with_findings'], 3)
        self.assertEqual([Path(p).name for p in summary['invalid_files']], sorted(INVALID))
        self.assertEqual(summary['patterns'], [
            {'key': 'retry_loop', 'count': 1},
            {'key': 'wasted_handoff', 'count': 1},
            {'key': 'reviewer_miss', 'count': 1},
        ])
        self.assertEqual(summary['workers'], [
            {'key': 'claude', 'count': 1}, {'key': 'codex', 'count': 1}, {'key': 'grok-build', 'count': 1},
        ])
        # The duplicated retry fixture makes codex and retry_loop recur; order stays stable.
        self.assertEqual(second['summary']['workers'][0], {'key': 'codex', 'count': 2})
        self.assertEqual(second['summary']['pattern_workers'][0], {'key': 'retry_loop:codex', 'count': 2})
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(tr.review_traces(paths), sort_keys=True))

    def test_no_network_and_files_unmodified(self):
        paths = sorted(FIXTURES.glob('*.jsonl'))
        before = _snapshot(paths)

        def _blocked(*args, **kwargs):
            raise AssertionError('network access attempted')

        with mock.patch.object(socket, 'socket', _blocked), \
                mock.patch.object(socket, 'create_connection', _blocked):
            result = tr.review_traces(paths)
        self.assertEqual(result['summary']['files_reviewed'], len(paths))
        self.assertEqual(_snapshot(paths), before)

    def test_main_prints_text_and_json_with_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tr.main([str(CLEAN['retry_loop'])])
        self.assertEqual(code, 0)
        self.assertIn('clean', out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tr.main(['--json', str(POSITIVE['reviewer_miss'])])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())['summary']['patterns'][2]['count'], 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tr.main([str(FIXTURES / 'truncated.jsonl')])
        self.assertEqual(code, 2)
        self.assertIn('truncated JSON', out.getvalue())


if __name__ == '__main__':
    unittest.main()
