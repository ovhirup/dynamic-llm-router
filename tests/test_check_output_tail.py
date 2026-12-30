import contextlib
import io
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest import mock

import helpers
import test_task_dispatch
from llm_router import check, cli, job_dispatch


class CheckOutputTailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = test_task_dispatch.repo(self.root / 'project')
        self.policy = helpers.load_policy()
        terms = self.root / 'terms.txt'
        terms.write_text(helpers.TERM + '\n')
        self.policy['run_task']['private_terms_file'] = str(terms)
        self.settings = {}

    def fixture(self, source, suite=False):
        (self.repo / 'fixture.py').write_text(source)
        python = shlex.quote(sys.executable)
        self.settings['test_cmd'] = (f'{python} -m unittest fixture -v' if suite
                                     else f'{python} fixture.py')

    def invoke(self, as_json=True):
        stdout = io.StringIO()
        args = ['check', '--repo', str(self.repo), '--base', 'HEAD']
        if as_json:
            args.append('--json')
        with (mock.patch.object(job_dispatch, 'repo_settings', return_value=self.settings),
              contextlib.redirect_stdout(stdout)):
            code = cli.main(args, policy=self.policy)
        return code, json.loads(stdout.getvalue()) if as_json else stdout.getvalue()

    def test_failure_includes_test_name_and_assertion_in_json_and_human_output(self):
        # Dropping the log or the human display would hide the failing assertion.
        self.fixture('import unittest\n'
                     'class Fixture(unittest.TestCase):\n'
                     '    def test_broken_widget(self):\n'
                     '        self.fail("widget assertion detail")\n', suite=True)
        code, result = self.invoke()
        self.assertEqual(code, 1)
        self.assertEqual(result['tests']['status'], 'failed')
        self.assertEqual(result['tests']['returncode'], 1)
        self.assertEqual(result['leak_check']['status'], 'clean')
        tail = result['tests'].get('output_tail', '')
        self.assertIn('test_broken_widget', tail)
        self.assertIn('AssertionError: widget assertion detail', tail)
        # Reuse this real check result: another run has a different snapshot path.
        with mock.patch.object(check, 'check', return_value=(code, result)):
            code, human = self.invoke(as_json=False)
        self.assertEqual(code, 1)
        self.assertIn(tail, human)

    def test_tail_keeps_last_eighty_lines(self):
        # A byte-only limit would retain too many short lines.
        self.fixture('import sys\n'
                     'for number in range(120):\n'
                     '    print(f"line-{number:03d}")\n'
                     'sys.exit(1)\n')
        code, result = self.invoke()
        self.assertEqual(code, 1)
        tail = result['tests'].get('output_tail', '')
        self.assertEqual(len(tail.splitlines()), 80)
        self.assertTrue(tail.startswith('line-040\n'), tail)
        self.assertTrue(tail.endswith('line-119\n'), tail)

    def test_tail_caps_bytes_and_keeps_end_of_long_line(self):
        # A line-only limit would retain the entire long line.
        self.fixture('import sys\n'
                     'print("x" * 9000 + "last-output-marker")\n'
                     'sys.exit(1)\n')
        code, result = self.invoke()
        self.assertEqual(code, 1)
        tail = result['tests'].get('output_tail', '')
        self.assertEqual(len(tail.encode('utf-8')), 8000)
        self.assertTrue(tail.endswith('last-output-marker\n'), tail[-80:])

    def test_tail_redacts_runtime_credentials_and_private_terms(self):
        # Omitting either redaction would expose runtime-only sensitive output.
        self.fixture('import sys\n'
                     'print("sk-" + "proj-" + "A1b2" * 8)\n'
                     'print("Zephyr" + "quill")\n'
                     'print("safe diagnostic")\n'
                     'sys.exit(1)\n')
        code, result = self.invoke()
        self.assertEqual(code, 1)
        self.assertEqual(result['leak_check']['status'], 'clean')
        tail = result['tests'].get('output_tail', '')
        self.assertIn('safe diagnostic', tail)
        self.assertIn('[REDACTED]', tail)
        self.assertIn('Ze***l', tail)
        self.assertNotIn('sk-' + 'proj-' + 'A1b2' * 8, json.dumps(result))
        self.assertNotIn(helpers.TERM, json.dumps(result))

    def test_log_tail_decodes_invalid_bytes_and_redacts_before_returning(self):
        # The log reader must redact even if its input has not been sanitized.
        log = self.root / 'tests.log'
        planted = 'sk-' + 'proj-' + 'A1b2' * 8
        log.write_bytes(b'$ fixture command\nexit status\ninvalid: \xff\n' +
                        (planted + '\n' + helpers.TERM + '\n').encode())
        tail = check._test_output_tail(log, [helpers.TERM])
        self.assertIn('invalid: \ufffd', tail)
        self.assertIn('[REDACTED]', tail)
        self.assertIn('Ze***l', tail)
        self.assertNotIn(planted, tail)
        self.assertNotIn(helpers.TERM, tail)
        self.assertNotIn('fixture command', tail)

    def test_decoding_at_byte_boundary_still_respects_output_limit(self):
        # A replacement character at the cut can otherwise expand the byte cap.
        log = self.root / 'tests.log'
        log.write_bytes(b'$ fixture command\nexit status\n' +
                        ('\u00e9' + 'x' * 7998 + '\n').encode())
        tail = check._test_output_tail(log, [])
        self.assertLessEqual(len(tail.encode('utf-8')), 8000)
        self.assertTrue(tail.endswith('x' * 7998 + '\n'))

    def test_unavailable_log_does_not_raise(self):
        # Optional diagnostics must not turn a test failure into a refused check.
        self.assertEqual(check._test_output_tail(self.root / 'missing.log', []), '')

    def test_pass_keeps_existing_test_fields_without_output_tail(self):
        # Attaching output unconditionally would alter successful JSON results.
        self.fixture('print("passing output")\n')
        code, result = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(result['tests']['status'], 'passed')
        self.assertEqual(result['tests']['returncode'], 0)
        self.assertEqual(set(result['tests']), {'status', 'returncode', 'elapsed_seconds'})
        code, human = self.invoke(as_json=False)
        self.assertEqual(code, 0)
        self.assertNotIn('passing output', human)

    def test_no_tests_keeps_existing_result_for_allowed_and_refused_checks(self):
        # No-tests results must stay unchanged on either exit path.
        for allowed, expected_code in ((False, 2), (True, 0)):
            with self.subTest(allowed=allowed):
                self.settings['allow_no_tests'] = allowed
                code, result = self.invoke()
                self.assertEqual(code, expected_code)
                self.assertEqual(result['tests'], {'status': 'no_tests'})
