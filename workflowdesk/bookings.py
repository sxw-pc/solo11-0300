"""Book a work window against one ready effect and check in to dispatch it."""

from .desks import window
from .effects import dispatch
from .journal import fields, identifier, integer, one, require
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
    occupied = db.execute("SELECT COUNT(*) FROM desk_bookings WHERE work_window=? AND state IN ('held','used')",
                          (work['id'],)).fetchone()[0]
    require(occupied < work['seats'], 'desk_window_full')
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


HANDLERS = {'book_desk': book_desk, 'release_desk': release_desk, 'check_in': check_in}
