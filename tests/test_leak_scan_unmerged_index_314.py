"""#474: leak gate must not report clean when the root index has unmerged paths."""

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fake_worker import FakeWorkerHarness
from helpers import load_policy
from llm_router import cli, job_dispatch, security
from test_task_dispatch import repo


def _load_test_bootstrap():
    name = 'dlr_tests_bootstrap_474'
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / '__init__.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def scrub_git_env():
    _load_test_bootstrap().scrub_inherited_git_env()


_UNMERGED_WORKER = r"""
import subprocess
from pathlib import Path

def git(*args):
    subprocess.run(['git', *args], check=True)

def blob(text):
    return subprocess.check_output(['git', 'hash-object', '-w', '--stdin'],
                                   input=text.encode()).decode().strip()

mode = '100644'
path = 'ghost.txt'
lines = []
for stage, text in enumerate(('base line\n', 'ours line\n', 'theirs line\n'), start=1):
    lines.append(f'{mode} {blob(text)} {stage}\t{path}')
subprocess.run(['git', 'update-index', '--index-info'], input='\n'.join(lines).encode(), check=True)
Path('out.txt').write_text('worker ok\n')
"""


class UnmergedIndexLeakScanTests(unittest.TestCase):
    def setUp(self):
        scrub_git_env()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = repo(self.root / 'project')
        self.git(self.repo, 'branch', '-M', 'main')

    def git(self, cwd, *args, check=True, input=None):
        done = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True,
                              text=True, input=input)
        if check:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout if check else done

    def commit(self, cwd):
        self.git(cwd, 'add', '-A')
        self.git(cwd, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'fixture')

    def _plant_unmerged_index(self):
        path = self.repo / 'shared.txt'
        path.write_text('base line\n')
        self.commit(self.repo)
        # A merge can fail before creating conflicts when no committer identity is
        # configured (as on CI). Plant the base/ours/theirs stages directly instead.
        self.git(self.repo, 'update-index', '--force-remove', 'shared.txt')
        lines = []
        for stage, text in enumerate(('base line\n', 'main line\n', 'side line\n'), start=1):
            blob = self.git(self.repo, 'hash-object', '-w', '--stdin', input=text).strip()
            lines.append(f'100644 {blob} {stage}\tshared.txt\n')
        self.git(self.repo, 'update-index', '--index-info', input=''.join(lines))
        path.write_text('main line\n')
        write_tree = self.git(self.repo, 'write-tree', check=False)
        self.assertNotEqual(write_tree.returncode, 0, write_tree.stderr)
        listed = self.git(self.repo, 'ls-files', '-u')
        self.assertTrue(listed.strip(), 'expected unmerged index entries')
        self.assertEqual({line.split()[2] for line in listed.splitlines()}, {'1', '2', '3'})

    def _run_check(self):
        policy = load_policy()
        policy['run_task']['private_terms_file'] = str(self.root / 'missing-terms.txt')
        settings = {'test_cmd': 'true', 'allow_no_tests': True}
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(cli.config, 'load_policy', return_value=policy),
              mock.patch.object(job_dispatch, 'repo_settings',
                                side_effect=lambda _policy, path: settings if path == self.repo else {}),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            try:
                code = cli.main(['check', '--repo', str(self.repo), '--json'])
            except SystemExit as error:
                code = error.code
        return code, stdout.getvalue(), stderr.getvalue()

    def _prepare_run_job(self):
        policy = load_policy()
        policy['run_task'].update(ledger=str(self.root / 'ledger.csv'),
                                  output_dir=str(self.root / 'worker-out'),
                                  block_log=str(self.root / 'block.log'),
                                  shim_dir=str(self.root / 'shims'),
                                  private_terms_file=str(self.root / 'missing-terms.txt'))
        policy['run_job'].update(worktree_root=str(self.root / 'wt'),
                                 lock_dir=str(self.root / 'locks'),
                                 jobs_dir=str(self.root / 'jobs'),
                                 repo_config=str(self.root / 'repos.json'),
                                 caffeinate=False)
        policy['alerts'] = {'file': str(self.root / 'alerts.jsonl'), 'macos_notification': False}
        for name in ('codex', 'grok-build', 'cursor'):
            FakeWorkerHarness('fail').install(policy, name)
        self.policy = policy

    def test_cached_leak_check_errors_on_unmerged_index(self):
        self._plant_unmerged_index()
        base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        result = security.leak_check(self.repo, base, [], None, cached=True)
        self.assertEqual(result['status'], 'error', result)
        self.assertNotEqual(result['status'], 'clean')

    def test_check_refuses_unmerged_index(self):
        self._plant_unmerged_index()
        code, stdout, stderr = self._run_check()
        self.assertNotEqual(code, 0, (stdout, stderr))
        payload = json.loads(stdout)
        self.assertFalse(payload.get('ok'))
        refused = payload.get('refused') or ''
        self.assertIn('unmerged', refused.lower())

    def test_run_job_final_leak_check_blocks_unmerged_index(self):
        self._prepare_run_job()
        task = self.root / 'task.md'
        task.write_text('# Add out.txt\n')
        real_leak = security.leak_check

        def leak_check(*args, **kwargs):
            if kwargs.get('cached'):
                return real_leak(*args, **kwargs)
            return {'status': 'clean', 'findings': [],
                    'note': 'private terms file missing; secret scan only'}

        self.policy['run_task']['commands']['codex'] = [sys.executable, '-c', _UNMERGED_WORKER, '-']
        select = lambda _chars, **_kw: {'eligible': ['codex'], 'meters': {'codex': 10}, 'reason': 'test'}
        real_changed = job_dispatch.changed_paths

        def changed_paths(cwd):
            # Final staging only adds worker outputs; leave the synthetic unmerged path alone.
            return real_changed(cwd) - {'ghost.txt'}

        with (mock.patch.object(security, 'leak_check', side_effect=leak_check),
              mock.patch.object(job_dispatch, 'changed_paths', side_effect=changed_paths)):
            result = job_dispatch.run_job(self.repo, task, policy=self.policy, test_cmd='test -f out.txt',
                                          select=select)
        self.assertEqual(result['status'], 'blocked_by_leak_check', result)
        self.assertIsNone(result['commit'])
        self.assertEqual((result.get('leak_check') or {}).get('status'), 'error')


if __name__ == '__main__':
    unittest.main()
