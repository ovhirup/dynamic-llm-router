"""End-to-end tests for workflow cleanup #593 (revision runs, PR admission, evidence, staged guard)."""
import copy
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import FakeWorkerHarness, load_policy
from llm_router import cli, config, job_dispatch as jd, pr_gate as pg, unit_review as ur
from test_job_dispatch import git, repo
from test_pr_gate import git as checked_git
ROOT = Path(__file__).resolve().parents[1]
STAGED_GUARD = ROOT / 'scripts' / 'pre-push-guard.staged'
ZERO = '0' * 40


class WorkflowCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.base = base
        self.repo = repo(base / 'main-repo')
        self.policy = copy.deepcopy(load_policy())
        rt, rj = self.policy['run_task'], self.policy['run_job']
        rt['ledger'] = str(base / 'ledger.csv')
        rt['output_dir'] = str(base / 'out')
        rt['private_terms_file'] = str(base / 'terms.txt')
        rt['block_log'] = str(base / 'block.log')
        rt['shim_dir'] = str(base / 'shims')
        (base / 'terms.txt').write_text('Zephyrquill\n')
        rj.update(worktree_root=str(base / 'wt'), lock_dir=str(base / 'locks'), jobs_dir=str(base / 'jobs'),
                  repo_config=str(base / 'repos.json'))
        self.policy['alerts'] = {'file': str(base / 'alerts.jsonl'), 'summary': str(base / 'ALERTS.md'),
                                 'macos_notification': False}
        rj['caffeinate'] = False
        for name in ('codex', 'grok-build', 'cursor'):
            FakeWorkerHarness('fail').install(self.policy, name)

    def tearDown(self):
        self.tmp.cleanup()

    def select(self, chars, **kw):
        return {'eligible': ['codex', 'grok-build'], 'meters': {'codex': 10, 'grok-build': 10}, 'reason': 'test'}

    def worker(self, code, name='codex'):
        tail = [a for a in self.policy['run_task']['commands'][name] if a in ('-', '{prompt_file}', '{prompt_pointer}')]
        self.policy['run_task']['commands'][name] = [sys.executable, '-c', code] + tail

    def task_with_issue(self, issue=593):
        task = self.base / 'revise.md'
        task.write_text(f'# Revise\nRelated: #{issue}\nAdjust out.txt.\n')
        return task

    def seed_open_pr_branch(self, branch='router/issue-593'):
        git(self.repo, 'checkout', '-q', '-b', branch)
        (self.repo / 'pr-tip.txt').write_text('pr branch tip\n')
        git(self.repo, 'add', 'pr-tip.txt')
        git(self.repo, '-c', 'user.name=T', '-c', 'user.email=t@example.invalid', 'commit', '-qm', 'pr tip')
        tip = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'checkout', '-q', '-')
        return branch, tip

    def open_prs_for(self, branch, issue=593, number=41):
        return [{'number': number, 'state': 'open', 'head': branch, 'body': f'Related: #{issue}'}]

    def run_guard(self, cwd, *lines):
        stdin = '\n'.join(lines) + '\n' if lines else ''
        return subprocess.run(['bash', str(STAGED_GUARD)], input=stdin, cwd=cwd,
                                capture_output=True, text=True)

    def test_router_opens_then_revises_same_pr_with_automatic_previous_evidence(self):
        remote = self.base / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(remote)], check=True)
        checked_git(self.repo, 'remote', 'add', 'origin', str(remote))
        base_branch = checked_git(self.repo, 'branch', '--show-current')
        checked_git(self.repo, 'push', '-q', 'origin', base_branch)
        settings = {'remote': 'origin', 'base': base_branch, 'visibility': 'public'}
        (self.base / 'repos.json').write_text(json.dumps({str(self.repo.resolve()): settings}))
        self.policy['pr_gate'] = {
            'approvals_file': str(self.base / 'approvals.jsonl'),
            'gate_dir': str(self.base / 'gate'), 'reviews_dir': str(self.base / 'reviews')}
        self.policy['run_job']['vault_dir'] = str(self.base / 'vault')
        prs, gh_calls, reviews = [], [], []

        def github(policy, settings, cwd, *args, **kwargs):
            gh_calls.append(args)
            if args[:2] == ('pr', 'list'):
                selected = prs
                if '--head' in args:
                    selected = [p for p in prs if p['headRefName'] == args[args.index('--head') + 1]]
                return subprocess.CompletedProcess(args, 0, json.dumps(selected), '')
            self.assertEqual(args[:2], ('pr', 'create'))
            body = Path(args[args.index('--body-file') + 1]).read_text()
            branch = args[args.index('--head') + 1]
            prs.append({'number': 41, 'state': 'OPEN', 'headRefName': branch, 'body': body,
                        'url': 'https://github.com/example/local/pull/41', 'isDraft': True})
            return subprocess.CompletedProcess(args, 0, prs[-1]['url'] + '\n', '')

        # Exceed both the old report limit and the test-tail limit: reviewers need the full files.
        reports = ['FIRST-REPORT-BEGIN\n' + 'original detail\n' * 3000 + 'FIRST-REPORT-END\n',
                   'REVISION-REPORT-BEGIN\n' + 'revised detail\n' * 3000 + 'REVISION-REPORT-END\n']

        def reviewer(name, packet, prompt, policy):
            index = len(reviews)
            staged = Path(packet['worktree']) / ur.REVIEW_EVIDENCE_DIR
            contents = '\n'.join(p.read_text() for p in staged.rglob('*') if p.is_file())
            reviews.append({'packet': packet, 'prompt': prompt, 'contents': contents})
            self.assertIn(reports[index], contents)
            self.assertIn(f'TEST-{index}-BEGIN', contents)
            self.assertIn(f'TEST-{index}-END', contents)
            self.assertIn(reports[index], prompt)
            self.assertEqual(checked_git(Path(packet['worktree']), 'status', '--porcelain'), '')
            if index:
                self.assertIn(reports[0], contents)
                self.assertIn('TEST-0-BEGIN', contents)
                self.assertIn('TEST-0-END', contents)
                self.assertIn('previous review: check out.txt', contents)
                self.assertTrue(packet['prior_evidence_paths'])
                for path in packet['staged_evidence']:
                    self.assertTrue((Path(packet['worktree']) / path).is_file(), path)
                    self.assertIn(path, prompt)
            return {'status': 'done', 'text': json.dumps({
                'schema_version': 1, 'verdict': 'approve', 'notes': 'previous review: check out.txt'})}

        task = self.task_with_issue()
        with mock.patch.object(pg, '_gh', side_effect=github):
            results, pushes = [], []
            for index, report in enumerate(reports):
                self.worker(f"open('out.txt','w').write({str(index)!r}); "
                            f"open('WORKFLOW-report.md','w').write({report!r})")
                command = f"printf 'TEST-{index}-BEGIN\\n'; " + "printf 'detail\\n%.0s' " + \
                    "$(seq 1 700); " + f"printf 'TEST-{index}-END\\n'; test -f out.txt"
                result = jd.run_job(
                    self.repo, task, policy=self.policy, task_class='revision' if index else 'feature',
                    select=self.select, test_cmd=command, reviewer=reviewer, keep=False)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['review']['status'], 'recorded', result['review'])
                self.assertEqual(result['review']['head'], result['commit'])
                self.assertFalse(Path(result['worktree']).exists())
                pg.review(result['job_id'], policy=self.policy)
                pg.approve(result['job_id'], 'push', policy=self.policy)
                pushes.append(pg.push(result['job_id'], policy=self.policy))
                results.append(result)
                if not index:
                    duplicate = jd.run_job(self.repo, task, policy=self.policy, task_class='feature',
                                           select=self.select, test_cmd='true')
                    self.assertEqual(duplicate['status'], 'refused')
            self.assertEqual(len(reviews), 2)
            self.assertEqual(len(prs), 1)
            self.assertIn('Related: #593', prs[0]['body'])
            self.assertEqual([p['pr']['number'] for p in pushes], [41, 41])
            self.assertEqual(sum(c[:2] == ('pr', 'create') for c in gh_calls), 1)
            first, revision = results
            self.assertEqual(revision['branch'], first['branch'])
            self.assertEqual(revision['base_sha'], first['commit'])
            self.assertTrue(revision['revision_branch'])
            checked_git(self.repo, 'merge-base', '--is-ancestor', first['commit'], revision['commit'])
            remote_tip = checked_git(self.repo, 'ls-remote', 'origin', f"refs/heads/{first['branch']}")
            self.assertEqual(remote_tip.split()[0], revision['commit'])

    def test_ci_pr_workflow_is_slim_and_main_push_restores_dlr_and_leak(self):
        pr_ci = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text()
        nightly = (ROOT / '.github' / 'workflows' / 'ci-nightly.yml').read_text()
        self.assertIn('pull_request:', pr_ci)
        self.assertIn('push:\n    branches: [main]', pr_ci)
        self.assertNotIn('matrix:', pr_ci)
        self.assertIn('python -m unittest discover -t . -s . -v', pr_ci)
        self.assertIn('leak-scan:', pr_ci)
        self.assertIn('dlr-check:', pr_ci)
        self.assertIn('matrix:', nightly)
        self.assertIn('macos-latest', nightly)
        for command in ('dlr --version', 'site-packages',
                        'sh examples/demo/setup.sh --quickstart /tmp/dlr-quickstart'):
            self.assertIn(command, nightly)
        for name in ('gate-ubuntu.yml', 'wheel-install.yml', 'quickstart.yml'):
            workflow = (ROOT / '.github' / 'workflows' / name).read_text()
            self.assertNotIn('  push:', workflow)
            self.assertIn('  workflow_dispatch:', workflow)

    def test_revision_class_is_accepted_by_config_cli_and_bot_dispatch(self):
        self.assertIn('revision', config.TASK_CLASSES)
        payload = jd.bot_dispatch(str(self.repo), str(self.task_with_issue()), task_class='revision',
                                  policy=self.policy, run_job_fn=lambda *a, **k: {'ok': False, 'status': 'refused',
                                                                                 'warnings': ['blocked']})
        self.assertEqual(payload['action'], 'refused')
        self.assertEqual(payload['task_class'], 'revision')
        output = io.StringIO()
        with mock.patch.object(config, 'load_policy', return_value=self.policy), \
                mock.patch.object(jd, 'run_job', return_value={'ok': False, 'status': 'refused'}) as run, \
                contextlib.redirect_stdout(output):
            cli.main(['run-job', '--repo', str(self.repo), '--task-file', str(self.task_with_issue()),
                      '--class', 'revision'])
        self.assertEqual(run.call_args.kwargs['task_class'], 'revision')

    def test_revision_run_job_reuses_open_pr_branch(self):
        branch, tip = self.seed_open_pr_branch()
        self.worker("open('out.txt','w').write('rev\\n')")
        task = self.task_with_issue()
        open_prs = self.open_prs_for(branch)
        result = jd.run_job(self.repo, task, policy=self.policy, task_class='revision', select=self.select,
                            test_cmd='test -f out.txt', open_prs=open_prs)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result.get('revision_branch'))
        self.assertEqual(result['branch'], branch)
        self.assertEqual(result['base_sha'], tip)
        self.assertNotEqual(result['commit'], tip)
        self.assertEqual(git(self.repo, 'rev-parse', branch), result['commit'])

    def test_revision_failure_preserves_existing_pr_branch(self):
        branch, tip = self.seed_open_pr_branch()
        task = self.task_with_issue()
        open_prs = self.open_prs_for(branch)
        result = jd.run_job(self.repo, task, policy=self.policy, task_class='revision', select=self.select,
                            test_cmd='false', open_prs=open_prs, keep=False)
        self.assertFalse(result['ok'])
        self.assertEqual(git(self.repo, 'rev-parse', '-q', '--verify', f'refs/heads/{branch}'), tip)
        self.assertEqual(result.get('branch_state'), 'kept')

    def test_run_job_refuses_second_coding_pr_for_issue(self):
        task = self.base / 'feature.md'
        task.write_text('Related: #593\nBuild feature.\n')
        open_prs = self.open_prs_for('router/other', issue=593)
        result = jd.run_job(self.repo, task, policy=self.policy, task_class='feature', select=self.select,
                            open_prs=open_prs)
        self.assertEqual(result['status'], 'refused')
        self.assertTrue(any('open DLR PR' in w for w in result.get('warnings') or []))

    def test_ensure_issue_pr_allowed_when_prs_unlistable(self):
        self.assertEqual(checked_git(self.repo, 'remote'), '')
        for message in ('no git remotes found', 'GitHub unavailable'):
            with self.subTest(message=message), mock.patch.object(
                    pg, '_gh', return_value=subprocess.CompletedProcess([], 1, '', message)):
                allow = jd.ensure_issue_pr_allowed(self.policy, self.repo, 593, task_class='feature')
            self.assertEqual(allow['reason'], 'open_prs_unavailable')
            self.assertTrue(allow['allowed'])
            self.assertIn(message, allow['warning'])

    def test_revision_no_changes_and_cleanup_preserve_existing_pr_branch(self):
        branch, tip = self.seed_open_pr_branch()
        self.worker('pass')
        for keep in (False, True):
            with self.subTest(keep=keep):
                result = jd.run_job(self.repo, self.task_with_issue(), policy=self.policy,
                                    task_class='revision', select=self.select, test_cmd='true',
                                    open_prs=self.open_prs_for(branch), keep=keep)
                self.assertIsNone(result['commit'], result)
                if keep:
                    cleanup = jd.cleanup('0m', policy=self.policy)
                    self.assertEqual(len(cleanup['removed']), 1, cleanup)
                    self.assertEqual(cleanup['removed'][0]['branch_action'], 'kept')
                self.assertEqual(checked_git(self.repo, 'rev-parse', branch), tip)

    def test_revision_refuses_existing_branch_without_open_pr(self):
        git(self.repo, 'checkout', '-q', '-b', 'router/manual')
        git(self.repo, 'checkout', '-q', '-')
        git(self.repo, 'checkout', '-q', '-b', 'router/open')
        (self.repo / 'open-pr.txt').write_text('open\n')
        git(self.repo, 'add', 'open-pr.txt')
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                        'commit', '-qm', 'open pr'], check=True)
        git(self.repo, 'checkout', '-q', '-')
        task = self.task_with_issue()
        with self.assertRaisesRegex(jd.Refused, 'no open DLR PR'):
            jd.run_job(self.repo, task, policy=self.policy, task_class='revision', select=self.select,
                       branch='router/manual', open_prs=[])
        open_prs = self.open_prs_for('router/open')
        with self.assertRaisesRegex(jd.Refused, 'cannot reuse branch'):
            jd.run_job(self.repo, task, policy=self.policy, task_class='revision', select=self.select,
                       branch='router/manual', open_prs=open_prs)

    def test_pr_body_includes_related_issue_for_router_created_prs(self):
        job = {'job_id': 'j1', 'tests': [{'status': 'passed', 'command': 'true'}],
               'tests_status': 'passed', 'workers': ['codex'], 'issue_number': 593}
        body = pg.pr_body(job, 'a' * 40, {'status': 'clean'}, self.policy)
        self.assertIn('Related: #593', body)

    def test_staged_pre_push_guard_executes_ff_delete_main_and_lane_rules(self):
        self.assertTrue(STAGED_GUARD.is_file())
        base = self.base / 'guard-repo'
        subprocess.run(['git', 'init', '-q', '--initial-branch=main', str(base)], check=True)
        cfg = ['-c', 'user.name=T', '-c', 'user.email=t@example.invalid']

        def g(*args):
            subprocess.run(['git', '-C', str(base), *cfg, *args], check=True, capture_output=True, text=True)

        lane = 'feat/demo-20261212'
        g('commit', '--allow-empty', '-qm', 'base')
        remote_sha = git(base, 'rev-parse', 'HEAD')
        g('checkout', '-q', '-b', lane)
        g('commit', '--allow-empty', '-qm', 'lane tip')
        local_sha = git(base, 'rev-parse', 'HEAD')

        ff = self.run_guard(base, f'refs/heads/{lane} {local_sha} refs/heads/{lane} {remote_sha}')
        self.assertEqual(ff.returncode, 0, ff.stderr)

        g('checkout', '-q', lane)
        parent = git(base, 'rev-parse', 'HEAD~1')
        g('checkout', '-q', parent)
        g('checkout', '-q', '-b', 'feat/diverged-20261212')
        g('commit', '--allow-empty', '-qm', 'diverged')
        diverged_sha = git(base, 'rev-parse', 'HEAD')
        g('checkout', '-q', lane)
        bad = self.run_guard(base, f'refs/heads/{lane} {local_sha} refs/heads/{lane} {diverged_sha}')
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('non-fast-forward', bad.stderr)

        deleted = self.run_guard(base, f'refs/heads/{lane} {ZERO} refs/heads/{lane} {local_sha}')
        self.assertNotEqual(deleted.returncode, 0)
        self.assertIn('refusing delete', deleted.stderr)

        main_push = self.run_guard(base, f'refs/heads/main {local_sha} refs/heads/main {remote_sha}')
        self.assertNotEqual(main_push.returncode, 0)

        off_lane = self.run_guard(base, f'refs/heads/wild {local_sha} refs/heads/wild {ZERO}')
        self.assertNotEqual(off_lane.returncode, 0)
        self.assertIn('non-lane', off_lane.stderr)
        self.assertFalse((ROOT / 'reuse-evidence').exists())

    def test_prepare_reviewer_evidence_uses_temp_worktree_not_repo_root(self):
        with tempfile.TemporaryDirectory() as wt:
            worktree = repo(Path(wt) / 'worktree')
            (worktree / 'WORKFLOW-report.md').write_text('full implementer narrative\n')
            packet = {'worktree': str(worktree), 'unit': 'u1', 'head': 'a' * 40,
                      'tests': {'status': 'passed', 'command': 'true', 'tail': ''}}
            prepared = ur.prepare_reviewer_evidence(packet, {})
            self.assertEqual(prepared['tests']['tail'], '')
            staged = worktree / '.llm-router-review-evidence'
            self.assertTrue(staged.is_dir())
            self.assertIn(f'{ur.REVIEW_EVIDENCE_DIR}/WORKFLOW-report.md', prepared['staged_evidence'])
            self.assertIn('full implementer narrative', prepared['implementer_report'])
        self.assertFalse((ROOT / '.llm-router-review-evidence').exists())

    def test_prepare_reviewer_evidence_blocks_failed_tests_and_missing_report(self):
        with tempfile.TemporaryDirectory() as wt:
            worktree = repo(Path(wt) / 'worktree')
            packet = {'worktree': str(worktree), 'unit': 'u1', 'head': 'a' * 40,
                      'tests': {'status': 'failed', 'command': 'false', 'tail': 'boom'}}
            with self.assertRaisesRegex(jd.Refused, 'missing passing test evidence'):
                ur.prepare_reviewer_evidence(packet, {})
            packet['tests'] = {'status': 'passed', 'command': 'true', 'tail': ''}
            allowed = ur.prepare_reviewer_evidence(packet, {})
            self.assertIn('no captured output', allowed['implementer_report'])
            packet.pop('implementer_report')
            packet['tests']['tail'] = 'tests ran, but the implementer report is missing'
            reviewer = mock.Mock()
            with self.assertRaisesRegex(jd.Refused, 'missing implementer report'):
                ur.dispatch_review(packet, '', {}, reviewer=reviewer)
            reviewer.assert_not_called()
            packet['tests']['tail'] = ''
            packet['tests']['log'] = str(worktree / 'missing-test-output.log')
            with self.assertRaisesRegex(jd.Refused, 'missing prior evidence or report'):
                ur.dispatch_review(packet, '', {}, reviewer=reviewer)
            reviewer.assert_not_called()
            packet['tests'].pop('log')
            packet['prior_evidence_paths'] = ['missing-evidence.txt']
            with self.assertRaisesRegex(jd.Refused, 'missing prior evidence'):
                ur.prepare_reviewer_evidence(packet, {})

    def test_previous_evidence_discovery_excludes_other_repos_issues_branches_and_heads(self):
        jobs = self.base / 'jobs'
        jobs.mkdir()
        head = checked_git(self.repo, 'rev-parse', 'HEAD')
        current = {'job_id': 'current', 'repo': str(self.repo), 'branch': 'router/593',
                   'issue_number': 593, 'base_sha': head}
        previous = dict(current, job_id='previous', commit=head)
        for name, updates in [('related', {}), ('other-repo', {'repo': str(self.base / 'other')}),
                              ('other-issue', {'issue_number': 999}),
                              ('other-branch', {'branch': 'router/999'}),
                              ('unknown-head', {'commit': 'a' * 40})]:
            (jobs / f'{name}.json').write_text(json.dumps(dict(previous, **updates)))
        self.assertEqual(jd._previous_job_evidence(current, self.policy), [str(jobs / 'related.json')])

    def test_unit_review_discovers_revision_files_and_keeps_duplicate_names_distinct(self):
        evidence = self.repo / 'revision-evidence'
        for directory, text in [('claude', 'earlier Claude finding'), ('codex', 'earlier Codex finding')]:
            path = evidence / directory / 'review.md'
            path.parent.mkdir(parents=True)
            path.write_text(text)
        (self.repo / 'WORKFLOW-revision-report.md').write_text('earlier revision report')
        packet = {'worktree': str(self.repo), 'unit': 'u1', 'head': 'a' * 40,
                  'tests': {'status': 'passed', 'command': 'true', 'tail': ''}}
        prepared = ur.prepare_reviewer_evidence(packet, {})
        copied = [self.repo / p for p in prepared['staged_evidence'] if '/prior/' in p]
        self.assertEqual(len(copied), 3)
        self.assertEqual({p.read_text() for p in copied},
                         {'earlier Claude finding', 'earlier Codex finding', 'earlier revision report'})

    def test_job_review_packet_and_dispatch_review_stage_full_evidence(self):
        git(self.repo, 'checkout', '-q', '-b', 'review-evidence')
        (self.repo / 'x.py').write_text('1\n')
        git(self.repo, 'add', 'x.py')
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                        'commit', '-qm', 'add x'], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD')
        base = git(self.repo, 'rev-parse', 'HEAD~1')
        (self.repo / 'WORKFLOW-report.md').write_text('job report body\n')
        summary = {'job_id': 'job-ev', 'base_sha': base, 'commit': head, 'task': 'task.md',
                   'allowed_paths': ['x.py'], 'workers': ['codex'], 'tests_status': 'passed',
                   'tests': [{'status': 'passed', 'command': 'true', 'tail': ''}],
                   'evidence': {'commands': ['true'], 'exit_codes': [0], 'output_tail': ['ok\n']}}
        packet = jd._job_review_packet(summary, self.repo, ['x.py'])
        self.assertIn('ok', packet.get('implementer_report', ''))

        def fake_reviewer(name, pkt, prompt, policy):
            self.assertIn('job report body', prompt)
            self.assertTrue((self.repo / '.llm-router-review-evidence').is_dir())
            return {'status': 'done', 'text': json.dumps({'schema_version': 1, 'verdict': 'approve',
                                                           'notes': 'looks good'})}

        report = ur.dispatch_review(packet, '', self.policy, reviewer=fake_reviewer)
        self.assertEqual(report['status'], 'recorded')

    def test_pr_gate_refuses_duplicate_issue_pr(self):
        policy = {'run_job': {'branch_prefix': 'router/'}, 'pr_gate': {}}
        job = {'repo': str(self.repo), 'branch': 'router/new', 'issue_number': 587}
        prs = [{'number': 41, 'state': 'open', 'head': 'router/old', 'body': 'Related: #587'}]
        with mock.patch.object(pg, 'list_open_prs', return_value=prs):
            msg = pg._refuse_duplicate_issue_pr(policy, job, {})
        self.assertIn('PR #41', msg)


if __name__ == '__main__':
    unittest.main()
