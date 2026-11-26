"""Instance movement and durable effect/timer creation."""

from .definitions import step
from .journal import decoded, encoded, one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS instances (
    id TEXT PRIMARY KEY, family TEXT NOT NULL, version INTEGER NOT NULL, step TEXT NOT NULL,
    phase TEXT NOT NULL, data TEXT NOT NULL, frontier INTEGER NOT NULL, visit INTEGER NOT NULL,
    FOREIGN KEY (family,version,step) REFERENCES steps(family,version,name)
);
CREATE TABLE IF NOT EXISTS waits (
    instance TEXT REFERENCES instances(id), visit INTEGER, opened INTEGER NOT NULL, due INTEGER NOT NULL,
    signal TEXT NOT NULL, tie TEXT NOT NULL, origin_version INTEGER NOT NULL, outcome TEXT,
    winning_receipt TEXT, settled_at INTEGER,
    PRIMARY KEY (instance,visit)
);
CREATE TABLE IF NOT EXISTS signals (
    instance TEXT, visit INTEGER, receipt TEXT PRIMARY KEY, at INTEGER NOT NULL, payload TEXT NOT NULL,
    FOREIGN KEY (instance,visit) REFERENCES waits(instance,visit)
);
CREATE INDEX IF NOT EXISTS signal_order ON signals(instance,visit,at,receipt);
CREATE TABLE IF NOT EXISTS transitions (
    command TEXT, ordinal INTEGER, instance TEXT REFERENCES instances(id), at INTEGER NOT NULL,
    version INTEGER NOT NULL, step TEXT NOT NULL, phase TEXT NOT NULL, cause TEXT NOT NULL,
    PRIMARY KEY (command,ordinal)
);
CREATE TABLE IF NOT EXISTS forwards (
    instance TEXT REFERENCES instances(id), visit INTEGER, definition_version INTEGER NOT NULL,
    provider TEXT NOT NULL, action TEXT NOT NULL, undo TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL, applied_receipt TEXT,
    PRIMARY KEY (instance,visit)
);
CREATE TABLE IF NOT EXISTS undos (
    instance TEXT, visit INTEGER, state TEXT NOT NULL, applied_receipt TEXT NOT NULL,
    PRIMARY KEY (instance,visit), FOREIGN KEY (instance,visit) REFERENCES forwards(instance,visit)
);
'''


def instance(db, key):
    return one(db, 'SELECT * FROM instances WHERE id=?', (key,), 'unknown_instance')


def active_wait(db, row):
    return one(db, 'SELECT * FROM waits WHERE instance=? AND visit=? AND outcome IS NULL',
               (row['id'], row['visit']), 'unknown_open_wait')


def history(db, key, command_id, at, cause):
    row = instance(db, key)
    ordinal = db.execute('SELECT COUNT(*) FROM transitions WHERE command=?', (command_id,)).fetchone()[0]
    db.execute('INSERT INTO transitions VALUES (?,?,?,?,?,?,?,?)',
               (command_id, ordinal, key, at, row['version'], row['step'], row['phase'], cause))


def begin_unwind(db, key, command_id, at, cause):
    db.execute('''INSERT INTO undos(instance,visit,state,applied_receipt)
                  SELECT instance,visit,'pending',applied_receipt FROM forwards
                  WHERE instance=? AND state='applied' ORDER BY visit DESC''', (key,))
    pending = db.execute('SELECT COUNT(*) FROM undos WHERE instance=?', (key,)).fetchone()[0]
    phase = 'compensating' if pending else 'compensated'
    db.execute('UPDATE instances SET phase=? WHERE id=?', (phase, key))
    history(db, key, command_id, at, cause)
    return {'status': phase, 'undo_count': pending}


def enter(db, key, target, at, command_id, cause):
    row = instance(db, key)
    spec = step(db, row['family'], row['version'], target)
    visit = row['visit'] + 1
    phase = {'wait': 'waiting', 'effect': 'effect', 'end': 'completed'}[spec['kind']]
    db.execute('UPDATE instances SET step=?,phase=?,visit=? WHERE id=?', (target, phase, visit, key))
    if phase == 'waiting':
        due = at + spec['delay']
        db.execute('INSERT INTO waits VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)',
                   (key, visit, at, due, spec['signal'], spec['tie'], row['version']))
        history(db, key, command_id, at, cause)
        return {'phase': phase, 'step': target, 'visit': visit, 'due': due}
    if phase == 'effect':
        db.execute('INSERT INTO forwards VALUES (?,?,?,?,?,?,?,\'ready\',NULL)',
                   (key, visit, row['version'], spec['provider'], spec['action'], spec['undo'], row['data']))
    elif spec['outcome'] == 'unwind':
        result = begin_unwind(db, key, command_id, at, cause)
        return {'phase': result['status'], 'step': target, 'visit': visit, 'undo_count': result['undo_count']}
    history(db, key, command_id, at, cause)
    return {'phase': phase, 'step': target, 'visit': visit}
