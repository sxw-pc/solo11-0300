import itertools
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from workflowdesk import open_store

PACK_STEPS = {
    'pack': {'kind': 'effect', 'provider': 'case-shop', 'action': 'pack',
             'undo': 'unpack', 'next': 'done'},
    'done': {'kind': 'end', 'outcome': 'complete'},
}


class GroupBookingTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'group.sqlite'
        self.store = open_store(self.path)
        self.addCleanup(self.store.close)

    def apply(self, key, op, **args):
        return self.store.apply({'id': key, 'op': op, 'args': args})

    def state(self, table):
        return self.store.read_state()[table]

    def publish_packing(self, *instances):
        self.apply('publish-packing', 'publish', family='packing', version=1,
                   start='pack', required=[], steps=PACK_STEPS)
        for index, name in enumerate(instances):
            self.apply(f'start-{name}', 'start', instance=name,
                       family='packing', version=1, at=1, data={})

    def publish_acceptance_windows(self):
        # Adjacent, non-overlapping early and late windows with one seat each.
        self.apply('window-early', 'publish_window', window='early', desk='A',
                   opens=3, closes=5, seats=1)
        self.apply('window-late', 'publish_window', window='late', desk='A',
                   opens=5, closes=7, seats=1)

    def group_orders(self):
        # jia can only reach the early window; yi can reach either window.
        return [
            {'instance': 'jia', 'visit': 1, 'windows': ['early']},
            {'instance': 'yi', 'visit': 1, 'windows': ['early', 'late']},
        ]

    def test_full_group_arrives_together_for_every_input_order(self):
        self.publish_packing('jia', 'yi')
        self.publish_acceptance_windows()
        for number, permutation in enumerate(itertools.permutations(self.group_orders())):
            with self.subTest(order=[item['instance'] for item in permutation]), \
                    closing(open_store(':memory:')) as probe:
                probe.apply({'id': 'p', 'op': 'publish', 'args': {
                    'family': 'packing', 'version': 1, 'start': 'pack',
                    'required': [], 'steps': PACK_STEPS}})
                for name in ('jia', 'yi'):
                    probe.apply({'id': f's-{name}', 'op': 'start', 'args': {
                        'instance': name, 'family': 'packing',
                        'version': 1, 'at': 1, 'data': {}}})
                probe.apply({'id': 'we', 'op': 'publish_window', 'args': {
                    'window': 'early', 'desk': 'A', 'opens': 3, 'closes': 5, 'seats': 1}})
                probe.apply({'id': 'wl', 'op': 'publish_window', 'args': {
                    'window': 'late', 'desk': 'A', 'opens': 5, 'closes': 7, 'seats': 1}})
                preview = probe.apply({'id': f'pv-{number}', 'op': 'preview_group', 'args': {
                    'at': 2, 'require_all': True, 'orders': list(permutation)}})
                self.assertTrue(preview['feasible'])
                seats = {item['instance']: item['window'] for item in preview['seated']}
                self.assertEqual(seats, {'jia': 'early', 'yi': 'late'})
                verdict = probe.apply({'id': f'cf-{number}', 'op': 'book_group', 'args': {
                    'at': 2, 'require_all': True, 'orders': list(permutation)}})
                self.assertEqual(verdict['status'], 'group_booked')
                seats = {item['instance']: item['window'] for item in verdict['seated']}
                self.assertEqual(seats, {'jia': 'early', 'yi': 'late'})
                self.assertEqual(verdict['unseated'], [])

    def test_acceptance_full_group_seats_jia_early_and_yi_late(self):
        # An already confirmed booking lives at a different desk and must survive.
        self.publish_packing('jia', 'yi', 'legacy')
        self.apply('window-legacy', 'publish_window', window='oldwin', desk='B',
                   opens=3, closes=5, seats=1)
        self.apply('legacy-book', 'book_desk', window='oldwin', instance='legacy',
                   visit=1, at=2)
        self.apply('legacy-checkin', 'check_in', booking='legacy-book', at=3)
        self.publish_acceptance_windows()

        for order in (self.group_orders(), list(reversed(self.group_orders()))):
            preview = self.apply(f'preview-{order[0]["instance"]}', 'preview_group',
                                 at=2, require_all=True, orders=order)
            self.assertTrue(preview['feasible'])
            self.assertEqual({item['instance']: item['window'] for item in preview['seated']},
                             {'jia': 'early', 'yi': 'late'})
        verdict = self.apply('group-confirm', 'book_group', at=2,
                             require_all=True, orders=self.group_orders())
        self.assertEqual(verdict['status'], 'group_booked')
        seats = {item['instance']: item['window'] for item in verdict['seated']}
        self.assertEqual(seats, {'jia': 'early', 'yi': 'late'})
        rows = {row['id']: (row['work_window'], row['state'])
                for row in self.state('desk_bookings')}
        # The old confirmed seat is untouched and the group holds both new seats.
        self.assertEqual(rows['legacy-book'], ('oldwin', 'used'))
        self.assertEqual(rows['group-confirm.jia'], ('early', 'held'))
        self.assertEqual(rows['group-confirm.yi'], ('late', 'held'))

    def test_confirmation_survives_restart_and_audit_against_original_desk_table(self):
        self.test_acceptance_full_group_seats_jia_early_and_yi_late()
        before = self.store.read_state()
        self.store.close()
        with closing(open_store(self.path)) as reopened:
            self.assertTrue(reopened.audit()['verified'])
            after = reopened.read_state()
            self.assertEqual(before['work_windows'], after['work_windows'])
            self.assertEqual(before['desk_bookings'], after['desk_bookings'])
        self.store = open_store(self.path)
        self.addCleanup(self.store.close)

    def test_stale_preview_is_readjudicated_and_never_half_seats(self):
        self.publish_packing('jia', 'yi', 'rusher')
        self.publish_acceptance_windows()
        preview = self.apply('preview', 'preview_group', at=2,
                             require_all=True, orders=self.group_orders())
        self.assertTrue(preview['feasible'])
        # A second connection normally takes the last seat of the late window.
        with closing(open_store(self.path)) as other:
            stolen = other.apply({'id': 'steal', 'op': 'book_desk', 'args': {
                'window': 'late', 'instance': 'rusher', 'visit': 1, 'at': 2}})
        self.assertEqual(stolen['status'], 'desk_booked')
        # The earlier preview is not a reservation: the group is refused as a whole.
        verdict = self.apply('late-confirm', 'book_group', at=2,
                             require_all=True, orders=self.group_orders())
        self.assertEqual((verdict['status'], verdict['code']),
                         ('rejected', 'desk_group_unmatched'))
        rows = {row['id']: row['state'] for row in self.state('desk_bookings')}
        self.assertNotIn('late-confirm.jia', rows)
        self.assertNotIn('late-confirm.yi', rows)
        self.assertEqual(rows, {'steal': 'held'})
        self.assertTrue(self.store.audit()['verified'])

    def test_two_connections_never_oversell_the_last_seat(self):
        self.publish_packing('jia', 'yi', 'rusher')
        self.publish_acceptance_windows()
        self.apply('preview', 'preview_group', at=2,
                  require_all=True, orders=self.group_orders())
        barrier = Barrier(2)

        def submit(item):
            with closing(open_store(self.path)) as connection:
                barrier.wait(timeout=5)
                return connection.apply(item)

        steal = {'id': 'steal', 'op': 'book_desk', 'args': {
            'window': 'late', 'instance': 'rusher', 'visit': 1, 'at': 2}}
        confirm = {'id': 'race-confirm', 'op': 'book_group', 'args': {
            'at': 2, 'require_all': True, 'orders': self.group_orders()}}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(submit, steal)
            second = pool.submit(submit, confirm)
            steal_result, group_result = first.result(), second.result()
        winners = [result['status'] for result in (steal_result, group_result)]
        # Exactly one contender gets the contested capacity; the loser is refused,
        # and whichever side wins the window never exceeds its single seat.
        self.assertEqual(len([status for status in winners if status == 'rejected']), 1)
        self.assertEqual(len([status for status in winners
                              if status in ('desk_booked', 'group_booked')]), 1)
        if group_result['status'] == 'group_booked':
            self.assertEqual(steal_result['code'], 'desk_window_full')
        else:
            self.assertEqual(group_result['code'], 'desk_group_unmatched')
        occupied = {}
        for row in self.state('desk_bookings'):
            if row['state'] in ('held', 'used'):
                occupied.setdefault(row['work_window'], 0)
                occupied[row['work_window']] += 1
        self.assertTrue(all(count <= 1 for count in occupied.values()))
        self.assertTrue(self.store.audit()['verified'])

    def test_best_effort_seats_only_orders_that_can_catch_the_bus(self):
        self.publish_packing('jia', 'yi', 'rusher')
        self.publish_acceptance_windows()
        # Only the early seat remains once another connection claims the late one.
        self.assertEqual(self.apply('take-late', 'book_desk', window='late',
                                    instance='rusher', visit=1, at=2)['status'], 'desk_booked')
        orders = [
            {'instance': 'yi', 'visit': 1, 'windows': ['early', 'late']},
            {'instance': 'jia', 'visit': 1, 'windows': ['early']},
        ]
        preview = self.apply('best-preview', 'preview_group', at=2,
                             require_all=False, orders=orders)
        self.assertFalse(preview['feasible'])
        self.assertEqual([item['instance'] for item in preview['seated']], ['yi'])
        self.assertEqual(preview['seated'][0]['window'], 'early')
        self.assertEqual([item['instance'] for item in preview['unseated']], ['jia'])
        verdict = self.apply('best-confirm', 'book_group', at=2,
                             require_all=False, orders=orders)
        self.assertEqual(verdict['status'], 'group_partially_booked')
        self.assertEqual([(item['instance'], item['window']) for item in verdict['seated']],
                         [('yi', 'early')])
        self.assertEqual([item['instance'] for item in verdict['unseated']], ['jia'])
        rows = {row['id']: row['work_window'] for row in self.state('desk_bookings')}
        self.assertEqual(rows['best-confirm.yi'], 'early')
        self.assertNotIn('best-confirm.jia', rows)

    def test_preview_holds_nothing_and_tracks_remaining_capacity(self):
        self.publish_packing('jia', 'yi')
        self.publish_acceptance_windows()
        first = self.apply('preview-one', 'preview_group', at=2,
                           require_all=True, orders=self.group_orders())
        second = self.apply('preview-two', 'preview_group', at=2,
                            require_all=True, orders=self.group_orders())

        def proposal(result):
            return {item['instance']: item['window'] for item in result['seated']}

        self.assertEqual(proposal(first), proposal(second))
        self.assertEqual(first['feasible'], second['feasible'])
        self.assertEqual(first['remaining'], {'early': 0, 'late': 0})
        self.assertEqual(second['remaining'], {'early': 0, 'late': 0})
        self.assertEqual(
            [row for row in self.state('desk_bookings') if row['state'] == 'held'], [])
        # A repeated command id replays the stored verdict instead of rebooking.
        self.assertEqual(
            self.store.apply({'id': 'preview-one', 'op': 'preview_group', 'args': {
                'at': 2, 'require_all': True, 'orders': self.group_orders()}}),
            first)

    def test_rejecting_full_group_commits_no_business_change(self):
        self.publish_packing('jia', 'yi', 'rusher')
        self.publish_acceptance_windows()
        self.apply('fill-early', 'book_desk', window='early',
                  instance='rusher', visit=1, at=2)
        before = self.state('desk_bookings')
        verdict = self.apply('no-match', 'book_group', at=2,
                             require_all=True, orders=self.group_orders())
        self.assertEqual(verdict['code'], 'desk_group_unmatched')
        self.assertEqual(before, self.state('desk_bookings'))
        log = self.state('command_log')
        self.assertEqual([row['id'] for row in log if row['id'] == 'no-match'], ['no-match'])

    def test_group_bookings_flow_into_check_in_and_release(self):
        self.publish_packing('jia', 'yi')
        self.publish_acceptance_windows()
        self.apply('group-confirm', 'book_group', at=2,
                  require_all=True, orders=self.group_orders())
        check_in = self.apply('yi-present', 'check_in',
                              booking='group-confirm.yi', at=5)
        self.assertEqual(check_in['status'], 'desk_checked_in')
        receipt = self.apply('yi-receipt', 'receipt', token='yi-present',
                             provider='case-shop', result='applied', at=6)
        self.assertEqual(receipt['phase'], 'completed')
        release = self.apply('jia-release', 'release_desk', booking='group-confirm.jia')
        self.assertEqual(release['status'], 'desk_released')
        rows = {row['id']: row['state'] for row in self.state('desk_bookings')}
        self.assertEqual(rows['group-confirm.yi'], 'used')
        self.assertEqual(rows['group-confirm.jia'], 'released')


if __name__ == '__main__':
    unittest.main()
