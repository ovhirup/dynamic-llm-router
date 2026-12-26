"""U524: policy-diff proposal and human-approval gate, with synthetic fixtures only."""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import policy_diff

NOW = 1_800_000_000.0


class PolicyDiffBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.current = self.dir / 'policy.json'
        self.proposed = self.dir / 'proposed.json'
        self.approval = self.dir / 'approval.json'
        self.current_doc = {'routing': {'threshold': 0.5, 'old_gate': True},
                            'protected_paths': ['src/a.py'], 'gate': {'skips_allowed': 0}}
        self.proposed_doc = {'gate': {'skips_allowed': 0}, 'protected_paths': ['src/a.py', 'src/b.py'],
                             'routing': {'new_gate': 'strict', 'threshold': 0.7}}
        self.write(self.current, self.current_doc)
        self.write(self.proposed, self.proposed_doc)

    @staticmethod
    def write(path, doc):
        path.write_text(json.dumps(doc, indent=2) + '\n')

    def approve(self, ttl=900, now=NOW):
        sha = policy_diff.diff_files(self.current, self.proposed)['diff_sha256']
        record = policy_diff.create_approval(sha, 'human-reviewer', self.current, ttl_seconds=ttl, now=now)
        policy_diff.write_approval(self.approval, record)
        return sha


class DiffRenderingTests(PolicyDiffBase):
    def test_added_changed_removed_grouping_and_canonical_hash(self):
        result = policy_diff.diff_files(self.current, self.proposed)
        self.assertEqual([e['path'] for e in result['added']], ['/routing/new_gate'])
        self.assertEqual([e['path'] for e in result['changed']], ['/protected_paths', '/routing/threshold'])
        self.assertEqual([e['path'] for e in result['removed']], ['/routing/old_gate'])
        self.assertRegex(result['diff_sha256'], r'^[0-9a-f]{64}$')
        # Key order and whitespace do not change the canonical hash.
        self.proposed.write_text(json.dumps(dict(reversed(list(self.proposed_doc.items())))))
        self.assertEqual(policy_diff.diff_files(self.current, self.proposed)['diff_sha256'], result['diff_sha256'])

        text = policy_diff.render_human(result)
        self.assertIn('diff_sha256: ' + result['diff_sha256'], text)
        self.assertIn('Added (1)', text)
        self.assertIn('Changed (2)', text)
        self.assertIn('Removed (1)', text)
        self.assertIn('+ /routing/new_gate = "strict"', text)
        self.assertIn('~ /routing/threshold: 0.5 -> 0.7', text)
        self.assertIn('- /routing/old_gate = true', text)
        self.assertLess(text.index('Added'), text.index('Changed'))
        self.assertLess(text.index('Changed'), text.index('Removed'))

        payload = json.loads(policy_diff.render_json(result))
        self.assertEqual(payload['diff_sha256'], result['diff_sha256'])
        self.assertEqual(set(payload), {'current', 'proposed', 'diff_sha256', 'added', 'changed', 'removed'})
        self.assertEqual(policy_diff.render_json(result), policy_diff.render_json(result))

    def test_identical_files_give_empty_diff(self):
        self.write(self.proposed, self.current_doc)
        result = policy_diff.diff_files(self.current, self.proposed)
        self.assertEqual((result['added'], result['changed'], result['removed']), ([], [], []))

    def test_module_entry_point_json_mode_is_read_only(self):
        before = self.current.read_bytes()
        with mock.patch('sys.stdout') as out:
            code = policy_diff.main(['diff', str(self.current), str(self.proposed), '--json'])
        self.assertEqual(code, 0)
        written = ''.join(call.args[0] for call in out.write.call_args_list)
        self.assertIn('"diff_sha256"', written)
        self.assertEqual(self.current.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ['policy.json', 'proposed.json'])


class ApplyGateTests(PolicyDiffBase):
    def assertUntouched(self, before):
        self.assertEqual(self.current.read_bytes(), before)
        self.assertEqual([p for p in self.dir.iterdir() if p.suffix == '.bak'], [])

    def test_refuses_when_proposed_changes_after_approval(self):
        self.approve()
        before = self.current.read_bytes()
        self.proposed_doc['routing']['threshold'] = 0.9
        self.write(self.proposed, self.proposed_doc)
        with self.assertRaises(policy_diff.ApprovalError) as ctx:
            policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW + 1)
        self.assertEqual(ctx.exception.reason, 'hash_mismatch')
        self.assertUntouched(before)
        self.assertFalse(json.loads(self.approval.read_text())['used'])

    def test_refuses_expired_approval(self):
        self.approve(ttl=60)
        before = self.current.read_bytes()
        with self.assertRaises(policy_diff.ApprovalError) as ctx:
            policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW + 61)
        self.assertEqual(ctx.exception.reason, 'expired')
        self.assertUntouched(before)

    def test_refuses_replayed_approval(self):
        self.approve()
        original = self.current.read_bytes()
        policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW + 1)
        self.current.write_bytes(original)
        for bak in self.dir.glob('*.bak'):
            bak.unlink()
        with self.assertRaises(policy_diff.ApprovalError) as ctx:
            policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW + 2)
        self.assertEqual(ctx.exception.reason, 'used')
        self.assertUntouched(original)

    def test_refuses_edited_record_with_overlong_lifetime(self):
        self.approve()
        record = json.loads(self.approval.read_text())
        record['expires_at'] = record['created_at'] + policy_diff.MAX_TTL_SECONDS * 30
        self.approval.write_text(json.dumps(record))
        before = self.current.read_bytes()
        with self.assertRaises(policy_diff.ApprovalError) as ctx:
            policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW + 1)
        self.assertEqual(ctx.exception.reason, 'invalid')
        self.assertUntouched(before)

    def test_refuses_approval_for_a_different_target(self):
        self.approve()
        other = self.dir / 'other.json'
        other.write_bytes(self.current.read_bytes())
        with self.assertRaises(policy_diff.ApprovalError) as ctx:
            policy_diff.apply_proposal(other, self.proposed, self.approval, now=NOW + 1)
        self.assertEqual(ctx.exception.reason, 'invalid')
        self.assertEqual(other.read_bytes(), self.current.read_bytes())

    def test_refuses_missing_approval(self):
        with self.assertRaises(policy_diff.ApprovalError) as ctx:
            policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW)
        self.assertEqual(ctx.exception.reason, 'missing')

    def test_valid_approval_writes_atomically_with_backup_and_consumes(self):
        sha = self.approve()
        original = self.current.read_bytes()
        proposed_bytes = self.proposed.read_bytes()
        with mock.patch('os.replace', wraps=os.replace) as replace:
            result = policy_diff.apply_proposal(self.current, self.proposed, self.approval, now=NOW + 1)
        self.assertEqual(result['diff_sha256'], sha)
        self.assertEqual(self.current.read_bytes(), proposed_bytes)
        targets = [Path(call.args[1]) for call in replace.call_args_list]
        self.assertIn(self.current, targets)
        baks = list(self.dir.glob('*.bak'))
        self.assertEqual(len(baks), 1)
        self.assertRegex(baks[0].name, r'^policy\.json\.\d{8}T\d{6}Z\.bak$')
        self.assertEqual(baks[0].read_bytes(), original)
        self.assertEqual(Path(result['backup']), baks[0])
        record = json.loads(self.approval.read_text())
        self.assertTrue(record['used'])
        self.assertEqual(record['diff_sha256'], sha)
        leftovers = [p.name for p in self.dir.iterdir() if p.name.startswith('.') or p.suffix == '.tmp']
        self.assertEqual(leftovers, [])


class RedactionTests(PolicyDiffBase):
    def test_sensitive_values_are_redacted_in_human_and_json_output(self):
        key_value = 'plain' + 'value' + '42xyz'
        vendor_token = 'gh' + 'p_' + 'Q' * 36
        term = 'Zebra' + 'Codename'
        self.current_doc['workers'] = {'api_' + 'key': key_value, 'note': 'old'}
        self.proposed_doc['workers'] = {'api_' + 'key': key_value + 'b', 'note': 'uses ' + vendor_token,
                                        'auth': {'pass' + 'word': key_value}, 'label': term + ' lane'}
        self.proposed_doc['repos'] = [{'name': 'r', 'tok' + 'en': key_value}]
        self.write(self.current, self.current_doc)
        self.write(self.proposed, self.proposed_doc)
        result = policy_diff.diff_files(self.current, self.proposed, terms=[term])
        outputs = [policy_diff.render_human(result), policy_diff.render_json(result)]
        for text in outputs:
            with self.subTest(text=text[:40]):
                self.assertNotIn(key_value, text)
                self.assertNotIn(vendor_token, text)
                self.assertNotIn(term, text)
                self.assertIn('[REDACTED]', text)
                self.assertIn('/workers/api_key', text)
        # The redacted view still reports that the sensitive field changed.
        self.assertIn('/workers/api_key', [e['path'] for e in result['changed']])

    def test_counting_fields_are_not_mistaken_for_secrets(self):
        self.proposed_doc['pacing'] = {'max_tokens': 4096}
        self.write(self.proposed, self.proposed_doc)
        text = policy_diff.render_human(policy_diff.diff_files(self.current, self.proposed))
        self.assertIn('+ /pacing/max_tokens = 4096', text)

    def test_sensitive_files_are_refused_without_reading(self):
        for name in ('private_terms.txt', '.env', 'id_rsa', 'server.pem'):
            with self.subTest(name=name):
                target = self.dir / name
                with mock.patch.object(Path, 'read_bytes', side_effect=AssertionError('read')):
                    with self.assertRaises(policy_diff.PolicyError):
                        policy_diff.diff_files(target, self.proposed)
                    with self.assertRaises(policy_diff.PolicyError):
                        policy_diff.diff_files(self.current, target)
        self.assertTrue(re.fullmatch(r'\[REDACTED\]', policy_diff.REDACTED))


if __name__ == '__main__':
    unittest.main()
