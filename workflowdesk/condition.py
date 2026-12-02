"""Decide one transport interval from samples or retain its evidence gap.

The single-calibration ``assess_travel`` handler is the original one-scale
acceptance.  The interval analysis core it uses is also reused by the
multi-monitor handoff acceptance in :mod:`workflowdesk.acceptance`, which must
put both thermometers on one transport scale before any splicing.
"""

from .journal import encoded, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cold_chain_verdicts (
    id TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES instances(id),
    calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    opens INTEGER NOT NULL, closes INTEGER NOT NULL, outcome TEXT NOT NULL, evidence TEXT NOT NULL
);
'''


def _as_samples(rows):
    return [{'id': row['id'], 'at': row['at'], 'temperature': row['temperature']} for row in rows]


def analyze_window(low, high, samples, minimum, maximum, max_gap):
    """Evaluate one responsibility window on a single time scale.

    ``low``/``high`` are inclusive boundary ticks (journey or handoff
    endpoints).  ``samples`` are plain mappings with ``at`` already expressed
    on that scale and ``temperature`` already calibrated.  Boundaries count as
    adjacent sample anchors, so a missing reading at an endpoint still leaves
    the boundary gap in the spine.

    Returns the spine, the oversized-gap intervals, the out-of-range readings
    and a combined ``intervals`` list that names every span or point that
    blocks release.  Outcome precedence is excursion first, then gap, then
    within_limits (matching the original single-calibration rule).
    """
    ordered = sorted(samples, key=lambda item: (item['at'], str(item.get('id', ''))))
    if ordered:
        spine = sorted(set([low, high, *(item['at'] for item in ordered)]))
        gaps = [
            {'kind': 'gap', 'start': left, 'end': right, 'length': right - left,
             'limit': max_gap}
            for left, right in zip(spine, spine[1:]) if right - left > max_gap
        ]
    else:
        # No admissible sample for this responsibility window: the whole span
        # is unverified, even if the boundary distance alone is within limit.
        spine = [low, high]
        gaps = [{'kind': 'gap', 'start': low, 'end': high, 'length': high - low,
                 'limit': max_gap, 'empty': True}]
    excursions = [
        {'kind': 'excursion', 'start': item['at'], 'end': item['at'], 'at': item['at'],
         'reading': item['id'], 'temperature': item['temperature'],
         'minimum': minimum, 'maximum': maximum}
        for item in ordered if not minimum <= item['temperature'] <= maximum
    ]
    intervals = sorted(gaps + excursions, key=lambda item: (item['start'], item['end'], item['kind']))
    if excursions:
        outcome = 'excursion'
    elif gaps:
        outcome = 'gap'
    else:
        outcome = 'within_limits'
    return {'outcome': outcome, 'spine': spine, 'gaps': gaps,
            'excursions': excursions, 'intervals': intervals,
            'effective': [item['id'] for item in ordered]}


def naive_splice_assessment(old_samples, new_samples, opens, closes, minimum, maximum, max_gap):
    """The conventional but illegal "sort every recorded stamp" splice.

    It treats both calibrations' recorded ``at`` values as if they were one
    transport scale and ignores clock offset conversion and the responsibility
    handoff.  It is kept as the contrast oracle for the counterexample: a
    result of ``within_limits`` here only means the raw stamps happen to interleave
    densely; it is never admissible evidence by itself.
    """
    merged = [*old_samples, *new_samples]
    return analyze_window(opens, closes, merged, minimum, maximum, max_gap)


def assess_travel(db, key, args):
    fields(args, ('instance', 'calibration', 'opens', 'closes', 'minimum', 'maximum', 'max_gap'))
    instance, ref = identifier(args['instance']), identifier(args['calibration'])
    one(db, 'SELECT id FROM instances WHERE id=?', (instance,), 'unknown_instance')
    opens, closes = integer(args['opens']), integer(args['closes'])
    low, high = integer(args['minimum'], -2000, 2000), integer(args['maximum'], -2000, 2000)
    gap = integer(args['max_gap'], 1)
    require(opens < closes and low <= high, 'invalid_travel_limits')
    calibration = one(db, 'SELECT * FROM monitor_calibrations WHERE id=?', (ref,), 'unknown_calibration')
    require(calibration['opens'] <= opens < closes <= calibration['closes'], 'reading_outside_calibration')
    rows = list(db.execute('SELECT * FROM monitor_readings WHERE calibration=? AND at>=? AND at<? ORDER BY at',
                           (ref, opens, closes)))
    evidence = [row['id'] for row in rows]
    analysis = analyze_window(opens, closes, _as_samples(rows), low, high, gap)
    outcome = analysis['outcome']
    db.execute('INSERT INTO cold_chain_verdicts VALUES (?,?,?,?,?,?,?)',
               (key, instance, ref, opens, closes, outcome, encoded(evidence)))
    return {'status': 'travel_assessed', 'outcome': outcome, 'evidence': evidence,
            'intervals': analysis['intervals'], 'spine': analysis['spine']}


HANDLERS = {'assess_travel': assess_travel}
