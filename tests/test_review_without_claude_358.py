"""Offline reviewer diagnostics and optional chat fallback coverage (Related: #358)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import helpers
import test_setup_wizard as wizard_helpers
from llm_router import cli, config, job_dispatch, roles, setup_wizard


class ReviewWithoutClaudeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {
            'LLM_ROUTER_STATE_DIR': str(self.base / 'state'),
            'LLM_ROUTER_CONFIG_DIR': str(self.base / 'settings'),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.policy = helpers.load_policy(
            worker_order=['codex'],
            binaries={'claude': str(self.base / 'missing-claude')})

    def review_warnings(self):
        return [warning for warning in cli.doctor(self.policy)['warnings']
                if 'review' in warning.lower()]

    def test_missing_claude_warns_that_review_will_stay_pending(self):
        warnings = self.review_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn('pending', warnings[0])
        self.assertIn('human', warnings[0].lower())
        self.assertIn('README', warnings[0])

    def test_banned_or_setup_disabled_claude_cannot_review(self):
        self.policy['binaries']['claude'] = sys.executable
        self.policy['unmetered_workers'] = ['claude']
        self.policy['never'] = ['claude']
        self.assertEqual(len(self.review_warnings()), 1)
        result = setup_wizard.run_setup(
            dry_run=True, input_fn=wizard_helpers.answers({'codex': {'worker': True}}, consent=False),
            output_fn=lambda message: None, which=wizard_helpers.fake_which(('codex',)))
        self.policy = config.deep_merge(self.policy, result['config'])
        self.policy['never'] = []
        self.assertEqual(len(self.review_warnings()), 1)

    def test_installed_claude_without_usable_meter_warns(self):
        self.policy['binaries']['claude'] = sys.executable
        self.assertEqual(len(self.review_warnings()), 1)
        self.policy['quota']['claude']['enabled'] = True
        self.assertEqual(len(self.review_warnings()), 1)

    def test_usable_unmetered_claude_needs_no_review_warning(self):
        self.policy['binaries']['claude'] = sys.executable
        self.policy['unmetered_workers'] = ['claude']
        self.assertEqual(self.review_warnings(), [])
        self.policy['ineligible']['claude'] = 'operator_disabled'
        self.assertEqual(len(self.review_warnings()), 1)

    def test_no_review_required_worker_needs_no_warning(self):
        for workers in ([], ['grok-build'], ['claude']):
            with self.subTest(workers=workers):
                self.policy['worker_order'] = workers
                self.assertEqual(self.review_warnings(), [])

    def test_local_workers_also_need_review(self):
        self.policy['worker_order'] = ['aider-ollama']
        self.policy['run_task']['commands']['aider-ollama'] = [sys.executable]
        self.assertEqual(len(self.review_warnings()), 1)

    def test_wizard_excludes_optional_chat_worker_from_every_role(self):
        result = setup_wizard.run_setup(
            dry_run=True, input_fn=wizard_helpers.answers({'codex': {'worker': True}}, consent=False),
            output_fn=lambda message: None, which=wizard_helpers.fake_which(('codex',)))
        policy = config.deep_merge(config.defaults(), result['config'])
        for role in ('planner', 'coder', 'searcher', 'judge', 'advisor'):
            with self.subTest(role=role):
                self.assertEqual(roles.role_order(policy, role), ['codex'])

    def test_pending_packet_accepts_human_or_other_worker_identity(self):
        jobs = self.base / 'jobs'
        jobs.mkdir()
        self.policy['run_job'].update(jobs_dir=str(jobs), lock_dir=str(self.base / 'locks'))
        for reviewer in ('human', 'codex'):
            with self.subTest(reviewer=reviewer):
                pending = job_dispatch._job_review_record(
                    {'status': 'no_reviewer', 'reason': 'no reviewer was available'},
                    self.base / 'packet.md')
                self.assertEqual(pending['status'], 'pending')
                self.assertNotIn('verdict', pending)
                job = {'job_id': 'example', 'repo': str(self.base), 'commit': 'a' * 40,
                       'ok': True, 'status': 'committed', 'review_required': True, 'review': pending}
                (jobs / 'example.json').write_text(json.dumps(job))
                result = job_dispatch.record_review('example', 'approve', reviewer=reviewer,
                                                    policy=self.policy)
                self.assertEqual(result['review']['status'], 'recorded')
                self.assertEqual(result['review']['reviewer'], reviewer)
                self.assertEqual(result['review']['head'], 'a' * 40)


if __name__ == '__main__':
    unittest.main()
