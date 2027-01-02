import contextlib
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from helpers import load_policy, TERM
from llm_router import cli, quota_service


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv)
    return code, out.getvalue()


class CliTests(unittest.TestCase):
    def test_paths_and_help(self):
        code, out = run(['paths'])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertIn('llm-router-tests-', data['state_dir'])
        for name in ('select', 'run-task', 'run-job', 'quota', 'status', 'scan', 'doctor', 'init'):
            with self.assertRaises(SystemExit) as done, contextlib.redirect_stdout(io.StringIO()):
                cli.main([name, '--help'])
            self.assertEqual(done.exception.code, 0)

    def test_every_help_string_renders(self):
        # argparse %-formats help text: a bare '%' crashes `--help` everywhere and, on Python 3.14+, every command
        import argparse
        parser, _ = cli.build_parser()
        self.assertIn('llm-router', parser.format_help())
        subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        for name, sub in subparsers.choices.items():
            with self.subTest(command=name):
                sub.format_help()
        self.assertIn('used %,', parser.format_help())  # '%%' renders as a literal '%'

    def test_jobs_job_flag_serves_status_and_verdict(self):
        parser, _ = cli.build_parser()
        shown = parser.parse_args(['jobs', '--job', 'abc'])
        self.assertEqual(shown.job_id, 'abc')
        self.assertIsNone(shown.verdict)
        recorded = parser.parse_args(['jobs', '--job', 'abc', '--verdict', 'approve'])
        self.assertEqual(recorded.job_id, 'abc')
        self.assertEqual(recorded.verdict, 'approve')

    def test_init_never_overwrites(self):
        import os
        saved = os.environ['LLM_ROUTER_CONFIG_DIR']
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['LLM_ROUTER_CONFIG_DIR'] = tmp
            try:
                code, out = run(['init', '--workers', 'codex', '--non-interactive'])
                first = json.loads(out)
                self.assertEqual(json.loads((Path(tmp) / 'config.json').read_text())['worker_order'][0], 'codex')
                code, out = run(['init', '--workers', 'codex', '--non-interactive'])
                preserved = json.loads(out)
            finally:
                os.environ['LLM_ROUTER_CONFIG_DIR'] = saved
        self.assertEqual(len(first['written']), 3)
        self.assertEqual(code, 0)
        self.assertTrue(preserved.get('preserved'))
        self.assertEqual(preserved['skipped_existing'], [str(Path(tmp) / 'config.json')])

    def test_scan_and_bad_config(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            terms = Path(other) / 'terms.txt'
            terms.write_text(TERM + '\n')
            (Path(tmp) / 'f.txt').write_text('clean\n')
            code, out = run(['scan', tmp, '--terms', str(terms)])
            self.assertEqual((code, json.loads(out)['status']), (0, 'clean'))
            (Path(tmp) / 'g.txt').write_text(TERM + '\n')
            code, out = run(['scan', tmp, '--terms', str(terms)])
            self.assertEqual((code, json.loads(out)['status']), (1, 'blocked'))
            bad = Path(other) / 'bad.json'
            bad.write_text('{"worker_order": ["nope"]}')
            code, out = run(['--config', str(bad), 'paths'])
            self.assertEqual(code, 2)
            self.assertIn('unknown workers', out)

    def test_select_cached_only_without_meters_picks_nobody(self):
        code, out = run(['select', '--cached-only'])
        self.assertIsNone(json.loads(out)['worker'])

    def test_bot_dispatch_refuses_research_class_with_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / 'task.md'
            task.write_text('Survey options.\n')
            code, out = run(['bot-dispatch', '--repo', tmp, '--task-file', str(task), '--class', 'research'])
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload['action'], 'refused')
        self.assertIsNone(payload['worker'])
        self.assertIsNone(payload['job_id'])
        self.assertIn('research', payload['reason'])

    def test_bot_dispatch_calls_run_job_and_prints_one_json_object(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'config.json'
            cfg.write_text(json.dumps({
                'worker_order': ['codex', 'cursor'],
                'unmetered_workers': ['codex', 'cursor'],
                'class_order': {'bugfix': ['cursor', 'codex']},
            }))
            task = Path(tmp) / 'fix.md'
            task.write_text('Fix bug.\n')
            fake_job = {'ok': True, 'status': 'committed', 'job_id': 'repo-20261031-120000',
                        'workers': ['cursor'], 'reason': 'preferred_eligible_worker',
                        'branch': 'router/fix-20261031-120000', 'commit': 'abc1234'}
            with mock.patch('llm_router.job_dispatch.run_job', return_value=fake_job) as mocked:
                code, out = run(['--config', str(cfg), 'bot-dispatch', '--repo', tmp,
                                 '--task-file', str(task), '--class', 'bugfix', '--size', 'full'])
        self.assertEqual(code, 0)
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(mocked.call_args.kwargs['task_class'], 'bugfix')
        self.assertEqual(mocked.call_args.kwargs['size'], 'full')
        payload = json.loads(out)
        self.assertEqual(payload['action'], 'dispatched')
        self.assertEqual(payload['worker'], 'cursor')
        self.assertEqual(payload['job_id'], 'repo-20261031-120000')
        self.assertEqual(payload['reason'], 'preferred_eligible_worker')
        self.assertEqual(payload['class_order'], ['cursor', 'codex', 'grok-bot'])


class RefreshHangTests(unittest.TestCase):
    def test_hung_observer_does_not_block_refresh(self):
        """Fix for the Cursor reader hang: the real (isolated) io path degrades to unknown + backoff."""
        with tempfile.TemporaryDirectory() as tmp:
            policy = load_policy(worker_order=['codex', 'cursor'], quota={
                'codex': {'observer': 'fake_observers:ok', 'hard_timeout_seconds': 20},
                'cursor': {'enabled': True, 'observer': 'fake_observers:hang', 'hard_timeout_seconds': 2}})
            policy['quota_refresh'].update(state_file=f'{tmp}/s.json', lock_file=f'{tmp}/l.lock')
            policy['alerts'] = {'file': f'{tmp}/a.jsonl', 'summary': f'{tmp}/A.md'}
            started = time.monotonic()
            report = quota_service.refresh(policy, once=True, now=datetime(2026, 10, 17, 6, 36, tzinfo=timezone.utc))
            self.assertLess(time.monotonic() - started, 15)
            self.assertEqual(report['workers']['codex']['action'], 'refreshed')
            self.assertEqual(report['workers']['cursor']['action'], 'failed')
            self.assertEqual(report['workers']['cursor']['reason'], 'hard_timeout')


class EntryPointTests(unittest.TestCase):
    def test_python_m_runs(self):
        done = subprocess.run([sys.executable, '-m', 'llm_router', '--version'], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0)
        self.assertTrue(done.stdout.startswith('llm-router '))


if __name__ == '__main__':
    unittest.main()
