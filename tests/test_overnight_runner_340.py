"""#340 headless overnight runner. Fakes only: no network, no gh, no real CLIs."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from llm_router import cli, job_dispatch, overnight_runner

REPO = 'example-owner/example-repo'
REPO_PATH = '/nonexistent/example-repo'


def board_item(number, status='Ready', priority='P2', labels=(), title=None, body='Do the thing.',
               repo=REPO, kind='Issue', state='OPEN'):
    return {'status': status, 'priority': priority, 'labels': list(labels),
            'title': title or f'Item {number}',
            'content': {'number': number, 'title': title or f'Item {number}', 'body': body,
                        'repository': repo, 'type': kind, 'state': state}}


def preflight_json(**workers):
    return json.dumps({'ok': all(workers.values()),
                       'workers': {name: {'ok': ok, 'reason': 'ok' if ok else 'sign_in_failed',
                                          'message': 'synthetic'}
                                   for name, ok in workers.items()}})


class FakeRunner:
    """Records every command; answers preflight and the board read with canned output."""

    def __init__(self, preflight='', board=None, board_code=0):
        self.calls = []
        self.preflight = preflight
        self.board = board
        self.board_code = board_code

    def __call__(self, argv, timeout=None):
        self.calls.append(list(argv))
        if argv[1:2] == ['preflight']:
            return {'returncode': 0, 'stdout': self.preflight, 'stderr': ''}
        if argv[:3] == ['gh', 'project', 'item-list']:
            return {'returncode': self.board_code, 'stdout': json.dumps({'items': self.board or []}),
                    'stderr': ''}
        raise AssertionError(f'unexpected command {argv}')


class FakeStarter:
    def __init__(self):
        self.started = []

    def __call__(self, argv):
        self.started.append(list(argv))
        return {'pid': 1000 + len(self.started), 'argv': list(argv)}


class SelectionTests(unittest.TestCase):
    def test_ready_items_are_ordered_p1_bugs_first(self):
        items = [
            board_item(10, priority='P2', labels=['bug']),
            board_item(11, priority='P1'),
            board_item(12, priority='P1', labels=['bug']),
            board_item(13, priority='P3'),
            board_item(9, priority='P1', labels=['Bug']),
            board_item(14, priority=''),
        ]
        selected, _ = overnight_runner.select_items(items)
        self.assertEqual([i['number'] for i in selected], [9, 12, 11, 10, 13, 14])

    def test_priority_can_come_from_a_label(self):
        selected, _ = overnight_runner.select_items([
            board_item(20, priority=''),
            board_item(21, priority='', labels=['bug', 'P1']),
        ])
        self.assertEqual([i['number'] for i in selected], [21, 20])

    def test_in_progress_items_are_not_selected(self):
        items = [board_item(30, status='In progress', priority='P1', labels=['bug']),
                 board_item(31, status='Ready')]
        selected, skipped = overnight_runner.select_items(items)
        self.assertEqual([i['number'] for i in selected], [31])
        self.assertIn({'repo': REPO, 'number': 30, 'title': 'Item 30', 'reason': 'in_progress'}, skipped)

    def test_issue_in_progress_elsewhere_on_board_is_not_started(self):
        items = [board_item(40, status='Ready', priority='P1', labels=['bug']),
                 board_item(40, status='In progress')]
        selected, skipped = overnight_runner.select_items(items)
        self.assertEqual(selected, [])
        self.assertTrue(all(row['reason'] == 'in_progress' for row in skipped))

    def test_only_ready_well_scoped_open_issues_are_selected(self):
        items = [
            board_item(50, status='Todo'),
            board_item(51, status='Done'),
            board_item(52, labels=['epic']),
            board_item(53, labels=['needs-design']),
            board_item(54, body=''),
            board_item(55, kind='PullRequest'),
            board_item(56, kind='DraftIssue'),
            board_item(57, state='CLOSED'),
            board_item(58),
        ]
        selected, skipped = overnight_runner.select_items(items)
        self.assertEqual([i['number'] for i in selected], [58])
        reasons = {row['number']: row['reason'] for row in skipped}
        self.assertEqual(reasons[52], 'not_well_scoped_label')
        self.assertEqual(reasons[53], 'not_well_scoped_label')
        self.assertEqual(reasons[54], 'missing_title_or_body')
        self.assertEqual(reasons[55], 'not_an_issue')
        self.assertEqual(reasons[56], 'not_an_issue')
        self.assertEqual(reasons[57], 'closed')
        self.assertNotIn(50, reasons)
        self.assertNotIn(51, reasons)

    def test_board_read_is_read_only_gh_item_list_of_project_2(self):
        runner = FakeRunner(board=[board_item(1)])
        items = overnight_runner.default_read_board(runner)
        self.assertEqual(len(items), 1)
        self.assertEqual(runner.calls[0][:4], ['gh', 'project', 'item-list', '2'])
        self.assertNotIn('item-edit', runner.calls[0])

    def test_board_read_failure_raises(self):
        with self.assertRaises(RuntimeError):
            overnight_runner.default_read_board(FakeRunner(board_code=1))


class JobCommandTests(unittest.TestCase):
    def test_job_argv_is_run_job_with_repo_and_task_file_and_no_worker(self):
        argv = overnight_runner.job_argv(REPO_PATH, '/nonexistent/task.md')
        self.assertEqual(argv, ['llm-router', 'run-job', '--repo', REPO_PATH, '--task-file', '/nonexistent/task.md'])
        self.assertNotIn('--worker', argv)

    def test_wave_starts_each_job_through_run_job_without_worker(self):
        runner = FakeRunner(preflight=preflight_json(claude=True, codex=True, cursor=True),
                            board=[board_item(61, priority='P1', labels=['bug']), board_item(62)])
        starter = FakeStarter()
        with tempfile.TemporaryDirectory() as tmp:
            plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, tasks_dir=tmp, run=runner,
                                             start=starter, dry_run=False, limit=3)
            self.assertTrue(plan['ok'])
            self.assertEqual(len(starter.started), 2)
            for argv in starter.started:
                self.assertEqual(argv[:4], ['llm-router', 'run-job', '--repo', REPO_PATH])
                self.assertEqual(argv[4], '--task-file')
                self.assertEqual(len(argv), 6)
                self.assertNotIn('--worker', argv)
                self.assertTrue(Path(argv[5]).is_file())
            first = Path(starter.started[0][5]).read_text(encoding='utf-8')
            self.assertIn('Related: #61', first)
            self.assertNotIn('Closes #', first)
        flat = [arg for call in runner.calls + starter.started for arg in call]
        for forbidden in ('push', 'merge', 'approve', '--worker'):
            self.assertNotIn(forbidden, flat)

    def test_task_file_uses_the_template_and_a_later_wave_can_reuse_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            for wording in ('First text.', 'Second text.'):
                body = f'{wording}\n\n## Allowed paths\n- src/a.py'
                runner = FakeRunner(preflight=preflight_json(claude=True), board=[board_item(65, body=body)])
                starter = FakeStarter()
                overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, tasks_dir=tmp, run=runner,
                                          start=starter, dry_run=False)
                self.assertEqual(len(starter.started), 1)
                text = Path(starter.started[0][5]).read_text(encoding='utf-8')
                self.assertTrue(text.startswith('# Item 65 (Related: #65)\n'), text)
                self.assertIn(body, text)
                verified = text.split('## Definition of verified', 1)[1].split('## Expected outcome', 1)
                self.assertEqual(len(verified), 2)
                self.assertIn('Every done-check in issue #65 is met', verified[0])
                self.assertEqual(job_dispatch.parse_allowed_paths(text), ['src/a.py'])

    def test_dry_run_starts_nothing_and_writes_nothing(self):
        runner = FakeRunner(preflight=preflight_json(claude=True), board=[board_item(63)])
        starter = FakeStarter()
        with tempfile.TemporaryDirectory() as tmp:
            plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, tasks_dir=tmp, run=runner,
                                             start=starter, dry_run=True)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        self.assertEqual(starter.started, [])
        self.assertEqual([j['number'] for j in plan['jobs']], [63])
        self.assertNotIn('--worker', plan['jobs'][0]['argv'])

    def test_unmapped_repo_is_skipped(self):
        runner = FakeRunner(preflight=preflight_json(claude=True),
                            board=[board_item(64, repo='example-owner/other')])
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner, start=FakeStarter())
        self.assertEqual(plan['jobs'], [])
        self.assertEqual(plan['skipped'][0]['reason'], 'repo_not_mapped')


class PreflightTests(unittest.TestCase):
    def test_preflight_runs_before_the_board_read(self):
        runner = FakeRunner(preflight=preflight_json(claude=True), board=[board_item(70)])
        overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner, start=FakeStarter())
        self.assertEqual(runner.calls[0], ['llm-router', 'preflight', '--json'])
        self.assertEqual(runner.calls[1][:3], ['gh', 'project', 'item-list'])

    def test_failed_sign_in_skips_that_worker_and_its_slot(self):
        runner = FakeRunner(preflight=preflight_json(claude=True, codex=False, cursor=False),
                            board=[board_item(71, priority='P1', labels=['bug']), board_item(72), board_item(73)])
        starter = FakeStarter()
        with tempfile.TemporaryDirectory() as tmp:
            plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, tasks_dir=tmp, run=runner,
                                             start=starter, dry_run=False, limit=3)
        self.assertEqual(plan['preflight']['usable'], ['claude'])
        self.assertEqual(plan['preflight']['skipped'], {'codex': 'sign_in_failed', 'cursor': 'sign_in_failed'})
        self.assertEqual([j['number'] for j in plan['jobs']], [71])
        self.assertEqual(len(starter.started), 1)
        self.assertEqual({row['number']: row['reason'] for row in plan['skipped']}, {72: 'wave_full', 73: 'wave_full'})

    def test_no_signed_in_worker_starts_nothing_and_skips_board(self):
        runner = FakeRunner(preflight=preflight_json(claude=False, codex=False), board=[board_item(74)])
        starter = FakeStarter()
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner, start=starter, dry_run=False,
                                         tasks_dir='/nonexistent/never-used')
        self.assertFalse(plan['ok'])
        self.assertEqual(plan['stopped'], 'no_signed_in_worker')
        self.assertEqual(starter.started, [])
        self.assertEqual(len(runner.calls), 1)

    def test_unreadable_preflight_fails_closed(self):
        runner = FakeRunner(preflight='not json', board=[board_item(75)])
        starter = FakeStarter()
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner, start=starter, dry_run=False,
                                         tasks_dir='/nonexistent/never-used')
        self.assertFalse(plan['ok'])
        self.assertEqual(starter.started, [])


class CliTests(unittest.TestCase):
    def _main(self, argv, runner):
        out = io.StringIO()
        with patch.object(overnight_runner, 'default_run', runner), \
                patch.object(overnight_runner, 'default_start', side_effect=AssertionError('no start')), \
                contextlib.redirect_stdout(out):
            code = cli.main(argv, policy={})
        return code, out.getvalue()

    def test_overnight_dry_run_prints_plan(self):
        runner = FakeRunner(preflight=preflight_json(claude=True), board=[board_item(80, priority='P1', labels=['bug'])])
        code, out = self._main(['overnight', '--dry-run', '--repo-map', REPO, REPO_PATH], runner)
        self.assertEqual(code, 0)
        plan = json.loads(out)
        self.assertTrue(plan['dry_run'])
        self.assertEqual(plan['jobs'][0]['argv'][:4], ['llm-router', 'run-job', '--repo', REPO_PATH])
        self.assertNotIn('--worker', plan['jobs'][0]['argv'])
        self.assertEqual(plan['started'], [])

    def test_overnight_without_a_flag_is_a_dry_run(self):
        runner = FakeRunner(preflight=preflight_json(claude=True), board=[board_item(81)])
        code, out = self._main(['overnight', '--repo-map', REPO, REPO_PATH], runner)
        self.assertEqual(code, 0)
        plan = json.loads(out)
        self.assertTrue(plan['dry_run'])
        self.assertEqual([j['number'] for j in plan['jobs']], [81])
        self.assertEqual(plan['started'], [])

    def test_overnight_live_with_dry_run_is_refused(self):
        runner = FakeRunner()
        code, out = self._main(['overnight', '--live', '--dry-run'], runner)
        self.assertEqual(code, 2)
        self.assertIn('refused', json.loads(out))
        self.assertEqual(runner.calls, [])


if __name__ == '__main__':
    unittest.main()
