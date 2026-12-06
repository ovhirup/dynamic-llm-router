"""Run the README quickstart with disposable repos and no AI CLI or account."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import helpers
from llm_router import config


ROOT = Path(__file__).resolve().parents[1]


def isolated_environment(base):
    env = {name: value for name, value in os.environ.items()
           if not name.startswith('GIT_CONFIG_') and not name.startswith('LLM_ROUTER_')}
    env['LLM_ROUTER_CONFIG_DIR'] = str(base / 'config')
    env['LLM_ROUTER_STATE_DIR'] = str(base / 'state')
    env['PYTHONPATH'] = str(ROOT / 'src')
    env['PATH'] = os.pathsep.join([str(Path(sys.executable).parent), '/usr/bin', '/bin'])
    return env


class QuickstartTests(unittest.TestCase):
    def test_fresh_doctor_and_preflight_offer_a_next_step_without_probes(self):
        with tempfile.TemporaryDirectory() as directory:
            env = isolated_environment(Path(directory))
            for command in ('doctor', 'preflight', 'preflight --json'):
                with self.subTest(command=command):
                    done = subprocess.run(
                        [sys.executable, '-m', 'llm_router.cli', *command.split()],
                        env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                    self.assertIn('No workers configured.', done.stdout)
                    self.assertIn('llm-router init --workers codex --non-interactive', done.stdout)
                    if command.endswith('--json') or command == 'doctor':
                        self.assertFalse(json.loads(done.stdout)['ok'])
                    self.assertNotIn('Sign-in preflight passed', done.stdout)

    def test_configured_custom_worker_does_not_get_first_run_hint(self):
        from llm_router import preflight
        policy = config.deep_merge(config.defaults(), {
            'worker_order': ['demo'], 'unmetered_workers': ['demo'],
            'run_task': {'commands': {'demo': [sys.executable, '-c', 'print("ok")']}},
        })
        import io
        output = io.StringIO()
        report = preflight.run_command(policy, workers=['demo'], output=output)
        self.assertTrue(report['ok'])
        self.assertNotIn('next_step', report)
        self.assertNotIn('No workers configured', output.getvalue())

    def test_readme_install_order_and_quickstart_position(self):
        readme = (ROOT / 'README.md').read_text()
        sections = re.findall(r'^## (.+)$', readme, re.MULTILINE)
        self.assertEqual(sections[sections.index('Install') + 1],
                         'Quickstart (no AI account needed)')
        install = readme.split('## Install\n', 1)[1].split('\n## ', 1)[0]
        for prerequisite in ('Python 3.10+', 'git', 'pip or pipx'):
            self.assertIn(prerequisite, install)
        self.assertLess(install.index('python3 -m venv'), install.index('pipx install'))

    def test_readme_quickstart_commits_a_tested_local_job(self):
        readme = (ROOT / 'README.md').read_text()
        quickstart = readme.split('## Quickstart (no AI account needed)\n', 1)[1].split('\n## ', 1)[0]
        blocks = re.findall(r'```sh\n(.*?)```', quickstart, re.DOTALL)
        self.assertEqual(len(blocks), 1, 'One copy-paste quickstart block')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            script = blocks[0].replace('/tmp/dlr-quickstart', str(base / 'demo'))
            done = subprocess.run(['sh', '-eu', '-c', script], cwd=ROOT,
                                  env=isolated_environment(base), capture_output=True,
                                  text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            job = json.loads(done.stdout.strip().splitlines()[-1])
            self.assertEqual(job['status'], 'committed')
            self.assertTrue(job['ok'])
            self.assertEqual(job['tests_status'], 'passed')
            self.assertEqual(job['leak_check']['status'], 'clean')
            self.assertEqual(job['workers'], ['demo'])
            self.assertTrue(job['branch'].startswith('router/'))
            sample = base / 'demo' / 'sample'
            def git(*args):
                return subprocess.check_output(['git', '-C', str(sample), *args],
                                               env=isolated_environment(base), text=True).strip()
            self.assertEqual(git('rev-list', '--count', 'main'), '1')
            self.assertEqual(git('rev-list', '--count', job['commit']), '2')
            self.assertIn('def negate', git('show', job['commit'] + ':src/calc.py'))
            self.assertIn('test_negate', git('show', job['commit'] + ':tests/test_calc.py'))
            self.assertEqual(git('status', '--porcelain'), '')
            self.assertEqual(git('remote'), '')
            again = subprocess.run(['sh', '-eu', '-c', script], cwd=ROOT,
                                   env=isolated_environment(base), capture_output=True,
                                   text=True, timeout=30)
            self.assertEqual(again.returncode, 1)
            self.assertIn('refusing:', again.stderr)

    def test_ci_runs_the_readme_rehearsal_on_both_platforms(self):
        workflow = (ROOT / '.github/workflows/quickstart.yml').read_text()
        for required in ('ubuntu-latest', 'macos-latest', 'test_quickstart_355 -v'):
            self.assertIn(required, workflow)
        self.assertNotIn('continue-on-error', workflow)


if __name__ == '__main__':
    unittest.main()
