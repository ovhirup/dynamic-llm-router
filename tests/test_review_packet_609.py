"""#609: stronger-model review refuses to start unless the prompt carries task, verify script and test output."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import job_dispatch as jd
from llm_router import unit_review as ur
from test_task_dispatch import repo


TASK = 'Author task line one\nDone-check: prove behavior.\n'
VERIFY = 'echo verify-609-marker'
OUTPUT = '$ echo verify-609-marker\nexit=0\nRan 1 tests in 0.0s\nOK\n'


def complete_packet(worktree):
    return {'worktree': str(worktree), 'unit': 'u609', 'batch_id': 'b609', 'worker': 'codex',
            'head': 'a' * 40, 'base_sha': 'b' * 40, 'scope': ['src/'], 'changed': ['src/a.py'],
            'diff': '+x\n', 'diff_truncated': False, 'implementer_report': 'Worker finished the change.',
            'task_text': TASK, 'verify_script': VERIFY, 'test_output': OUTPUT,
            'tests': {'status': 'passed', 'command': VERIFY, 'returncode': 0, 'tail': OUTPUT}}


class ReviewPacket609Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.worktree = repo(Path(self.tmp.name) / 'r').resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def test_complete_packet_starts_review(self):
        reviewer = mock.Mock(return_value={'status': 'handoff_to_orchestrator'})
        ur.dispatch_review(complete_packet(self.worktree), '', {}, reviewer=reviewer)
        reviewer.assert_called_once()
        prompt = reviewer.call_args.args[2]
        self.assertIn(TASK, prompt)
        self.assertIn(VERIFY, prompt)
        self.assertIn(OUTPUT, prompt)

    def test_missing_task_text_blocks_review(self):
        packet = complete_packet(self.worktree)
        prompt = ur.review_prompt(packet)
        packet['task_text'] = 'not embedded in prompt'
        with self.assertRaisesRegex(jd.Refused, 'missing task text'):
            ur.assert_review_prompt_complete(prompt, packet)

    def test_missing_verify_script_blocks_review(self):
        packet = complete_packet(self.worktree)
        prompt = ur.review_prompt(packet)
        packet['verify_script'] = 'not embedded in prompt'
        with self.assertRaisesRegex(jd.Refused, 'missing verify script'):
            ur.assert_review_prompt_complete(prompt, packet)

    def test_missing_test_output_blocks_review(self):
        packet = complete_packet(self.worktree)
        prompt = ur.review_prompt(packet)
        packet['test_output'] = 'not embedded in prompt'
        with self.assertRaisesRegex(jd.Refused, 'missing complete test output'):
            ur.assert_review_prompt_complete(prompt, packet)


if __name__ == '__main__':
    unittest.main()