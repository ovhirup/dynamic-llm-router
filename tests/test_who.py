"""#601: `llm-router who` compact live worker status (read-only)."""
import io
import json
from datetime import timedelta
import unittest
from unittest import mock

from helpers import TERM, load_policy
from llm_router import cli, quota_service as qs, who
from test_live_feed_v2 import FeedFixture, NOW, SECRET, SHA
from test_quota_service import FakeIO, evidence as quota_evidence


class WhoTests(FeedFixture):
    def report(self, **kwargs):
        return who.build_who_report(policy=self.policy, now=NOW, **kwargs)

    def test_empty_feed(self):
        report = self.report()
        self.assertEqual(report['jobs'], [])
        buffer = io.StringIO()
        self.assertEqual(who.run(policy=self.policy, now=NOW.isoformat(timespec='seconds'), stream=buffer), 0)
        self.assertIn('No active or recent jobs', buffer.getvalue())

    def test_active_job_building_with_recent_event_not_silent(self):
        self.running('demo-20261112-175000', '20261112-175000')
        self.events('20261112-175000', 1, 'codex', [('edit', 'src/app.py')],
                    start=0)  # last event at 17:51:00, NOW 18:00 -> 9m but threshold default 300 -> silent
        # Use fresher event timestamp
        path = self.out / '20261112-175000-a1-codex.events.jsonl'
        path.write_text('')
        with path.open('a') as handle:
            handle.write(json.dumps({'ts': '2026-11-12T17:59:30.000+00:00', 'worker': 'codex',
                                     'stream': 'stdout', 'kind': 'edit', 'text': 'src/app.py'}) + '\n')
        row = self.report()['jobs'][0]
        self.assertTrue(row['active'])
        self.assertEqual(row['phase'], 'building')
        self.assertFalse(row['silent'])
        self.assertEqual(row['last_action'], {'kind': 'edit', 'source': 'event'})
        self.assertLess(row['seconds_since_activity'], 60)

    def test_active_job_flags_silent_from_stale_event_evidence(self):
        self.running('demo-20261112-175100', '20261112-175100')
        self.events('20261112-175100', 1, 'codex', [('message', 'working')], start=0)  # 17:51:00 vs 18:00
        row = self.report(silent_seconds=300)['jobs'][0]
        self.assertTrue(row['silent'])
        self.assertEqual(row['phase'], 'silent')
        self.assertGreater(row['silence_seconds'], 300)
        self.assertEqual(row['last_action']['kind'], 'message')

    def test_active_job_without_activity_evidence_never_claims_silent(self):
        self.running('demo-20261112-175200')
        row = self.report(silent_seconds=60)['jobs'][0]
        self.assertFalse(row['silent'])
        self.assertFalse(row['activity_known'])
        self.assertIsNone(row['seconds_since_activity'])
        self.assertEqual(row['last_action']['kind'], 'building')

    def test_recent_job_waiting_on_approval_gate(self):
        self.finished('demo-20261112-174200')
        row = self.report()['jobs'][0]
        self.assertFalse(row['active'])
        self.assertEqual(row['phase'], 'waiting')
        self.assertEqual(row['last_action'], {'kind': 'waiting', 'source': 'phase'})

    def test_json_schema_is_stable_sanitized_and_has_no_secrets(self):
        self.running(f'demo-20261112-175000', '20261112-175000')
        self.events('20261112-175000', 1, 'codex', [('message', f'{TERM} {SECRET}')])
        self.finished('demo-20261112-174200')
        payload = json.loads(who.emit_who_json(self.report()))
        self.assertEqual(payload['schema_version'], who.SCHEMA_VERSION)
        self.assertEqual(payload['silent_seconds'], 300)
        self.assertIn('jobs', payload)
        self.assertNotIn(SECRET, json.dumps(payload))
        self.assertNotIn(TERM.lower(), json.dumps(payload).lower())
        for job in payload['jobs']:
            self.assertIn('worktree_id', job)
            self.assertIn('quota_known', job)
            self.assertNotIn('log_path', job)
            branch = job.get('branch') or ''
            self.assertFalse(branch.startswith('/') and len(branch) > 1)
        again = json.loads(who.emit_who_json(self.report()))
        self.assertEqual(payload, again)

    def test_quota_remaining_only_when_fresh_cache_known(self):
        self.running('demo-20261112-175000', '20261112-175000')
        self.events('20261112-175000', 1, 'codex', [('command', 'ls')], start=50)
        observation = {'evidence': quota_evidence(
            'codex', {'weekly': (40, NOW + timedelta(days=3))}, observed=NOW)}
        io = FakeIO({}, cache={'codex': observation}).io()
        row = self.report(io=io)['jobs'][0]
        self.assertTrue(row['quota_known'])
        self.assertEqual(row['quota_remaining_percent'], 60.0)

    def test_cli_json_exit_and_bad_silent_seconds(self):
        policy = load_policy()
        with mock.patch.object(who, 'build_who_report', return_value={'schema_version': 1,
                                                                      'updated_at': 't',
                                                                      'silent_seconds': 1,
                                                                      'jobs': []}):
            self.assertEqual(cli.main(['who', '--json'], policy=policy), 0)
        self.assertEqual(cli.main(['who', '--silent-seconds', '0'], policy=policy), 2)


if __name__ == '__main__':
    unittest.main()