import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import load_policy
from llm_router import job_dispatch as jd
from llm_router import task_dispatch as td
from test_task_dispatch import repo


def git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True).stdout.strip()


class DetectBloodTestCmdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / 'blood-proj'
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_package_blood_at_root(self):
        (self.root / 'package.blood').write_text('name = "demo"\n')
        self.assertEqual(jd.detect_test_cmd(self.root), jd.BLOOD_AUTO_TEST_CMD)

    def test_blood_source_file_without_package_blood(self):
        src = self.root / 'src'
        src.mkdir()
        (src / 'main.blood').write_text('pub fn main() -> u8 { 0 }\n')
        self.assertEqual(jd.detect_test_cmd(self.root), jd.BLOOD_AUTO_TEST_CMD)

    def test_python_tests_tree_still_wins(self):
        (self.root / 'tests').mkdir()
        (self.root / 'src').mkdir()
        (self.root / 'src' / 'main.blood').write_text('')
        self.assertTrue(jd.detect_test_cmd(self.root).endswith('-m unittest discover -s tests'))

    def test_pytest_still_wins_over_blood(self):
        (self.root / 'package.blood').write_text('')
        (self.root / 'pytest.ini').write_text('[pytest]\n')
        self.assertIn('-m pytest', jd.detect_test_cmd(self.root))

    def test_node_and_swift_unchanged_with_blood_present(self):
        (self.root / 'package.blood').write_text('')
        (self.root / 'package.json').write_text(json.dumps({'scripts': {'test': 'node --test'}}))
        self.assertEqual(jd.detect_test_cmd(self.root), 'npm test --silent')
        blood_only = self.base / 'swift-blood'
        blood_only.mkdir()
        (blood_only / 'package.blood').write_text('')
        (blood_only / 'Package.swift').write_text('// swift')
        self.assertEqual(jd.detect_test_cmd(blood_only), 'swift test')

    def test_repos_json_test_cmd_overrides_auto_detect(self):
        repo_path = repo(self.base / 'main-repo')
        (repo_path / 'package.blood').write_text('')
        policy = copy.deepcopy(load_policy())
        policy['run_job']['repo_config'] = str(self.base / 'repos.json')
        (self.base / 'repos.json').write_text(
            json.dumps({str(repo_path): {'test_cmd': 'custom-verify'}})
        )
        settings = jd.repo_settings(policy, repo_path)
        resolved = settings.get('test_cmd') or jd.detect_test_cmd(repo_path)
        self.assertEqual(resolved, 'custom-verify')

    def test_missing_blood_binary_fails_with_clear_error(self):
        (self.root / 'package.blood').write_text('')
        cmd = jd.detect_test_cmd(self.root)
        log = self.base / 'blood-missing.log'
        policy = copy.deepcopy(load_policy())
        policy['run_task']['output_dir'] = str(self.base / 'out')
        policy['run_task']['ledger'] = str(self.base / 'ledger.csv')
        policy['run_task']['private_terms_file'] = str(self.base / 'terms.txt')
        (self.base / 'terms.txt').write_text('nope\n')
        env, _ = td.worker_environment(policy)
        env['PATH'] = ''
        result = jd.run_tests(
            policy, self.root, cmd, 5, log,
            runner=lambda argv, cwd, timeout, grace, env=env, stall_seconds=None: td.run_bounded(
                argv, cwd, timeout, grace, env=env, stall_seconds=stall_seconds,
            ),
        )
        self.assertEqual(result['status'], 'failed')
        self.assertIn(jd._BLOOD_MISSING_ERROR, log.read_text())

    def test_blood_detected_at_git_base(self):
        repo_path = repo(self.base / 'tracked-blood')
        (repo_path / 'pkg.blood').write_text('')
        git(repo_path, 'add', 'pkg.blood')
        git(repo_path, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-qm', 'blood')
        base_sha = git(repo_path, 'rev-parse', 'HEAD')
        detected = jd.detect_test_cmd(
            repo_path, repo_path, base=base_sha, env=jd._isolated_git_env(),
        )
        self.assertEqual(detected, jd.BLOOD_AUTO_TEST_CMD)


if __name__ == '__main__':
    unittest.main()