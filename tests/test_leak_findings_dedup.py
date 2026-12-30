"""Cached scans deduplicate identical source observations, preserving every finding."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from helpers import TERM
from llm_router import security


class CachedFindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith('GIT_CONFIG_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                        GIT_CONFIG_NOSYSTEM='1')
        self.git('init', '-q')
        self.path = self.repo / 'a.txt'

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Fixture',
                               '-c', 'user.email=fixture@example.invalid', *args],
                              env=self.env, capture_output=True, text=True, check=True).stdout.strip()

    def stage_lines(self, before, after):
        self.path.write_text(before)
        self.git('add', 'a.txt')
        self.git('commit', '-qm', 'fixture base')
        base = self.git('rev-parse', 'HEAD')
        self.path.write_text(after)
        self.git('add', 'a.txt')
        return base

    def stage_change(self, before, after):
        base = self.stage_lines(before, after)
        return security.leak_check(self.repo, base, [], [TERM], cached=True)

    def finding(self, line):
        return {'file': f'a.txt:{line}', 'kind': 'private_term', 'match': security.mask(TERM)}

    def test_added_line_observed_in_index_and_worktree_is_reported_once(self):
        result = self.stage_change('hello\n', TERM + '\n')
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)]})

    def test_distinct_locations_survive_in_first_observation_order(self):
        result = self.stage_change(TERM + '\nold\n', TERM + '\n' + TERM + '\n')
        # The new diff line is observed first, then the unchanged worktree line.
        self.assertEqual(result, {'status': 'blocked',
                                  'findings': [self.finding(2), self.finding(1)]})

    def test_distinct_rules_at_one_location_keep_their_masked_matches(self):
        planted = 'ghp_' + 'x' * 36
        result = self.stage_change('hello\n', planted + ' ' + TERM + '\n')
        self.assertEqual(result, {'status': 'blocked', 'findings': [
            {'file': 'a.txt:1', 'kind': 'github_token', 'match': security.mask(planted)},
            self.finding(1),
        ]})

    def test_dedup_distinct_same_kind_terms_on_identical_cached_line(self):
        terms = [TERM, 'Nimbusglade']
        base = self.stage_lines('hello\n', ' '.join(terms) + '\n')
        result = security.leak_check(self.repo, base, [], terms, cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [
            {'file': 'a.txt:1', 'kind': 'private_term', 'match': security.mask(term)}
            for term in terms
        ]})
        for term in terms:
            self.assertNotIn(term, str(result))

    def test_dedup_distinct_terms_with_colliding_masks_on_cached_line(self):
        terms = [TERM, 'Zephyrspill']
        self.assertEqual(security.mask(terms[0]), security.mask(terms[1]))
        base = self.stage_lines('hello\n', ' '.join(terms) + '\n')
        result = security.leak_check(self.repo, base, [], terms, cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)] * 2})
        for term in terms:
            self.assertNotIn(term, str(result))

    def test_dedup_distinct_fake_tokens_with_colliding_masks_and_repeated_occurrences(self):
        tokens = ['ghp_' + 'x' * 36, 'ghp_' + 'y' * 35 + 'x']
        self.assertEqual(security.mask(tokens[0]), security.mask(tokens[1]))
        base = self.stage_lines('hello\n', ' '.join([*tokens, tokens[0]]) + '\n')
        result = security.leak_check(self.repo, base, [], [], cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [
            {'file': 'a.txt:1', 'kind': 'github_token', 'match': security.mask(tokens[0])}
        ] * 3})
        for token in tokens:
            self.assertNotIn(token, str(result))

    def test_dedup_distinct_staged_worktree_terms_at_same_coordinate(self):
        terms = [TERM, 'Zephyrspill']
        self.assertEqual(security.mask(terms[0]), security.mask(terms[1]))
        base = self.stage_lines('hello\n', terms[0] + '\n')
        self.path.write_text(terms[1] + '\n')
        result = security.leak_check(self.repo, base, [], terms, cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)] * 2})
        for term in terms:
            self.assertNotIn(term, str(result))

    def test_dedup_distinct_source_lines_with_same_term_at_same_coordinate(self):
        base = self.stage_lines('hello\n', TERM + ' staged\n')
        self.path.write_text(TERM + ' worktree\n')
        result = security.leak_check(self.repo, base, [], [TERM], cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)] * 2})

    def test_dedup_distinct_line_endings_preserve_both_observations(self):
        base = self.stage_lines('hello\n', TERM + '\n')
        self.path.write_bytes((TERM + '\r\n').encode())
        result = security.leak_check(self.repo, base, [], [TERM], cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)] * 2})

    def test_dedup_distinct_source_line_with_embedded_separator(self):
        base = self.stage_lines('hello\n', TERM + '\n')
        self.path.write_text(TERM + '\u2028different\n')
        result = security.leak_check(self.repo, base, [], [TERM], cached=True)
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)] * 2})

    def test_identical_crlf_source_observations_are_deduplicated(self):
        result = self.stage_change('hello\r\n', TERM + '\r\n')
        self.assertEqual(result, {'status': 'blocked', 'findings': [self.finding(1)]})

    def test_dedup_distinct_noncached_findings_include_colliding_masks(self):
        terms = [TERM, 'Zephyrspill', 'Nimbusglade']
        base = self.stage_lines('hello\n', ' '.join(terms) + '\n')
        result = security.leak_check(self.repo, base, [], terms, cached=False)
        self.assertEqual(result, {'status': 'blocked', 'findings': [
            {'file': 'a.txt:1', 'kind': 'private_term', 'match': security.mask(term)}
            for term in terms
        ]})

    def test_dedup_distinct_untracked_findings_in_both_modes(self):
        terms = [TERM, 'Zephyrspill']
        base = self.stage_lines('hello\n', 'changed\n')
        (self.repo / 'new.txt').write_text(' '.join(terms) + '\n')
        for cached in (False, True):
            with self.subTest(cached=cached):
                result = security.leak_check(self.repo, base, ['new.txt'], terms, cached=cached)
                self.assertEqual(result, {'status': 'blocked', 'findings': [
                    {'file': 'new.txt:1', 'kind': 'private_term', 'match': security.mask(TERM)}
                ] * 2})

    def test_partial_error_keeps_redundant_worktree_observations(self):
        base = self.stage_lines('hello\n', TERM + '\n')
        with mock.patch.object(security, '_skipped', side_effect=OSError):
            result = security.leak_check(self.repo, base, ['new.txt'], [TERM], cached=True)
        self.assertEqual(result, {'status': 'error', 'error': 'OSError',
                                  'findings': [self.finding(1)] * 2})
