"""Store calibrated temperature observations for a travelling archive."""

from .journal import fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS monitor_calibrations (
    id TEXT PRIMARY KEY, monitor TEXT NOT NULL, opens INTEGER NOT NULL,
    closes INTEGER NOT NULL, shift INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_readings (
    id TEXT PRIMARY KEY, calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    at INTEGER NOT NULL, temperature INTEGER NOT NULL, UNIQUE(calibration,at)
);
'''


def register_monitor(db, key, args):
    fields(args, ('monitor', 'opens', 'closes', 'shift'))
    name = identifier(args['monitor'])
    opens, closes = integer(args['opens']), integer(args['closes'])
    shift = integer(args['shift'], -1000, 1000)
    require(opens < closes, 'empty_calibration_interval')
    db.execute('INSERT INTO monitor_calibrations VALUES (?,?,?,?,?)', (key, name, opens, closes, shift))
    return {'status': 'monitor_registered', 'calibration': key}


def read_monitor(db, key, args):
    fields(args, ('calibration', 'at', 'raw'))
    ref, at = identifier(args['calibration']), integer(args['at'])
    raw = integer(args['raw'], -1000, 1000)
    calibration = one(db, 'SELECT * FROM monitor_calibrations WHERE id=?', (ref,), 'unknown_calibration')
    require(calibration['opens'] <= at < calibration['closes'], 'reading_outside_calibration')
    exists = db.execute('SELECT 1 FROM monitor_readings WHERE calibration=? AND at=?', (ref, at)).fetchone()
    require(exists is None, 'duplicate_reading_time')
    corrected = raw + calibration['shift']
    db.execute('INSERT INTO monitor_readings VALUES (?,?,?,?)', (key, calibration['id'], at, corrected))
    return {'status': 'reading_recorded', 'at': at, 'temperature': corrected}


HANDLERS = {'register_monitor': register_monitor, 'read_monitor': read_monitor}
