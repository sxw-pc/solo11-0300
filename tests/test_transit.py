import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workflowdesk import GROUPS, open_store

FIXTURES = Path(__file__).resolve().parent.parent / 'workflowdesk' / 'fixtures'


class TransitTest(unittest.TestCase):
    def test_reading_gap_and_confirmed_excursion_are_different(self):
        with tempfile.TemporaryDirectory() as temp, closing(open_store(Path(temp) / 'travel.sqlite')) as store:
            store.load(FIXTURES / 'transit-setup.jsonl')
            initial = store.load(FIXTURES / 'transit-failure.jsonl', GROUPS['transit'])
            self.assertEqual(initial[1]['code'], 'reading_outside_calibration')
            self.assertEqual(initial[2]['outcome'], 'gap')
            reading = store.apply({'id': 'cold', 'op': 'read_monitor',
                                   'args': {'calibration': 'cal-a', 'at': 2, 'raw': 1}})
            self.assertEqual(reading['temperature'], 2)
            verdict = store.apply({'id': 'travel', 'op': 'assess_travel',
                                   'args': {'instance': 'folio-17', 'calibration': 'cal-a', 'opens': 0,
                                            'closes': 4, 'minimum': 4, 'maximum': 6, 'max_gap': 2}})
            self.assertEqual(verdict['outcome'], 'excursion')
            self.assertEqual(verdict['evidence'], ['cold'])
            self.assertTrue(store.audit()['verified'])
