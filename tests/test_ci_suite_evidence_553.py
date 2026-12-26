"""#553: GitHub CI is the single full-suite gate; the evidence parser and readiness rules."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from llm_router import ci_suite_evidence as cse

HEAD = 'a' * 40
OTHER = 'b' * 40


def run(head=HEAD, status='completed', conclusion='success', number=11):
    return {'databaseId': number, 'headSha': head, 'status': status, 'conclusion': conclusion}


def log(head=HEAD, tests=812, skipped=0, failures=0, errors=0, result='ok'):
    return (f'test (ubuntu-latest, 3.12)\tFull-suite test count\t2026-12-27T00:00:00Z '
            f'DLR-SUITE head={head} tests={tests} skipped={skipped} failures={failures} '
            f'errors={errors} result={result}\n')


class SummaryParsingTests(unittest.TestCase):
    def test_ok_summary(self):
        text = 'test_a ... ok\n----\nRan 812 tests in 901.2s\n\nOK\n'
        self.assertEqual(cse.parse_unittest_summary(text),
                         {'tests': 812, 'skipped': 0, 'failures': 0, 'errors': 0, 'ok': True})

    def test_ok_with_skips_is_counted(self):
        summary = cse.parse_unittest_summary('Ran 5 tests in 0.1s\n\nOK (skipped=2)\n')
        self.assertEqual((summary['tests'], summary['skipped'], summary['ok']), (5, 2, False))

    def test_every_decorated_success_is_blocked(self):
        for decoration in ('expected failures=1', 'unexpected successes=1', 'skipped=0', 'unknown=1'):
            with self.subTest(decoration=decoration):
                summary = cse.parse_unittest_summary(f'Ran 5 tests in 1s\n\nOK ({decoration})\n')
                self.assertFalse(summary['ok'])
                self.assertFalse(cse.evaluate(HEAD, run=run(),
                                             log_text=cse.evidence_line(summary, HEAD))['ready'])

    def test_failed_summary(self):
        summary = cse.parse_unittest_summary('Ran 9 tests in 1s\n\nFAILED (failures=1, errors=2, skipped=1)\n')
        self.assertEqual(summary, {'tests': 9, 'skipped': 1, 'failures': 1, 'errors': 2, 'ok': False})

    def test_truncated_log_has_no_summary(self):
        self.assertIsNone(cse.parse_unittest_summary('test_a ... ok\n'))
        self.assertIsNone(cse.parse_unittest_summary('Ran 3 tests in 1s\n'))

    def test_evidence_line_round_trips(self):
        line = cse.evidence_line({'tests': 7, 'skipped': 0, 'failures': 0, 'errors': 0, 'ok': True}, HEAD)
        self.assertEqual(cse.parse_evidence(line)[0]['tests'], 7)
        missing = cse.parse_evidence(cse.evidence_line(None, HEAD))[0]
        self.assertEqual((missing['tests'], missing['ok']), (0, False))


class CliTests(unittest.TestCase):
    def _main(self, text, checkout=HEAD):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'suite.log'
            path.write_text(text)
            summary_file = Path(tmp) / 'summary.md'
            out = io.StringIO()
            old = os.environ.get('GITHUB_STEP_SUMMARY')
            os.environ['GITHUB_STEP_SUMMARY'] = str(summary_file)
            try:
                with contextlib.redirect_stdout(out):
                    code = cse.main([str(path), '--head', HEAD, '--checkout', checkout])
            finally:
                if old is None:
                    os.environ.pop('GITHUB_STEP_SUMMARY', None)
                else:
                    os.environ['GITHUB_STEP_SUMMARY'] = old
            return code, out.getvalue(), summary_file.read_text()

    def test_cli_records_counts_and_passes_clean_suite(self):
        code, out, summary = self._main('Ran 4 tests in 0.2s\n\nOK\n')
        self.assertEqual(code, 0)
        self.assertIn(f'DLR-SUITE head={HEAD} tests=4 skipped=0', out)
        self.assertIn('tests=4', summary)

    def test_cli_fails_on_skips_zero_tests_and_missing_summary(self):
        self.assertEqual(self._main('Ran 4 tests in 0.2s\n\nOK (skipped=1)\n')[0], 1)
        self.assertEqual(self._main('Ran 0 tests in 0.0s\n\nOK\n')[0], 1)
        code, out, _ = self._main('interrupted\n')
        self.assertEqual(code, 1)
        self.assertIn('tests=0', out)

    def test_cli_binds_to_checked_out_commit(self):
        code, out, _ = self._main('Ran 4 tests in 0.2s\n\nOK\n', checkout=OTHER)
        self.assertEqual(code, 1)
        record = cse.parse_evidence(out)[0]
        self.assertEqual(record['head'], OTHER)
        self.assertFalse(record['ok'])
        self.assertFalse(cse.evaluate(HEAD, run=run(), log_text=out)['ready'])
        self.assertEqual(self._main('Ran 4 tests in 1s\n\nOK\n', checkout=HEAD[:12])[0], 1)

    def test_cli_rejects_decorated_success(self):
        for decoration in ('expected failures=1', 'skipped=0', 'unexpected successes=1', 'unknown=1'):
            with self.subTest(decoration=decoration):
                code, out, _ = self._main(f'Ran 4 tests in 1s\n\nOK ({decoration})\n')
                self.assertEqual(code, 1)
                self.assertIn('result=failed', out)

    def test_workflow_tests_pr_checkout_and_measures_actual_head(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/ci.yml').read_text()
        suite_job = workflow.split('  test:\n', 1)[1].split('  dlr-check:\n', 1)[0]
        self.assertIn('ref: ${{ github.event.pull_request.head.sha || github.sha }}', suite_job)
        self.assertIn('--checkout "$(git rev-parse HEAD)"', suite_job)
        self.assertIn('python -m unittest discover -t . -s . -v', suite_job)


class ReadinessTests(unittest.TestCase):
    def test_complete_suite_for_exact_head_is_ready(self):
        result = cse.evaluate(HEAD, run=run(), log_text=log())
        self.assertTrue(result['ready'])
        self.assertEqual(result['evidence']['tests'], 812)

    def test_missing_run_blocks(self):
        chosen, status = cse.pick_run([], HEAD)
        self.assertEqual(status, 'missing')
        self.assertFalse(cse.evaluate(HEAD, run=chosen, run_status=status)['ready'])
        self.assertEqual(cse.evaluate(HEAD)['status'], 'missing')

    def test_stale_run_blocks(self):
        chosen, status = cse.pick_run([run(head=OTHER)], HEAD)
        self.assertEqual(status, 'stale')
        self.assertEqual(cse.evaluate(HEAD, run=run(head=OTHER), log_text=log())['status'], 'stale')
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=log(head=OTHER))['status'], 'stale')

    def test_prefix_of_head_is_not_accepted(self):
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=log(head=HEAD[:12]))['status'], 'stale')

    def test_pick_run_takes_newest_exact_run(self):
        chosen, status = cse.pick_run([run(number=3), run(number=9, conclusion='failure'), run(head=OTHER, number=20)],
                                      HEAD)
        self.assertIsNone(status)
        self.assertEqual(chosen['databaseId'], 9)

    def test_failed_run_blocks(self):
        self.assertEqual(cse.evaluate(HEAD, run=run(conclusion='failure'), log_text=log())['status'], 'failed')
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=log(failures=1, result='failed'))['status'],
                         'failed')

    def test_skipped_run_and_skipped_tests_block(self):
        self.assertEqual(cse.evaluate(HEAD, run=run(conclusion='skipped'))['status'], 'skipped')
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=log(skipped=1))['status'], 'skipped')

    def test_cancelled_run_blocks(self):
        self.assertEqual(cse.evaluate(HEAD, run=run(conclusion='cancelled'))['status'], 'cancelled')

    def test_incomplete_run_or_log_blocks(self):
        self.assertEqual(cse.evaluate(HEAD, run=run(status='in_progress', conclusion=''))['status'], 'incomplete')
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text='no evidence here\n')['status'], 'incomplete')
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=None)['status'], 'incomplete')

    def test_zero_tests_blocks(self):
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=log(tests=0))['status'], 'zero_tests')

    def test_any_bad_matrix_entry_blocks(self):
        text = log() + log(skipped=2)
        self.assertEqual(cse.evaluate(HEAD, run=run(), log_text=text)['status'], 'skipped')

    def test_lead_time_from_existing_records(self):
        self.assertEqual(cse.lead_time_seconds('2026-12-12T09:00:00+05:30', '2026-12-12T10:30:00+05:30'), 5400)
        self.assertIsNone(cse.lead_time_seconds(None, '2026-12-12T10:30:00+05:30'))
        self.assertIsNone(cse.lead_time_seconds('2026-12-12T11:00:00+05:30', '2026-12-12T10:30:00+05:30'))
        self.assertIsNone(cse.lead_time_seconds('2026-12-12T09:00:00', '2026-12-12T10:30:00+05:30'))


if __name__ == '__main__':
    unittest.main()
