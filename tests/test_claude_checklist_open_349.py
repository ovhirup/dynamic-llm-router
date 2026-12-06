"""Fake Claude: exit 0, open checklist, handoff note missing Switch reason (#349).

The fake repairs only when the prompt contains the new repair sentence. Open-item
wording and a fenced mention of the section heading are not enough.
"""
import tempfile
import unittest
from pathlib import Path

from helpers import load_policy
from llm_router import claude_handoff, handoff
from llm_router import task_dispatch as td
from test_task_dispatch import repo

REPAIR = (
    'Repair the handoff note: add a non-empty ## Switch reason section to '
    '.llm-router-handoff.md. That section is missing or empty, so write it '
    'before you stop.'
)

OPEN_LINE = '- [ ] close the open item'
CLOSED_LINE = '- [x] close the open item'


def _note(switch_reason):
    body = (
        '## Goal\nfinish the checklist\n'
        '## Files touched\nnone\n'
        '## Test status\nnot_run\n'
        '## Next steps\nclose the open item\n'
        '## Decisions\nnone\n'
        '## Gotchas\nnone\n'
    )
    if switch_reason is not None:
        body += f'## Switch reason\n{switch_reason}\n'
    return body


class SwitchReasonRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = repo(self.base / 'repo')
        self.task = self.base / 'task.md'
        self.task.write_text('Close the open checklist item.\n')

    def policy(self):
        return load_policy(
            worker_order=['claude', 'codex'],
            unmetered_workers=['claude'],
            workers={'claude': {'command': ['fake-claude'], 'prompt_delivery': 'stdin'}},
            run_task={
                'ledger': str(self.base / 'ledger.csv'),
                'shim_dir': str(self.base / 'shims'),
                'block_log': str(self.base / 'blocks'),
                'timeouts_seconds': {'claude': 100},
            },
        )

    def run_claude(self, on_call):
        prompts = []
        hops = []

        def runner(argv, cwd, timeout, grace, **kwargs):
            prompt = kwargs.get('input_text') or ''
            prompts.append(prompt)
            stdout, note = on_call(prompt, Path(cwd))
            if note is not None:
                (Path(cwd) / handoff.NOTE_FILE).write_text(note)
            return {'returncode': 0, 'timed_out': False, 'elapsed_seconds': 1,
                    'stdout': stdout, 'stderr': ''}

        def hop(record, nxt):
            hops.append((record.get('worker'), record.get('success_check'), nxt))
            return ''

        result = td.run_task(
            self.task, self.repo, policy=self.policy(), runner=runner, handoff=hop,
            select=lambda *args, **kwargs: {
                'eligible': ['claude', 'codex'], 'meters': {'codex': 10}},
            output_root=self.base / 'out')
        return result, prompts, hops

    def test_build_prompt_adds_repair_sentence_only_when_asked(self):
        plain = claude_handoff.build_prompt('task', 'medium', 30, open_items=(OPEN_LINE,))
        self.assertIn('These checklist items remain open:', plain)
        self.assertNotIn(REPAIR, plain)
        repaired = claude_handoff.build_prompt(
            'task', 'medium', 30, open_items=(OPEN_LINE,), repair_switch_reason=True)
        self.assertIn(REPAIR, repaired)
        self.assertEqual(claude_handoff.SWITCH_REASON_REPAIR, REPAIR)

    def test_missing_switch_reason_is_not_a_repair_when_the_section_is_present(self):
        self.assertFalse(handoff.note_missing_switch_reason(None))
        self.assertFalse(handoff.note_missing_switch_reason(handoff.parse(_note('checkpoint'))))
        self.assertTrue(handoff.note_missing_switch_reason(handoff.parse(_note(None))))
        self.assertTrue(handoff.note_missing_switch_reason(handoff.parse(_note('   '))))
        other = handoff.parse(_note('checkpoint').replace('## Goal\nfinish the checklist\n', ''))
        self.assertFalse(handoff.note_missing_switch_reason(other))
        self.assertIn("section 'Goal' missing or empty", handoff.validate_note(other, set()))

    def test_exit_zero_open_items_missing_switch_reason_prompts_repair(self):
        def on_call(prompt, cwd):
            if REPAIR in prompt:
                return CLOSED_LINE + '\n', _note('checkpoint')
            return OPEN_LINE + '\n', _note(None)

        result, prompts, hops = self.run_claude(on_call)
        self.assertEqual([item['worker'] for item in result['attempts']], ['claude'])
        self.assertEqual(hops, [])
        self.assertTrue(result['ok'], result)
        self.assertGreaterEqual(len(prompts), 2)
        self.assertNotIn(REPAIR, prompts[0])
        self.assertIn(REPAIR, prompts[1])
        self.assertNotIn('These checklist items remain open:', prompts[0])
        attempt = result['attempts'][0]
        self.assertTrue(attempt.get('checklist_open'))
        self.assertIsNone(attempt['success_check'])
        warnings = '\n'.join(result['warnings'])
        self.assertIn('claude: checklist_open', warnings)
        self.assertIn('claude: continuing (1 of 2)', warnings)
        self.assertIn('repair missing ## Switch reason', warnings)
        # The saved run log carries the per-call marker and the truthful decision (#349 item 3).
        log = Path(attempt['output_path']).read_text()
        calls = log.split('$ exit=')[1:]
        self.assertEqual(len(calls), 2, log)
        self.assertIn('--- router\nclaude: checklist_open\n'
                      'claude: continuing (1 of 2); repair missing ## Switch reason\n', calls[0])
        self.assertNotIn('--- router', calls[1])
        saved = handoff.parse((self.repo / handoff.NOTE_FILE).read_text())
        self.assertEqual(handoff.validate_note(saved, set()), [])
        self.assertEqual(saved['sections']['Switch reason'], 'checkpoint')

    def test_empty_switch_reason_is_the_same_repair(self):
        def on_call(prompt, cwd):
            if REPAIR in prompt:
                return CLOSED_LINE + '\n', _note('checkpoint')
            return OPEN_LINE + '\n', _note('  \n')

        result, prompts, hops = self.run_claude(on_call)
        self.assertEqual(hops, [])
        self.assertTrue(result['ok'], result)
        self.assertIn(REPAIR, prompts[1])
        self.assertIn('repair missing ## Switch reason', '\n'.join(result['warnings']))

    def test_open_items_with_a_valid_switch_reason_continue_without_repair(self):
        def on_call(prompt, cwd):
            if REPAIR in prompt:
                return OPEN_LINE + '\n', _note(None)
            if 'These checklist items remain open:' in prompt:
                return CLOSED_LINE + '\n', _note('checkpoint')
            return OPEN_LINE + '\n', _note('checkpoint')

        result, prompts, hops = self.run_claude(on_call)
        self.assertEqual([item['worker'] for item in result['attempts']], ['claude'])
        self.assertEqual(hops, [])
        self.assertTrue(result['ok'], result)
        self.assertTrue(all(REPAIR not in prompt for prompt in prompts))
        warnings = '\n'.join(result['warnings'])
        self.assertIn('claude: continuing (1 of 2)', warnings)
        self.assertNotIn('repair missing ## Switch reason', warnings)
        self.assertTrue(result['attempts'][0].get('checklist_open'))
        log = Path(result['attempts'][0]['output_path']).read_text()
        self.assertIn('claude: checklist_open\nclaude: continuing (1 of 2)\n', log)
        self.assertNotIn('repair missing ## Switch reason', log)
        self.assertIn('claude: checklist_open', warnings)
