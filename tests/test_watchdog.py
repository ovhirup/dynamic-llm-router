"""Tests for worker watchdog (#131): stalled, looping, drifting, infra failure, and reassignment."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from helpers import load_policy
from llm_router import alerts, cli, watchdog

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.policy = load_policy()
        self.policy['run_job']['heartbeats_dir'] = str(self.base / 'hb')
        self.policy['alerts'] = {
            'file': str(self.base / 'alerts.jsonl'),
            'summary': str(self.base / 'ALERTS.md'),
            'macos_notification': False,
        }

    def test_detects_stalled_looping_drifting_and_infra_failure(self):
        wt = self.base / 'wt'
        wt.mkdir()
        # 1. Stalled job
        watchdog.write_heartbeat(
            self.policy, 'job-stalled', 'codex', wt, pid=99991,
            now=NOW - timedelta(seconds=400),
        )
        hb_stalled = watchdog.read_heartbeat(self.policy, 'job-stalled')
        diag_stalled = watchdog.inspect_job(self.policy, hb_stalled, now=NOW, stall_seconds=300)
        self.assertEqual(diag_stalled['status'], 'stalled')

        # 2. Looping job
        loop_log = self.base / 'loop.log'
        loop_log.write_text('AssertionError: expected 1 got 2\n' * 3)
        watchdog.write_heartbeat(
            self.policy, 'job-loop', 'claude', wt, log_path=loop_log, now=NOW,
        )
        diag_loop = watchdog.inspect_job(
            self.policy, watchdog.read_heartbeat(self.policy, 'job-loop'), now=NOW,
        )
        self.assertEqual(diag_loop['status'], 'looping')
        self.assertIn('AssertionError', diag_loop['detail'])

        # 3. Drifting job
        watchdog.write_heartbeat(
            self.policy, 'job-drift', 'cursor', wt,
            allowed_paths=['src/allowed.py'], now=NOW,
        )
        diag_drift = watchdog.inspect_job(
            self.policy,
            watchdog.read_heartbeat(self.policy, 'job-drift'),
            now=NOW,
            changed_paths_fn=lambda _: {'src/allowed.py', 'secrets/extra.py'},
        )
        self.assertEqual(diag_drift['status'], 'drifting')
        self.assertIn('secrets/extra.py', diag_drift['detail'])

        # 4. Infra failure (quota exhausted mid-job)
        infra_log = self.base / 'infra.log'
        infra_log.write_text('HTTP 429 Too Many Requests: rate limit reached\n')
        watchdog.write_heartbeat(
            self.policy, 'job-infra', 'grok-build', wt, log_path=infra_log, now=NOW,
        )
        diag_infra = watchdog.inspect_job(
            self.policy, watchdog.read_heartbeat(self.policy, 'job-infra'), now=NOW,
        )
        self.assertEqual(diag_infra['status'], 'infra_failure')
        self.assertEqual(diag_infra['detail'], 'quota_exhausted')

    def test_recover_kills_and_reassigns_to_next_eligible_worker_preserving_worktree(self):
        wt = self.base / 'wt'
        wt.mkdir()
        (wt / 'wip.txt').write_text('partial work\n')
        watchdog.write_heartbeat(
            self.policy, 'job-1', 'codex', wt, pid=54321,
            now=NOW - timedelta(seconds=500),
        )
        killed = []
        reassigned = []
        report = watchdog.check_all(
            policy=self.policy,
            now=NOW,
            stall_seconds=300,
            recover=True,
            select_fn=lambda: {'eligible': ['codex', 'claude', 'grok-bot']},
            kill_fn=lambda pid: killed.append(pid),
            re_runner=lambda jid, w, path: reassigned.append((jid, w, path)) or {'ok': True},
        )
        self.assertEqual(killed, [54321])
        self.assertEqual(len(report['actions']), 1)
        action = report['actions'][0]
        self.assertEqual(action['action'], 'reassigned')
        self.assertEqual(action['next_worker'], 'claude')
        self.assertTrue(action['worktree_preserved'])
        self.assertTrue((wt / 'wip.txt').is_file())
        self.assertEqual(reassigned, [('job-1', 'claude', str(wt))])
        # No alert raised when automatic reassignment succeeded
        self.assertEqual(alerts.open_alerts(self.policy), [])

    def test_notifies_only_when_no_eligible_worker_left_and_cli_runs(self):
        wt = self.base / 'wt2'
        wt.mkdir()
        watchdog.write_heartbeat(
            self.policy, 'job-2', 'codex', wt, pid=54322,
            now=NOW - timedelta(seconds=500),
        )
        report = watchdog.check_all(
            policy=self.policy,
            now=NOW,
            stall_seconds=300,
            recover=True,
            select_fn=lambda: {'eligible': ['grok-bot']},
            kill_fn=lambda pid: None,
        )
        self.assertEqual(report['actions'][0]['action'], 'human_attention_required')
        self.assertIsNone(report['actions'][0]['next_worker'])
        self.assertEqual(len(alerts.open_alerts(self.policy)), 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(['watchdog', '--stall-seconds', '999999'])
        self.assertEqual(code, 0)
        self.assertIn('checked', json.loads(out.getvalue()))


def _synthetic_secrets():
    """Credential-shaped synthetic values built at runtime (never literal in the source)."""
    return {
        'anthropic': 'sk-' + 'ant-' + 'Z' * 24,
        'github': 'gh' + 'p_' + 'Q' * 36,
        'email': 'dev.person' + '@' + 'example.com',
    }


class WatchdogAdvisorEscalationTests(unittest.TestCase):
    """Watchdog escalates stuck coders to an injected advisor and resumes them with guidance (#135 D3/A3)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.policy = load_policy()
        self.policy['run_job']['heartbeats_dir'] = str(self.base / 'hb')
        self.policy['alerts'] = {
            'file': str(self.base / 'alerts.jsonl'),
            'summary': str(self.base / 'ALERTS.md'),
            'macos_notification': False,
        }
        self.wt = self.base / 'wt'
        self.wt.mkdir()
        self.secrets = _synthetic_secrets()
        self.advisor_prompts = []
        self.coder_calls = []

    def advisor(self, prompt):
        self.advisor_prompts.append(prompt)
        return '- Check the parser fixture first\n- Rerun only the failing test'

    def coder(self, job_id, worker, worktree, guidance):
        self.coder_calls.append((job_id, worker, worktree, guidance))
        return {'ok': True, 'resumed': worker}

    def _heartbeat(self, job_id, log_body, worker='claude', pid=None):
        log = self.base / f'{job_id}.log'
        log.write_text(log_body)
        watchdog.write_heartbeat(self.policy, job_id, worker, self.wt, pid=pid, log_path=log, now=NOW)
        return watchdog.read_heartbeat(self.policy, job_id)

    def assert_redacted(self, text):
        for value in self.secrets.values():
            self.assertNotIn(value, text)

    def test_repeated_errors_invoke_advisor_with_redacted_summary_and_resume_coder(self):
        s = self.secrets
        log_body = (
            'Running tests\n'
            f'AssertionError: expected 1 got 2 (auth {s["anthropic"]})\n'
            f'editing parser.py for {s["email"]}\n'
            f'AssertionError: expected 1 got 2 (auth {s["anthropic"]})\n'
            f'pushing with {s["github"]} disabled\n'
        )
        hb = self._heartbeat('job-err', log_body)
        # Non-consecutive repeats are not a loop: the job stays healthy and is never killed.
        killed = []
        report = watchdog.check_all(
            policy=self.policy, now=NOW, recover=True,
            select_fn=lambda: {'eligible': ['codex']}, kill_fn=killed.append,
            advisor_fn=self.advisor, coder_fn=self.coder,
        )
        self.assertEqual([c['status'] for c in report['checked']], ['healthy'])
        self.assertEqual(killed, [])
        self.assertEqual(report['actions'], [])
        self.assertEqual(len(self.advisor_prompts), 1)
        prompt = self.advisor_prompts[0]
        self.assertIn('## Advisor Escalation', prompt)
        self.assertIn('AssertionError: expected 1 got 2', prompt)
        self.assert_redacted(prompt)
        self.assertEqual(len(self.coder_calls), 1)
        job_id, worker, worktree, guidance = self.coder_calls[0]
        self.assertEqual((job_id, worker, worktree), ('job-err', 'claude', str(self.wt)))
        self.assertIn('Check the parser fixture first', guidance)
        esc = report['escalations'][0]
        self.assertTrue(esc['escalated'])
        self.assertTrue(esc['reason'].startswith('repeated_error'))
        self.assert_redacted(esc['reason'])
        self.assertEqual(esc['coder_result'], {'ok': True, 'resumed': 'claude'})

        # A second scan with the same signals does not re-escalate.
        again = watchdog.check_all(policy=self.policy, now=NOW, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertEqual(again['escalations'], [])
        self.assertEqual(len(self.advisor_prompts), 1)
        self.assertEqual(hb['job_id'], 'job-err')

    def test_loop_recovery_routes_advisor_guidance_to_the_resumed_coder(self):
        s = self.secrets
        hb = self._heartbeat('job-loop', f'retrying push as {s["email"]}\n' * 3, worker='codex', pid=4242)
        killed, reran = [], []
        report = watchdog.check_all(
            policy=self.policy, now=NOW, recover=True,
            select_fn=lambda: {'eligible': ['codex', 'claude']}, kill_fn=killed.append,
            re_runner=lambda *a: reran.append(a),
            advisor_fn=self.advisor, coder_fn=self.coder,
        )
        self.assertEqual(report['checked'][0]['status'], 'looping')
        self.assertEqual(killed, [4242])
        action = report['actions'][0]
        self.assertEqual(action['action'], 'reassigned')
        self.assertEqual(action['next_worker'], 'claude')
        self.assertEqual(action['advisor']['reason'], 'loop_detected')
        self.assertEqual(len(self.advisor_prompts), 1)
        self.assert_redacted(self.advisor_prompts[0])
        self.assertIn('retrying push as', self.advisor_prompts[0])
        # The resumed coder (the reassigned worker) gets the guidance; the plain re-runner is not used.
        self.assertEqual(reran, [])
        self.assertEqual(self.coder_calls[0][:3], ('job-loop', 'claude', str(self.wt)))
        self.assertIn('Rerun only the failing test', self.coder_calls[0][3])
        self.assertEqual(action['reassigned_result'], {'ok': True, 'resumed': 'claude'})
        self.assertEqual(hb['worker'], 'codex')

    def test_uncertain_done_invokes_advisor_without_killing(self):
        s = self.secrets
        hb = self._heartbeat(
            'job-unsure',
            f'Implemented the change for {s["email"]}.\nI am not sure whether the task is complete.\n',
            worker='claude', pid=777,
        )
        killed = []
        result = watchdog.escalate_to_advisor(
            self.policy, hb, advisor_fn=self.advisor, coder_fn=self.coder,
            task_text=f'Fix the parser; contact {s["email"]} with {s["github"]}',
        )
        self.assertEqual(killed, [])
        self.assertTrue(result['escalated'])
        self.assertEqual(result['reason'], 'uncertain_completion')
        self.assertEqual(len(self.advisor_prompts), 1)
        self.assert_redacted(self.advisor_prompts[0])
        self.assertIn('not sure whether the task is complete', self.advisor_prompts[0])
        self.assertEqual(self.coder_calls[0][:2], ('job-unsure', 'claude'))
        self.assertIn('Check the parser fixture first', result['guidance'])

    def test_healthy_log_does_not_escalate_and_advisor_failure_is_reported(self):
        hb = self._heartbeat('job-ok', 'Running tests\nRan 4 tests in 0.1s\nOK\n')
        result = watchdog.escalate_to_advisor(self.policy, hb, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertFalse(result['escalated'])
        self.assertEqual(self.advisor_prompts, [])
        self.assertEqual(self.coder_calls, [])

        def broken_advisor(prompt):
            raise RuntimeError('advisor offline')

        hb2 = self._heartbeat('job-unsure2', 'Unable to verify the change works.\n')
        result2 = watchdog.escalate_to_advisor(self.policy, hb2, advisor_fn=broken_advisor, coder_fn=self.coder)
        self.assertTrue(result2['escalated'])
        self.assertIsNone(result2['guidance'])
        self.assertIn('advisor_error', result2)
        self.assertEqual(self.coder_calls, [])

        # A transient failure is not permanent: the next scan retries and delivers the guidance.
        result3 = watchdog.escalate_to_advisor(self.policy, hb2, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertNotEqual(result3.get('skipped'), 'already_advised')
        self.assertTrue(result3['escalated'])
        self.assertIn('Check the parser fixture first', result3['guidance'])
        self.assertEqual(len(self.coder_calls), 1)
        self.assertEqual(self.coder_calls[0][:2], ('job-unsure2', 'claude'))
        # Only after delivery is the signal marked as advised.
        result4 = watchdog.escalate_to_advisor(self.policy, hb2, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertEqual(result4.get('skipped'), 'already_advised')
        self.assertEqual(len(self.advisor_prompts), 1)

    def test_empty_advisor_answer_is_retried(self):
        hb = self._heartbeat('job-empty', 'Unable to verify the change works.\n')
        result = watchdog.escalate_to_advisor(self.policy, hb, advisor_fn=lambda p: '   ', coder_fn=self.coder)
        self.assertEqual(result['advisor_error'], 'empty advisor answer')
        retry = watchdog.escalate_to_advisor(self.policy, hb, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertIn('Rerun only the failing test', retry['guidance'])
        self.assertEqual(len(self.coder_calls), 1)

    def test_escaped_jsonl_credential_never_reaches_advisor(self):
        # Built at runtime: a config-style credential whose quotes are escaped inside a JSONL string value.
        field = 'pass' + 'word'
        value = 'Synth' + 'Val' + '7' * 12
        inner = '{"' + field + '": "' + value + '"}'
        records = [json.dumps({'type': 'tool_result', 'content': 'wrote config ' + inner})]
        records += [json.dumps({'type': 'error', 'content': 'AssertionError: config rejected'})] * 2
        records.append(json.dumps({'type': 'note', 'content': 'not sure whether the task is complete'}))
        hb = self._heartbeat('job-jsonl', '\n'.join(records) + '\n')
        # On disk the quotes are escaped, which raw `security.redact` does not recognise.
        self.assertIn('\\"' + field + '\\": \\"' + value, (self.base / 'job-jsonl.log').read_text())
        result = watchdog.escalate_to_advisor(self.policy, hb, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertTrue(result['escalated'])
        self.assertEqual(len(self.advisor_prompts), 1)
        self.assertNotIn(value, self.advisor_prompts[0])
        self.assertIn('wrote config', self.advisor_prompts[0])

    def test_private_key_is_redacted_when_tail_starts_inside_its_opener(self):
        label = 'PRIV' + 'ATE KEY'
        opener = '-----BEGIN ' + label + '-----'
        closer = '-----END ' + label + '-----'
        body_lines = ['QkFTRTY0%03d' % i + chr(ord('A') + i % 26) * 53 for i in range(121)]
        body_lines.append('QkFTRTY0' + 'Z' * 27)
        error_line = 'AssertionError: signature mismatch\n'
        log_body = '\n'.join([opener] + body_lines + [closer]) + '\n' + error_line * 2
        # Each error record is 35 characters including its newline; the cut splits the opener.
        self.assertEqual(len(log_body), 8025)
        self.assertEqual(len(opener), 27)
        self.assertEqual(log_body[-8000:], log_body[25:])

        hb = self._heartbeat('job-pem-opener', log_body)
        result = watchdog.escalate_to_advisor(self.policy, hb, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertTrue(result['escalated'])
        self.assertEqual(len(self.advisor_prompts), 1)
        prompt = self.advisor_prompts[0]
        self.assertIn('signature mismatch', prompt)
        for line in body_lines:
            self.assertFalse(line in prompt, 'Private-key body reached advisor prompt')

    def test_multiline_private_key_is_redacted_when_tail_drops_its_delimiter(self):
        # Built at runtime: a synthetic PEM-shaped key whose opening delimiter lies before the tail window.
        label = 'PRIV' + 'ATE KEY'
        body_lines = ['QkFTRTY0%03d' % i + chr(ord('A') + i % 26) * 53 for i in range(150)]
        filler = ['progress line %03d' % i for i in range(50)]
        log_body = '\n'.join(
            filler + ['-----BEGIN ' + label + '-----'] + body_lines + ['-----END ' + label + '-----']
            + ['AssertionError: signature mismatch'] * 2) + '\n'
        # The default character tail starts inside the key body, after its opening delimiter.
        self.assertNotIn('BEGIN', log_body[-8000:])
        self.assertIn(body_lines[-1], log_body[-8000:])

        hb = self._heartbeat('job-pem', log_body)
        result = watchdog.escalate_to_advisor(self.policy, hb, advisor_fn=self.advisor, coder_fn=self.coder)
        self.assertTrue(result['escalated'])
        self.assertIn('signature mismatch', self.advisor_prompts[0])
        for line in body_lines:
            self.assertNotIn(line, self.advisor_prompts[0])

        # With the full log passed in, redaction runs before the last twenty lines are selected.
        hb2 = self._heartbeat('job-pem2', log_body)
        watchdog.escalate_to_advisor(self.policy, hb2, advisor_fn=self.advisor, log_text=log_body)
        self.assertEqual(len(self.advisor_prompts), 2)
        for line in body_lines:
            self.assertNotIn(line, self.advisor_prompts[1])


if __name__ == '__main__':
    unittest.main()
