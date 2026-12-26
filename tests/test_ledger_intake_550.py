"""Ledger intake (#550): offline synthetic fixtures only; no network, no real credentials."""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401  selects this checkout's src before llm_router
from llm_router import ledger_intake as li
from llm_router import scheduler

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
SIGNING = b'synthetic-test-signing-material'
APPROVERS = ('owner-a',)


def job(issue, revision='r1', owner_signer='owner-a', material=SIGNING, signed_revision=None, **kw):
    """A job record whose approval signs the whole record (minus the approval itself)."""
    record = {'type': 'job', 'issue': issue, 'revision': revision}
    record.update(kw)
    record['approval'] = {'owner': owner_signer, 'revision': signed_revision or revision,
                          'sig': li.sign(material, record, owner_signer)}
    return record


class Harness:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = li.Ledger(self.root / 'ledger.jsonl')
        self.claims = li.ClaimStore(self.root / 'claims.json')
        self.started, self.escalated = [], []

    def start(self, record, owner, token):
        self.started.append((record['issue'], owner, token))
        return f'job-{record["issue"]}-{token}'

    def escalate(self, key, kind, message):
        self.escalated.append((key, kind))

    def tick(self, now=NOW, owners=('bot-1', 'bot-2'), known_jobs=None, **kw):
        return li.tick(self.ledger, self.claims, key=SIGNING, approvers=APPROVERS,
                       start=self.start, choose_owner=lambda rec, avail: avail[0] if avail else None,
                       owners=list(owners), now=now, known_jobs=known_jobs, **kw)


class PickupTests(unittest.TestCase):
    def test_approved_job_is_claimed_before_start_and_start_is_written_back(self):
        h = Harness(self)
        h.ledger.append(job(1))
        seen = []

        def start(record, owner, token):
            seen.append(h.claims.get(1, 'r1')['status'])
            return 'job-1'
        h.start = start
        result = h.tick()
        self.assertEqual(seen, ['claimed'])
        claim = h.claims.get(1, 'r1')
        self.assertEqual((claim['status'], claim['job_id'], claim['owner']), ('started', 'job-1', 'bot-1'))
        starts = [e for e in h.ledger.events() if e.get('kind') == 'start']
        self.assertEqual(len(starts), 1)
        self.assertEqual((starts[0]['worker'], starts[0]['job_id']), ('bot-1', 'job-1'))
        self.assertEqual(starts[0]['started_at'], NOW.isoformat())
        self.assertEqual(result['dispatched'], [1])

    def test_missing_forged_wrong_revision_or_unlisted_approver_produce_no_job(self):
        h = Harness(self)
        h.ledger.append({'type': 'job', 'issue': 1, 'revision': 'r1'})
        h.ledger.append(job(2, material=b'other-material'))
        h.ledger.append(job(3, revision='r2', signed_revision='r1'))
        h.ledger.append(job(4, owner_signer='stranger'))
        tampered = job(5)
        tampered['depends_on'] = []  # any field changed after signing breaks the approval
        h.ledger.append(tampered)
        retyped = job(6)
        retyped['issue'] = '6'
        h.ledger.append(retyped)
        h.tick()
        self.assertEqual(h.started, [])
        self.assertEqual(h.claims.all(), {})

    def test_revoke_and_hold_match_across_identifier_types(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.ledger.append({'type': 'revoke', 'issue': '1', 'revision': 'r1'})
        h.ledger.append(job(2))
        h.ledger.append({'type': 'hold', 'issue': '2'})
        h.ledger.append(job(3, depends_on=['2']))
        h.tick()
        self.assertEqual(h.started, [])

    def test_later_record_cannot_clear_a_hold(self):
        h = Harness(self)
        h.ledger.append(job(1, held=True))
        h.ledger.append(job(1, held=False))
        h.tick()
        self.assertEqual(h.started, [])

    def test_revoked_approval_produces_no_job(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.ledger.append({'type': 'revoke', 'issue': 1, 'revision': 'r1'})
        h.tick()
        self.assertEqual(h.started, [])

    def test_approval_rechecked_at_dispatch(self):
        h = Harness(self)
        h.ledger.append(job(1))

        def revoke_between(record):
            h.ledger.append({'type': 'revoke', 'issue': 1, 'revision': 'r1'})
        h.tick(before_start=revoke_between)
        self.assertEqual(h.started, [])
        self.assertEqual(h.claims.get(1, 'r1')['status'], 'cancelled')

    def test_held_and_transitively_held_produce_no_job(self):
        h = Harness(self)
        h.ledger.append(job(1, held=True))
        h.ledger.append(job(2, depends_on=[1]))
        h.ledger.append(job(3, depends_on=[2]))
        h.ledger.append(job(4))
        h.ledger.append({'type': 'hold', 'issue': 4})
        h.ledger.append(job(5))
        h.tick()
        self.assertEqual([s[0] for s in h.started], [5])


class ClaimTests(unittest.TestCase):
    def test_duplicates_are_dispatched_once(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.ledger.append(job(1))
        h.tick()
        h.tick()
        self.assertEqual(len(h.started), 1)

    def test_finished_issue_not_dispatched_for_new_revision(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.tick()
        h.ledger.append(job(1, revision='r2'))
        h.tick(known_jobs={'job-1-1': 'finished'})
        self.assertEqual(len(h.started), 1)

    def test_concurrent_claims_have_one_winner_with_fencing_token(self):
        h = Harness(self)
        other = li.ClaimStore(h.root / 'claims.json')
        first = h.claims.claim(1, 'r1', 'bot-1', NOW)
        second = other.claim(1, 'r1', 'bot-2', NOW)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(first['token'], 1)
        self.assertEqual(other.claim(2, 'r1', 'bot-2', NOW)['token'], 2)

    def test_restart_with_claim_but_no_job_id_blocks_as_unknown(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.claims.claim(1, 'r1', 'bot-1', NOW)  # crash after the claim, before start returned
        restarted = li.ClaimStore(h.root / 'claims.json')
        h.claims = restarted
        result = h.tick(known_jobs={})
        self.assertEqual(restarted.get(1, 'r1')['status'], 'unknown')
        self.assertEqual(h.started, [])
        self.assertIn(1, result['blocked'])

    def test_restart_reconciles_against_real_job_ids(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.ledger.append(job(2))
        h.tick()
        h.claims = li.ClaimStore(h.root / 'claims.json')
        h.tick(known_jobs={'job-1-1': 'running'})
        self.assertEqual(h.claims.get(1, 'r1')['status'], 'running')
        self.assertEqual(h.claims.get(2, 'r1')['status'], 'unknown')
        self.assertEqual(len(h.started), 2)

    def test_reconcile_skipped_without_job_listing(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.tick()
        h.tick(known_jobs=None)
        self.assertEqual(h.claims.get(1, 'r1')['status'], 'started')


class StaleOwnerTests(unittest.TestCase):
    def test_unconfirmed_owner_is_transferred_and_fenced_out(self):
        h = Harness(self)
        h.ledger.append(job(1, owner='bot-1'))
        h.tick()
        offered = h.claims.get(1, 'r1')
        self.assertEqual((offered['status'], offered['owner']), ('offered', 'bot-1'))
        self.assertEqual(h.started, [])
        h.tick(now=NOW + timedelta(minutes=31), pickup_timeout=timedelta(minutes=30))
        moved = h.claims.get(1, 'r1')
        self.assertEqual(moved['owner'], 'bot-2')
        self.assertGreater(moved['token'], offered['token'])
        transfers = [e for e in h.ledger.events() if e.get('kind') == 'transfer']
        self.assertEqual([(t['from'], t['to']) for t in transfers], [('bot-1', 'bot-2')])
        self.assertFalse(h.claims.can_start(1, 'r1', 'bot-1', offered['token']))
        self.assertTrue(h.claims.can_start(1, 'r1', 'bot-2', moved['token']))
        h.ledger.append({'type': 'pickup', 'issue': 1, 'revision': 'r1', 'owner': 'bot-1',
                         'token': offered['token']})
        h.tick(now=NOW + timedelta(minutes=32))
        self.assertEqual(h.started, [])

    def test_confirmed_pickup_starts_with_current_token(self):
        h = Harness(self)
        h.ledger.append(job(1, owner='bot-1'))
        h.tick()
        token = h.claims.get(1, 'r1')['token']
        h.ledger.append({'type': 'pickup', 'issue': 1, 'revision': 'r1', 'owner': 'bot-1', 'token': token})
        h.tick(now=NOW + timedelta(minutes=5))
        self.assertEqual(h.started, [(1, 'bot-1', token)])


class WriteBackTests(unittest.TestCase):
    def test_completion_is_idempotent_and_routine_goes_only_to_ledger(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.tick()
        details = {'branch': 'feat/x', 'commit': 'abc1234', 'pr': 7, 'tests': 'OK'}
        first = li.record_result(h.ledger, h.claims, 1, 'r1', 'completion', details, NOW, h.escalate)
        second = li.record_result(h.ledger, h.claims, 1, 'r1', 'completion', details, NOW, h.escalate)
        self.assertEqual(first['id'], second['id'])
        done = [e for e in h.ledger.events() if e.get('kind') == 'completion']
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]['pr'], 7)
        self.assertEqual(h.escalated, [])
        self.assertEqual(h.claims.get(1, 'r1')['status'], 'finished')

    def test_failure_and_blocker_escalate_to_runner_owner_once(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.tick()
        for _ in range(2):
            li.record_result(h.ledger, h.claims, 1, 'r1', 'failure', {'reason': 'tests failed'}, NOW,
                             h.escalate)
            li.record_result(h.ledger, h.claims, 1, 'r1', 'blocker', {'reason': 'needs input'}, NOW,
                             h.escalate)
        self.assertEqual(sorted(k for _, k in h.escalated), ['blocker', 'failure'])

    def test_privacy_unknown_fields_dropped_and_secret_shapes_redacted(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.tick()
        shaped = 'sk-' + 'x' * 24
        li.record_result(h.ledger, h.claims, 1, 'r1', 'failure',
                         {'reason': 'saw ' + shaped, 'prompt': 'private text', 'local_path': '/somewhere'},
                         NOW, h.escalate)
        raw = (h.root / 'ledger.jsonl').read_text()
        self.assertNotIn(shaped, raw)
        self.assertNotIn('private text', raw)
        self.assertNotIn('/somewhere', raw)


class WakeTests(unittest.TestCase):
    BOTS = {'bot-1': {'instant': True}, 'bot-2': {'instant': False}}

    def test_wakes_only_addressed_bot(self):
        event = {'channel': 'notify', 'to': 'bot-1', 'author': 'bot-2'}
        self.assertEqual(li.route(event, self.BOTS), {'wake': ['bot-1'], 'deferred': []})

    def test_ledger_memory_and_own_writes_wake_no_one(self):
        for event in ({'channel': 'ledger', 'to': 'bot-1', 'author': 'router'},
                      {'channel': 'memory', 'to': 'bot-1', 'author': 'router'},
                      {'channel': 'notify', 'to': 'bot-1', 'author': 'bot-1'},
                      {'channel': 'notify', 'author': 'router'}):
            self.assertEqual(li.route(event, self.BOTS)['wake'], [])

    def test_bot_without_instant_notifications_waits_for_next_check(self):
        event = {'channel': 'notify', 'to': 'bot-2', 'author': 'router'}
        self.assertEqual(li.route(event, self.BOTS), {'wake': [], 'deferred': ['bot-2']})

    def test_completion_while_bot_offline_is_seen_at_next_check(self):
        h = Harness(self)
        h.ledger.append(job(1))
        h.tick()
        cursor = len(h.ledger.read())
        li.record_result(h.ledger, h.claims, 1, 'r1', 'completion', {'branch': 'b', 'tests': 'OK'}, NOW,
                         h.escalate, to='bot-2')
        pending, new_cursor = li.next_check(h.ledger, 'bot-2', cursor)
        self.assertEqual([e['kind'] for e in pending], ['completion'])
        self.assertEqual(li.next_check(h.ledger, 'bot-2', new_cursor)[0], [])


class SchedulerHookTests(unittest.TestCase):
    def test_disabled_by_default_does_nothing(self):
        self.assertEqual(scheduler.ledger_tick({}, NOW), {'enabled': False})
        self.assertEqual(scheduler.ledger_tick({'scheduler': {'ledger': {'path': 'x'}}}, NOW),
                         {'enabled': False})

    def test_enabled_hook_runs_one_intake_pass(self):
        h = Harness(self)
        h.ledger.append(job(1))
        cfg = {'enabled': True, 'path': str(h.root / 'ledger.jsonl'),
               'claims': str(h.root / 'claims.json'), 'approvers': list(APPROVERS)}
        policy = {'scheduler': {'ledger': cfg}}
        result = scheduler.ledger_tick(policy, NOW, key=SIGNING, start=h.start, owners=['bot-1'])
        self.assertEqual(result['dispatched'], [1])
        self.assertEqual(h.started, [(1, 'bot-1', 1)])
        event = scheduler.ledger_result(policy, 1, 'r1', 'failure', {'reason': 'tests failed'}, NOW,
                                        escalate=h.escalate)
        self.assertEqual(event['kind'], 'failure')
        self.assertEqual(h.escalated, [(event['id'], 'failure')])
        self.assertIsNone(scheduler.ledger_result({}, 1, 'r1', 'failure', {}, NOW, escalate=h.escalate))

    def test_enabled_without_signing_material_blocks(self):
        cfg = {'enabled': True, 'path': 'unused', 'claims': 'unused', 'approvers': ['owner-a']}
        result = scheduler.ledger_tick({'scheduler': {'ledger': cfg}}, NOW, key=None,
                                       start=lambda *a: None, owners=['bot-1'])
        self.assertEqual(result, {'enabled': True, 'blocked': 'no_signing_material'})


if __name__ == '__main__':
    unittest.main()
