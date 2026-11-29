"""Retry prompts and final job diffs must ignore repo-local diff.external."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import helpers
import test_task_dispatch
from llm_router import job_dispatch


class JobExternalDiffTests(unittest.TestCase):
    def setUp(self):
        # Keep Git configuration and worker subprocesses inside disposable fixtures.
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in list(os.environ):
            if name.startswith('GIT_'):
                os.environ.pop(name)
        os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                          GIT_CONFIG_NOSYSTEM='1', GIT_ATTR_NOSYSTEM='1',
                          GIT_TERMINAL_PROMPT='0')
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = test_task_dispatch.repo(self.root / 'main-repo')
        self.git('branch', '-M', 'main')
        self.original = (self.repo / 'README.md').read_text()
        (self.repo / 'local-notes.txt').write_text('fixture work in progress\n')
        self.before = job_dispatch.main_state(self.repo)
        self.base = self.before['head']
        self.addCleanup(self.assert_main_untouched)
        self.raw = 'ordinary-behavior-305-line'
        self.driver_output = 'external-driver-output-305'
        self.marker = self.root / 'external-driver-ran'
        self.prompts = self.root / 'prompts.jsonl'
        self.task = self.root / 'task.md'
        self.task.write_text('# Add an ordinary README line\nAppend the fixture line.\n')
        self.policy = helpers.load_policy()
        run, job = self.policy['run_task'], self.policy['run_job']
        terms = self.root / 'terms.txt'
        terms.write_text('Zephyrquill\n')
        run.update(ledger=str(self.root / 'ledger.csv'), output_dir=str(self.root / 'worker-out'),
                   private_terms_file=str(terms), block_log=str(self.root / 'block.log'),
                   shim_dir=str(self.root / 'shims'))
        job.update(worktree_root=str(self.root / 'wt'), lock_dir=str(self.root / 'locks'),
                   jobs_dir=str(self.root / 'jobs'), repo_config=str(self.root / 'repos.json'),
                   handoffs_dir=str(self.root / 'handoffs'), vault_dir=str(self.root / 'vault'),
                   max_retries=0, caffeinate=False)
        self.policy['alerts'] = {'file': str(self.root / 'alerts.jsonl'), 'macos_notification': False}
        for worker in run['commands']:
            helpers.FakeWorkerHarness('fail').install(self.policy, worker)
        # A local Python fake captures the real prompt and makes the same benign edit each time.
        run.setdefault('prompt_delivery', {})['grok-build'] = 'stdin'
        run['commands']['grok-build'] = [sys.executable, '-c', (
            "import json, sys; "
            f"open({str(self.prompts)!r}, 'a').write(json.dumps(sys.stdin.read()) + '\\n'); "
            f"open('README.md', 'a').write({self.raw + chr(10)!r})"
        ), '-']
        self.install_external_driver()

    def git(self, *args):
        result = subprocess.run(['git', '-C', str(self.repo), *args],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def assert_main_untouched(self):
        self.assertEqual(job_dispatch.main_state(self.repo), self.before)
        self.assertEqual((self.repo / 'README.md').read_text(), self.original)
        self.assertEqual((self.repo / 'local-notes.txt').read_text(), 'fixture work in progress\n')

    def install_external_driver(self):
        driver = self.root / 'external-diff.sh'
        driver.write_text('#!/bin/sh\n'
                          f'printf "ran\\n" >> {shlex.quote(str(self.marker))}\n'
                          f'printf "%s\\n" {shlex.quote(self.driver_output)}\n')
        driver.chmod(0o755)
        self.git('config', '--local', 'diff.external', str(driver))
        # Positive control: ordinary diff really executes this repo-local driver.
        try:
            (self.repo / 'README.md').write_text(self.original + self.raw + '\n')
            control = self.git('diff', self.base)
            self.assertIn(self.driver_output, control)
            self.assertNotIn('+' + self.raw, control)
            self.assertTrue(self.marker.exists(), 'ordinary diff did not execute the fixture driver')
        finally:
            (self.repo / 'README.md').write_text(self.original)
            self.marker.unlink(missing_ok=True)
        self.assert_main_untouched()

    def observe_diff(self, *, retry, observed):
        real_git = job_dispatch._git

        def git_at_site(worktree, *args, **kwargs):
            # Revision shape identifies the dedicated consumer even if suppression is removed.
            revisions = [arg for arg in args[1:] if not arg.startswith('-')]
            target = (args and args[0] == 'diff' and '--no-color' in args and
                      (revisions == [self.base] if retry else
                       len(revisions) == 2 and revisions[0] == self.base))
            if target:
                self.marker.unlink(missing_ok=True)
            result = real_git(worktree, *args, **kwargs)
            if target:
                observed.append((result.stdout, self.marker.exists()))
            return result

        return mock.patch.object(job_dispatch, '_git', side_effect=git_at_site)

    def run_job(self, test_cmd):
        def select(_chars, **_kwargs):
            return {'eligible': ['grok-build'], 'meters': {'grok-build': 10}, 'reason': 'fixture'}

        def no_reviewer(*_args, **_kwargs):
            self.fail('these fixtures must not invoke a reviewer')

        return job_dispatch.run_job(self.repo, self.task, policy=self.policy, worker='grok-build',
                                    test_cmd=test_cmd, select=select, meter=lambda _worker: 10,
                                    reviewer=no_reviewer)

    def test_retry_prompt_keeps_raw_diff_without_external_driver(self):
        self.policy['run_job'].update(max_retries=1, forget_after_attempts=1)
        observed = []
        with self.observe_diff(retry=True, observed=observed):
            # The first real test fails; the second passes after the fake appends another line.
            result = self.run_job(f'test $(grep -c "^{self.raw}$" README.md) -eq 2')
        self.assertTrue(result['ok'], result)
        self.assertEqual([attempt['tests'] for attempt in result['attempts']], ['failed', 'passed'])
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertFalse(result['review_required'])
        self.assertTrue(result['main_checkout_untouched'])
        self.assertEqual(len(observed), 1, 'dedicated retry diff must run exactly once')
        prompts = [json.loads(line) for line in self.prompts.read_text().splitlines()]
        self.assertEqual(len(prompts), 2)
        self.assertIn('### Best Candidate Diff', prompts[1])
        self.assertIn('+' + self.raw, prompts[1], 'retry prompt lost raw added content')
        self.assertNotIn(self.driver_output, prompts[1])
        diff, driver_ran = observed[0]
        self.assertIn('+' + self.raw, diff)
        self.assertNotIn(self.driver_output, diff)
        self.assertFalse(driver_ran, 'retry diff executed diff.external')
        self.assert_main_untouched()

    def test_summary_keeps_raw_diff_without_external_driver(self):
        observed = []
        with self.observe_diff(retry=False, observed=observed), mock.patch.object(
                job_dispatch.risk_tiers, 'classify_diff',
                wraps=job_dispatch.risk_tiers.classify_diff) as classify:
            result = self.run_job('test -s README.md')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'committed')
        self.assertEqual([attempt['tests'] for attempt in result['attempts']], ['passed'])
        self.assertEqual(result['forget_restarts'], [])
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertFalse(result['review_required'])
        self.assertTrue(result['main_checkout_untouched'])
        self.assertEqual(len(observed), 1, 'dedicated summary diff must run exactly once')
        classify.assert_called_once()
        summary_diff = classify.call_args.kwargs['diff_text']
        self.assertIn('+' + self.raw, summary_diff, 'summary diff lost raw added content')
        self.assertNotIn(self.driver_output, summary_diff)
        diff, driver_ran = observed[0]
        self.assertEqual(summary_diff, diff)
        self.assertFalse(driver_ran, 'summary diff executed diff.external')
        self.assertEqual(len(self.prompts.read_text().splitlines()), 1)
        self.assert_main_untouched()

    def test_suppression_mutation_fails_each_diff_path(self):
        # Removing --no-ext-diff from one dedicated call must fail that path's assertions.
        if os.environ.get('JOBDIFF_MUTATION_CHILD'):
            return
        cases = (
            ('retry',
             "diff_now = _git(worktree, 'diff', '--no-color', '--no-ext-diff', '--no-textconv',",
             'test_retry_prompt_keeps_raw_diff_without_external_driver',
             'retry prompt lost raw added content'),
            ('summary',
             "diff_text = _git(worktree, 'diff', '--no-color', '--no-ext-diff', '--no-textconv',",
             'test_summary_keeps_raw_diff_without_external_driver',
             'summary diff lost raw added content'),
        )
        for path_name, call, test_name, failure in cases:
            with self.subTest(path=path_name):
                code, output = _run_suppression_mutant(call, test_name)
                self.assertNotEqual(code, 0, output[-1500:])
                self.assertIn('FAIL:', output)
                self.assertIn(failure, output)
                self.assertIn('FAILED', output)


def _run_suppression_mutant(call, test_name):
    repo = Path(__file__).resolve().parents[1]
    source = (repo / 'src' / 'llm_router' / 'job_dispatch.py').read_text()
    flag = "'--no-ext-diff', "
    if flag not in call or source.count(call) != 1:
        raise AssertionError('dedicated diff call is missing or not unique')
    updated = source.replace(call, call.replace(flag, '', 1), 1)
    if source.count(flag) - updated.count(flag) != 1:
        raise AssertionError('suppression flag was not removed from exactly one call')
    compile(updated, 'job_dispatch.py', 'exec')
    temp = tempfile.TemporaryDirectory(prefix='jobdiff-mutant-')
    try:
        dest = Path(temp.name) / 'src'
        shutil.copytree(repo / 'src', dest, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (dest / 'llm_router' / 'job_dispatch.py').write_text(updated)
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_CONFIG_')}
        env['PYTHONPATH'] = str(dest)
        env['JOBDIFF_MUTATION_CHILD'] = '1'
        proc = subprocess.run(
            [sys.executable, '-m', 'unittest',
             'test_job_external_diff_305.JobExternalDiffTests.' + test_name],
            cwd=repo / 'tests', env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors='replace', timeout=180)
        return proc.returncode, proc.stdout
    finally:
        temp.cleanup()
