"""#543: immediate handoff events for failed, blocked and no-result jobs, plus the completion hook."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # isolates config/state dirs and puts this checkout's src first
from llm_router import handoff_events as he
from llm_router import overnight_runner as onr
from llm_router import wave_runner as wr


def _read(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


class SanitizeTests(unittest.TestCase):
    def test_reason_is_redacted_and_user_paths_removed(self):
        text = 'boom in /Users/someone/dev/repo/x.py and /home/other/y.py'
        clean = he.sanitize_reason(text)
        self.assertNotIn('someone', clean)
        self.assertNotIn('other', clean)
        self.assertEqual(clean.count('[local-path]'), 2)

    def test_reason_is_single_line_and_bounded(self):
        clean = he.sanitize_reason('a\nb\t c ' + 'x' * 2000)
        self.assertNotIn('\n', clean)
        self.assertLessEqual(len(clean), he.MAX_REASON)

    def test_file_uri_windows_and_colon_prefixed_paths_are_removed(self):
        clean = he.sanitize_reason('file:///Users/someone/x error:/home/other/y C:\\Users\\someone\\x')
        self.assertNotIn('someone', clean)
        self.assertNotIn('other', clean)
        self.assertEqual(clean.count('[local-path]'), 3)
        self.assertIn('https://example.invalid/pr/7', he.sanitize_reason('https://example.invalid/pr/7'))

    def test_redact_is_used(self):
        with mock.patch.object(he.security, 'redact', return_value='masked') as redact:
            self.assertEqual(he.sanitize_reason('anything'), 'masked')
        redact.assert_called_once()


class ClassifyTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(he.classify({'status': 'failed', 'ok': False}), 'failed')
        self.assertEqual(he.classify({'status': 'blocked_tests'}), 'blocked')
        self.assertEqual(he.classify({'status': 'blocked'}), 'blocked')
        self.assertEqual(he.classify(None), 'no_result')
        self.assertEqual(he.classify({'returncode': 3}), 'no_result')
        self.assertEqual(he.classify({'finished_at': '2026-12-26T16:19:59Z'}), 'no_result')
        self.assertEqual(he.classify({'status': 'refused', 'reason': 'leak check'}), 'refused')
        self.assertEqual(he.classify({'status': 'blocked_leak_check'}), 'refused')
        self.assertIsNone(he.classify({'status': 'committed', 'ok': True}))
        self.assertIsNone(he.classify({'pid': 123, 'argv': ['x']}))
        self.assertEqual(he.classify({'status': 'exited', 'returncode': 3}), 'no_result')

    def test_safety_refusals_are_never_retried(self):
        for result in ({'status': 'refused'}, {'status': 'blocked_permission'},
                       {'status': 'blocked_leak'}, {'status': 'blocked_by_leak_check'},
                       {'status': 'failed', 'reason': 'permission denied by safety control'},
                       {'status': 'failed', 'safety_refusal': True}):
            self.assertFalse(he.retry_allowed(result), result)
        self.assertTrue(he.retry_allowed({'status': 'failed', 'ok': False}))
        self.assertFalse(he.retry_allowed({'status': 'committed', 'ok': True}))

    def test_stderr_permission_error_is_ordinary_failure(self):
        result = {'status': 'failed', 'ok': False, 'stderr': 'permission denied: cannot write file'}
        self.assertEqual(he.classify(result), 'failed')
        self.assertTrue(he.retry_allowed(result))
        self.assertFalse(he.is_safety_refusal(result))


class JobEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'events' / 'handoff.jsonl'

    def test_rc3_exit_without_result_emits_immediately(self):
        event = he.emit_job_result(self.path, {'returncode': 3, 'stderr': 'crash in /Users/someone/x'},
                                   job_id='job-521', unit_id='U521H')
        rows = _read(self.path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], event)
        self.assertEqual(rows[0]['event'], 'job_no_result')
        self.assertEqual(rows[0]['job_id'], 'job-521')
        self.assertEqual(rows[0]['unit_id'], 'U521H')
        self.assertEqual(rows[0]['exit_code'], 3)
        self.assertEqual(rows[0]['status'], 'no_result')
        self.assertNotIn('someone', rows[0]['reason'])
        self.assertTrue(rows[0]['ts'])

    def test_failed_and_blocked_events(self):
        he.emit_job_result(self.path, {'status': 'failed', 'ok': False, 'job_id': 'j1',
                                       'unit_id': 'u1', 'exit_code': 1, 'reason': 'tests failed'})
        he.emit_job_result(self.path, {'status': 'blocked_tests', 'job_id': 'j2', 'failure_reason': 'skips'})
        rows = _read(self.path)
        self.assertEqual([r['event'] for r in rows], ['job_failed', 'job_blocked'])
        self.assertEqual(rows[0]['exit_code'], 1)
        self.assertEqual(rows[0]['reason'], 'tests failed')
        self.assertEqual(rows[1]['job_id'], 'j2')
        self.assertEqual(rows[1]['reason'], 'skips')
        self.assertTrue(rows[0]['retry_allowed'])

    def test_refused_event_carries_reason_and_no_retry(self):
        he.emit_job_result(self.path, {'status': 'refused', 'reason': 'leak check found a secret'})
        row = _read(self.path)[0]
        self.assertEqual(row['event'], 'job_refused')
        self.assertFalse(row['retry_allowed'])
        self.assertIn('leak check', row['reason'])

    def test_success_and_pending_emit_nothing(self):
        self.assertIsNone(he.emit_job_result(self.path, {'status': 'committed', 'ok': True}))
        self.assertIsNone(he.emit_job_result(self.path, {'pid': 1}))
        self.assertFalse(self.path.exists())

    def test_append_only(self):
        he.emit_job_result(self.path, {'status': 'failed', 'ok': False, 'job_id': 'a'})
        he.emit_job_result(self.path, {'status': 'failed', 'ok': False, 'job_id': 'b'})
        self.assertEqual([r['job_id'] for r in _read(self.path)], ['a', 'b'])

    def test_emission_failure_never_raises(self):
        blocker = Path(self.tmp.name) / 'file'
        blocker.write_text('x')
        self.assertIsNone(he.emit_job_result(blocker / 'sub' / 'e.jsonl', {'status': 'failed', 'ok': False}))
        self.assertFalse(he.emit(blocker / 'sub' / 'e.jsonl', {'event': 'x'}))
        self.assertIsNone(he.emit_job_result(None, {'status': 'failed', 'ok': False}))

    def test_attempt_exit_details_and_reason_are_preserved(self):
        event = he.emit_job_result(self.path, {'status': 'failed', 'attempts': [
            {'returncode': 3, 'failure_reason': 'worker crashed'}]})
        self.assertEqual(event['exit_code'], 3)
        self.assertEqual(event['reason'], 'worker crashed')


class CompletionHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'handoff.jsonl'

    def test_pr_open_ci_green_merge_lines(self):
        for kind in ('pr_opened', 'ci_green', 'pr_merged'):
            self.assertIsNotNone(he.emit_completion(self.path, kind, job_id='j', unit_id='u',
                                                    pr_number=7, head_sha='abc123'))
        rows = _read(self.path)
        self.assertEqual([r['event'] for r in rows], ['pr_opened', 'ci_green', 'pr_merged'])
        self.assertTrue(all(r['pr_number'] == 7 and r['head_sha'] == 'abc123' for r in rows))

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            he.emit_completion(self.path, 'pr_closed')

    def test_completion_write_exception_is_best_effort(self):
        with mock.patch.object(he, 'emit', side_effect=OSError('disk unavailable')):
            self.assertIsNone(he.emit_completion(self.path, 'ci_green'))

    def test_tail_does_not_consume_partial_line(self):
        self.path.write_bytes(b'{"event":"ci_green"}')
        self.assertEqual(he.tail_events(self.path), ([], 0))
        with self.path.open('ab') as handle:
            handle.write(b'\n')
        self.assertEqual(he.tail_events(self.path)[0], [{'event': 'ci_green'}])

    def test_tail_reads_from_offset(self):
        he.emit_completion(self.path, 'pr_opened', job_id='a')
        events, offset = he.tail_events(self.path)
        self.assertEqual(len(events), 1)
        he.emit_completion(self.path, 'pr_merged', job_id='a')
        events, offset2 = he.tail_events(self.path, offset)
        self.assertEqual([e['event'] for e in events], ['pr_merged'])
        self.assertGreater(offset2, offset)
        self.assertEqual(he.tail_events(Path(self.tmp.name) / 'missing'), ([], 0))


class OvernightWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'handoff.jsonl'

    def test_record_job_result_emits_before_github_even_if_github_fails(self):
        class Boom:
            def __getattr__(self, name):
                raise RuntimeError('transport down')
        result = {'status': 'blocked', 'job_id': 'j9', 'reason': 'no tests',
                  'started_at': 's', 'finished_at': 'f'}
        with self.assertRaises(Exception):
            onr.record_job_result(result, repository='o/r', title='t', issues=(1,), github=Boom(),
                                  events_path=self.path)
        self.assertEqual(_read(self.path)[0]['event'], 'job_blocked')

    def test_record_job_result_emission_error_does_not_change_result(self):
        with mock.patch.object(he, 'emit', side_effect=RuntimeError('disk')):
            out = onr.record_job_result({'pid': 1}, repository='o/r', title='t', issues=(1,),
                                        github=object(), events_path=self.path)
        self.assertEqual(out, {'status': 'pending'})

    def test_run_wave_emits_for_terminal_start_result_without_github(self):
        board = [{'status': 'Ready', 'content': {'number': 5, 'title': 'T', 'body': 'B',
                                                  'repository': 'o/r', 'type': 'Issue'}}]
        preflight = {'returncode': 0, 'stdout': json.dumps({'workers': {'claude': {'ok': True}}})}
        plan = onr.run_wave(repo_paths={'o/r': self.tmp.name}, tasks_dir=Path(self.tmp.name) / 'tasks',
                            read_board=lambda: board, run=lambda argv: preflight,
                            start=lambda argv: {'returncode': 3, 'job_id': 'jx'},
                            dry_run=False, events_path=self.path)
        self.assertEqual(len(plan['started']), 1)
        row = _read(self.path)[0]
        self.assertEqual(row['event'], 'job_no_result')
        self.assertEqual(row['exit_code'], 3)
        self.assertEqual(row['unit_id'], 'o/r#5')

    def test_default_event_path_and_empty_start_result(self):
        board = [{'status': 'Ready', 'content': {'number': 5, 'title': 'T', 'body': 'B',
                                                  'repository': 'o/r', 'type': 'Issue'}}]
        preflight = {'returncode': 0, 'stdout': json.dumps({'workers': {'claude': {'ok': True}}})}
        with mock.patch.object(he, 'event_path', return_value=self.path):
            onr.run_wave(repo_paths={'o/r': self.tmp.name}, tasks_dir=Path(self.tmp.name) / 'tasks',
                         read_board=lambda: board, run=lambda argv: preflight,
                         start=lambda argv: None, dry_run=False)
        self.assertEqual(_read(self.path)[0]['event'], 'job_no_result')


class WaveWiringTests(unittest.TestCase):
    def setUp(self):
        import copy
        from test_task_dispatch import repo
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = repo(base / 'main-repo').resolve()
        policy = copy.deepcopy(helpers.load_policy())
        policy['run_job'].update(worktree_root=str(base / 'wt'), lock_dir=str(base / 'locks'),
                                 jobs_dir=str(base / 'jobs'), units_dir=str(base / 'units'),
                                 merge_queue_dir=str(base / 'mq'), waves_dir=str(base / 'waves'),
                                 repo_config=str(base / 'repos.json'),
                                 handoff_events_file=str(base / 'handoff.jsonl'))
        (base / 'repos.json').write_text(json.dumps({str(self.repo): {'test_cmd': 'true'}}))
        self.policy = policy
        self.path = base / 'handoff.jsonl'

    def test_failed_and_refused_units_emit_immediately(self):
        outcomes = {'api': {'ok': False, 'status': 'failed', 'reason': 'boom', 'exit_code': 3},
                    'ui': {'ok': False, 'status': 'refused', 'reason': 'leak check refused the diff'}}
        seen = []

        def runner(entry, prompt, policy):
            seen.append(entry['id'])
            return outcomes[entry['id']]
        units = [{'id': 'api', 'prompt': 'p', 'scope': ['src/api/']},
                 {'id': 'ui', 'prompt': 'p', 'scope': ['src/ui/']}]
        result = wr.run_batch(self.repo, units, assignment={'api': 'claude', 'ui': 'claude'},
                              policy=self.policy, batch_id='b543', unit_runner=runner,
                              acquire_slot=lambda p, w: ('uncapped', None))
        self.assertFalse(result['ok'])
        self.assertEqual(seen, ['api', 'ui'])  # refused unit ran once; no automatic retry
        rows = _read(self.path)
        self.assertEqual([(r['event'], r['unit_id']) for r in rows],
                         [('job_failed', 'api'), ('job_refused', 'ui')])
        self.assertEqual(rows[0]['job_id'], 'b543-api')
        self.assertEqual(rows[0]['exit_code'], 3)
        self.assertFalse(rows[1]['retry_allowed'])

    def test_missing_result_emits_before_trace_and_queue(self):
        def trace(*args, **kwargs):
            self.assertEqual(_read(self.path)[0]['event'], 'job_no_result')

        with mock.patch.object(wr.traces, 'record_span', side_effect=trace):
            result = wr.run_batch(self.repo, [{'id': 'api', 'prompt': 'p', 'scope': ['src/api/']}],
                                  assignment={'api': 'claude'}, policy=self.policy, batch_id='missing',
                                  unit_runner=lambda *args: {'returncode': 3},
                                  acquire_slot=lambda *args: ('uncapped', None))
        self.assertFalse(result['ok'])
        event = _read(self.path)[0]
        self.assertEqual(event['event'], 'job_no_result')
        self.assertEqual(event['exit_code'], 3)
        self.assertEqual(result['waves'][0][0]['status'], 'no_result')

    def test_default_runner_keeps_attempt_exit_code(self):
        outcome = {'ok': False, 'attempts': [{'returncode': 3, 'failure_reason': 'crashed'}]}
        with mock.patch.object(wr.task_dispatch, 'run_task', return_value=outcome):
            result = wr.default_unit_runner({'worker': 'claude', 'worktree': str(self.repo)}, 'p', self.policy)
        self.assertEqual(he.build_job_event(result)['exit_code'], 3)
        self.assertIsNotNone(result['status'])

    def test_unit_outcome_status_falls_back_to_failed_when_classify_is_blank(self):
        with mock.patch.object(he, 'classify', return_value=None):
            self.assertEqual(wr._unit_outcome_status({'ok': False}, False), 'failed')
        self.assertEqual(wr._unit_outcome_status({'ok': False, 'status': 'worker_exit_unknown'}, False),
                         'worker_exit_unknown')

    def test_cli_health_filters_worker_before_worktree_or_retry(self):
        units = [{'id': 'api', 'prompt': 'p', 'scope': ['src/api/']}]
        runner = mock.Mock()
        cli_run = mock.Mock(return_value={'error': 'FileNotFoundError'})
        with mock.patch.object(wr.uw, 'create_batch') as create:
            result = wr.run_batch(self.repo, units, assignment={'api': 'claude'}, policy=self.policy,
                                  unit_runner=runner, cli_run=cli_run)
        runner.assert_not_called()
        create.assert_not_called()
        self.assertEqual(cli_run.call_count, 1)
        self.assertIn('install', result['deferred'][0]['reason'])

    def test_cli_health_resolves_binary_and_is_cached_for_worker(self):
        self.policy['run_task']['commands']['claude'] = ['{claude}', 'run']
        self.policy['binaries'] = {'claude': '/synthetic/claude'}
        units = [{'id': name, 'prompt': 'p', 'scope': [f'src/{name}/']} for name in ('api', 'ui')]
        cli_run = mock.Mock(return_value={'error': 'FileNotFoundError'})
        wr.run_batch(self.repo, units, assignment={'api': 'claude', 'ui': 'claude'}, policy=self.policy,
                     unit_runner=mock.Mock(), cli_run=cli_run)
        cli_run.assert_called_once_with(['/synthetic/claude', '--version'], timeout=2.0)


if __name__ == '__main__':
    unittest.main()
