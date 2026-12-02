"""Store calibrated temperature observations for a travelling archive.

Each calibration record belongs to one thermometer batch and carries the
temperature correction (``shift``).  Clock synchronization evidence is stored
alongside the calibration it explains: a sync credential constrains how far
that monitor's own clock lags the single transport scale, either as a set of
possible offsets (delivered credentials) or as one pinned offset (a trusted
original document).
"""

from .journal import RuleError, encoded, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS monitor_calibrations (
    id TEXT PRIMARY KEY, monitor TEXT NOT NULL, opens INTEGER NOT NULL,
    closes INTEGER NOT NULL, shift INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_readings (
    id TEXT PRIMARY KEY, calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    at INTEGER NOT NULL, temperature INTEGER NOT NULL, UNIQUE(calibration,at)
);
CREATE TABLE IF NOT EXISTS monitor_clock_syncs (
    id TEXT PRIMARY KEY, calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    slow_offsets TEXT NOT NULL, authority TEXT NOT NULL, note TEXT NOT NULL DEFAULT ''
);
'''

SYNC_AUTHORITIES = ('credential', 'original')


def _offset_list(value):
    if isinstance(value, int) and not isinstance(value, bool):
        values = [value]
    elif isinstance(value, list) and value:
        values = value
    else:
        raise ValueError('offset_list_required')
    result = []
    for item in values:
        require(type(item) is int and not isinstance(item, bool)
                and -100000 <= item <= 100000, 'invalid_clock_offsets', repr(value))
        if item not in result:
            result.append(item)
    require(result, 'invalid_clock_offsets')
    return sorted(result)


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


def register_clock_sync(db, key, args):
    """Record clock-conversion evidence for one monitor calibration.

    ``slow_offsets`` lists the candidate amounts by which this monitor's local
    clock lags the transport scale (transport tick = local tick + slow).  A
    delivered sync credential may leave several candidates (e.g. ``[1, 2]``);
    a trusted original document pins exactly one and uses
    ``authority='original'``.
    """
    fields(args, ('calibration',), optional=('slow_offsets', 'slow', 'authority', 'note'))
    ref = identifier(args['calibration'])
    calibration = one(db, 'SELECT * FROM monitor_calibrations WHERE id=?', (ref,), 'unknown_calibration')
    raw_offsets = args.get('slow_offsets', args.get('slow'))
    require(raw_offsets is not None, 'clock_offsets_required')
    try:
        offsets = _offset_list(raw_offsets)
    except ValueError as exc:
        raise RuleError('invalid_clock_offsets', str(exc)) from exc
    authority = args.get('authority', 'credential')
    require(authority in SYNC_AUTHORITIES, 'invalid_sync_authority', repr(authority))
    require(not (authority == 'original' and len(offsets) != 1), 'original_requires_single_offset')
    note = args.get('note', '')
    require(isinstance(note, str) and len(note) <= 200, 'invalid_sync_note')
    db.execute('INSERT INTO monitor_clock_syncs VALUES (?,?,?,?,?)',
               (key, calibration['id'], encoded(offsets), authority, note))
    return {'status': 'clock_sync_registered', 'sync': key, 'calibration': ref,
            'slow_offsets': offsets, 'authority': authority}


HANDLERS = {
    'register_monitor': register_monitor,
    'read_monitor': read_monitor,
    'register_clock_sync': register_clock_sync,
    'sync_clock': register_clock_sync,
    'register_clock_offset': register_clock_sync,
    'record_clock_sync': register_clock_sync,
}
