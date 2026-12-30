"""Job result evidence is required, ordered, and persisted without losing redaction."""
import copy
import json
import unittest
from pathlib import Path

import test_job_dispatch
import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import job_dispatch as jd


class JobResultEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_job_dispatch.JobTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.worker("open('out.txt','w').write('hi\\n')", 'grok-build')

    def result(self, **options):
        options.setdefault('worker', 'grok-build')
        options.setdefault('test_cmd', "printf 'Ran 2 tests\\n\\nOK\\nskipped%s0\\n' '='")
        return self.fixture.job(**options)

    def stored(self, result):
        return json.loads((self.fixture.base / 'jobs' / f'{result["job_id"]}.json').read_text())

    def test_success_persists_evidence_before_report_summary(self):
        result = self.result()
        self.assertTrue(result['ok'], result)
        self.assertIn('decisions', result)
        self.assertTrue(result['decisions'])
        self.assertTrue(result['check_gaps'])
        self.assertEqual(result['evidence']['commands'], [result['test_command']])
        self.assertEqual(result['evidence']['exit_codes'], [0])
        self.assertEqual(result['evidence']['output_tail'],
                         ['Ran 2 tests\n\nOK\nskipped' + chr(61) + '0\n'])
        for field in ('decisions', 'check_gaps', 'evidence'):
            self.assertEqual(self.stored(result)[field], result[field])
        report = Path(result['vault_note']).read_text()
        for heading in ('## Evidence', '## Decisions', '## Check gaps'):
            self.assertIn(heading, report)
        self.assertLess(report.index('Ran 2 tests'), report.index('## Summary'))
        self.assertIn(result['test_command'], report)
        self.assertIn('Exit code: 0', report)
        self.assertIn('skipped' + chr(61) + '0', report)
        self.assertTrue(any('does not' in gap for gap in result['check_gaps']))
        self.assertTrue(any('default' in decision.lower() for decision in result['decisions']))
        self.assertTrue(any('out of scope' in decision.lower() for decision in result['decisions']))

    def test_missing_or_empty_result_fields_cannot_be_stored_as_ok(self):
        valid = self.result()
        for field in ('decisions', 'check_gaps', 'evidence'):
            for value in (None, [], '', ['   ']):
                with self.subTest(field=field, value=value):
                    job = copy.deepcopy(valid)
                    if value is None:
                        job.pop(field)
                    else:
                        job[field] = value
                    stored = jd._store_job(self.fixture.policy, job)
                    self.assertFalse(stored['ok'], field)
                    self.assertEqual(stored['status'], 'incomplete_result')
                    self.assertFalse(self.stored(valid)['ok'])

    def test_missing_or_malformed_command_evidence_cannot_be_ok(self):
        valid = self.result()
        mutations = [
            ('commands', None), ('exit_codes', None), ('output_tail', None),
            ('commands', []), ('commands', [' ']), ('commands', 'true'),
            ('exit_codes', []), ('exit_codes', [True]), ('exit_codes', ['0']),
            ('output_tail', []), ('output_tail', [None]),
        ]
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                job = copy.deepcopy(valid)
                if value is None:
                    job['evidence'].pop(field)
                else:
                    job['evidence'][field] = value
                self.assertFalse(jd._store_job(self.fixture.policy, job)['ok'])

    def test_recorded_approval_cannot_restore_ok_with_missing_evidence(self):
        valid = self.result()
        valid['review_required'] = True
        valid['review'] = {'status': 'pending'}
        valid.pop('evidence', None)
        path = self.fixture.base / 'jobs' / f'{valid["job_id"]}.json'
        path.write_text(json.dumps(valid))
        reviewed = jd.record_review(valid['job_id'], 'approve', policy=self.fixture.policy)
        self.assertFalse(reviewed['ok'])
        self.assertFalse(self.stored(valid)['ok'])
        snapshot = copy.deepcopy(valid)
        snapshot['ok'] = True
        self.assertFalse(jd._store_job(self.fixture.policy, snapshot)['ok'])

    def test_retry_keeps_every_command_exit_and_tail_in_order(self):
        result = self.result(test_cmd="test -f tried.txt || { touch tried.txt; printf 'first failure\\n'; exit 1; }; printf 'second success\\n'")
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['evidence']['commands'], [result['test_command']] * 2)
        self.assertEqual(result['evidence']['exit_codes'], [1, 0])
        self.assertEqual(result['evidence']['output_tail'], ['first failure\n', 'second success\n'])
        test_gaps = [line for line in result['check_gaps'] if line.startswith('Tests ')]
        self.assertEqual(len(test_gaps), 2)
        self.assertTrue(all('does not' in line for line in test_gaps))

    def test_failed_job_still_has_required_fields(self):
        self.fixture.worker('import sys; sys.exit(1)', 'grok-build')
        result = self.result(test_cmd='true')
        self.assertFalse(result['ok'])
        self.assertTrue(result['decisions'])
        self.assertTrue(result['check_gaps'])
        self.assertEqual(result['evidence'], {'commands': [], 'exit_codes': [], 'output_tail': []})
        report = Path(result['vault_note']).read_text()
        self.assertIn('## Evidence', report)
        self.assertIn('No check commands ran.', report)

    def test_quiet_command_has_real_empty_output_tail(self):
        result = self.result(test_cmd='true')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['evidence'], {'commands': ['true'], 'exit_codes': [0], 'output_tail': ['']})

    def test_evidence_retains_existing_secret_redaction(self):
        synthetic = 'sk-' + ''.join('Ab3x' for _ in range(9))
        result = self.result(test_cmd=f"printf '%s\\n' '{synthetic}'")
        self.assertTrue(result['ok'], result)
        for text in (json.dumps(result), json.dumps(self.stored(result)), Path(result['vault_note']).read_text()):
            self.assertNotIn(synthetic, text)


if __name__ == '__main__':
    unittest.main()
