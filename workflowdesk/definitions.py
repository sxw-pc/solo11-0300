"""Immutable workflow definitions and admission of upgrade maps."""

from .journal import (choice, decoded, encoded, fields, identifier, integer,
                      one, require, unique_ids)

SCHEMA = '''
CREATE TABLE IF NOT EXISTS definitions (
    family TEXT, version INTEGER, start TEXT NOT NULL, required TEXT NOT NULL,
    PRIMARY KEY (family,version)
);
CREATE TABLE IF NOT EXISTS steps (
    family TEXT, version INTEGER, name TEXT, kind TEXT NOT NULL, spec TEXT NOT NULL,
    PRIMARY KEY (family,version,name),
    FOREIGN KEY (family,version) REFERENCES definitions(family,version)
);
CREATE TABLE IF NOT EXISTS upgrade_maps (
    family TEXT, source INTEGER, target INTEGER, approval TEXT NOT NULL, wait_map TEXT NOT NULL,
    data_map TEXT NOT NULL, PRIMARY KEY (family,source,target),
    FOREIGN KEY (family,source) REFERENCES definitions(family,version),
    FOREIGN KEY (family,target) REFERENCES definitions(family,version)
);
'''


def definition(db, family, version):
    return one(db, 'SELECT * FROM definitions WHERE family=? AND version=?',
               (family, version), 'unknown_definition')


def step(db, family, version, name):
    row = one(db, 'SELECT spec FROM steps WHERE family=? AND version=? AND name=?',
              (family, version, name), 'unknown_step')
    return decoded(row['spec'])


def _validate_step(spec):
    require(isinstance(spec, dict), 'object_required')
    kind = choice(spec.get('kind'), ('wait', 'effect', 'end'))
    if kind == 'wait':
        fields(spec, ('kind', 'signal', 'delay', 'tie', 'on_signal', 'on_timer'))
        identifier(spec['signal'])
        integer(spec['delay'], 1)
        choice(spec['tie'], ('signal', 'timer'))
        return [identifier(spec['on_signal']), identifier(spec['on_timer'])]
    if kind == 'effect':
        fields(spec, ('kind', 'provider', 'action', 'undo', 'next'))
        for key in ('provider', 'action', 'undo'):
            identifier(spec[key])
        return [identifier(spec['next'])]
    fields(spec, ('kind', 'outcome'))
    choice(spec['outcome'], ('complete', 'unwind'))
    return []


def _validate_graph(graph, start):
    require(len(graph) <= 128 and start in graph, 'invalid_start_or_size')
    for targets in graph.values():
        require(all(target in graph for target in targets), 'dangling_edge')
    visiting, visited = set(), set()

    def walk(name):
        require(name not in visiting, 'definition_cycle', name)
        if name in visited:
            return
        visiting.add(name)
        for target in graph[name]:
            walk(target)
        visiting.remove(name)
        visited.add(name)

    walk(start)
    require(visited == graph.keys(), 'unreachable_steps')


def publish(db, command_id, args):
    fields(args, ('family', 'version', 'start', 'required', 'steps'))
    family = identifier(args['family'])
    version = integer(args['version'], 1)
    start = identifier(args['start'])
    required = unique_ids(args['required'])
    raw_steps = args['steps']
    require(isinstance(raw_steps, dict), 'object_required')
    latest = db.execute('SELECT MAX(version) FROM definitions WHERE family=?', (family,)).fetchone()[0]
    require(version == (latest or 0) + 1, 'nonconsecutive_definition')
    graph = {identifier(name): _validate_step(spec) for name, spec in raw_steps.items()}
    _validate_graph(graph, start)
    db.execute('INSERT INTO definitions VALUES (?,?,?,?)', (family, version, start, encoded(required)))
    db.executemany('INSERT INTO steps VALUES (?,?,?,?,?)',
                   ((family, version, name, spec['kind'], encoded(spec)) for name, spec in raw_steps.items()))
    return {'status': 'definition_published', 'family': family, 'version': version, 'steps': len(graph)}


def _validate_data_map(data_map, old_required, new_required):
    require(isinstance(data_map, dict), 'object_required')
    require(set(new_required) <= data_map.keys(), 'target_field_unmapped')
    for target_key, spec in data_map.items():
        identifier(target_key)
        fields(spec, (), ('from', 'const'))
        require(len(spec) == 1, 'ambiguous_data_mapping')
        if 'from' in spec:
            require(identifier(spec['from']) in old_required, 'source_field_not_guaranteed')


def authorize(db, command_id, args):
    fields(args, ('family', 'source', 'target', 'approver', 'wait_map', 'data_map'))
    family = identifier(args['family'])
    source = integer(args['source'], 1)
    target = integer(args['target'], 1)
    approver = identifier(args['approver'])
    require(target == source + 1, 'upgrade_must_be_adjacent')
    old = definition(db, family, source)
    new = definition(db, family, target)
    require(not db.execute('SELECT 1 FROM upgrade_maps WHERE family=? AND source=? AND target=?',
                           (family, source, target)).fetchone(), 'upgrade_map_already_authorized')
    waits = args['wait_map']
    require(isinstance(waits, dict) and waits, 'wait_map_required')
    for before, after in waits.items():
        old_step = step(db, family, source, identifier(before))
        new_step = step(db, family, target, identifier(after))
        require(old_step['kind'] == new_step['kind'] == 'wait', 'upgrade_requires_wait_steps')
        require(old_step['signal'] == new_step['signal'], 'signal_contract_changed', before)
    data_map = args['data_map']
    _validate_data_map(data_map, decoded(old['required']), decoded(new['required']))
    db.execute('INSERT INTO upgrade_maps VALUES (?,?,?,?,?,?)',
               (family, source, target, approver, encoded(waits), encoded(data_map)))
    return {'status': 'upgrade_authorized', 'source': source, 'target': target, 'mapped_waits': sorted(waits)}


HANDLERS = {'publish': publish, 'authorize': authorize}
