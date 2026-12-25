"""Deletion warnings use synthetic history and disposable repositories only."""
import json
import subprocess
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import job_dispatch as jd
import test_job_dispatch as job_helpers


class DeletionGuardTests(unittest.TestCase):
    setUp = job_helpers.job_setup
    tearDown = job_helpers.job_teardown
    select = job_helpers.job_select
    worker = job_helpers.job_worker
    job = job_helpers.run_job_fixture

    def git(self, *args):
        result = subprocess.run(['git', '-C', str(self.repo), *args],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def commit(self, message):
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@localhost')
        self.git('add', '--', 'README.md')
        self.git('commit', '-qm', message)
        return self.git('rev-parse', 'HEAD')

    def flags(self, result):
        return [warning for warning in result['warnings']
                if warning.startswith('unintended_deletion:')]

    def test_188_recently_merged_guard_revert_is_flagged_before_review_and_saved(self):
        original = 'def allowed():\n    return True\n\nlabel = "old"\n'
        guarded = original.replace('    return True\n',
                                   '    if blocked():\n        return False\n    return True\n')
        path = self.repo / 'README.md'
        path.write_text(original)
        self.commit('original implementation')
        main = self.git('branch', '--show-current')
        self.git('checkout', '-qb', 'recent-guard')
        path.write_text(guarded)
        self.commit('add guard')
        self.git('checkout', main)
        self.git('merge', '--no-ff', '-qm', 'merge recent guard', 'recent-guard')
        merged = self.git('rev-parse', 'HEAD')
        # A stale worker removes the merged guard while making its requested edit.
        replacement = original.replace('"old"', '"new"')
        self.worker("open('README.md', 'w').write(%r)" % replacement)
        before_review = []
        real_review = jd._stronger_review

        def review(summary, *args):
            before_review.extend(self.flags(summary))
            return real_review(summary, *args)

        from unittest import mock
        with mock.patch.object(jd, '_stronger_review', side_effect=review):
            result = self.job(test_cmd='true', reviewer=lambda *args:
                              job_helpers.review_done('approve'))
        self.assertTrue(result['ok'], result)
        flags = self.flags(result)
        self.assertTrue(flags, 'the recently merged guard disappeared without a warning')
        self.assertEqual(before_review, flags)
        self.assertTrue(any('recent_revert' in flag and 'README.md' in flag
                            and merged[:12] in flag for flag in flags), flags)
        saved = json.loads((self.base / 'jobs' / (result['job_id'] + '.json')).read_text())
        self.assertEqual(self.flags(saved), flags)

    def test_large_deletion_threshold_counts_removed_lines_even_with_additions(self):
        (self.repo / 'README.md').write_text(''.join('old line %d\n' % i for i in range(100)))
        self.commit('old content')
        replacement = ''.join('replacement %d\n' % i for i in range(150))
        self.worker("open('README.md', 'w').write(%r)" % replacement, 'grok-build')
        result = self.job(test_cmd='true', worker='grok-build')
        self.assertTrue(result['ok'], result)
        self.assertFalse(result['review_required'])
        self.assertTrue(any('large_deletion' in flag for flag in self.flags(result)))

    def test_99_deleted_lines_are_below_large_deletion_threshold(self):
        (self.repo / 'README.md').write_text(''.join('old line %d\n' % i for i in range(100)))
        self.commit('old content')
        self.worker("open('README.md', 'w').write('old line 0\\n')", 'grok-build')
        result = self.job(test_cmd='true', worker='grok-build')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.flags(result), [])

    def test_small_squashed_replacement_revert_is_flagged(self):
        (self.repo / 'README.md').write_text('return unsafe\n')
        self.commit('original')
        (self.repo / 'README.md').write_text('return guarded\n')
        recent = self.commit('squashed guard')
        self.worker("open('README.md', 'w').write('return unsafe\\n')", 'grok-build')
        result = self.job(test_cmd='true', worker='grok-build')
        self.assertTrue(result['ok'], result)
        self.assertTrue(any('recent_revert' in flag and recent[:12] in flag
                            for flag in self.flags(result)))

    def test_ordinary_edit_of_recent_code_is_not_a_revert(self):
        (self.repo / 'README.md').write_text('return unsafe\n')
        self.commit('original')
        (self.repo / 'README.md').write_text('return guarded\n')
        self.commit('guard')
        self.worker("open('README.md', 'w').write('return improved_guard\\n')", 'grok-build')
        result = self.job(test_cmd='true', worker='grok-build')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.flags(result), [])

    def test_recent_window_excludes_commit_21(self):
        (self.repo / 'README.md').write_text('return unsafe\n')
        self.commit('original')
        (self.repo / 'README.md').write_text('return guarded\n')
        self.commit('old guard')
        for number in range(20):
            self.git('commit', '--allow-empty', '-qm', 'later change %d' % number)
        self.worker("open('README.md', 'w').write('return unsafe\\n')", 'grok-build')
        result = self.job(test_cmd='true', worker='grok-build')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.flags(result), [])


if __name__ == '__main__':
    unittest.main()
