"""U510: opt-in GitHub PR evidence, with synthetic data and no live gh/API."""
import copy
import json
import subprocess
import unittest
from unittest import mock

from llm_router import pr_artifacts


class PrArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.sha = 'a1' * 20
        self.endpoint = '/repos/example/project/pulls/17'
        self.pr = {'head': {'sha': self.sha}, 'body': 'Existing PR body merge brief.'}
        self.original_pr = copy.deepcopy(self.pr)
        self.artifacts = []
        self.run = mock.patch('subprocess.run', side_effect=self.fake_gh).start()
        self.addCleanup(mock.patch.stopall)
        mock.patch('socket.socket', side_effect=AssertionError('network forbidden')).start()

    def fake_gh(self, argv, **kwargs):
        self.assertEqual(argv[:2], ['gh', 'api'])
        self.assertIn('--hostname', argv)
        self.assertEqual(argv[argv.index('--hostname') + 1], 'github.com')
        self.assertEqual(kwargs['timeout'], 30)
        self.assertTrue(kwargs['capture_output'])
        self.assertTrue(kwargs['text'])
        method = argv[argv.index('--method') + 1]
        if method == 'GET' and argv[-1] == self.endpoint:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.pr), '')
        self.assertEqual(method, 'PUT', 'publisher must never PATCH the PR body')
        self.assertEqual(argv[-1], self.endpoint + '/artifacts/dlr-review-evidence')
        self.assertIn('--input', argv)
        self.assertEqual(argv[argv.index('--input') + 1], '-')
        payload = json.loads(kwargs['input'])
        self.artifacts.append(payload)
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            'name': 'dlr-review-evidence', 'commit_oid': payload['commit_oid'],
        }), '')

    def publish(self, **options):
        args = dict(github_repo='example/project', pr_number=17, head_sha=self.sha,
                    merge_brief='Synthetic merge brief.', check_output_tail='Ran 3 tests\nOK',
                    enabled=True)
        args.update(options)
        return pr_artifacts.publish_pr_artifact(**args)

    def test_default_is_disabled_and_never_calls_gh(self):
        result = pr_artifacts.publish_pr_artifact(
            github_repo='example/project', pr_number=17, head_sha=self.sha,
            merge_brief='Brief', check_output_tail='Output')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'disabled')
        self.run.assert_not_called()

    def test_only_explicit_boolean_true_enables_publishing(self):
        for enabled in (False, None, 'false', 1):
            with self.subTest(enabled=enabled):
                result = self.publish(enabled=enabled)
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], 'disabled')
        self.run.assert_not_called()

    def test_publishes_one_markdown_artifact_bound_to_exact_head(self):
        result = self.publish()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['head_sha'], self.sha)
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(len(self.artifacts), 1)
        payload = self.artifacts[0]
        self.assertEqual(payload['commit_oid'], self.sha)
        self.assertIn('Synthetic merge brief.', payload['body'])
        self.assertIn('Ran 3 tests\nOK', payload['body'])
        self.assertIn('## Merge brief', payload['body'])
        self.assertIn('## Check output tail', payload['body'])
        self.assertIn(self.sha, payload['body'])
        self.assertNotIn('type', payload)  # Omitted type is a Markdown artifact.

    def test_publishing_does_not_modify_pr_body(self):
        self.publish()
        self.assertEqual(self.pr, self.original_pr)
        for call in self.run.call_args_list:
            argv = call.args[0]
            if argv[-1] == self.endpoint:
                self.assertEqual(argv[argv.index('--method') + 1], 'GET')
            self.assertNotIn('edit', argv)
        self.assertEqual(set(self.artifacts[0]), {'body', 'commit_oid'})

    def test_missing_or_invalid_full_sha_refuses_before_any_call(self):
        for sha in (None, '', ' ', 'a1b2c3d', 'z' * 40, self.sha + '\n'):
            with self.subTest(sha=sha):
                result = self.publish(head_sha=sha)
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], 'refused')
                self.assertIn('SHA', result['reason'])
        self.run.assert_not_called()

    def test_sha_mismatch_refuses_without_upload(self):
        self.pr['head']['sha'] = 'b2' * 20
        result = self.publish()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'refused')
        self.assertIn('does not match', result['reason'])
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.artifacts, [])

    def test_missing_or_malformed_remote_head_refuses_without_upload(self):
        for head in (None, {}, {'sha': ''}, {'sha': 'bad'}, []):
            with self.subTest(head=head):
                self.pr['head'] = head
                result = self.publish()
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], 'refused')
                self.assertIn('head SHA', result['reason'])
        self.assertEqual(self.artifacts, [])

    def test_invalid_repository_pr_or_evidence_refuses_locally(self):
        for options in ({'github_repo': '../project'}, {'github_repo': 'example/project/extra'},
                        {'pr_number': 0}, {'pr_number': True}, {'pr_number': '17'},
                        {'merge_brief': None}, {'check_output_tail': []}):
            with self.subTest(options=options):
                result = self.publish(**options)
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], 'refused')
        self.run.assert_not_called()

    def test_missing_gh_is_a_nonfatal_non_success_result(self):
        self.run.side_effect = FileNotFoundError('synthetic missing executable')
        result = self.publish()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'error')
        self.assertIn('gh', result['reason'])
        self.assertEqual(self.artifacts, [])

    def test_head_lookup_api_error_is_nonfatal_and_does_not_upload(self):
        self.run.side_effect = lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 1, '', 'HTTP 403: synthetic permission denied')
        result = self.publish()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'error')
        self.assertIn('head lookup', result['reason'])
        self.assertIn('403', result['reason'])
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.artifacts, [])

    def test_publish_api_error_is_nonfatal_and_never_counts_as_a_pass(self):
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, json.dumps(self.pr), ''),
            subprocess.CompletedProcess([], 1, '', 'HTTP 404: synthetic preview unavailable'),
        ]
        result = self.publish()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'error')
        self.assertIn('publish', result['reason'])
        self.assertIn('404', result['reason'])
        self.assertEqual(self.pr, self.original_pr)

    def test_timeouts_and_process_errors_are_nonfatal_at_either_step(self):
        for error in (subprocess.TimeoutExpired(['gh'], 30), OSError('synthetic I/O failure'),
                      subprocess.CalledProcessError(2, ['gh'])):
            for lookup_succeeded in (False, True):
                with self.subTest(error=type(error).__name__, lookup_succeeded=lookup_succeeded):
                    self.run.side_effect = ([subprocess.CompletedProcess(
                        [], 0, json.dumps(self.pr), ''), error] if lookup_succeeded else error)
                    result = self.publish()
                    self.assertFalse(result['ok'])
                    self.assertEqual(result['status'], 'error')

    def test_malformed_lookup_responses_are_nonfatal_and_do_not_upload(self):
        for response in ('not json', '[]', 'null', '{}'):
            with self.subTest(response=response):
                self.run.side_effect = lambda *args, **kwargs: subprocess.CompletedProcess(
                    [], 0, response, '')
                result = self.publish()
                self.assertFalse(result['ok'])
                self.assertIn(result['status'], ('error', 'refused'))
        self.assertEqual(self.artifacts, [])

    def test_success_exit_without_confirmed_commit_is_not_success(self):
        for response in ('not json', '[]', '{}', json.dumps({'commit_oid': 'b2' * 20})):
            with self.subTest(response=response):
                self.run.side_effect = [
                    subprocess.CompletedProcess([], 0, json.dumps(self.pr), ''),
                    subprocess.CompletedProcess([], 0, response, ''),
                ]
                result = self.publish()
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], 'error')
                self.assertIn('unconfirmed', result['reason'])

    def test_secret_shapes_are_redacted_in_both_evidence_sections_and_errors(self):
        planted = 'sk-proj-' + 'SyntheticValue12345678901234567890'
        self.publish(merge_brief='Brief ' + planted, check_output_tail='Output ' + planted)
        body = self.artifacts[0]['body']
        self.assertNotIn(planted, body)
        self.assertEqual(body.count('[REDACTED]'), 2)
        self.run.side_effect = lambda *args, **kwargs: subprocess.CompletedProcess(
            [], 1, '', 'HTTP 403 ' + planted)
        result = self.publish()
        self.assertNotIn(planted, result['reason'])
        self.assertIn('[REDACTED]', result['reason'])

    def test_log_fences_cannot_escape_the_markdown_code_block(self):
        self.publish(check_output_tail='```\n## synthetic log heading\n````')
        body = self.artifacts[0]['body']
        self.assertIn('`````text\n```\n## synthetic log heading\n````\n`````', body)


if __name__ == '__main__':
    unittest.main()
