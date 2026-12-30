"""Unified worker rules reach real prompt assembly without live workers or state."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from helpers import load_policy
from llm_router import job_dispatch, shared_skills, task_dispatch


class PromptCaptured(Exception):
    """Stop at the worker boundary before any execution or result gates."""


class WorkerRulesPackTests(unittest.TestCase):
    def test_all_workers_receive_every_rule_from_the_shared_source(self):
        # Dropping the common context or any rule must fail for each worker.
        required_rules = (
            'Write the done-check before editing',
            'separate worktree and feature branch',
            'Never work on `main`',
            'Never push, merge, approve, or run `gh`',
            'docs/pacing.md', 'src/llm_router/pacing.py', 'tests/test_pacing.py',
            '.env', '~/.codex', '~/.config/llm-router', 'config.json', 'repos.json',
            'skipped tests never count as passing',
            'cd tests && python -m unittest discover -t . -s . -v',
            'Never approve your own fix',
            'Do not run `git commit`',
            'A real leak-scan finding stops the job',
            'never suppress or bypass the leak gate',
            'Never stage `*.orig` or `*.rej`',
            'Stop at the third `REVISE`',
        )
        source = shared_skills.skills_dir() / 'dlr-worker-rules.md'
        self.assertTrue(source.is_file(), 'the shared worker rules source is missing')
        rules = source.read_text().strip()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / 'worktree'
            worktree.mkdir()
            task = root / 'task.md'
            task.write_text('Implement a synthetic feature.\n')
            policy = load_policy()
            rt = policy['run_task']
            rt.update(output_dir=str(root / 'output'), shim_dir=str(root / 'shims'),
                      block_log=str(root / 'blocks'), slot_dir=str(root / 'slots'),
                      private_terms_file=str(root / 'private-terms'))
            rt['stackwich'] = {}
            with patch.object(job_dispatch.lessons, 'render_for_prompt', return_value=''):
                context, _ = job_dispatch._plan_job(policy, {}, worktree, task.read_text())
            for worker in ('claude', 'codex', 'cursor'):
                with self.subTest(worker=worker):
                    policy['never'] = []
                    policy['unmetered_workers'] = [worker]
                    rt['commands'][worker] = ['synthetic-worker']
                    rt['prompt_delivery'][worker] = 'stdin'
                    rt.setdefault('success', {})[worker] = {}
                    prompts = []

                    def capture(argv, cwd, timeout, grace, **options):
                        prompts.append(options['input_text'])
                        raise PromptCaptured

                    # Only Git metadata and the external worker are replaced. Prompt
                    # composition, including Claude's wrapper, executes normally.
                    git_result = subprocess.CompletedProcess([], 0, str(worktree), '')
                    with patch.object(task_dispatch, 'check_repo', return_value='synthetic-head'), \
                            patch.object(task_dispatch, '_git', return_value=git_result), \
                            self.assertRaises(PromptCaptured):
                        task_dispatch.run_task(
                            task, worktree, worker=worker, policy=policy,
                            extra_prompt=context, runner=capture,
                            select=lambda *args, **kwargs: {'eligible': [worker], 'meters': {}},
                            sign_in_check=lambda *args: {'ok': True})
                    self.assertEqual(len(prompts), 1)
                    self.assertIn(rules, prompts[0])
                    self.assertEqual(prompts[0].count(rules), 1)
                    for rule in required_rules:
                        self.assertIn(rule, prompts[0])

    def test_missing_or_empty_mandatory_rules_are_not_silently_omitted(self):
        self.assertTrue(callable(getattr(shared_skills, 'render_worker_rules', None)),
                        'mandatory worker rules renderer is missing')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(shared_skills, 'skills_dir', return_value=root):
                with self.assertRaisesRegex(ValueError, 'worker rules'):
                    shared_skills.render_worker_rules()
                (root / 'dlr-worker-rules.md').write_text('  \n')
                with self.assertRaisesRegex(ValueError, 'worker rules'):
                    shared_skills.render_worker_rules()

    def test_rules_use_the_existing_redacted_skill_loader(self):
        self.assertTrue(callable(getattr(shared_skills, 'render_worker_rules', None)),
                        'mandatory worker rules renderer is missing')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sensitive = 'sk-' + 'aBcD1234' * 5
            (root / 'dlr-worker-rules.md').write_text('Synthetic rules: ' + sensitive)
            with patch.object(shared_skills, 'skills_dir', return_value=root):
                rendered = shared_skills.render_worker_rules()
            self.assertIn('dlr-worker-rules.md', rendered)
            self.assertIn('Synthetic rules:', rendered)
            self.assertNotIn(sensitive, rendered)


if __name__ == '__main__':
    unittest.main()
