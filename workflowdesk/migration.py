"""Compare-and-swap upgrades of an instance's live wait and business data."""

from .journal import decoded, encoded, fields, identifier, integer, one, require
from .machine import active_wait, history, instance

SCHEMA = '''
CREATE TABLE IF NOT EXISTS migration_receipts (
    command TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES instances(id), visit INTEGER NOT NULL,
    old_version INTEGER NOT NULL, new_version INTEGER NOT NULL, old_step TEXT NOT NULL,
    new_step TEXT NOT NULL, before_data TEXT NOT NULL, after_data TEXT NOT NULL
);
'''


def migrate(db, command_id, args):
    fields(args, ('instance', 'expect_version', 'expect_visit', 'target'))
    key = identifier(args['instance'])
    expected = integer(args['expect_version'], 1)
    visit = integer(args['expect_visit'], 1)
    target = integer(args['target'], 1)
    row = instance(db, key)
    require(row['version'] == expected and row['visit'] == visit, 'stale_instance_version_or_visit')
    require(row['phase'] == 'waiting', 'upgrade_at_wait_only')
    wait = active_wait(db, row)
    plan = one(db, 'SELECT * FROM upgrade_maps WHERE family=? AND source=? AND target=?',
               (row['family'], expected, target), 'upgrade_not_authorized')
    step_map = decoded(plan['wait_map'])
    require(row['step'] in step_map, 'active_wait_unmapped')
    target_step = step_map[row['step']]
    old_data = decoded(row['data'])
    new_data = {key: old_data[rule['from']] if 'from' in rule else rule['const']
                for key, rule in decoded(plan['data_map']).items()}
    db.execute('UPDATE instances SET version=?,step=?,data=? WHERE id=?',
               (target, target_step, encoded(new_data), key))
    db.execute('INSERT INTO migration_receipts VALUES (?,?,?,?,?,?,?,?,?)',
               (command_id, key, visit, expected, target, row['step'], target_step, row['data'], encoded(new_data)))
    history(db, key, command_id, max(row['frontier'], wait['opened']), 'migrated')
    return {'status': 'migrated', 'version': target, 'step': target_step, 'visit': visit,
            'deadline': wait['due'], 'tie': wait['tie'], 'origin_version': wait['origin_version']}


HANDLERS = {'migrate': migrate}
