"""Local packing desks offered in fixed non-overlapping work windows."""

from .journal import fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS work_windows (
    id TEXT PRIMARY KEY, desk TEXT NOT NULL, opens INTEGER NOT NULL,
    closes INTEGER NOT NULL, seats INTEGER NOT NULL
);
'''


def window(db, key):
    return one(db, 'SELECT * FROM work_windows WHERE id=?', (key,), 'window_not_found')


def occupied(db, key):
    """Seats no longer available for new bookings in a window."""
    return db.execute(
        "SELECT COUNT(*) FROM desk_bookings WHERE work_window=? AND state IN ('held','used')",
        (key,)).fetchone()[0]


def remaining(db, work):
    """Free seats at this moment, counting only what is actually still held or used."""
    return work['seats'] - occupied(db, work['id'])


def publish_window(db, command_id, args):
    fields(args, ('window', 'desk', 'opens', 'closes', 'seats'))
    key = identifier(args['window'])
    desk = identifier(args['desk'])
    opens, closes = integer(args['opens']), integer(args['closes'])
    seats = integer(args['seats'], 1, 32)
    require(opens < closes, 'empty_work_window')
    require(not db.execute('SELECT 1 FROM work_windows WHERE id=?', (key,)).fetchone(), 'work_window_exists')
    overlaps = db.execute('SELECT 1 FROM work_windows WHERE desk=? AND opens<? AND closes>?',
                          (desk, closes, opens)).fetchone()
    require(not overlaps, 'work_window_overlaps')
    db.execute('INSERT INTO work_windows VALUES (?,?,?,?,?)', (key, desk, opens, closes, seats))
    return {'status': 'work_window_published', 'window': key}


HANDLERS = {'publish_window': publish_window}
