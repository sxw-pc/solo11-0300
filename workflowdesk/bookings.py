"""Book a work window against one ready effect and check in to dispatch it.

Besides the single-order ``book_desk`` path, a group of waiting effects can be
matched together:

* ``preview_group`` proposes a window for every order from the capacity free at
  that moment. A preview holds nothing and is never a reservation.
* ``book_group`` re-adjudicates against the seats actually remaining inside the
  write transaction. With ``require_all`` the whole group is either seated or
  the command is rejected as an empty business change; otherwise the largest
  feasible part is seated and the unseated orders are reported explicitly.
"""

from .desks import remaining, window
from .effects import dispatch
from .journal import RuleError, fields, identifier, integer, one, require
from .machine import instance

SCHEMA = '''
CREATE TABLE IF NOT EXISTS desk_bookings (
    id TEXT PRIMARY KEY, work_window TEXT NOT NULL REFERENCES work_windows(id),
    instance TEXT NOT NULL REFERENCES instances(id), visit INTEGER NOT NULL,
    state TEXT NOT NULL, dispatch_token TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS held_effect_booking
    ON desk_bookings(instance, visit) WHERE state='held';
'''


def _held(db, key):
    row = one(db, 'SELECT * FROM desk_bookings WHERE id=?', (key,), 'booking_not_found')
    require(row['state'] == 'held', 'booking_not_held')
    return row


def book_desk(db, command_id, args):
    fields(args, ('window', 'instance', 'visit', 'at'))
    work = window(db, identifier(args['window']))
    key, visit, at = identifier(args['instance']), integer(args['visit'], 1), integer(args['at'])
    current = instance(db, key)
    require(current['phase'] == 'effect' and current['visit'] == visit, 'desk_effect_stale')
    effect = one(db, 'SELECT state FROM forwards WHERE instance=? AND visit=?',
                 (key, visit), 'desk_effect_missing')
    require(effect['state'] == 'ready', 'desk_effect_not_ready')
    require(current['frontier'] <= at < work['closes'], 'desk_booking_closed')
    active = db.execute("SELECT 1 FROM desk_bookings WHERE instance=? AND visit=? AND state='held'",
                        (key, visit)).fetchone()
    require(not active, 'desk_effect_already_booked')
    require(remaining(db, work) > 0, 'desk_window_full')
    db.execute("INSERT INTO desk_bookings VALUES (?,?,?,?,'held',NULL)", (command_id, work['id'], key, visit))
    return {'status': 'desk_booked', 'booking': command_id, 'desk': work['desk']}


def release_desk(db, command_id, args):
    fields(args, ('booking',))
    booking = _held(db, identifier(args['booking']))
    db.execute("UPDATE desk_bookings SET state='released' WHERE id=?", (booking['id'],))
    return {'status': 'desk_released', 'booking': booking['id']}


def check_in(db, command_id, args):
    fields(args, ('booking', 'at'))
    booking = _held(db, identifier(args['booking']))
    at = integer(args['at'])
    work = window(db, booking['work_window'])
    require(work['opens'] <= at < work['closes'], 'desk_checkin_outside_window')
    result = dispatch(db, command_id, {'instance': booking['instance'], 'visit': booking['visit'],
                                       'at': at, 'direction': 'forward'})
    db.execute("UPDATE desk_bookings SET state='used',dispatch_token=? WHERE id=?", (command_id, booking['id']))
    return {'status': 'desk_checked_in', 'booking': booking['id'], 'dispatch': result}


def _booking_id(command_id, order):
    if 'booking' in order:
        return identifier(order['booking'])
    return f'{command_id}.{order["instance"]}'


def _normalise_orders(db, command_id, args):
    """Validate the group request and return one admissible order per input."""
    raw_orders = args['orders']
    require(isinstance(raw_orders, list) and raw_orders, 'empty_group')
    at = integer(args['at'])
    seen_effects, seen_bookings, orders = set(), set(), []
    for raw in raw_orders:
        fields(raw, ('instance', 'visit', 'windows'), ('booking',))
        key = identifier(raw['instance'])
        visit = integer(raw['visit'], 1)
        require((key, visit) not in seen_effects, 'duplicate_group_order', key)
        seen_effects.add((key, visit))
        current = instance(db, key)
        require(current['phase'] == 'effect' and current['visit'] == visit, 'desk_effect_stale')
        effect = one(db, 'SELECT state FROM forwards WHERE instance=? AND visit=?',
                     (key, visit), 'desk_effect_missing')
        require(effect['state'] == 'ready', 'desk_effect_not_ready')
        require(not db.execute(
            "SELECT 1 FROM desk_bookings WHERE instance=? AND visit=? AND state='held'",
            (key, visit)).fetchone(), 'desk_effect_already_booked')
        options = raw['windows']
        require(isinstance(options, list) and options, 'empty_group_windows', key)
        eligible = []
        for candidate in options:
            work = window(db, identifier(candidate))
            require(current['frontier'] <= at < work['closes'], 'desk_booking_closed')
            eligible.append(work['id'])
        require(len(set(eligible)) == len(eligible), 'duplicate_group_window', key)
        booking_id = _booking_id(command_id, raw)
        require(booking_id not in seen_bookings, 'duplicate_booking_id', booking_id)
        seen_bookings.add(booking_id)
        require(not db.execute('SELECT 1 FROM desk_bookings WHERE id=?', (booking_id,)).fetchone(),
                'desk_booking_exists', booking_id)
        orders.append({'instance': key, 'visit': visit, 'booking': booking_id,
                       'windows': eligible})
    return at, orders


def _match(orders, free, works, sequence):
    """Capacitated bipartite matching of orders to windows they can reach.

    ``sequence`` fixes processing order: a content-sorted sequence makes a
    full-group allocation independent of input order; input order keeps the
    operator's stated preference when only a partial group can be seated.
    Window preference is always earliest opening first.
    """
    seat_holders = {wid: [] for wid in free}
    assignment = {}

    def augment(index, seen_windows):
        order = orders[index]
        ranked = sorted(order['windows'],
                        key=lambda wid: (works[wid]['opens'], works[wid]['closes'], wid))
        for wid in ranked:
            if wid in seen_windows:
                continue
            seen_windows.add(wid)
            if len(seat_holders[wid]) < free[wid]:
                seat_holders[wid].append(index)
                assignment[index] = wid
                return True
            for position, resident in enumerate(list(seat_holders[wid])):
                if augment(resident, seen_windows):
                    seat_holders[wid][position] = index
                    assignment[index] = wid
                    return True
        return False

    for index in sequence:
        augment(index, set())
    return assignment


def _propose(db, command_id, args):
    require(isinstance(args.get('require_all'), bool), 'invalid_choice', 'require_all')
    at, orders = _normalise_orders(db, command_id, args)
    works = {}
    for order in orders:
        for wid in order['windows']:
            works.setdefault(wid, window(db, wid))
    # Capacity is read from the actual held/used rows at adjudication time, so
    # an earlier preview can never be mistaken for a reservation.
    free = {wid: remaining(db, work) for wid, work in works.items()}
    if args['require_all']:
        # Content-defined order: the same group always yields the same verdict.
        sequence = sorted(range(len(orders)),
                          key=lambda index: (orders[index]['instance'], orders[index]['visit']))
    else:
        # The operator's input order expresses preference for partial seating.
        sequence = list(range(len(orders)))
    assignment = _match(orders, free, works, sequence)
    return at, orders, works, free, assignment


def _seating(orders, works, assignment):
    seated, unseated = [], []
    for index, order in enumerate(orders):
        if index in assignment:
            work = works[assignment[index]]
            seated.append({'booking': order['booking'], 'instance': order['instance'],
                           'visit': order['visit'], 'window': work['id'], 'desk': work['desk']})
        else:
            unseated.append({'instance': order['instance'], 'visit': order['visit'],
                             'reason': 'no_capacity_within_reachable_windows'})
    return seated, unseated


def preview_group(db, command_id, args):
    fields(args, ('orders', 'require_all', 'at'))
    at, orders, works, free, assignment = _propose(db, command_id, args)
    seated, unseated = _seating(orders, works, assignment)
    used = {wid: 0 for wid in free}
    for item in seated:
        used[item['window']] += 1
    return {'status': 'group_preview', 'at': at, 'require_all': args['require_all'],
            'feasible': not unseated, 'seated': seated, 'unseated': unseated,
            'remaining': {wid: free[wid] - used[wid] for wid in sorted(free)}}


def book_group(db, command_id, args):
    fields(args, ('orders', 'require_all', 'at'))
    at, orders, works, free, assignment = _propose(db, command_id, args)
    unseated_orders = [index for index in range(len(orders)) if index not in assignment]
    if args['require_all'] and unseated_orders:
        # All-or-nothing: commit an empty business change, never half a group.
        raise RuleError('desk_group_unmatched',
                        'unseated=' + ','.join(orders[index]['instance'] for index in unseated_orders))
    seated, unseated = _seating(orders, works, assignment)
    for item in seated:
        order = next(order for order in orders if order['booking'] == item['booking'])
        db.execute("INSERT INTO desk_bookings VALUES (?,?,?,?,'held',NULL)",
                   (item['booking'], item['window'], order['instance'], order['visit']))
    return {'status': 'group_booked' if not unseated else 'group_partially_booked',
            'at': at, 'require_all': args['require_all'], 'seated': seated, 'unseated': unseated}


HANDLERS = {'book_desk': book_desk, 'release_desk': release_desk, 'check_in': check_in,
            'preview_group': preview_group, 'book_group': book_group}
