"""#400: a short human merge brief for the PR body and the live jobs / approval surface."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest

import helpers
import test_live_feed_v2 as feedv2
from llm_router import job_dispatch, live_jobs_feed, pr_gate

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


class SpotCheckTests(unittest.TestCase):
    def test_first_added_nonblank_line_per_file_capped_at_three(self):
        # The blank added line 11 is skipped; the deleted file has no pointer.
        self.assertEqual(job_dispatch._spot_checks(DIFF), ['src/app.py:12', 'docs/a.md:1', 'c.py:6'])

    def test_empty_diff_has_no_pointers(self):
        self.assertEqual(job_dispatch._spot_checks(''), [])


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

    def test_no_commit_has_no_brief(self):
        self.finished('demo-20261112-174300', commit=None, ok=False, status='failed', **JOB)
        self.assertNotIn('merge_brief', self.approval('demo-20261112-174300'))


if __name__ == '__main__':
    unittest.main()
