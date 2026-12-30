"""Offline contracts for per-run GitHub logs (Related: #341)."""
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import run_log, security


class FakeGitHub:
    """In-memory REST boundary; unexpected requests fail the test."""

    def __init__(self, issues=()):
        self.issues = list(issues)
        self.comments = []
        self.calls = []

    def __call__(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        root = '/repos/example/project/issues'
        if method == 'GET' and path == root:
            params = kwargs['params']
            if params['state'] != 'all' or params['per_page'] != 100:
                raise AssertionError('Lookup must include all issue states')
            start = (params['page'] - 1) * 100
            return self.issues[start:start + 100]
        if method == 'POST' and path == root:
            issue = dict(kwargs['json'], number=len(self.issues) + 1, state='open')
            self.issues.append(issue)
            return issue
        if method == 'POST' and path.endswith('/comments'):
            number = int(path.removeprefix(root + '/').removesuffix('/comments'))
            if not any(issue['number'] == number for issue in self.issues):
                raise AssertionError('Comment target must exist')
            comment = dict(kwargs['json'], issue_number=number)
            self.comments.append(comment)
            return comment
        raise AssertionError('Unexpected GitHub operation')


def entry(**changes):
    fields = dict(
        started_at='2026-12-05T23:00:00Z', worker='codex', job_id='night-341',
        issues=(341, 339), commit='abcdef0123456789', test_result='OK; 12 tests; 0 skipped',
        outcome='finished', reason='Unit completed', finished_at='2026-12-05T23:04:00Z',
    )
    fields.update(changes)
    return run_log.RunEntry(**fields)


class RunLog341Tests(unittest.TestCase):
    def test_success_opens_issue_with_complete_entry_then_reuses_it(self):
        github = FakeGitHub()
        number = run_log.write_run_log('example/project', 'Overnight 2026-12-05', entry(), github)
        self.assertEqual(number, 1)
        self.assertEqual(len(github.issues), 1)
        body = github.issues[0]['body']
        for expected in (
            '2026-12-05T23:00:00Z', 'codex', 'night-341', '#341', '#339',
            'abcdef0123456789', 'OK; 12 tests; 0 skipped', 'finished',
            'Unit completed', '2026-12-05T23:04:00Z',
        ):
            self.assertIn(expected, body)
        self.assertEqual(github.issues[0]['title'], 'Overnight 2026-12-05')
        again = run_log.write_run_log(
            'example/project', 'Overnight 2026-12-05', entry(job_id='night-342'), github,
        )
        self.assertEqual(again, number)
        self.assertEqual(len(github.issues), 1)
        self.assertEqual(len(github.comments), 1)
        self.assertEqual(github.comments[0]['issue_number'], number)
        self.assertIn('night-342', github.comments[0]['body'])

    def test_exact_title_reuses_closed_issue_after_pagination_and_ignores_pr(self):
        title = 'Overnight 2026-12-05'
        issues = [dict(number=1, title=title, pull_request={})]
        issues.extend(dict(number=n, title=title + ' extra') for n in range(2, 101))
        issues.append(dict(number=101, title=title, state='closed'))
        github = FakeGitHub(issues)
        number = run_log.write_run_log('example/project', title, entry(), github)
        self.assertEqual(number, 101)
        self.assertEqual(len(github.issues), 101)
        self.assertEqual(github.comments[0]['issue_number'], 101)

    def test_blocked_run_redacts_sensitive_content_in_all_fields_and_title(self):
        credential = 'ghp_' + 'a' * 36
        email = 'runner' + '@' + 'example.invalid'
        paths = ('/Users/synthetic/.config/router', '/home/synthetic/work',
                 '~/local/setup', 'C:\\Users\\synthetic\\settings')
        detail = 'credential ' + credential + ' contact ' + email + ' ' + ' '.join(paths)
        github = FakeGitHub()
        blocked = entry(
            started_at='2026-12-05T23:00:00Z ' + detail,
            worker='codex ' + detail, job_id='blocked-341 ' + detail,
            issues=('341 ' + detail,), commit='abcdef ' + detail,
            test_result='not run ' + detail, outcome='blocked',
            reason='Dependency unavailable; setup: personal workstation details; ' + detail,
            finished_at='',
        )
        run_log.write_run_log(
            'example/project', 'Night ' + detail, blocked, github,
        )
        posted = github.issues[0]['title'] + '\n' + github.issues[0]['body']
        for private in (credential, email, *paths, 'personal workstation details'):
            self.assertNotIn(private, posted)
        self.assertIn('[REDACTED]', posted)
        self.assertIn('blocked', posted)
        self.assertIn('Dependency unavailable', posted)
        self.assertIn('not run', posted)
        self.assertEqual(security.scan_text(posted, ()), [])

    def test_failed_run_retains_failure_reason_and_test_result(self):
        github = FakeGitHub()
        run_log.write_run_log(
            'example/project', 'Night',
            entry(outcome='failed', test_result='FAILED; 1 failure', reason='Assertion mismatch'),
            github,
        )
        body = github.issues[0]['body']
        self.assertIn('failed', body)
        self.assertIn('FAILED; 1 failure', body)
        self.assertIn('Assertion mismatch', body)

    def test_supplied_private_terms_are_redacted_case_insensitively(self):
        github = FakeGitHub()
        run_log.write_run_log(
            'example/project', 'Night InternalDevice',
            entry(reason='Dependency unavailable on INTERNALDEVICE'), github,
            private_terms=('InternalDevice',),
        )
        posted = github.issues[0]['title'] + github.issues[0]['body']
        self.assertNotIn('internaldevice', posted.lower())
        self.assertIn('Dependency unavailable', posted)

    def test_scanner_hit_blocks_every_github_call_without_disclosing_finding(self):
        github = FakeGitHub()
        # A synthetic scanner finding models a future rule the redactor does not know.
        with mock.patch.object(security, 'scan_text', return_value=[(1, 'new_rule', 'masked')]):
            with self.assertRaises(run_log.RunLogBlocked) as caught:
                run_log.write_run_log('example/project', 'Night', entry(), github)
        self.assertEqual(github.calls, [])
        self.assertNotIn('masked', str(caught.exception))

    def test_real_scanner_sees_final_payload_before_transport(self):
        github = FakeGitHub()
        original = security.scan_text
        scanned = []

        def scan(text, terms):
            self.assertEqual(github.calls, [])
            scanned.append(text)
            return original(text, terms)

        with mock.patch.object(security, 'scan_text', side_effect=scan):
            run_log.write_run_log('example/project', 'Night', entry(), github)
        self.assertTrue(any('Night' in text for text in scanned))
        self.assertTrue(any(github.issues[0]['body'] in text for text in scanned))

    def test_real_scanner_blocks_a_private_term_in_generated_markdown(self):
        github = FakeGitHub()
        # This term occurs in the generated heading, outside sanitized field values.
        with self.assertRaises(run_log.RunLogBlocked):
            run_log.write_run_log(
                'example/project', 'Night', entry(), github, private_terms=('Run entry',),
            )
        self.assertEqual(github.calls, [])

    def test_missing_reason_invalid_outcome_or_bad_repository_never_posts(self):
        for changes in ({'reason': ''}, {'outcome': 'unknown'}, {'worker': '  '}):
            with self.subTest(changes=changes):
                github = FakeGitHub()
                with self.assertRaises(ValueError):
                    run_log.write_run_log('example/project', 'Night', entry(**changes), github)
                self.assertEqual(github.calls, [])
        github = FakeGitHub()
        with self.assertRaises(ValueError):
            run_log.write_run_log('../example/project', 'Night', entry(), github)
        self.assertEqual(github.calls, [])

    def test_transport_failure_is_not_reported_as_success(self):
        def offline(*args, **kwargs):
            raise OSError('Synthetic transport failure')

        with self.assertRaises(OSError):
            run_log.write_run_log('example/project', 'Night', entry(), offline)


if __name__ == '__main__':
    unittest.main()
