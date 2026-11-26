"""Forward execution and compensation with fenced, reconciled provider receipts."""

from .definitions import step
from .journal import choice, decoded, fields, identifier, integer, one, require
from .machine import begin_unwind, enter, history, instance

SCHEMA = '''
CREATE TABLE IF NOT EXISTS effect_attempts (
    token TEXT PRIMARY KEY, instance TEXT NOT NULL, visit INTEGER NOT NULL, direction TEXT NOT NULL,
    number INTEGER NOT NULL, opened INTEGER NOT NULL, state TEXT NOT NULL,
    UNIQUE(instance,visit,direction,number),
    FOREIGN KEY (instance,visit) REFERENCES forwards(instance,visit)
);
CREATE TABLE IF NOT EXISTS provider_receipts (
    id TEXT PRIMARY KEY, token TEXT NOT NULL REFERENCES effect_attempts(token),
    at INTEGER NOT NULL, result TEXT NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL
);
'''


def _forward(db, key, visit):
    return one(db, 'SELECT * FROM forwards WHERE instance=? AND visit=?', (key, visit), 'missing_forward')


def _head_undo(db, key):
    return one(db, 'SELECT * FROM undos WHERE instance=? AND state<>\'done\' ORDER BY visit DESC LIMIT 1',
               (key,), 'no_pending_undo')


def _valid_at(row, raw):
    at = integer(raw, 0, 2 * 10**12)
    require(at >= row['frontier'], 'effect_before_frontier')
    return at


def dispatch(db, command_id, args):
    fields(args, ('instance', 'direction', 'visit', 'at'))
    key = identifier(args['instance'])
    direction = choice(args['direction'], ('forward', 'undo'))
    visit = integer(args['visit'], 1)
    row = instance(db, key)
    at = _valid_at(row, args['at'])
    original = _forward(db, key, visit)
    if direction == 'forward':
        require(row['phase'] == 'effect' and row['visit'] == visit, 'not_current_forward')
        require(original['state'] == 'ready', 'forward_not_dispatchable')
        table, operation = 'forwards', original['action']
    else:
        require(row['phase'] == 'compensating', 'not_compensating')
        undo = _head_undo(db, key)
        require(undo['visit'] == visit, 'undo_out_of_order')
        require(undo['state'] in ('pending', 'retry'), 'undo_not_dispatchable')
        table, operation = 'undos', original['undo']
    number = db.execute('SELECT COUNT(*) FROM effect_attempts WHERE instance=? AND visit=? AND direction=?',
                        (key, visit, direction)).fetchone()[0] + 1
    db.execute('INSERT INTO effect_attempts VALUES (?,?,?,?,?,?,\'sent\')',
               (command_id, key, visit, direction, number, at))
    db.execute(f"UPDATE {table} SET state='sent' WHERE instance=? AND visit=?", (key, visit))
    db.execute('UPDATE instances SET frontier=? WHERE id=?', (at, key))
    return {'status': 'dispatched', 'token': command_id, 'attempt': number, 'provider': original['provider'],
            'operation': operation, 'payload': decoded(original['payload']),
            'effect_key': f'{key}/{visit}/{direction}', 'original_receipt': original['applied_receipt'],
            'definition_version': original['definition_version']}


def _record(db, command_id, args, reconciliation):
    fields(args, ('token', 'provider', 'result', 'at'))
    token = identifier(args['token'])
    provider = identifier(args['provider'])
    expected = 'unknown' if reconciliation else 'sent'
    allowed = ('applied', 'failed') if reconciliation else ('unknown', 'applied', 'failed')
    result = choice(args['result'], allowed)
    attempt = one(db, 'SELECT * FROM effect_attempts WHERE token=?', (token,), 'unknown_attempt')
    require(attempt['state'] == expected, 'attempt_not_awaiting_receipt')
    key, visit, direction = attempt['instance'], attempt['visit'], attempt['direction']
    row = instance(db, key)
    at = _valid_at(row, args['at'])
    require(at >= attempt['opened'], 'receipt_before_dispatch')
    original = _forward(db, key, visit)
    require(provider == original['provider'], 'wrong_effect_provider')
    db.execute('INSERT INTO provider_receipts VALUES (?,?,?,?,?,?)',
               (command_id, token, at, result, provider, 'reconcile' if reconciliation else 'receipt'))
    db.execute('UPDATE effect_attempts SET state=? WHERE token=?', (result, token))
    db.execute('UPDATE instances SET frontier=? WHERE id=?', (at, key))
    table = 'forwards' if direction == 'forward' else 'undos'
    if result == 'unknown':
        db.execute(f"UPDATE {table} SET state='unknown' WHERE instance=? AND visit=?", (key, visit))
        return {'status': 'effect_uncertain', 'direction': direction, 'visit': visit}
    if direction == 'forward':
        if result == 'failed':
            db.execute("UPDATE forwards SET state='failed' WHERE instance=? AND visit=?", (key, visit))
            return begin_unwind(db, key, command_id, at, 'forward_failed')
        db.execute("UPDATE forwards SET state='applied',applied_receipt=? WHERE instance=? AND visit=?",
                   (command_id, key, visit))
        current = step(db, row['family'], row['version'], row['step'])
        return {'status': 'forward_applied', **enter(db, key, current['next'], at, command_id, 'forward_applied')}
    new_state = 'done' if result == 'applied' else 'retry'
    db.execute('UPDATE undos SET state=? WHERE instance=? AND visit=?', (new_state, key, visit))
    if result == 'failed':
        return {'status': 'undo_retryable', 'visit': visit}
    pending = db.execute("SELECT COUNT(*) FROM undos WHERE instance=? AND state<>'done'", (key,)).fetchone()[0]
    if not pending:
        db.execute("UPDATE instances SET phase='compensated' WHERE id=?", (key,))
        history(db, key, command_id, at, 'all_undos_confirmed')
    return {'status': 'undo_applied' if pending else 'compensated', 'remaining': pending, 'visit': visit}


def receipt(db, command_id, args):
    return _record(db, command_id, args, False)


def reconcile(db, command_id, args):
    return _record(db, command_id, args, True)


HANDLERS = {'dispatch': dispatch, 'receipt': receipt, 'reconcile': reconcile}
