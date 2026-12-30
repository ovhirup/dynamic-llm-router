"""Replay recorded Grok output and synthetic error traces through the real runner."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import helpers
import test_task_dispatch as dispatch_helpers
import test_worker_events as stream_helpers
from llm_router import task_dispatch as td, worker_events


class GrokBuildStreamJsonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def dispatch(self, output, returncode, stderr=''):
        target = dispatch_helpers.repo(self.base / 'target')
        task = self.base / 'task.md'
        task.write_text('Append a line to README.md.\n')
        policy = helpers.load_policy()
        policy['run_task']['ledger'] = str(self.base / 'ledger.csv')
        # A local Python process replays the fixture; no worker CLI or network is used.
        script = (
            'from pathlib import Path\n'
            'import sys\n'
            'sys.stdout.write(sys.argv[1])\n'
            'sys.stderr.write(sys.argv[2])\n'
            'if int(sys.argv[3]) == 0:\n'
            "    Path('README.md').write_text('hello\\nworld\\n')\n"
            'sys.exit(int(sys.argv[3]))\n'
        )
        policy['run_task']['commands']['grok-build'] = [
            sys.executable, '-c', script, output, stderr, str(returncode),
        ]
        return td.run_task(task, target, policy=policy, worker='grok-build',
                           output_root=self.base / 'out',
                           select=lambda *args, **kwargs: {
                               'eligible': ['grok-build'], 'meters': {'grok-build': 10},
                           })

    def test_recorded_success_normalizes_assistant_text_and_done(self):
        events = stream_helpers.replay('grok-build', 'grok', self.base / 'events.jsonl')
        messages = [event['text'] for event in events if event['kind'] == 'message']
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0], "I'll create `hello.txt` with `hi`, then list it.")
        self.assertTrue(messages[1].startswith('`hello.txt` is there and contains `hi`.'))
        self.assertEqual([(event['kind'], event['text']) for event in events
                          if event['kind'] in ('done', 'error', 'raw')], [('done', 'finished')])
        self.assertEqual(events[-1]['kind'], 'done')

    def test_error_fixture_normalizes_fatal_and_tool_errors_separately(self):
        events = [event for line in stream_helpers.fixture_lines('grok_build_error_401')
                  for event in worker_events.parse('grok-build', line)]
        self.assertEqual([(event['kind'], event['text']) for event in events], [
            ('message', 'Checking the synthetic task.'),
            ('error', 'Synthetic worker stopped unexpectedly.'),
            ('error', 'exit 2: python -m unittest'),
            ('error', 'failed: rg missing-file'),
            ('done', 'finished (error)'),
        ])
        self.assertTrue(events[0]['partial'])
        self.assertTrue(all(event['worker'] == 'grok-build' and event['stream'] == 'stdout'
                            for event in events))

    def test_recorded_success_reaches_runner_event_log(self):
        output = '\n'.join(stream_helpers.fixture_lines('grok')) + '\n'
        result = self.dispatch(output, 0)
        self.assertTrue(result['ok'])
        self.assertTrue(result['attempts'][0]['ok'])
        event_path = next((self.base / 'out').glob('*.events.jsonl'))
        events = [json.loads(line) for line in event_path.read_text().splitlines()]
        self.assertEqual([event['text'] for event in events if event['kind'] == 'message'][0],
                         "I'll create `hello.txt` with `hi`, then list it.")
        self.assertEqual((events[-1]['kind'], events[-1]['text']), ('done', 'finished'))
        self.assertNotIn('failure_reason', result)

    def test_fatal_error_survives_later_tool_errors_and_stderr(self):
        output = '\n'.join(stream_helpers.fixture_lines('grok_build_error_401')) + '\n'
        result = self.dispatch(output, 1, 'Error: generic process failure\n')
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_reason'], 'Synthetic worker stopped unexpectedly.')
        self.assertEqual(result['attempts'][0]['failure_reason'],
                         'Synthetic worker stopped unexpectedly.')
        self.assertEqual(result['error'], 'grok-build: Synthetic worker stopped unexpectedly.')

    def test_top_level_error_data_is_used_without_a_message(self):
        rows = [json.loads(line) for line in stream_helpers.fixture_lines('grok_build_error_401')]
        rows[1]['data'] = rows[1].pop('message')
        result = self.dispatch('\n'.join(json.dumps(row) for row in rows), 1)
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_reason'], 'Synthetic worker stopped unexpectedly.')

    def test_recoverable_tool_errors_do_not_replace_stderr_failure(self):
        output = '\n'.join(stream_helpers.fixture_lines('grok_build_tool_failure_401')) + '\n'
        result = self.dispatch(output, 1, 'Error: synthetic process failure\n')
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_reason'], 'Error: synthetic process failure')
        self.assertEqual(result['attempts'][0]['failure_reason'], 'Error: synthetic process failure')

    def test_recoverable_tool_errors_do_not_fail_a_successful_run(self):
        output = '\n'.join(stream_helpers.fixture_lines('grok_build_tool_failure_401')) + '\n'
        result = self.dispatch(output, 0)
        self.assertTrue(result['ok'])
        self.assertNotIn('failure_reason', result)


if __name__ == '__main__':
    unittest.main()
