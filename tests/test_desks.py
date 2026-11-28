import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workflowdesk import GROUPS, open_store


class DeskBookingsTest(unittest.TestCase):
    def test_release_then_check_in_survives_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / 'desks.sqlite'
            with closing(open_store(database)) as store:
                def apply(key, op, **args):
                    return store.apply({'id': key, 'op': op, 'args': args})

                apply('pub', 'publish', family='packing', version=1, start='pack', required=[], steps={
                    'pack': {'kind': 'effect', 'provider': 'packer', 'action': 'pack', 'undo': 'unpack', 'next': 'done'},
                    'done': {'kind': 'end', 'outcome': 'complete'},
                })
                for folder in ('blue', 'red'):
                    apply(f'start-{folder}', 'start', instance=folder, family='packing', version=1, at=1, data={})
                self.assertIn('check_in', GROUPS['desks'])
                self.assertEqual(apply('window', 'publish_window', window='morning', desk='A', opens=3,
                                       closes=7, seats=1)['status'], 'work_window_published')
                self.assertEqual(apply('overlap', 'publish_window', window='noon', desk='A', opens=6,
                                       closes=8, seats=1)['code'], 'work_window_overlaps')
                self.assertEqual(apply('blue-seat', 'book_desk', window='morning', instance='blue', visit=1,
                                       at=2)['status'], 'desk_booked')
                self.assertEqual(apply('red-early', 'book_desk', window='morning', instance='red', visit=1,
                                       at=2)['code'], 'desk_window_full')
                self.assertEqual(apply('release', 'release_desk', booking='blue-seat')['status'], 'desk_released')
                self.assertEqual(apply('red-seat', 'book_desk', window='morning', instance='red', visit=1,
                                       at=2)['status'], 'desk_booked')
                self.assertEqual(apply('too-early', 'check_in', booking='red-seat', at=2)['code'],
                                 'desk_checkin_outside_window')
                self.assertEqual(apply('present', 'check_in', booking='red-seat', at=3)['status'], 'desk_checked_in')
                self.assertEqual(apply('receipt', 'receipt', token='present', provider='packer', at=4,
                                       result='applied')['phase'], 'completed')
            with closing(open_store(database)) as store:
                self.assertTrue(store.audit()['verified'])
                states = {row['id']: row['state'] for row in store.read_state()['desk_bookings']}
                self.assertEqual(states, {'blue-seat': 'released', 'red-seat': 'used'})
