"""PR #353 review fixes (Related: #340): opt-in live dispatch, collision-free task files, redacted plan.

Fakes only: no network, no gh, no real worker CLI. Credential-shaped values are built at runtime.
"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_overnight_runner_340 as base
import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import cli, overnight_runner


def _main(argv, runner, starter):
    out = io.StringIO()
    with patch.object(overnight_runner, 'default_run', runner), \
            patch.object(overnight_runner, 'default_start', starter), \
            contextlib.redirect_stdout(out):
        code = cli.main(argv, policy={})
    return code, out.getvalue()


def _credential_shaped():
    # Assembled from pieces so no secret-looking literal exists in this source file.
    return ''.join(['g', 'h', 'p', '_']) + ''.join('q7' for _ in range(18))


class LiveOptInTests(unittest.TestCase):
    def test_default_and_dry_run_start_nothing(self):
        for flags in ([], ['--dry-run']):
            with self.subTest(flags=flags):
                runner = base.FakeRunner(preflight=base.preflight_json(claude=True), board=[base.board_item(90)])
                starter = base.FakeStarter()
                code, out = _main(['overnight', *flags, '--repo-map', base.REPO, base.REPO_PATH], runner, starter)
                self.assertEqual(code, 0)
                plan = json.loads(out)
                self.assertTrue(plan['dry_run'])
                self.assertEqual([j['number'] for j in plan['jobs']], [90])
                self.assertEqual(plan['started'], [])
                self.assertEqual(starter.started, [])

    def test_live_starts_planned_run_jobs_without_worker(self):
        runner = base.FakeRunner(preflight=base.preflight_json(claude=True, codex=True),
                                 board=[base.board_item(91, priority='P1', labels=['bug']), base.board_item(92)])
        starter = base.FakeStarter()
        with tempfile.TemporaryDirectory() as tmp:
            code, out = _main(['overnight', '--live', '--tasks-dir', tmp,
                               '--repo-map', base.REPO, base.REPO_PATH], runner, starter)
            self.assertEqual(code, 0)
            plan = json.loads(out)
            self.assertFalse(plan['dry_run'])
            self.assertEqual(len(starter.started), 2)
            self.assertEqual(len(plan['started']), 2)
            self.assertEqual(starter.started, [job['argv'] for job in plan['jobs']])
            for argv in starter.started:
                self.assertEqual(argv[:4], ['llm-router', 'run-job', '--repo', base.REPO_PATH])
                self.assertNotIn('--worker', argv)
                self.assertTrue(Path(argv[5]).is_file())
                self.assertEqual(Path(argv[5]).parent, Path(tmp))

    def test_live_and_dry_run_together_are_refused(self):
        runner = base.FakeRunner()
        starter = base.FakeStarter()
        code, out = _main(['overnight', '--live', '--dry-run', '--repo-map', base.REPO, base.REPO_PATH],
                          runner, starter)
        self.assertEqual(code, 2)
        self.assertIn('refused', json.loads(out))
        self.assertEqual(runner.calls, [])
        self.assertEqual(starter.started, [])


class TaskFileIdentityTests(unittest.TestCase):
    def test_hyphen_slash_lookalike_repos_get_distinct_task_files(self):
        first, second = 'example/a-b', 'example-a/b'
        runner = base.FakeRunner(preflight=base.preflight_json(claude=True, codex=True),
                                 board=[base.board_item(7, repo=first, body='Instructions for first.'),
                                        base.board_item(7, repo=second, body='Instructions for second.')])
        starter = base.FakeStarter()
        with tempfile.TemporaryDirectory() as tmp:
            plan = overnight_runner.run_wave(repo_paths={first: '/nonexistent/first', second: '/nonexistent/second'},
                                             tasks_dir=tmp, run=runner, start=starter, dry_run=False, limit=3)
            self.assertEqual(len(starter.started), 2)
            files = {argv[3]: argv[5] for argv in starter.started}
            self.assertNotEqual(files['/nonexistent/first'], files['/nonexistent/second'])
            first_text = Path(files['/nonexistent/first']).read_text(encoding='utf-8')
            second_text = Path(files['/nonexistent/second']).read_text(encoding='utf-8')
            self.assertIn(f'Issue: {first}#7', first_text)
            self.assertIn('Instructions for first.', first_text)
            self.assertIn(f'Issue: {second}#7', second_text)
            self.assertIn('Instructions for second.', second_text)
        self.assertEqual(sorted(j['repo'] for j in plan['jobs']), sorted([first, second]))

    def test_task_file_path_is_stable(self):
        item = {'repo': 'example/a-b', 'number': 7}
        self.assertEqual(overnight_runner.task_file_path('/x', item), overnight_runner.task_file_path('/x', item))


class PlanRedactionTests(unittest.TestCase):
    def test_credential_shaped_title_is_redacted_in_printed_plan(self):
        secret_like = _credential_shaped()
        title = f'Rotate {secret_like} now'
        runner = base.FakeRunner(preflight=base.preflight_json(claude=True),
                                 board=[base.board_item(93, title=title)])
        starter = base.FakeStarter()
        code, out = _main(['overnight', '--repo-map', base.REPO, base.REPO_PATH], runner, starter)
        self.assertEqual(code, 0)
        self.assertNotIn(secret_like, out)
        plan = json.loads(out)
        self.assertEqual(plan['jobs'][0]['title'], 'Rotate [REDACTED] now')
        self.assertNotIn(secret_like, json.dumps(plan))


if __name__ == '__main__':
    unittest.main()
