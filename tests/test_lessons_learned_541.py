"""Public retrospective and automatic worker/review context (#541)."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
from llm_router import agent_map, job_dispatch, security, unit_review

ROOT = Path(__file__).resolve().parents[1]
LESSONS = 'docs/lessons-learned.md'


class LessonsLearnedTests(unittest.TestCase):
    def write_lessons(self, repo, text=None):
        path = Path(repo) / LESSONS
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text or (
            '# Lessons learned\n\n'
            '| Date | Incident/Signal | Root Cause | Guardrail/Fix |\n'
            '| --- | --- | --- | --- |\n'
            '| 2026-12-27 | Repeated fixture delay | Unsafe test data | '
            'Use neutral synthetic fixtures ([#541](https://example.test/issues/541)). |\n'
        ))
        return path

    def test_public_log_and_worker_instructions(self):
        self.assertTrue((ROOT / LESSONS).is_file())
        text = (ROOT / LESSONS).read_text()
        for field in ('Date', 'Incident/Signal', 'Root Cause', 'Guardrail/Fix',
                      'Architecture & Settled Decisions'):
            self.assertIn(field, text)
        for source in ((ROOT / 'AGENTS.md').read_text(), (ROOT / 'CLAUDE.md').read_text(),
                       agent_map.DEFAULT_AGENTS_MD, agent_map.DEFAULT_CLAUDE_MD):
            self.assertIn(LESSONS, source)
            self.assertIn('before starting', source)
            self.assertIn('successes, delays', source)
            self.assertIn('non-author review', source)

    def test_all_incidents_and_decisions_are_recorded(self):
        text = (ROOT / LESSONS).read_text()
        for signal in ('#539', '#542', '#543', '#538', '#521', '#535', '#544',
                       '#545', '#546', '#549', 'U539', 'U541', 'U543', 'U521H',
                       'core.hooksPath', '0.165.0', '0.180.0', '21-job',
                       '23:57', '21:49:59', 'env_assignment', 'Sunday',
                       'Deterministic code', 'Inner loop', 'Scope-tuned ceremony',
                       'Delete before optimizing', 'Grok Build', 'Grok Bot'):
            with self.subTest(signal=signal):
                self.assertIn(signal, text)

    def test_worker_task_receives_target_repo_lessons(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_lessons(tmp)
            with mock.patch.object(job_dispatch.lessons, 'render_for_prompt', return_value=''):
                prompt, _ = job_dispatch._plan_job({}, {'repo': tmp}, tmp, 'Implement a fix')
            self.assertIn(LESSONS, prompt)
            self.assertIn('Use neutral synthetic fixtures', prompt)

    def review(self, repo):
        packet = {'subject': 'job', 'unit': 'synthetic-job', 'worker': 'codex',
                  'head': 'b' * 40, 'base_sha': 'a' * 40, 'worktree': repo,
                  'scope': ['out.txt'], 'changed': ['out.txt'], 'diff': '+fixed',
                  'diff_truncated': False,
                  'tests': {'command': 'synthetic check', 'status': 'passed',
                            'returncode': 0, 'tail': 'OK'}}
        with mock.patch.object(job_dispatch, '_job_review_packet', return_value=packet), \
                mock.patch.object(unit_review, '_write_prompt'), \
                mock.patch.object(unit_review, 'dispatch_review', return_value={
                    'verdict': 'approve', 'reviewer': 'claude'}) as dispatch:
            job_dispatch._stronger_review({'job_id': 'synthetic-job'}, repo, ['out.txt'], None, {})
        return dispatch.call_args.args[1], unit_review.review_prompt(packet)

    def test_review_task_receives_target_repo_lessons(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_lessons(tmp)
            prompt, _ = self.review(tmp)
        self.assertIn(LESSONS, prompt)
        self.assertIn('Use neutral synthetic fixtures', prompt)

    def test_absent_lessons_leave_map_and_review_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'AGENTS.md').write_text('Existing map')
            self.assertEqual(agent_map.load_repo_map(tmp),
                             '## Repository Agent Map\n\n### `AGENTS.md`\nExisting map')
            prompt, original = self.review(tmp)
            self.assertEqual(prompt, original)

    def test_lessons_survive_a_full_repository_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_lessons(tmp)
            (Path(tmp) / 'AGENTS.md').write_text('m' * 8000)
            prompt = agent_map.load_repo_map(tmp)
        self.assertIn('Use neutral synthetic fixtures', prompt)
        self.assertLessEqual(len(prompt), agent_map.MAX_MAP_CHARS)

    def test_current_lessons_are_bounded_and_reloaded(self):
        from llm_router import lessons_prompt
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_lessons(tmp, '# Lessons\n\n' + '\n'.join(
                f'| 2026-12-{day:02d} | signal-{day} | cause | fix-{day} ' + 'x' * 600 + ' |'
                for day in range(1, 28)))
            prompt = lessons_prompt.render(tmp)
            self.assertIn('signal-27', prompt)
            self.assertNotIn('signal-1 |', prompt)
            self.assertLessEqual(len(prompt), lessons_prompt.MAX_PROMPT_CHARS)
            path.write_text('# Lessons\n\nA newly learned guardrail.\n')
            self.assertIn('A newly learned guardrail.', lessons_prompt.render(tmp))

    def test_missing_empty_unreadable_and_symlink_lessons(self):
        from llm_router import lessons_prompt
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(lessons_prompt.render(tmp), '')
            path = self.write_lessons(tmp, '\n')
            self.assertEqual(lessons_prompt.render(tmp), '')
            with mock.patch.object(Path, 'read_text', side_effect=OSError):
                self.assertEqual(lessons_prompt.render(tmp), '')
            outside = Path(tmp) / 'outside.md'
            outside.write_text('Do not load a linked file')
            path.unlink()
            path.symlink_to(outside)
            self.assertEqual(lessons_prompt.render(tmp), '')
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(Path(tmp), target_is_directory=True)
            self.assertEqual(lessons_prompt.render(tmp), '')

    def test_prompt_uses_existing_redaction_and_is_leak_clean(self):
        from llm_router import lessons_prompt
        with tempfile.TemporaryDirectory() as tmp:
            self.write_lessons(tmp)
            with mock.patch.object(security, 'redact', wraps=security.redact) as redact:
                prompt = lessons_prompt.render(tmp)
            self.assertTrue(redact.called)
            self.assertEqual(list(security.find_secrets(prompt)), [])

    def test_repeated_fixture_rule_names_prevention_without_matched_text(self):
        from llm_router import lessons_prompt
        scan = {'status': 'blocked', 'findings': [
            {'file': 'tests/test_synthetic.py:11', 'kind': 'env_assignment', 'match': 'hidden'},
            {'file': 'tests/test_synthetic.py:12', 'kind': 'env_assignment', 'match': 'hidden'}]}
        warning = lessons_prompt.repeated_fixture_warning(scan)
        self.assertIn('env_assignment', warning)
        self.assertIn(LESSONS, warning)
        self.assertIn('git -c', warning)
        self.assertNotIn('hidden', warning)
        self.assertEqual(lessons_prompt.repeated_fixture_warning({'findings': scan['findings'][:1]}), '')
        self.assertEqual(lessons_prompt.repeated_fixture_warning({'findings': scan['findings'][:1] * 2}), '')

    def test_new_fixture_sources_and_lessons_pass_secret_shape_preflight(self):
        # Repeated fixture leaks now have an executable check, not just a retrospective note.
        for rel in (LESSONS, 'tests/test_lessons_learned_541.py', 'tests/test_agent_map.py'):
            kinds = sorted({kind for kind, _, _ in security.find_secrets((ROOT / rel).read_text())})
            self.assertEqual(kinds, [], f'{rel}: {kinds}')


if __name__ == '__main__':
    unittest.main()
