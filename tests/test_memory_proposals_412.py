"""Memory suggestions are optional, safe job outputs; direct memory edits warn."""
import copy
import json
from pathlib import Path
import unittest

import test_job_dispatch
import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import job_dispatch as jd
from llm_router import task_dispatch as td
from llm_router import stackwich
from llm_router.adapters import structured_outputs as outputs


def valid_job():
    return {'ok': True, 'status': 'committed', 'decisions': ['Synthetic job'],
            'check_gaps': ['No command coverage claimed'],
            'evidence': {'commands': [], 'exit_codes': [], 'output_tail': []},
            'warnings': []}


class ProposalValidationTests(unittest.TestCase):
    def test_missing_and_empty_proposals_are_optional(self):
        for fields in ({}, {'memory_proposals': []}):
            with self.subTest(fields=fields):
                job = valid_job()
                job.update(fields)
                jd._validate_job_result(job)
                self.assertTrue(job['ok'])
                self.assertEqual(job.get('memory_proposals', []), [])
                self.assertEqual(job['warnings'], [])

    def test_malformed_containers_are_dropped_without_failing_job(self):
        for value in (None, {}, 'decision', 3, True):
            with self.subTest(value=value):
                job = valid_job()
                job['memory_proposals'] = value
                jd._validate_job_result(job)
                self.assertTrue(job['ok'])
                self.assertEqual(job['memory_proposals'], [])
                self.assertTrue(any('memory_proposals' in line for line in job['warnings']))

    def test_invalid_items_drop_individually_and_leave_valid_siblings(self):
        good = {'kind': 'open', 'text': 'Investigate synthetic latency', 'reason': 'One slow fixture'}
        invalid = [None, [], 'decision', {}, {'kind': 'other', 'text': 'Invalid kind'},
                   {'kind': ['decision'], 'text': 'Invalid kind type'},
                   {'kind': 'decision', 'text': ''}, {'kind': 'decision', 'text': '   '},
                   {'kind': 'decision', 'text': 5},
                   {'kind': 'decision', 'text': 'First\nSecond'},
                   {'kind': 'decision', 'text': 'First\rSecond'},
                   {'kind': 'decision', 'text': 'First\u2028Second'},
                   {'kind': 'decision', 'text': 'First\n'},
                   {'kind': 'decision', 'text': 'x' * 501},
                   {'kind': 'open', 'text': 'Valid', 'reason': 9},
                   {'kind': 'open', 'text': 'Valid', 'reason': 'First\nSecond'},
                   {'kind': 'open', 'text': 'Valid', 'reason': 'x' * 501}]
        job = valid_job()
        job['memory_proposals'] = invalid + [copy.deepcopy(good)]
        jd._validate_job_result(job)
        self.assertTrue(job['ok'])
        self.assertEqual(job['memory_proposals'], [good])
        self.assertEqual(len(job['warnings']), len(invalid))
        warnings = list(job['warnings'])
        jd._validate_job_result(job)
        self.assertEqual(job['warnings'], warnings)

    def test_single_line_limits_and_optional_reason_are_preserved(self):
        proposals = [{'kind': 'decision', 'text': 'x' * 500},
                     {'kind': 'open', 'text': 'Question', 'reason': 'y' * 500},
                     {'kind': 'decision', 'text': '  Trim outer spaces  ', 'reason': ''}]
        job = valid_job()
        job['memory_proposals'] = proposals
        jd._validate_job_result(job)
        self.assertTrue(job['ok'])
        self.assertEqual(job['memory_proposals'],
                         proposals[:2] + [{'kind': 'decision', 'text': 'Trim outer spaces', 'reason': ''}])
        self.assertEqual(job['warnings'], [])

    def test_secrets_in_text_reason_or_extra_fields_are_rejected_without_echo(self):
        synthetic = 'sk-' + 'Ab3x' * 9
        for field in ('text', 'reason', 'extra'):
            with self.subTest(field=field):
                job = valid_job()
                item = {'kind': 'decision', 'text': 'A safe suggestion'}
                item[field] = synthetic
                job['memory_proposals'] = [item]
                jd._validate_job_result(job)
                self.assertTrue(job['ok'])
                self.assertEqual(job['memory_proposals'], [])
                self.assertTrue(job['warnings'])
                self.assertNotIn(synthetic, json.dumps(job))


class WorkerReportSchemaTests(unittest.TestCase):
    def test_optional_proposals_preserve_existing_report_contract(self):
        for fields in ({}, {'memory_proposals': []},
                       {'memory_proposals': [{'kind': 'open', 'text': 'A synthetic question'}]},
                       {'memory_proposals': [None]}, {'memory_proposals': 'invalid suggestion'}):
            with self.subTest(fields=fields):
                report = dict(stackwich.SCHEMA, **fields)
                parsed = outputs.parse_json(json.dumps(report), outputs.WORKER_REPORT_V1,
                                            outputs.MAX_REPORT_BYTES)
                self.assertEqual(parsed, report)
        for field in stackwich.SCHEMA:
            report = dict(stackwich.SCHEMA, memory_proposals=[])
            del report[field]
            with self.subTest(missing=field), self.assertRaises(outputs.InvalidStructuredOutput):
                outputs.parse_json(json.dumps(report), outputs.WORKER_REPORT_V1, outputs.MAX_REPORT_BYTES)
        with self.assertRaises(outputs.InvalidStructuredOutput):
            outputs.parse_json(json.dumps(dict(stackwich.SCHEMA, unrelated=[])),
                               outputs.WORKER_REPORT_V1, outputs.MAX_REPORT_BYTES)


class MemoryProposalJobTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_job_dispatch.JobTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.policy['run_job']['vault_dir'] = str(self.fixture.base / 'vault')
        self.fixture.worker("open('out.txt', 'w').write('synthetic change\\n')", 'grok-build')

    def job(self, **options):
        return self.fixture.job(worker='grok-build', test_cmd='test -f out.txt', **options)

    def saved(self, result):
        return json.loads((self.fixture.base / 'jobs' / f'{result["job_id"]}.json').read_text())

    def memory_warnings(self, result):
        return [line for line in result['warnings'] if 'AGENTS.md' in line and 'memory_proposals' in line]

    def worker_report(self, **fields):
        # Workers may add memory_proposals: a list of {kind: decision|open, text,
        # optional reason}; text/reason are single lines of at most 500 characters.
        self.fixture.policy['run_task'].setdefault('prompt_delivery', {})['grok-build'] = 'stdin'
        self.fixture.policy['run_task']['commands']['grok-build'] = []
        test_job_dispatch.StackwichJobTests.supported(
            self.fixture, suffix=f'r.update({fields!r}); ', name='grok-build')

    def test_worker_proposals_reach_json_and_markdown_report(self):
        proposals = [{'kind': 'decision', 'text': 'Prefer synthetic fixtures'},
                     {'kind': 'open', 'text': 'Measure synthetic latency', 'reason': 'Fixture evidence'}]

        self.worker_report(memory_proposals=proposals)
        result = self.job()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result.get('memory_proposals'), proposals)
        self.assertEqual(self.saved(result)['memory_proposals'], proposals)
        report = Path(result['vault_note']).read_text()
        self.assertIn('## Memory proposals', report)
        for item in proposals:
            self.assertIn(item['text'], report)
            self.assertIn(item['kind'], report)
        self.assertIn('Fixture evidence', report)
        self.assertEqual(self.memory_warnings(result), [])
        self.assertFalse((self.fixture.repo / 'AGENTS.md').exists())

    def test_invalid_worker_items_do_not_reach_persisted_outputs(self):
        self.worker_report(memory_proposals=[None, {'kind': 'decision', 'text': 'Two\nlines'},
                                           {'kind': 'open', 'text': 'Safe question'}])
        result = self.job()
        self.assertTrue(result['ok'], result)
        proposals = [{'kind': 'open', 'text': 'Safe question'}]
        self.assertEqual(result.get('memory_proposals'), proposals)
        self.assertEqual(self.saved(result)['memory_proposals'], proposals)
        self.assertIn('Safe question', Path(result['vault_note']).read_text())
        self.assertEqual(len([line for line in result['warnings']
                              if line.startswith('memory_proposals item ')]), 2)

    def test_missing_empty_and_malformed_worker_proposals_do_not_fail_jobs(self):
        for fields in ({}, {'memory_proposals': []}, {'memory_proposals': None}):
            with self.subTest(fields=fields):
                self.worker_report(**fields)
                result = self.job()
                self.assertTrue(result['ok'], result)
                self.assertEqual(result.get('memory_proposals'), [])
                warnings = [line for line in result['warnings'] if 'memory_proposals' in line]
                self.assertEqual(bool(warnings), fields == {'memory_proposals': None})

    def test_task_drops_secret_shaped_items_before_result_redaction(self):
        synthetic = 'sk-' + 'Cd4y' * 9
        for field in ('text', 'reason'):
            with self.subTest(field=field):
                item = {'kind': 'decision', 'text': 'A safe suggestion', field: synthetic}
                self.worker_report(memory_proposals=[item, {'kind': 'open', 'text': 'Safe question'}])
                result = td.run_task(self.fixture.task, self.fixture.repo, policy=self.fixture.policy,
                                     worker='grok-build', select=self.fixture.select, allow_dirty=True)
                self.assertEqual(result.get('memory_proposals'), [{'kind': 'open', 'text': 'Safe question'}])
                self.assertTrue(any('secret-shaped' in line for line in result['warnings']))
                self.assertNotIn(synthetic, json.dumps(result))
                # A synthetic credential in a report must still trip the unchanged leak gate.
                self.assertTrue(result['blocked_by_leak_check'])

    def test_persistence_and_report_validate_direct_callers(self):
        result = self.job()
        synthetic = 'sk-' + 'Ef5z' * 9
        result['memory_proposals'] = [{'kind': 'decision', 'text': synthetic},
                                      {'kind': 'open', 'text': 'Keep this question'}]
        stored = jd._store_job(self.fixture.policy, result)
        self.assertTrue(stored['ok'])
        self.assertEqual(self.saved(result)['memory_proposals'],
                         [{'kind': 'open', 'text': 'Keep this question'}])
        result['memory_proposals'] = [{'kind': 'open', 'text': 'Two\nlines'},
                                      {'kind': 'decision', 'text': 'Keep this decision'}]
        report = jd._write_job_report(self.fixture.policy, result).read_text()
        self.assertIn('Keep this decision', report)
        self.assertNotIn('Two\nlines', report)
        self.assertNotIn(synthetic, report)
        self.assertEqual(result['memory_proposals'],
                         [{'kind': 'decision', 'text': 'Keep this decision'}])

    def seed_agents(self, text, path='AGENTS.md'):
        target = self.fixture.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        test_job_dispatch.git(self.fixture.repo, 'add', '--', path)
        test_job_dispatch.git(self.fixture.repo, '-c', 'user.name=t', '-c', 'user.email=t@t',
                              'commit', '-qm', 'synthetic memory baseline')

    def edit_agents(self, text, path='AGENTS.md', staged=False):
        self.fixture.worker(
            "from pathlib import Path; import subprocess; "
            "Path('out.txt').write_text('synthetic change\\n'); "
            f"Path({path!r}).parent.mkdir(parents=True, exist_ok=True); "
            f"Path({path!r}).write_text({text!r}); "
            + (f"subprocess.run(['git', 'add', '--', {path!r}], check=True)" if staged else ''),
            'grok-build')

    def test_direct_memory_section_edits_warn_without_blocking(self):
        baseline = ('# Map\n\n## Decisions\n- Old decision\n### Details\nNested detail\n'
                    '\n## Open\n- Old question\n\n## Other\nUnchanged\n')
        self.seed_agents(baseline)
        changes = [baseline.replace('Old decision', 'New decision'),
                   baseline.replace('Old question', 'New question'),
                   baseline.replace('## Decisions', '## Former decisions'),
                   baseline.replace('## Open', '## Former questions'),
                   baseline.replace('Nested detail', 'New nested detail'),
                   baseline.replace('- Old question\n', '')]
        for text in changes:
            with self.subTest(text=text):
                self.edit_agents(text)
                result = self.job()
                self.assertTrue(result['ok'], result)
                self.assertTrue(self.memory_warnings(result), result['warnings'])
                self.assertEqual(self.saved(result)['warnings'], result['warnings'])

    def test_other_sections_and_context_do_not_warn(self):
        baseline = '# Map\n## Decisions\n- Keep\n## Open\n- Question\n## Other\nOld\n'
        self.seed_agents(baseline)
        for text in (baseline.replace('\nOld\n', '\nNew\n'),
                     baseline.replace('## Other', '## Miscellaneous')):
            with self.subTest(text=text):
                self.edit_agents(text)
                result = self.job()
                self.assertTrue(result['ok'], result)
                self.assertEqual(self.memory_warnings(result), [])

    def test_new_nested_agents_memory_warns(self):
        self.edit_agents('# Map\n## Open\n- A new question\n', 'nested/AGENTS.md')
        result = self.job()
        self.assertTrue(result['ok'], result)
        self.assertTrue(self.memory_warnings(result))
        self.assertIn('nested/AGENTS.md', self.memory_warnings(result)[0])

    def test_nested_memory_heading_preserves_enclosing_section(self):
        baseline = ('# Map\n## Decisions\n### Open\n- Question\n'
                    '### Details\nOld\n## Other\nOutside\n')
        self.seed_agents(baseline)
        for old, new, warns in (('Old', 'New', True), ('Outside', 'New outside', False)):
            with self.subTest(section=old):
                self.edit_agents(baseline.replace(old, new))
                result = self.job()
                self.assertTrue(result['ok'], result)
                self.assertEqual(bool(self.memory_warnings(result)), warns)

    def test_staged_memory_modification_warns(self):
        self.seed_agents('# Map\n## Decisions\n- Keep\n')
        self.edit_agents('# Map\n## Decisions\n- New decision\n', staged=True)
        result = self.job()
        self.assertTrue(result['ok'], result)
        self.assertTrue(self.memory_warnings(result))
        self.assertEqual(self.saved(result)['warnings'], result['warnings'])

    def test_staged_memory_deletion_detection_preserves_diff(self):
        self.seed_agents('# Map\n## Decisions\n- Keep\n')
        summary = {'base_sha': test_job_dispatch.git(self.fixture.repo, 'rev-parse', 'HEAD'),
                   'warnings': []}
        (self.fixture.repo / 'AGENTS.md').unlink()
        test_job_dispatch.git(self.fixture.repo, 'add', '--', 'AGENTS.md')
        jd._warn_direct_memory_edits(summary, self.fixture.repo, {'AGENTS.md'})
        self.assertEqual(len(self.memory_warnings(summary)), 1)
        self.assertEqual(test_job_dispatch.git(self.fixture.repo, 'diff', '--cached', '--name-status'),
                         'D\tAGENTS.md')


if __name__ == '__main__':
    unittest.main()
