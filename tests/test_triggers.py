"""Tests for proactive event triggers (#132): allowlists, deduplication, and `llm-router triggers status`."""
import contextlib
import importlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from helpers import load_policy
from llm_router import alerts, cli, job_dispatch, triggers


class EventTriggersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.policy = load_policy()
        self.policy['triggers'] = {
            'enabled': True,
            'mode': 'webhook',
            'allowed_authors': ['ovhirup'],
            'allowed_labels': ['dlr'],
            'state_file': str(self.base / 'triggers_seen.json'),
            'tasks_dir': str(self.base / 'tasks'),
        }
        self.policy['alerts'] = {
            'file': str(self.base / 'alerts.jsonl'),
            'summary': str(self.base / 'ALERTS.md'),
            'macos_notification': False,
        }

    def test_allowlist_blocks_untrusted_authors_labels_and_main_branch(self):
        for bad_event, expected_reason in [
            ({'kind': 'issue_labeled', 'author': 'stranger', 'labels': ['dlr'], 'issue_number': 1},
             'author_not_allowlisted:stranger'),
            ({'kind': 'issue_labeled', 'author': 'ovhirup', 'labels': ['bug'], 'issue_number': 1},
             'label_not_allowlisted'),
            ({'kind': 'ci_failed', 'author': 'ovhirup', 'branch': 'main', 'run_id': 9},
             'branch_not_dlr_managed:main'),
            ({'kind': 'pr_comment', 'author': 'ovhirup', 'branch': 'cursor/12-fix', 'body': 'looks good'},
             'comment_does_not_mention_dlr'),
            ({'kind': 'pr_comment', 'author': 'ovhirup', 'branch': 'main', 'body': '@dlr please fix'},
             'never_run_on_main'),
        ]:
            with self.subTest(bad_event=bad_event):
                res = triggers.handle_event(self.policy, bad_event)
                self.assertFalse(res['dispatched'])
                self.assertEqual(res['reason'], expected_reason)

    def test_dedup_ensures_one_event_equals_one_job_across_all_three_triggers(self):
        calls = []

        def fake_dispatch(**kwargs):
            calls.append(kwargs)
            return {'job_id': f'job-{len(calls)}', 'status': 'committed', 'ok': True}

        events = [
            {'kind': 'issue_labeled', 'author': 'ovhirup', 'labels': ['dlr'],
             'issue_number': 42, 'title': 'Add feature X', 'body': 'Do X'},
            {'kind': 'ci_failed', 'author': 'ovhirup', 'branch': 'cursor/42-feature-x',
             'run_id': 1001, 'check_name': 'pytest', 'log_tail': 'AssertionError'},
            {'kind': 'pr_comment', 'author': 'ovhirup', 'branch': 'cursor/42-feature-x',
             'pr_number': 150, 'comment_id': 555, 'body': '@dlr also update docs'},
        ]
        for ev in events:
            first = triggers.handle_event(self.policy, ev, dispatch_fn=fake_dispatch)
            self.assertTrue(first['dispatched'], first)
            self.assertTrue(Path(first['task_file']).is_file())
            # Replay the exact same event: must be deduplicated
            dup = triggers.handle_event(self.policy, ev, dispatch_fn=fake_dispatch)
            self.assertFalse(dup['dispatched'])
            self.assertEqual(dup['reason'], 'duplicate_event')
            self.assertEqual(dup['job_id'], first['job_id'])

        self.assertEqual(len(calls), 3)
        self.assertEqual(alerts.open_alerts(self.policy), [])  # least-attention: quiet on success

    def _issue_event(self, **extra):
        return {'kind': 'issue_labeled', 'author': 'ovhirup', 'labels': ['dlr'],
                'issue_number': 42, 'title': 'Add feature X', 'body': 'Do X', **extra}

    def test_every_event_kind_writes_the_task_template(self):
        branch = 'cursor/42-feature-x'
        for event, heading, body, check in [
            (self._issue_event(), '# Issue #42: Add feature X\n', 'Do X', 'requested in issue #42 passes'),
            ({'kind': 'ci_failed', 'author': 'ovhirup', 'branch': branch, 'run_id': 1, 'check_name': 'pytest',
              'log_tail': 'AssertionError'},
             f'# Fix CI failure on `{branch}`\n', '```\nAssertionError\n```',
             f'failed CI check `pytest` passes when its command is re-run on `{branch}`'),
            ({'kind': 'pr_comment', 'author': 'ovhirup', 'branch': branch, 'pr_number': 150, 'comment_id': 5,
              'body': '@dlr also update docs'},
             f'# PR #150 follow-up on `{branch}`\n', '@dlr also update docs',
             f'comment on PR #150 is in the diff on `{branch}`'),
        ]:
            with self.subTest(kind=event['kind']):
                path = Path(triggers.handle_event(self.policy, event)['task_file'])
                text = path.read_text(encoding='utf-8')
                self.assertTrue(text.startswith(heading), text)
                self.assertIn(body, text)
                verified = text.split('## Definition of verified', 1)[1].split('## Expected outcome', 1)
                self.assertEqual(len(verified), 2)
                self.assertIn(check, verified[0])
                self.assertIsNone(job_dispatch.parse_allowed_paths(text))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_blank_definition_of_verified_is_refused(self):
        with patch.dict(triggers.DEFINITION_OF_VERIFIED, issue_labeled='  '):
            with self.assertRaises(job_dispatch.Refused):
                triggers.handle_event(self.policy, self._issue_event())
        self.assertFalse((self.base / 'tasks').exists())

    def test_existing_task_file_is_refused_not_overwritten(self):
        path = self.base / 'tasks' / 'issue_labeled-evt-1.md'
        path.parent.mkdir()
        path.write_text('keep me', encoding='utf-8')
        calls = []
        with self.assertRaises(job_dispatch.Refused):
            triggers.handle_event(self.policy, self._issue_event(event_id='evt-1'),
                                  dispatch_fn=lambda **kwargs: calls.append(kwargs))
        self.assertEqual(path.read_text(encoding='utf-8'), 'keep me')
        self.assertEqual(calls, [])
        self.assertEqual(triggers.load_seen(self.policy)['seen'], {})

    def test_failed_state_write_can_be_retried_without_duplicate_dispatch(self):
        calls = []
        attempts = {'save': 0}

        def fake_dispatch(**kwargs):
            calls.append(kwargs)
            return {'job_id': 'job-save-retry', 'status': 'committed', 'ok': True}

        real_save = triggers._save_seen

        def flaky_save(policy, state):
            attempts['save'] += 1
            if attempts['save'] == 1:
                raise OSError('state write failed')
            return real_save(policy, state)

        event = self._issue_event()
        with patch.object(triggers, '_save_seen', flaky_save):
            with self.assertRaises(OSError):
                triggers.handle_event(self.policy, event, dispatch_fn=fake_dispatch)
        self.assertEqual(len(calls), 0)
        path = self.policy['triggers']['tasks_dir'] + f'/issue_labeled-{triggers.event_fingerprint(event)}.md'
        self.assertFalse(Path(path).is_file())
        self.assertEqual(triggers.load_seen(self.policy)['seen'], {})

        with patch.object(triggers, '_save_seen', flaky_save):
            retry = triggers.handle_event(self.policy, event, dispatch_fn=fake_dispatch)
        self.assertTrue(retry['dispatched'])
        self.assertEqual(retry['job_id'], 'job-save-retry')
        self.assertEqual(len(calls), 1)
        dup = triggers.handle_event(self.policy, event, dispatch_fn=fake_dispatch)
        self.assertFalse(dup['dispatched'])
        self.assertEqual(dup['reason'], 'duplicate_event')

    def test_failed_final_write_deduplicates_after_module_reload_including_none_result(self):
        for result in ({'job_id': 'job-restart', 'status': 'committed'}, None):
            with self.subTest(result=result):
                event = self._issue_event(event_id='none-result' if result is None else 'job-result')
                eid = triggers.event_fingerprint(event)
                fallback = f'trigger-{eid}'
                calls = []
                saves = []
                real_save = triggers._save_seen

                def fake_dispatch(**kwargs):
                    calls.append(kwargs)
                    reserved = triggers.load_seen(self.policy)
                    self.assertEqual(reserved['seen'][eid]['job_id'], fallback)
                    self.assertNotIn(eid, [r['event_id'] for r in reserved['dispatched']])
                    return result

                def flaky_save(policy, state):
                    saves.append(state['seen'][eid]['job_id'])
                    if len(saves) == 2:
                        raise OSError('final state write failed')
                    return real_save(policy, state)

                with patch.object(triggers, '_save_seen', flaky_save):
                    with self.assertRaisesRegex(OSError, 'final state write failed'):
                        triggers.handle_event(self.policy, event, dispatch_fn=fake_dispatch)
                self.assertEqual(saves, [fallback, (result or {}).get('job_id', fallback)])
                self.assertEqual(len(calls), 1)
                record = triggers.load_seen(self.policy)['seen'][eid]
                self.assertEqual(record['job_id'], fallback)
                self.assertTrue(Path(record['task_file']).is_file())

                # Reload discards all module globals, as a new process would.
                importlib.reload(triggers)
                retry = triggers.handle_event(self.policy, event, dispatch_fn=fake_dispatch)
                self.assertFalse(retry['dispatched'])
                self.assertEqual(retry['reason'], 'duplicate_event')
                self.assertEqual(retry['job_id'], fallback)
                self.assertNotIn('task_file', retry)
                self.assertEqual(len(calls), 1)

    def test_failed_final_write_still_alerts_for_human_attention(self):
        for status in ('handoff_to_orchestrator', 'blocked_by_leak_check'):
            with self.subTest(status=status):
                event = self._issue_event(event_id=status)
                real_save = triggers._save_seen
                attempts = {'save': 0}

                def flaky_save(policy, state):
                    attempts['save'] += 1
                    if attempts['save'] == 2:
                        raise OSError('final state write failed')
                    return real_save(policy, state)

                with patch.object(triggers, '_save_seen', flaky_save):
                    with self.assertRaisesRegex(OSError, 'final state write failed'):
                        triggers.handle_event(self.policy, event, dispatch_fn=lambda **kwargs: {
                            'job_id': f'job-{status}', 'status': status})
                importlib.reload(triggers)
                retry = triggers.handle_event(self.policy, event)
                self.assertFalse(retry['dispatched'])
                self.assertNotIn('task_file', retry)
                matching = [a for a in alerts.open_alerts(self.policy)
                            if a['key'] == f'trigger:{status}:human']
                self.assertEqual(len(matching), 1)
                self.assertIn(f'job-{status}', matching[0]['message'])
                self.assertIn(status, matching[0]['message'])

    def test_save_seen_failure_preserves_previous_state_and_cleans_temporary_file(self):
        old = {'seen': {'existing': {'job_id': 'job-existing'}}, 'dispatched': []}
        new = {'seen': {'new': {'job_id': 'job-new'}}, 'dispatched': []}
        triggers._save_seen(self.policy, old)
        path = triggers.state_path(self.policy)
        before = path.read_bytes()

        def partial_dump(value, handle, **kwargs):
            handle.write('{')
            raise OSError('partial write failed')

        for target, failure in (('json.dump', partial_dump),
                                ('os.replace', OSError('replace failed'))):
            with self.subTest(target=target):
                with patch(f'llm_router.triggers.{target}', side_effect=failure):
                    with self.assertRaises(OSError):
                        triggers._save_seen(self.policy, new)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(triggers.load_seen(self.policy), old)
                self.assertEqual(list(path.parent.iterdir()), [path])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        path.chmod(0o644)
        triggers._save_seen(self.policy, new)
        self.assertEqual(triggers.load_seen(self.policy), new)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_dispatch_can_be_retried(self):
        def failing(**kwargs):
            self.assertTrue(Path(kwargs['task_file']).is_file())
            raise RuntimeError('transient')

        event = self._issue_event()
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, 'transient'):
                triggers.handle_event(self.policy, event, dispatch_fn=failing)
            self.assertEqual(triggers.load_seen(self.policy)['seen'], {})
            self.assertEqual(triggers.load_seen(self.policy)['dispatched'], [])
            self.assertEqual(list(triggers.tasks_dir(self.policy).iterdir()), [])
        retry = triggers.handle_event(self.policy, event, dispatch_fn=lambda **kwargs: {'job_id': 'job-1'})
        self.assertTrue(retry['dispatched'])
        self.assertEqual(retry['job_id'], 'job-1')
        self.assertTrue(Path(retry['task_file']).is_file())

    def test_cli_triggers_status_outputs_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(['triggers', 'status'])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertIn('enabled', payload)
        self.assertIn('allowed_labels', payload)
        self.assertIn('seen_events', payload)


if __name__ == '__main__':
    unittest.main()
