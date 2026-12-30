"""#469 overnight preflight sign-out notice. Fakes only."""
import json
import re
import tempfile
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import overnight_runner, run_log, security
from test_overnight_runner_340 import FakeRunner, board_item
from test_run_log_341 import FakeGitHub, entry

LOG_REPO = 'example/project'
REPO = 'example-owner/example-repo'
REPO_PATH = '/nonexistent/example-repo'
CLAUDE_MSG = "Claude's sign-in ends in 20 hours. Renew it with /login."
FORBIDDEN_IN_PLAN = re.compile(
    r'(sk-[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|'
    r'/(?:Users|home)/[^/\s]+/\.(?:config|codex|env)|'
    r'\bTOKEN\s*=\s*\S+|\bAPI_KEY\s*=\s*\S+)',
    re.IGNORECASE,
)


def preflight_workers(**rows):
    workers = {}
    for name, spec in rows.items():
        if spec is True:
            workers[name] = {'ok': True, 'reason': 'ok', 'message': 'signed in'}
        elif spec is False:
            workers[name] = {'ok': False, 'reason': 'sign_in_failed', 'message': 'synthetic'}
        else:
            workers[name] = dict(spec)
            workers[name].setdefault('ok', False)
    return json.dumps({'ok': all(w.get('ok') for w in workers.values()), 'workers': workers})


class PreflightNotice469Tests(unittest.TestCase):
    def test_skipped_worker_carries_message_and_sign_out_notice(self):
        runner = FakeRunner(
            preflight=preflight_workers(
                claude={'ok': False, 'reason': 'sign_in_ending', 'message': CLAUDE_MSG},
                codex=True,
            ),
            board=[board_item(469)],
        )
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner,
                                         start=lambda argv: {'pid': 1, 'argv': argv})
        row = plan['preflight']['skipped']['claude']
        self.assertIs(type(row), str)
        self.assertEqual(row, 'sign_in_ending')
        self.assertEqual(plan['preflight']['messages']['claude'], CLAUDE_MSG)
        self.assertNotIn('codex', plan['preflight']['messages'])
        notice = plan['sign_out_notice']
        self.assertIn('claude', notice)
        self.assertIn('sign_in_ending', notice)
        self.assertIn(CLAUDE_MSG, notice)
        self.assertNotRegex(json.dumps(plan), FORBIDDEN_IN_PLAN)

    def test_message_survives_json_and_redaction(self):
        runner = FakeRunner(
            preflight=preflight_workers(
                claude={'ok': False, 'reason': 'sign_in_ending', 'message': CLAUDE_MSG},
                codex=True,
            ),
            board=[board_item(469)],
        )
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner,
                                         start=lambda argv: {'pid': 1, 'argv': argv})
        redacted = security.redact_obj(plan)
        for text in (json.dumps(plan), json.dumps(redacted)):
            shown = json.loads(text)
            self.assertEqual(shown['preflight']['skipped']['claude'], 'sign_in_ending')
            self.assertEqual(shown['preflight']['messages']['claude'], CLAUDE_MSG)
            self.assertIn(CLAUDE_MSG, shown['sign_out_notice'])
            self.assertIn('sign_in_ending', shown['sign_out_notice'])
            self.assertNotRegex(text, FORBIDDEN_IN_PLAN)
        self.assertIn(CLAUDE_MSG, overnight_runner.wave_run_log_text(redacted)['comment'])

    def test_secret_like_message_is_redacted_in_printed_plan(self):
        leaky = 'Renew it with /login. ' + 'sk-' + 'A' * 24
        runner = FakeRunner(
            preflight=preflight_workers(
                claude={'ok': False, 'reason': 'sign_in_ending', 'message': leaky},
                codex=True,
            ),
            board=[board_item(469)],
        )
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner,
                                         start=lambda argv: {'pid': 1, 'argv': argv})
        printed = json.dumps(security.redact_obj(plan))
        self.assertIn('Renew it with /login.', printed)
        self.assertNotRegex(printed, FORBIDDEN_IN_PLAN)

    def test_wave_run_log_text_contains_notice(self):
        runner = FakeRunner(
            preflight=preflight_workers(
                claude={'ok': False, 'reason': 'sign_in_ending', 'message': CLAUDE_MSG},
                codex=True,
            ),
            board=[board_item(469)],
        )
        plan = overnight_runner.run_wave(
            repo_paths={REPO: REPO_PATH}, run=runner, run_log_title='Overnight 2026-12-14',
            start=lambda argv: {'pid': 1, 'argv': argv},
        )
        wave = overnight_runner.wave_run_log_text(plan)
        self.assertIn(plan['sign_out_notice'], wave['comment'])
        github = FakeGitHub()
        run_log.write_run_log(
            LOG_REPO, wave['title'],
            entry(worker='preflight', job_id='wave-notice', issues=(469,),
                  outcome='blocked', reason=wave['comment'], test_result='not run'),
            github,
        )
        posted = github.issues[0]['body']
        self.assertIn('claude', posted)
        self.assertIn('sign_in_ending', posted)
        self.assertIn(CLAUDE_MSG, wave['comment'])
        # run_log redacts path-like text (`/login`) on its own; the human sentence survives.
        self.assertIn("Claude's sign-in ends in 20 hours.", posted)

    def test_unreadable_preflight_stops_as_preflight_unreadable(self):
        runner = FakeRunner(preflight='not json', board=[board_item(470)])
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner,
                                         start=lambda argv: {'pid': 1, 'argv': argv},
                                         tasks_dir='/nonexistent/unused', dry_run=False)
        self.assertFalse(plan['ok'])
        self.assertEqual(plan['stopped'], 'preflight_unreadable')
        self.assertEqual(plan['preflight']['error'], 'preflight output unreadable')

    def test_all_workers_failing_still_stops_with_notice_per_worker(self):
        runner = FakeRunner(
            preflight=preflight_workers(
                claude={'ok': False, 'reason': 'sign_in_ending', 'message': CLAUDE_MSG},
                codex={'ok': False, 'reason': 'sign_in_failed', 'message': 'Codex sign-in failed.'},
            ),
            board=[board_item(471)],
        )
        plan = overnight_runner.run_wave(repo_paths={REPO: REPO_PATH}, run=runner,
                                         start=lambda argv: {'pid': 1, 'argv': argv},
                                         tasks_dir='/nonexistent/unused', dry_run=False)
        self.assertFalse(plan['ok'])
        self.assertEqual(plan['stopped'], 'no_signed_in_worker')
        notice = plan['sign_out_notice']
        self.assertIn('claude', notice)
        self.assertIn('sign_in_ending', notice)
        self.assertIn('codex', notice)
        self.assertIn('sign_in_failed', notice)
        self.assertIn(CLAUDE_MSG, notice)
        self.assertIn('Codex sign-in failed.', notice)
        self.assertEqual(plan['preflight']['messages'],
                         {'claude': CLAUDE_MSG, 'codex': 'Codex sign-in failed.'})
        self.assertEqual(len(runner.calls), 1)

    def test_live_wave_publishes_preflight_notice_before_jobs_when_github_set(self):
        runner = FakeRunner(
            preflight=preflight_workers(
                claude={'ok': False, 'reason': 'sign_in_ending', 'message': CLAUDE_MSG},
                codex=True,
            ),
            board=[board_item(472, repo=LOG_REPO)],
        )
        github = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            plan = overnight_runner.run_wave(
                repo_paths={LOG_REPO: REPO_PATH}, tasks_dir=tmp, run=runner,
                start=lambda argv: {'pid': 99, 'argv': argv}, dry_run=False, github=github,
                run_log_title='Overnight 2026-12-14',
            )
        self.assertTrue(plan['ok'])
        self.assertTrue(github.issues or github.comments)
        bodies = [github.issues[0]['body']] + [c['body'] for c in github.comments]
        self.assertTrue(any('sign_in_ending' in body and 'claude' in body for body in bodies))


if __name__ == '__main__':
    unittest.main()