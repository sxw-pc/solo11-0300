"""Receiver-side thermometer swap (handoff) acceptance tests.

The worked journey is 0..12 on the transport scale with max sample spacing 3:
monitor A holds qualified transport-scale readings at 0, 3, 6; monitor B
stamps its own clock at 4, 7, 10 and delivered sync credentials only bound
its lag to 1 or 2 ticks; the handoff may be at transport tick 5 or 6; B's
first sample is over temperature.  The tests pin every clause of the handoff
acceptance contract, including the no-legal-chain sorted-splice
counterexample and late-supplement verdict immutability.
"""

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workflowdesk import GROUPS, open_store
from workflowdesk.condition import naive_splice_assessment

FIXTURES = Path(__file__).resolve().parent.parent / 'workflowdesk' / 'fixtures'
LIMITS = dict(opens=0, closes=12, minimum=4, maximum=6, max_gap=3)


def command(key, op, **args):
    return {'id': key, 'op': op, 'args': args}


def canonical_seed(store):
    """Workflow instance plus the two calibrated batches and sync credentials."""
    store.load(FIXTURES / 'transit-setup.jsonl')
    store.apply(command('cal-a', 'register_monitor', monitor='thermometer-a',
                        opens=0, closes=12, shift=0))
    store.apply(command('a-0', 'read_monitor', calibration='cal-a', at=0, raw=5))
    store.apply(command('a-3', 'read_monitor', calibration='cal-a', at=3, raw=5))
    store.apply(command('a-6', 'read_monitor', calibration='cal-a', at=6, raw=6))
    store.apply(command('cal-b', 'register_monitor', monitor='thermometer-b',
                        opens=0, closes=12, shift=0))
    store.apply(command('b-first', 'read_monitor', calibration='cal-b', at=4, raw=9))
    store.apply(command('b-second', 'read_monitor', calibration='cal-b', at=7, raw=5))
    store.apply(command('b-third', 'read_monitor', calibration='cal-b', at=10, raw=5))
    store.apply(command('sync-b-cred', 'register_clock_sync', calibration='cal-b',
                        slow_offsets=[1, 2], authority='credential'))
    store.apply(command('sync-b-orig', 'register_clock_sync', calibration='cal-b',
                        slow=1, authority='original'))


def original_handoff():
    return command('handoff-orig', 'register_handoff', instance='folio-17',
                   old_calibration='cal-a', new_calibration='cal-b',
                   handoff_times=[6], clock_sync='sync-b-orig', authority='original',
                   evidence=['trusted-original-paper'])


def credential_handoff():
    return command('handoff-cred', 'register_handoff', instance='folio-17',
                    old_calibration='cal-a', new_calibration='cal-b',
                    handoff_times=[5, 6], clock_sync='sync-b-cred', authority='evidence',
                    evidence=['swap-a-side', 'swap-b-side'])


class HandoffAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'handoff.sqlite'
        self.store = open_store(self.path)
        self.addCleanup(self.store.close)

    def apply(self, *items):
        return [self.store.apply(item) for item in items]

    def code(self, item, expected):
        result = self.store.apply(item)
        self.assertEqual((result['status'], result['code']), ('rejected', expected), result)
        return result

    def table(self, name):
        return self.store.read_state()[name]

    def test_trusted_original_pins_slow_one_and_handoff_six_for_full_release(self):
        canonical_seed(self.store)
        self.apply(original_handoff())
        verdict = self.store.apply(command('accept-full', 'accept_handoff',
                                           instance='folio-17', handoff='handoff-orig', **LIMITS))
        self.assertEqual(verdict['decision'], 'release')
        self.assertEqual(verdict['outcome'], 'within_limits')
        self.assertTrue(verdict['can_unload'] and verdict['unloadable'])
        self.assertEqual(verdict['chain_count'], 1)
        chain = verdict['chains'][0]
        self.assertEqual((chain['slow'], chain['handoff_at'], chain['outcome']), (1, 6, 'within_limits'))
        self.assertEqual(chain['effective_evidence'], ['a-0', 'a-3', 'a-6', 'b-second', 'b-third'])
        # The hot B sample maps to transport tick 5, before the tick-6 handoff:
        # it is outside B's effective takeover but stays in the archive.
        self.assertEqual(
            [e for e in verdict['excluded_evidence'] if e['reading'] == 'b-first'],
            [{'reading': 'b-first', 'meter': 'B', 'local_at': 4, 'transport_at': 5,
              'reason': 'before_handoff_responsibility'}])
        self.assertEqual(verdict['quarantine'], [])
        self.assertEqual(verdict['intervals'], [])
        self.assertEqual(verdict['accepted_intervals'], [{'start': 0, 'end': 12}])
        readings = {row['id']: row for row in self.table('monitor_readings')}
        self.assertEqual(set(readings), {'a-0', 'a-3', 'a-6', 'b-first', 'b-second', 'b-third'})
        self.assertEqual(readings['b-first']['temperature'], 9)
        row = next(r for r in self.table('handoff_verdicts') if r['id'] == 'accept-full')
        self.assertEqual(row['decision'], 'release')
        self.assertTrue(self.store.audit()['verified'])

    def test_uncertain_credentials_sign_partial_with_shortest_quarantine_interval(self):
        canonical_seed(self.store)
        self.apply(credential_handoff())
        verdict = self.store.apply(command('accept-partial', 'accept_handoff',
                                           instance='folio-17', handoff='handoff-cred', **LIMITS))
        self.assertEqual(verdict['decision'], 'partial')
        self.assertFalse(verdict['can_unload'])
        self.assertEqual([(c['slow'], c['handoff_at'], c['outcome']) for c in verdict['chains']],
                         [(1, 5, 'excursion'), (1, 6, 'within_limits'),
                          (2, 5, 'excursion'), (2, 6, 'excursion')])
        # The shortest interval covering every possible position of the archived
        # hot sample (transport 5 under slow=1, transport 6 under slow=2) is [5, 6].
        self.assertEqual(len(verdict['quarantine']), 1)
        region = verdict['quarantine'][0]
        self.assertEqual((region['start'], region['end']), (5, 6))
        self.assertEqual(region['reading'], 'b-first')
        self.assertIn('slow=1|handoff=5', region['chains'])
        self.assertIn('slow=2|handoff=6', region['chains'])
        self.assertEqual((verdict['shortest_quarantine']['start'],
                          verdict['shortest_quarantine']['end']), (5, 6))
        # Confirmed-qualified spans enter storage on both sides of the band.
        self.assertEqual(verdict['accepted_intervals'],
                         [{'start': 0, 'end': 5}, {'start': 6, 'end': 12}])
        # Only the (slow=1, handoff=6) chain is a fully releasable explanation,
        # exactly the one the trusted original later confirms.
        self.assertEqual(verdict['release_candidates'],
                         [{'slow': 1, 'handoff_at': 6, 'chain': 'slow=1|handoff=6'}])
        good_chain = verdict['chains'][1]
        self.assertEqual(good_chain['outcome'], 'within_limits')
        self.assertIn('b-first', [e['reading'] for e in good_chain['excluded']])
        for index in (0, 2, 3):
            self.assertIn('b-first', verdict['chains'][index]['effective_evidence'])
        self.assertTrue(self.store.audit()['verified'])

    def test_inline_candidate_sets_drive_the_same_decision(self):
        canonical_seed(self.store)
        release = self.store.apply(command('accept-inline-release', 'accept_handoff',
                                           instance='folio-17', old_calibration='cal-a',
                                           new_calibration='cal-b', slow_offsets=[1],
                                           handoff_times=[6], **LIMITS))
        self.assertEqual(release['decision'], 'release')
        self.assertIn('b-first', [e['reading'] for e in release['excluded_evidence']])
        partial = self.store.apply(command('accept-inline-partial', 'accept_handoff',
                                           instance='folio-17', old_calibration='cal-a',
                                           new_calibration='cal-b', slow_offsets=[1, 2],
                                           handoff_times=[5, 6], **LIMITS))
        self.assertEqual(partial['decision'], 'partial')
        self.assertEqual((partial['quarantine'][0]['start'], partial['quarantine'][0]['end']), (5, 6))

    def test_effective_post_handoff_excursion_is_reported_as_excursion_with_interval(self):
        canonical_seed(self.store)
        at_five = self.store.apply(command('accept-hot-at-five', 'accept_handoff',
                                           instance='folio-17', old_calibration='cal-a',
                                           new_calibration='cal-b', slow_offsets=[1],
                                           handoff_times=[5], **LIMITS))
        self.assertEqual(at_five['decision'], 'excursion')
        self.assertEqual(at_five['outcome'], 'excursion')
        self.assertFalse(at_five['can_unload'])
        defect = at_five['intervals'][0]
        self.assertEqual((defect['kind'], defect['start'], defect['reading']),
                         ('excursion', 5, 'b-first'))
        self.assertIn('b-first', at_five['chains'][0]['effective_evidence'])
        at_six = self.store.apply(command('accept-hot-at-six', 'accept_handoff',
                                          instance='folio-17', old_calibration='cal-a',
                                          new_calibration='cal-b', slow_offsets=[2],
                                          handoff_times=[6], **LIMITS))
        self.assertEqual(at_six['decision'], 'excursion')
        self.assertEqual(at_six['intervals'][0]['start'], 6)

    def test_all_allowed_handoffs_leaving_oversized_gap_gives_insufficient_evidence(self):
        self.store.load(FIXTURES / 'transit-setup.jsonl')
        self.apply(command('ca-sparse', 'register_monitor', monitor='A-sparse',
                           opens=0, closes=12, shift=0))
        self.apply(command('a-only-zero', 'read_monitor', calibration='ca-sparse', at=0, raw=5))
        self.apply(command('cb-regular', 'register_monitor', monitor='B-regular',
                           opens=0, closes=12, shift=0))
        for key, at in (('br-1', 3), ('br-2', 6), ('br-3', 9)):
            self.apply(command(key, 'read_monitor', calibration='cb-regular', at=at, raw=5))
        self.apply(command('sync-sparse', 'register_clock_sync', calibration='cb-regular',
                           slow_offsets=[1, 2]))
        self.apply(command('handoff-sparse', 'register_handoff', instance='folio-17',
                           old_calibration='ca-sparse', new_calibration='cb-regular',
                           handoff_times=[5, 6], clock_sync='sync-sparse'))
        verdict = self.store.apply(command('accept-sparse', 'accept_handoff',
                                           instance='folio-17', handoff='handoff-sparse', **LIMITS))
        self.assertEqual(verdict['decision'], 'insufficient_evidence')
        self.assertTrue(all(c['outcome'] == 'gap' for c in verdict['chains']))
        starts = {(iv['start'], iv['end']) for iv in verdict['blocked_intervals']
                  if iv['kind'] == 'gap'}
        self.assertIn((0, 6), starts)
        # A single pinned chain with the same defect names the exact break span.
        single = self.store.apply(command('accept-sparse-single', 'accept_handoff',
                                          instance='folio-17', old_calibration='ca-sparse',
                                          new_calibration='cb-regular', slow_offsets=[0],
                                          handoff_times=[6], **LIMITS))
        self.assertEqual(single['decision'], 'insufficient_evidence')
        self.assertEqual(single['intervals'][0], {
            'kind': 'gap', 'start': 0, 'end': 6, 'length': 6, 'limit': 3,
            'chain': 'slow=0|handoff=6', 'segment': 'old', 'meter': 'A'})

    def test_naive_sorted_splice_counterexample_has_no_legal_handoff_chain(self):
        self.store.load(FIXTURES / 'transit-setup.jsonl')
        # The conventional splice sorts A's transport stamp 0 together with B's
        # raw local stamps 3, 6, 9: a perfectly regular every-three-tick stream.
        self.apply(command('cx-a', 'register_monitor', monitor='A-counter',
                           opens=0, closes=12, shift=0))
        self.apply(command('cx-a0', 'read_monitor', calibration='cx-a', at=0, raw=5))
        self.apply(command('cx-b', 'register_monitor', monitor='B-counter',
                           opens=0, closes=12, shift=0))
        for key, at in (('cx-b1', 3), ('cx-b2', 6), ('cx-b3', 9)):
            self.apply(command(key, 'read_monitor', calibration='cx-b', at=at, raw=5))
        self.apply(command('cx-sync', 'register_clock_sync', calibration='cx-b',
                           slow_offsets=[1, 2], authority='credential'))
        self.apply(command('cx-handoff', 'register_handoff', instance='folio-17',
                           old_calibration='cx-a', new_calibration='cx-b',
                           handoff_times=[5, 6], clock_sync='cx-sync',
                           evidence=['cx-pair-a', 'cx-pair-b']))

        a_rows = [dict(r) for r in self.store.db.execute(
            'SELECT id,at,temperature FROM monitor_readings WHERE calibration=?', ('cx-a',))]
        b_rows = [dict(r) for r in self.store.db.execute(
            'SELECT id,at,temperature FROM monitor_readings WHERE calibration=?', ('cx-b',))]
        naive = naive_splice_assessment(a_rows, b_rows, 0, 12, 4, 6, 3)
        self.assertEqual(naive['outcome'], 'within_limits')
        self.assertEqual(naive['spine'], [0, 3, 6, 9, 12])
        self.assertEqual(naive['gaps'], [])

        legal = self.store.apply(command('cx-accept', 'accept_handoff',
                                          instance='folio-17', handoff='cx-handoff', **LIMITS))
        self.assertEqual(legal['decision'], 'insufficient_evidence')
        self.assertTrue(all(c['outcome'] == 'gap' for c in legal['chains']))
        # Every legal chain leaves A alone over [0, h] with a 5/6-tick break:
        # the naive interleaving borrows B's stamps that legally belong to the
        # new monitor's post-handoff responsibility after clock conversion.
        region = legal['blocked_intervals'][0]
        self.assertEqual((region['kind'], region['start'], region['end']), ('gap', 0, 6))
        self.assertTrue(self.store.audit()['verified'])

    def test_late_reading_after_old_release_creates_new_verdict_but_old_release_replays(self):
        canonical_seed(self.store)
        # The old batch was already released on the strength of a pair of
        # handoff evidence (A-side and B-side transfer confirmations) that
        # pinned the (slow=1, handoff=6) chain at that time.
        self.store.apply(command('handoff-old-pair', 'register_handoff', instance='folio-17',
                                 old_calibration='cal-a', new_calibration='cal-b',
                                 handoff_times=[6], clock_sync='sync-b-orig',
                                 authority='evidence',
                                 evidence=['handoff-a-confirm', 'handoff-b-confirm']))
        old_command = command('accept-old', 'accept_handoff', instance='folio-17',
                              handoff='handoff-old-pair', **LIMITS)
        old_verdict = self.store.apply(old_command)
        self.assertEqual(old_verdict['decision'], 'release')
        self.assertEqual(old_verdict['handoff_record'], 'handoff-old-pair')
        old_row = next(r for r in self.table('handoff_verdicts') if r['id'] == 'accept-old')
        old_result_snapshot = old_row['result']

        # Driver legally submits a late reading and the workbench is reopened.
        self.store.close()
        self.store = open_store(self.path)
        self.addCleanup(self.store.close)
        late = self.store.apply(command('b-late-hot', 'read_monitor', calibration='cal-b',
                                        at=9, raw=9))
        self.assertEqual(late['status'], 'reading_recorded')
        self.assertEqual(late['temperature'], 9)

        # Re-submitting the original acceptance command id returns the original
        # verdict computed against the then-available evidence.
        replay = self.store.apply(old_command)
        self.assertEqual(replay['decision'], 'release')
        self.assertEqual(replay['id'], 'accept-old')

        recheck = self.store.apply(command('accept-recheck', 'accept_handoff',
                                           instance='folio-17', handoff='handoff-old-pair', **LIMITS))
        self.assertEqual(recheck['decision'], 'excursion')
        self.assertIn('b-late-hot', recheck['evidence'])
        self.assertEqual(recheck['intervals'][0]['reading'], 'b-late-hot')
        self.assertEqual(recheck['intervals'][0]['start'], 10)  # local 9 + slow 1

        rows = {r['id']: r for r in self.table('handoff_verdicts')}
        self.assertEqual(rows['accept-old']['decision'], 'release')
        self.assertEqual(rows['accept-old']['result'], old_result_snapshot)
        self.assertEqual(rows['accept-recheck']['decision'], 'excursion')
        audit = self.store.audit()
        self.assertTrue(audit['verified'])
        self.assertEqual(audit['changed'], [])
        order = [r['id'] for r in self.store.db.execute('SELECT id FROM command_log ORDER BY seq')]
        self.assertLess(order.index('accept-old'), order.index('b-late-hot'))
        self.assertLess(order.index('b-late-hot'), order.index('accept-recheck'))

    def test_late_calibration_can_only_form_a_new_reacceptance(self):
        canonical_seed(self.store)
        self.apply(original_handoff())
        first = self.store.apply(command('accept-batch-one', 'accept_handoff',
                                          instance='folio-17', handoff='handoff-orig', **LIMITS))
        self.assertEqual(first['decision'], 'release')
        # A legally registered late calibration (a re-calibrated replacement
        # batch) arrives after the first release.
        self.store.apply(command('cal-late', 'register_monitor', monitor='thermometer-b-recal',
                                 opens=0, closes=12, shift=0))
        self.store.apply(command('late-b1', 'read_monitor', calibration='cal-late', at=7, raw=5))
        self.store.apply(command('late-b2', 'read_monitor', calibration='cal-late', at=10, raw=5))
        recheck = self.store.apply(command('accept-late-batch', 'accept_handoff',
                                           instance='folio-17', old_calibration='cal-a',
                                           new_calibration='cal-late', slow_offsets=[1],
                                           handoff_times=[6], **LIMITS))
        self.assertEqual(recheck['decision'], 'release')
        self.assertEqual(recheck['new_calibration'], 'cal-late')
        verdicts = {r['id']: r['decision'] for r in self.table('handoff_verdicts')}
        self.assertEqual(verdicts, {'accept-batch-one': 'release', 'accept-late-batch': 'release'})
        old_result = next(r for r in self.table('handoff_verdicts')
                          if r['id'] == 'accept-batch-one')['result']
        self.assertNotIn('cal-late', old_result)
        self.assertTrue(self.store.audit()['verified'])

    def test_evidence_chain_validation_rejects_illegal_records(self):
        canonical_seed(self.store)
        self.code(command('bad-original-sync', 'register_clock_sync', calibration='cal-b',
                          slow_offsets=[1, 2], authority='original'),
                  'original_requires_single_offset')
        self.code(command('bad-sync-cal', 'register_clock_sync', calibration='nope', slow=[1]),
                  'unknown_calibration')
        self.code(command('bad-handoff-same', 'register_handoff', instance='folio-17',
                          old_calibration='cal-a', new_calibration='cal-a',
                          handoff_times=[6]), 'same_calibration')
        # sync-b-orig belongs to cal-b; a sync registered for cal-a must not
        # back a handoff whose new monitor is cal-b.
        self.store.apply(command('sync-a', 'register_clock_sync', calibration='cal-a', slow=[0]))
        self.code(command('bad-handoff-sync2', 'register_handoff', instance='folio-17',
                          old_calibration='cal-a', new_calibration='cal-b',
                          handoff_times=[6], clock_sync='sync-a'),
                  'clock_sync_calibration_mismatch')
        self.code(command('bad-accept-record', 'accept_handoff', instance='folio-17',
                          handoff='no-such-record', **LIMITS), 'unknown_handoff_record')
        self.code(command('bad-accept-boundary', 'accept_handoff', instance='folio-17',
                          old_calibration='cal-a', new_calibration='cal-b', slow_offsets=[1],
                          handoff_times=[12], **LIMITS), 'handoff_outside_journey')
        self.code(command('bad-accept-offset', 'accept_handoff', instance='folio-17',
                          old_calibration='cal-a', new_calibration='cal-b',
                          handoff_times=[6], **LIMITS), 'clock_offset_unknown')
        self.code(command('bad-handoff-authority', 'register_handoff', instance='folio-17',
                          old_calibration='cal-a', new_calibration='cal-b',
                          handoff_times=[6], authority='bogus'), 'invalid_handoff_authority')

    def test_acceptance_fixture_files_encode_partial_then_full_and_audit(self):
        with closing(open_store(self.path.parent / 'acceptance-fixture.sqlite')) as store:
            store.load(FIXTURES / 'acceptance-setup.jsonl')
            normal = store.load(FIXTURES / 'acceptance-normal.jsonl', GROUPS['acceptance'])
            self.assertEqual([r['status'] for r in normal],
                             ['handoff_registered', 'handoff_accepted',
                              'handoff_registered', 'handoff_accepted'])
            partial, full = normal[1], normal[3]
            self.assertEqual(partial['decision'], 'partial')
            self.assertEqual((partial['quarantine'][0]['start'],
                              partial['quarantine'][0]['end']), (5, 6))
            self.assertEqual(full['decision'], 'release')
            self.assertTrue(store.audit()['verified'])
            failure = store.load(FIXTURES / 'acceptance-failure.jsonl', GROUPS['acceptance'])
            self.assertTrue(any(r['status'] == 'rejected' for r in failure))
            self.assertTrue(store.audit()['verified'])

    def test_reports_are_json_serializable_for_persistence(self):
        canonical_seed(self.store)
        self.apply(credential_handoff())
        verdict = self.store.apply(command('accept-json', 'accept_handoff',
                                           instance='folio-17', handoff='handoff-cred', **LIMITS))
        encoded = json.dumps(verdict, sort_keys=True)
        self.assertIn('"decision": "partial"', encoded)
        row = next(r for r in self.table('handoff_verdicts') if r['id'] == 'accept-json')
        self.assertEqual(json.loads(row['result'])['decision'], 'partial')


if __name__ == '__main__':
    unittest.main()
