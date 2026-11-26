"""Close a wait against its event-time frontier and frozen race contract."""

from .definitions import definition, step
from .journal import decoded, encoded, fields, identifier, integer, require
from .machine import active_wait, begin_unwind, enter, history, instance


def start(db, command_id, args):
    fields(args, ('instance', 'family', 'version', 'at', 'data'))
    key = identifier(args['instance'])
    family = identifier(args['family'])
    version = integer(args['version'], 1)
    at = integer(args['at'])
    spec = definition(db, family, version)
    data = args['data']
    require(isinstance(data, dict) and set(decoded(spec['required'])) <= data.keys(), 'instance_data_missing')
    require(not db.execute('SELECT 1 FROM instances WHERE id=?', (key,)).fetchone(), 'instance_exists')
    db.execute('INSERT INTO instances VALUES (?,?,?,?,?,?,?,0)',
               (key, family, version, spec['start'], 'starting', encoded(data), at - 1))
    return {'status': 'started', **enter(db, key, spec['start'], at, command_id, 'started')}


def signal(db, command_id, args):
    fields(args, ('instance', 'visit', 'signal', 'at', 'payload'))
    row = instance(db, identifier(args['instance']))
    visit = integer(args['visit'], 1)
    name = identifier(args['signal'])
    at = integer(args['at'])
    require(row['phase'] == 'waiting' and row['visit'] == visit, 'stale_wait_address')
    wait = active_wait(db, row)
    require(name == wait['signal'], 'wrong_signal')
    require(at >= wait['opened'] and at > row['frontier'], 'signal_behind_frontier')
    require(at <= wait['due'], 'signal_after_deadline')
    db.execute('INSERT INTO signals VALUES (?,?,?,?,?)',
               (row['id'], visit, command_id, at, encoded(args['payload'])))
    return {'status': 'signal_buffered', 'visit': visit, 'at': at}


def advance(db, command_id, args):
    fields(args, ('instance', 'through'))
    key = identifier(args['instance'])
    through = integer(args['through'], 0, 2 * 10**12)
    row = instance(db, key)
    require(row['phase'] == 'waiting', 'instance_not_waiting')
    require(through > row['frontier'], 'frontier_not_advanced')
    wait = active_wait(db, row)
    candidate = db.execute('''SELECT * FROM signals WHERE instance=? AND visit=? AND at<=?
                              ORDER BY at,receipt LIMIT 1''', (key, wait['visit'], through)).fetchone()
    if candidate is not None and (candidate['at'] < wait['due'] or wait['tie'] == 'signal'):
        winner, winner_id, decided_at = 'signal', candidate['receipt'], candidate['at']
    elif wait['due'] <= through:
        winner, winner_id, decided_at = 'timer', command_id, wait['due']
    else:
        db.execute('UPDATE instances SET frontier=? WHERE id=?', (through, key))
        return {'status': 'frontier_advanced', 'through': through}
    db.execute('UPDATE instances SET frontier=? WHERE id=?', (through, key))
    db.execute('UPDATE waits SET outcome=?,winning_receipt=?,settled_at=? WHERE instance=? AND visit=?',
               (winner, winner_id, decided_at, key, wait['visit']))
    spec = step(db, row['family'], row['version'], row['step'])
    history(db, key, command_id, decided_at, 'won_' + winner)
    # The outcome belongs to the old wait, but a migrated instance follows its current graph.
    # A closure larger than the winning timestamp cannot admit events at already closed times.
    next_state = enter(db, key, spec['on_' + winner], through, command_id, 'left_wait')
    return {'status': 'wait_resolved', 'winner': winner, 'evidence': winner_id,
            'settled_at': decided_at, **next_state}


def cancel(db, command_id, args):
    fields(args, ('instance', 'visit', 'at'))
    row = instance(db, identifier(args['instance']))
    at = integer(args['at'], 0, 2 * 10**12)
    require(row['phase'] == 'waiting' and row['visit'] == integer(args['visit'], 1), 'stale_wait_address')
    wait = active_wait(db, row)
    require(at >= wait['opened'] and at > row['frontier'], 'cancel_before_wait_frontier')
    # Cancellation cannot erase an event that has already reached the inbox or a due timer.
    require(at < wait['due'] and not db.execute('SELECT 1 FROM signals WHERE instance=? AND visit=? AND at<=?',
                                               (row['id'], wait['visit'], at)).fetchone(), 'resolve_wait_first')
    db.execute("UPDATE waits SET outcome='cancel',winning_receipt=?,settled_at=? WHERE instance=? AND visit=?",
               (command_id, at, row['id'], wait['visit']))
    db.execute('UPDATE instances SET frontier=? WHERE id=?', (at, row['id']))
    return begin_unwind(db, row['id'], command_id, at, 'operator_cancel')


HANDLERS = {'start': start, 'signal': signal, 'advance': advance, 'cancel': cancel}
