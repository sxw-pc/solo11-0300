"""Decide one transport interval from samples or retain its evidence gap."""

from .journal import encoded, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cold_chain_verdicts (
    id TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES instances(id),
    calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    opens INTEGER NOT NULL, closes INTEGER NOT NULL, outcome TEXT NOT NULL, evidence TEXT NOT NULL
);
'''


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
    readings = list(db.execute('SELECT * FROM monitor_readings WHERE calibration=? AND at>=? AND at<? ORDER BY at',
                               (ref, opens, closes)))
    evidence = [row['id'] for row in readings]
    times = [opens, *(row['at'] for row in readings), closes]
    gaps = [b - a for a, b in zip(times, times[1:])]
    if any(not low <= row['temperature'] <= high for row in readings):
        outcome = 'excursion'
    elif not readings or max(gaps) > gap:
        outcome = 'gap'
    else:
        outcome = 'within_limits'
    db.execute('INSERT INTO cold_chain_verdicts VALUES (?,?,?,?,?,?,?)',
               (key, instance, ref, opens, closes, outcome, encoded(evidence)))
    return {'status': 'travel_assessed', 'outcome': outcome, 'evidence': evidence}


HANDLERS = {'assess_travel': assess_travel}
