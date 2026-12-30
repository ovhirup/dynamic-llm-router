"""#400: a short human merge brief for the PR body and the live jobs / approval surface."""
from datetime import timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import helpers
import test_handoff
import test_job_dispatch
import test_live_feed_v2 as feedv2
from llm_router import handoff, job_dispatch, live_jobs_feed, pr_gate

DIFF = '\n'.join([
    'diff --git a/src/app.py b/src/app.py',
    '--- a/src/app.py',
    '+++ b/src/app.py',
    '@@ -10,3 +10,4 @@ def run():',
    '     keep = 1',
    '-    old = 2',
    '+',
    '+    new = 3',
    '     tail = 4',
    'diff --git a/docs/a.md b/docs/a.md',
    '--- a/docs/a.md',
    '+++ b/docs/a.md',
    '@@ -0,0 +1,2 @@',
    '+first',
    '+second',
    'diff --git a/gone.txt b/gone.txt',
    '--- a/gone.txt',
    '+++ /dev/null',
    '@@ -1 +0,0 @@',
    '-bye',
    'diff --git a/c.py b/c.py',
    '--- a/c.py',
    '+++ b/c.py',
    '@@ -5,0 +6 @@',
    '+x = 1',
    'diff --git a/d.py b/d.py',
    '--- a/d.py',
    '+++ b/d.py',
    '@@ -1,0 +2 @@',
    '+y = 2',
])

JOB = {'decisions': ['Reused the existing evidence helper.', 'Kept the schema unchanged.'],
       'check_gaps': ['Tests: covers the focused module only; does not establish full-suite coverage.'],
       'deleted_paths': ['gone.txt'], 'spot_checks': ['src/app.py:11', 'docs/a.md:1', 'c.py:6', 'd.py:2']}

# The job warnings written by the #398 deletion guard, next to an unrelated warning.
FLAGGED = dict(JOB, warnings=[
    'codex meter at 91%: handoff note written',
    'unintended_deletion: large_deletion: 120 text lines removed (threshold 100 across the diff)',
    "unintended_deletion: recent_revert: 'src/app.py' reverses a hunk from 0123456789ab "
    '(latest 20 first-parent base commits)'])


class SpotCheckTests(unittest.TestCase):
    def test_first_added_nonblank_line_per_file_capped_at_three(self):
        # The blank added line 11 is skipped; the deleted file has no pointer.
        self.assertEqual(job_dispatch._spot_checks(DIFF), ['src/app.py:12', 'docs/a.md:1', 'c.py:6'])

    def test_empty_diff_has_no_pointers(self):
        self.assertEqual(job_dispatch._spot_checks(''), [])

    def test_remaining_slots_use_more_lines_of_the_same_file(self):
        one = ['diff --git a/a.py b/a.py', '--- a/a.py', '+++ b/a.py', '@@ -1,0 +2,4 @@', '+a', '+', '+b', '+c']
        two = ['diff --git a/b.py b/b.py', '--- a/b.py', '+++ b/b.py', '@@ -7 +7 @@', '-old', '+new']
        self.assertEqual(job_dispatch._spot_checks('\n'.join(one)), ['a.py:2', 'a.py:4', 'a.py:5'])
        # Every changed file still gets its first pointer before any file gets a second one.
        self.assertEqual(job_dispatch._spot_checks('\n'.join(one + two)), ['a.py:2', 'b.py:7', 'a.py:4'])

    def test_content_that_looks_like_a_header_stays_content(self):
        diff = '\n'.join(['diff --git a/a.txt b/a.txt', '--- a/a.txt', '+++ b/a.txt',
                          '@@ -1,2 +1,3 @@', '--- a/old.txt', '+++ b/fake.txt', '+++ counter', ' keep',
                          '\\ No newline at end of file'])
        self.assertEqual(job_dispatch._spot_checks(diff), ['a.txt:1', 'a.txt:2'])

    def test_quoted_control_characters_stay_on_one_line(self):
        diff = '\n'.join(['diff --git "a/x\\ny" "b/x\\ny"', '--- /dev/null', '+++ "b/x\\ny\\"\\\\z"',
                          '@@ -0,0 +1 @@', '+a'])
        self.assertEqual(job_dispatch._spot_checks(diff), ['x\\ny"\\z:1'])


class RealJobBriefTests(unittest.TestCase):
    """The brief of a job produced by run_job with a fake worker in a disposable repository."""

    def setUp(self):
        self.fixture = test_job_dispatch.JobTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def run_worker(self, name, content, decisions):
        sections = dict(test_handoff.VALID['sections'], Decisions=decisions, **{'Files touched': f'- {name}'})
        note = handoff.render(dict(test_handoff.VALID, sections=sections))
        self.fixture.worker(f'open({name!r}, "w", encoding="utf-8").write({content!r}); '
                            f'open({handoff.NOTE_FILE!r}, "w", encoding="utf-8").write({note!r})')
        result = self.fixture.job(test_cmd='true')
        self.assertTrue(result['ok'], result)
        return result

    def test_worker_decisions_come_before_the_administrative_entries(self):
        chosen = [f'choice {n}' for n in range(4)]
        result = self.run_worker('out.txt', 'hi\n', '\n'.join(chosen))
        expected = [f'codex: {line}' for line in chosen]
        admin = result['decisions'][:-len(chosen)]
        self.assertEqual(result['decisions'][-len(chosen):], expected)  # run_job appends them last
        self.assertGreaterEqual(len(admin), 5)
        # Fails if run_job gains an administrative entry that the brief would rank as a worker decision.
        self.assertTrue(all(line.startswith(job_dispatch._ADMIN_DECISIONS) for line in admin), admin)
        self.assertEqual(job_dispatch.merge_brief(result)['decisions'], expected + [f'… {len(admin)} more'])

    def test_real_git_diff_with_quoted_path_and_plus_content(self):
        name = 'café.txt'
        with mock.patch.dict(os.environ):
            for key in [k for k in os.environ if k.startswith('GIT_CONFIG')]:
                del os.environ[key]
            test_job_dispatch.git(self.fixture.repo, 'config', 'core.quotePath', 'true')
            result = self.run_worker('out.txt', 'hi\n', 'none')
            worktree = Path(result['worktree'])
            worktree.joinpath(name).write_text('++ b/fake.txt\nsecond\nthird\n', encoding='utf-8')
            test_job_dispatch.git(worktree, 'add', '-N', name)
            diff = test_job_dispatch.git(worktree, 'diff', '--no-color', '--no-ext-diff')
        self.assertIn('+++ "b/caf', diff)  # git really quoted the name
        self.assertIn('\n+++ b/fake.txt', diff)
        self.assertEqual(job_dispatch._spot_checks(diff), [f'{name}:{n}' for n in (1, 2, 3)])


class PrBodyBriefTests(unittest.TestCase):
    def test_markdown_has_decisions_gaps_deletions_and_spot_checks(self):
        text = job_dispatch.merge_brief_markdown(JOB)
        self.assertIn('### Merge brief', text)
        for item in JOB['decisions'] + JOB['check_gaps']:
            self.assertIn(f'- {item}', text)
        self.assertIn('**Deletions flagged**', text)
        self.assertIn('- gone.txt', text)
        self.assertIn('can you explain this line?', text)
        self.assertIn('- `src/app.py:11`', text)
        self.assertNotIn('d.py:2', text)  # at most 3 pointers

    def test_empty_job_still_renders_every_section(self):
        text = job_dispatch.merge_brief_markdown({})
        self.assertEqual(text.count('- none recorded'), 2)
        self.assertIn('- none', text)
        self.assertIn('- no added lines', text)

    def test_reads_deletion_guard_field_when_present(self):
        brief = job_dispatch.merge_brief({'deletion_guard': {'flagged': ['src/old.py']}, 'deleted_paths': ['x']})
        self.assertEqual(brief['deletions'], ['src/old.py'])

    def test_deletion_guard_warnings_are_flagged_before_deleted_paths(self):
        brief = job_dispatch.merge_brief(FLAGGED)
        self.assertEqual(brief['deletions'], [
            'large_deletion: 120 text lines removed (threshold 100 across the diff)',
            "recent_revert: 'src/app.py' reverses a hunk from 0123456789ab (latest 20 first-parent base commits)",
            'gone.txt'])
        text = job_dispatch.merge_brief_markdown(FLAGGED)
        for item in brief['deletions']:
            self.assertIn(f'- {item}', text)
        self.assertNotIn('meter at 91%', text)

    def test_long_lists_are_kept_short(self):
        brief = job_dispatch.merge_brief({'decisions': [f'decision {n}' for n in range(9)]})
        self.assertEqual(len(brief['decisions']), job_dispatch.MERGE_BRIEF_LINES + 1)
        self.assertEqual(brief['decisions'][-1], '… 5 more')

    def test_credential_shaped_text_is_redacted(self):
        secret = 'gh' + 'p_' + 'Z' * 36
        text = job_dispatch.merge_brief_markdown({'decisions': [f'used {secret}']})
        self.assertNotIn(secret, text)


class PrGateBodyTests(unittest.TestCase):
    def test_pr_body_includes_the_same_merge_brief_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            reviews = Path(tmp) / 'reviews' / 'demo-job'
            reviews.mkdir(parents=True)
            reviews.joinpath('diffstat.txt').write_text('1 file changed')
            policy = helpers.load_policy(timezone='UTC')
            policy['pr_gate']['reviews_dir'] = str(Path(tmp) / 'reviews')
            job = dict(JOB, job_id='demo-job', workers=['codex'], tests_status='passed', tests=[])
            body = pr_gate.pr_body(job, 'abc123', {'status': 'clean'}, policy)
            self.assertIn('### Merge brief', body)
            self.assertIn('- Reused the existing evidence helper.', body)
            self.assertIn('Merging needs a separate merge approval', body)
            self.assertLess(body.index('### Merge brief'), body.index('Merging needs a separate merge approval'))


class ApprovalSurfaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.policy = helpers.load_policy(timezone='UTC')
        self.policy['run_job'].update(jobs_dir=str(self.base / 'jobs'), worktree_root=str(self.base / 'wt'))
        self.policy['run_task']['output_dir'] = str(self.base / 'out')
        self.policy['pr_gate'].update(gate_dir=str(self.base / 'gate'),
                                      approvals_file=str(self.base / 'approvals.jsonl'))
        for name in ('jobs', 'wt', 'out', 'gate'):
            (self.base / name).mkdir()

    def finished(self, job_id, **fields):
        data = {'job_id': job_id, 'repo': '/tmp/demo', 'task': 'task.md', 'workers': ['codex'],
                'started_at': (feedv2.NOW - timedelta(minutes=10)).isoformat(),
                'finished_at': (feedv2.NOW - timedelta(minutes=5)).isoformat(),
                'ok': True, 'status': 'committed', 'branch': 'router/task', 'commit': feedv2.SHA,
                'tests_status': 'passed', 'leak_check': {'status': 'clean'}, 'review_required': False, **fields}
        (self.base / 'jobs' / f'{job_id}.json').write_text(json.dumps(data))

    def approval(self, job_id):
        feed = live_jobs_feed.build_live_jobs_feed(policy=self.policy, now=feedv2.NOW)
        jobs = [j for section in ('running', 'recent', 'history') for j in feed[section] if j['job_id'] == job_id]
        return jobs[0]['gates']['approval']

    def test_waiting_approval_shows_the_same_brief_as_the_pr_body(self):
        self.finished('demo-20261112-174200', **JOB)
        approval = self.approval('demo-20261112-174200')
        self.assertEqual(approval['state'], 'waiting')
        self.assertEqual(approval['merge_brief'], job_dispatch.merge_brief(JOB))
        self.assertEqual(approval['merge_brief']['deletions'], ['gone.txt'])
        self.assertEqual(len(approval['merge_brief']['spot_checks']), 3)

    def test_waiting_approval_shows_deletion_guard_warnings(self):
        self.finished('demo-20261112-174400', **FLAGGED)
        brief = self.approval('demo-20261112-174400')['merge_brief']
        self.assertEqual(brief, job_dispatch.merge_brief(FLAGGED))
        self.assertTrue(brief['deletions'][0].startswith('large_deletion: '))

    def test_no_commit_has_no_brief(self):
        self.finished('demo-20261112-174300', commit=None, ok=False, status='failed', **JOB)
        self.assertNotIn('merge_brief', self.approval('demo-20261112-174300'))


if __name__ == '__main__':
    unittest.main()
