"""Regression pins for silent false-pass gate incidents (#500, #214, #216)."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from helpers import load_policy
from llm_router import batch_runner as br
from llm_router import evidence_loop
from llm_router import gate
from llm_router import job_dispatch as jd
from llm_router import pr_gate as pg

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'gate_false_pass_500'
UNITTEST_CMD = 'python -m unittest discover -t tests -s tests -v'
JEST_CMD = 'npm test'
JEST_ONLY_TAIL = 'Tests: 3 passed, 3 total\nRan all test suites.\n'


def _unittest_passed_result(tail: str) -> dict:
    return {'status': 'passed', 'returncode': 0, 'tail': tail, 'command': UNITTEST_CMD}


def _jest_passed_result(tail: str) -> dict:
    return {'status': 'passed', 'returncode': 0, 'tail': tail, 'command': JEST_CMD}


def _load(name: str) -> str:
    return (FIXTURES / name).read_text()


def _fake_test_runner(tail: str, *, returncode: int = 0):
    def runner(argv, cwd, timeout, grace, env=None, stall_seconds=None):
        return {'stdout': tail, 'stderr': '', 'returncode': returncode, 'timed_out': False,
                'elapsed_seconds': 0.01}
    return runner


def _minimal_run_tests_policy(tmp: Path) -> dict:
    policy = copy.deepcopy(load_policy(timezone='Asia/Kolkata'))
    policy['run_task'].update(ledger=str(tmp / 'ledger.csv'), private_terms_file=str(tmp / 'terms.txt'),
                               shim_dir=str(tmp / 'shims'), block_log=str(tmp / 'block.log'))
    policy['run_job'].update(kill_grace_seconds=5, test_output_tail_chars=8000)
    return policy


def _git(cwd, *args, check=True):
    done = subprocess.run(['git', '-C', str(cwd), '-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                           '-c', 'commit.gpgsign=false', *args], capture_output=True, text=True)
    if check and done.returncode != 0:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


class GateFalsePass500Tests(unittest.TestCase):
    def test_pytest_exit_zero_with_failed_summary_fails_closed_on_main(self):
        """Pin: gate.evaluate_pytest already rejects exit 0 + failed footer."""
        out = _load('pytest_exit0_failed_summary.txt')
        verdict = gate.evaluate_pytest(0, out)
        self.assertFalse(verdict['ok'], verdict)
        self.assertTrue(any('failed' in reason for reason in verdict['reasons']))

    def test_unittest_exit_zero_with_failed_summary_must_not_pass_gate_tests(self):
        tail = _load('unittest_exit0_failed_summary.txt')
        result = br.gate_tests(_unittest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_unittest_zero_ran_must_not_pass_gate_tests(self):
        tail = _load('unittest_exit0_zero_ran.txt')
        result = br.gate_tests(_unittest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_empty_unittest_tail_must_not_pass_gate_tests(self):
        tail = _load('unittest_exit0_empty.txt')
        result = br.gate_tests(_unittest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_evaluate_test_output_matches_gate_tests_unittest_cases(self):
        for name in ('unittest_exit0_failed_summary.txt', 'unittest_exit0_zero_ran.txt',
                     'unittest_exit0_empty.txt'):
            with self.subTest(fixture=name):
                tail = _load(name)
                verdict = gate.evaluate_test_output(0, tail)
                self.assertFalse(verdict['ok'], verdict)

    def test_empty_job_result_payload_cannot_stay_ok(self):
        base = {
            'ok': True,
            'status': 'committed',
            'decisions': ['kept scope minimal'],
            'check_gaps': ['tests: covers the checks exercised by true'],
            'evidence': {'commands': ['true'], 'exit_codes': [0], 'output_tail': ['ok']},
            'test_command': 'true',
        }
        for field in ('decisions', 'check_gaps', 'evidence'):
            job = copy.deepcopy(base)
            job.pop(field)
            jd._validate_job_result(job)
            self.assertFalse(job['ok'], field)
            self.assertEqual(job['status'], 'incomplete_result')

    def test_checks_ledger_pass_without_evidence_path_fails_closed(self):
        row = evidence_loop.normalize_check_row('u1', 'pytest -q', 'pass', evidence_path=None)
        self.assertEqual(row['status'], 'unresolved')
        self.assertIsNone(row['evidence'])

    def test_push_refuses_when_branch_head_differs_from_tested_commit(self):
        job = {
            'job_id': 'demo-job',
            'repo': '.',
            'branch': 'router/demo',
            'base_sha': 'a' * 40,
            'commit': 'b' * 40,
            'status': 'committed',
        }
        with self.assertRaises(pg.Refused) as refused:
            pg.require_tested_head(job, 'c' * 40)
        self.assertIn('tested commit', str(refused.exception).lower())

    def test_run_tests_exit_zero_failed_summary_fails_closed(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            tail = _load('unittest_exit0_failed_summary.txt')
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, UNITTEST_CMD, 30, log,
                                  runner=_fake_test_runner(tail))
            self.assertNotEqual(result['status'], 'passed', result)

    def test_run_tests_zero_ran_fails_closed(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            tail = _load('unittest_exit0_zero_ran.txt')
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, UNITTEST_CMD, 30, log,
                                  runner=_fake_test_runner(tail))
            self.assertNotEqual(result['status'], 'passed', result)

    def test_run_tests_empty_unittest_output_fails_closed(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            tail = _load('unittest_exit0_empty.txt')
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, UNITTEST_CMD, 30, log,
                                  runner=_fake_test_runner(tail))
            self.assertNotEqual(result['status'], 'passed', result)

    def test_run_tests_non_test_command_can_still_pass_on_bare_exit_zero(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, 'true', 5, log, runner=_fake_test_runner(''))
            self.assertEqual(result['status'], 'passed', result)

    def test_tighten_jest_at_least_one_passed_stays_passed(self):
        tail = _load('jest_exit0_three_passed.txt')
        result = gate.tighten_test_result(_jest_passed_result(tail))
        self.assertEqual(result['status'], 'passed', result)

    def test_tighten_jest_zero_passed_fails_closed(self):
        tail = _load('jest_exit0_zero_passed.txt')
        result = gate.tighten_test_result(_jest_passed_result(tail))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_tighten_unittest_command_with_jest_only_tail_fails_closed(self):
        result = gate.tighten_test_result(_unittest_passed_result(JEST_ONLY_TAIL))
        self.assertNotEqual(result['status'], 'passed', result)

    def test_run_tests_jest_at_least_one_passed_stays_passed(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            tail = _load('jest_exit0_three_passed.txt')
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, JEST_CMD, 30, log,
                                  runner=_fake_test_runner(tail))
            self.assertEqual(result['status'], 'passed', result)

    def test_run_tests_jest_zero_passed_fails_closed(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            tail = _load('jest_exit0_zero_passed.txt')
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, JEST_CMD, 30, log,
                                  runner=_fake_test_runner(tail))
            self.assertNotEqual(result['status'], 'passed', result)

    def test_run_tests_unittest_command_with_jest_only_tail_fails_closed(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo = tmp / 'repo'
            repo.mkdir()
            policy = _minimal_run_tests_policy(tmp)
            log = tmp / 'tests.log'
            result = jd.run_tests(policy, repo, UNITTEST_CMD, 30, log,
                                  runner=_fake_test_runner(JEST_ONLY_TAIL))
            self.assertNotEqual(result['status'], 'passed', result)


class PrGateTestedHeadMismatchTests(unittest.TestCase):
    """push()/merge() must refuse when the branch moved past the tested job commit."""

    JOB = 'gate500-20261224'
    BRANCH = 'router/gate500-20261224'
    NOW = datetime(2026, 10, 17, 18, 0, tzinfo=ZoneInfo('Asia/Kolkata'))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.base = Path(self.tmp.name)
        self.remote = base / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', '--initial-branch=main', str(self.remote)], check=True)
        self.repo = base / 'proj'
        subprocess.run(['git', 'init', '-q', '--initial-branch=main', str(self.repo)], check=True)
        (self.repo / 'app.txt').write_text('base\n')
        _git(self.repo, 'add', '-A')
        _git(self.repo, 'commit', '-q', '-m', 'base')
        _git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        _git(self.repo, 'push', '-q', 'origin', 'main')
        self.base_sha = _git(self.repo, 'rev-parse', 'HEAD')
        self.tested_commit = self._commit({'feature.txt': 'v1\n'}, 'router: tested')
        tests_log = base / 'tests.log'
        tests_log.write_text('$ true\nexit=0\nok\n')
        (base / 'jobs').mkdir()
        self.job = {'job_id': self.JOB, 'repo': str(self.repo), 'branch': self.BRANCH, 'base': 'HEAD',
                    'base_sha': self.base_sha, 'commit': self.tested_commit, 'status': 'committed', 'ok': True,
                    'worktree': str(base / 'worktree'), 'workers': ['codex'], 'tests_status': 'passed',
                    'tests': [{'status': 'passed', 'command': 'true', 'log': str(tests_log)}]}
        self._write_job()
        (base / 'terms.txt').write_text('Zephyrquill\n')
        policy = copy.deepcopy(load_policy(timezone='Asia/Kolkata'))
        rt, rj = policy['run_task'], policy['run_job']
        rt.update(ledger=str(base / 'ledger.csv'), private_terms_file=str(base / 'terms.txt'),
                  block_log=str(base / 'block.log'), shim_dir=str(base / 'shims'))
        rj.update(jobs_dir=str(base / 'jobs'), repo_config=str(base / 'repos.json'), caffeinate=False)
        policy['alerts'] = {'file': str(base / 'alerts.jsonl'), 'summary': str(base / 'ALERTS.md'),
                            'macos_notification': False}
        self.gh_dir = base / 'fakegh'
        self.gh_dir.mkdir()
        gh = self.gh_dir / 'gh'
        gh.write_text('#!' + sys.executable + '\nimport sys; sys.exit(0)\n')
        gh.chmod(0o755)
        policy['pr_gate'] = {'approvals_file': str(base / 'approvals.jsonl'), 'gate_dir': str(base / 'gate'),
                             'reviews_dir': str(base / 'reviews'), 'gh_bin': str(gh), 'approval_ttl_hours': 24}
        self.policy = policy
        settings = {'remote': 'origin', 'base': 'main', 'visibility': 'public', 'test_cmd': 'true',
                    'merge_method': 'squash', 'required_checks': ['ci']}
        (base / 'repos.json').write_text(json.dumps({'proj': settings}))

    def tearDown(self):
        self.tmp.cleanup()

    def _commit(self, files, message):
        current = _git(self.repo, 'symbolic-ref', '--short', 'HEAD')
        exists = _git(self.repo, 'rev-parse', '-q', '--verify', f'refs/heads/{self.BRANCH}', check=False)
        _git(self.repo, 'checkout', '-q', *([] if exists else ['-b']), self.BRANCH)
        for path, text in files.items():
            (self.repo / path).write_text(text)
        _git(self.repo, 'add', '-A')
        _git(self.repo, 'commit', '-q', '-m', message)
        sha = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'checkout', '-q', current)
        return sha

    def _write_job(self):
        (self.base / 'jobs' / f'{self.JOB}.json').write_text(json.dumps(self.job))

    def _advance_branch_past_tested_commit(self):
        moved = self._commit({'feature.txt': 'v2\n'}, 'router: moved tip')
        self.assertNotEqual(moved, self.tested_commit)
        return moved

    def _approve_push(self):
        pg.review(self.JOB, policy=self.policy, now=self.NOW)
        pg.approve(self.JOB, 'push', policy=self.policy, now=self.NOW)

    def test_push_refuses_when_branch_tip_is_not_the_tested_commit(self):
        self._advance_branch_past_tested_commit()
        self._approve_push()
        with self.assertRaises(pg.Refused) as refused:
            pg.push(self.JOB, policy=self.policy, now=self.NOW)
        self.assertIn('tested commit', str(refused.exception).lower())

    def test_merge_refuses_when_branch_tip_is_not_the_tested_commit(self):
        head = self._advance_branch_past_tested_commit()
        gate_dir = Path(self.policy['pr_gate']['gate_dir'])
        gate_dir.mkdir(parents=True, exist_ok=True)
        (gate_dir / f'{self.JOB}.json').write_text(json.dumps({
            'pr': {'number': 9, 'pushed_sha': head},
            'review': {'sha': head, 'leak_check': 'clean', 'dir': str(self.base / 'reviews' / self.JOB)},
        }))
        pg.review(self.JOB, policy=self.policy, now=self.NOW)
        pg.approve(self.JOB, 'merge', policy=self.policy, now=self.NOW)
        with self.assertRaises(pg.Refused) as refused:
            pg.merge(self.JOB, policy=self.policy, now=self.NOW)
        self.assertIn('tested commit', str(refused.exception).lower())


if __name__ == '__main__':
    unittest.main()