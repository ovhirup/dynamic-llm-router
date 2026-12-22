"""Regression pins for silent false-pass gate incidents (#500, #214, #216)."""
import copy
import unittest
from pathlib import Path

from llm_router import batch_runner as br
from llm_router import evidence_loop
from llm_router import gate
from llm_router import job_dispatch as jd
from llm_router import pr_gate as pg

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'gate_false_pass_500'
UNITTEST_CMD = 'python -m unittest discover -t tests -s tests -v'


def _unittest_passed_result(tail: str) -> dict:
    return {'status': 'passed', 'returncode': 0, 'tail': tail, 'command': UNITTEST_CMD}


def _load(name: str) -> str:
    return (FIXTURES / name).read_text()


class GateFalsePass500Tests(unittest.TestCase):
    def test_pytest_exit_zero_with_failed_summary_fails_closed_on_main(self):
        """Pin: gate.evaluate_pytest already rejects exit 0 + failed footer."""
        out = _load('pytest_exit0_failed_summary.txt')
        verdict = gate.evaluate_pytest(0, out)
        self.assertFalse(verdict['ok'], verdict)
        self.assertTrue(any('failed' in reason for reason in verdict['reasons']))

    def test_unittest_exit_zero_with_failed_summary_must_not_pass_gate_tests(self):
        tail = _load('unittest_exit0_failed_summary.txt')
        result = br.gate_tests(_unittest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_unittest_zero_ran_must_not_pass_gate_tests(self):
        tail = _load('unittest_exit0_zero_ran.txt')
        result = br.gate_tests(_unittest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_empty_unittest_tail_must_not_pass_gate_tests(self):
        tail = _load('unittest_exit0_empty.txt')
        result = br.gate_tests(_unittest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_evaluate_test_output_matches_gate_tests_unittest_cases(self):
        for name in ('unittest_exit0_failed_summary.txt', 'unittest_exit0_zero_ran.txt',
                     'unittest_exit0_empty.txt'):
            with self.subTest(fixture=name):
                tail = _load(name)
                verdict = gate.evaluate_test_output(0, tail)
                self.assertFalse(verdict['ok'], verdict)

    def test_empty_job_result_payload_cannot_stay_ok(self):
        base = {
            'ok': True,
            'status': 'committed',
            'decisions': ['kept scope minimal'],
            'check_gaps': ['tests: covers the checks exercised by true'],
            'evidence': {'commands': ['true'], 'exit_codes': [0], 'output_tail': ['ok']},
            'test_command': 'true',
        }
        for field in ('decisions', 'check_gaps', 'evidence'):
            job = copy.deepcopy(base)
            job.pop(field)
            jd._validate_job_result(job)
            self.assertFalse(job['ok'], field)
            self.assertEqual(job['status'], 'incomplete_result')

    def test_checks_ledger_pass_without_evidence_path_fails_closed(self):
        row = evidence_loop.normalize_check_row('u1', 'pytest -q', 'pass', evidence_path=None)
        self.assertEqual(row['status'], 'unresolved')
        self.assertIsNone(row['evidence'])

    def test_push_refuses_when_branch_head_differs_from_tested_commit(self):
        job = {
            'job_id': 'demo-job',
            'repo': '.',
            'branch': 'router/demo',
            'base_sha': 'a' * 40,
            'commit': 'b' * 40,
            'status': 'committed',
        }
        with self.assertRaises(pg.Refused) as refused:
            pg.require_tested_head(job, 'c' * 40)
        self.assertIn('tested commit', str(refused.exception).lower())


if __name__ == '__main__':
    unittest.main()