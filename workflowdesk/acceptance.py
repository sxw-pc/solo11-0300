"""Device-swap (thermometer handoff) acceptance on one transport scale.

The transit journey is covered by two thermometer batches.  Each batch is
stored under its own calibration (see :mod:`workflowdesk.monitors`), and the
old ``assess_travel`` verdict can only judge a journey against a single
calibration.  This module runs the receiver's one swap acceptance:

* clock conversion candidates for the new monitor come from sync credentials
  (a delivered credential may leave several possible offsets; a trusted
  original document pins the offset);
* handoff time candidates come from the registered handoff record (the pair
  of transfer evidence binding the old and new calibrations);
* every legal chain is the Cartesian product of an offset candidate and a
  handoff candidate.  The old monitor may testify only up to and including the
  handoff tick; the new monitor only from the handoff tick onward.  At the
  handoff tick both meters may submit;
* a chain is judged with the same sample-spacing and temperature rules as
  :func:`workflowdesk.condition.assess_travel`, on the converted transport
  scale;
* one pinned chain gives a definitive ``release`` / ``excursion`` /
  ``insufficient_evidence`` decision.  Several feasible chains with mixed
  outcomes produce a ``partial`` acceptance: intervals that could still hide a
  violation in any feasible chain are merged into the shortest quarantine
  regions, and the complementary spans are certified and may enter storage.

Every acceptance is persisted as its own immutable verdict keyed by the
command id, so later late evidence can only create a new re-acceptance; the
original release remains reproducible from the raw command log via
``Journal.audit``.
"""

import json

from .condition import analyze_window
from .journal import RuleError, encoded, fields, identifier, integer, one, require, unique_ids

SCHEMA = '''
CREATE TABLE IF NOT EXISTS handoff_records (
    id TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES instances(id),
    old_calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    new_calibration TEXT NOT NULL REFERENCES monitor_calibrations(id),
    handoff_times TEXT NOT NULL, clock_sync TEXT REFERENCES monitor_clock_syncs(id),
    authority TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoff_verdicts (
    id TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES instances(id),
    handoff_record TEXT REFERENCES handoff_records(id),
    old_calibration TEXT NOT NULL, new_calibration TEXT NOT NULL,
    opens INTEGER NOT NULL, closes INTEGER NOT NULL,
    minimum INTEGER NOT NULL, maximum INTEGER NOT NULL, max_gap INTEGER NOT NULL,
    decision TEXT NOT NULL, result TEXT NOT NULL
);
'''

DECISION_RELEASE = 'release'
DECISION_PARTIAL = 'partial'
DECISION_EXCURSION = 'excursion'
DECISION_INSUFFICIENT = 'insufficient_evidence'


def candidate_ints(value, code='invalid_candidate_times'):
    """Normalize an int or a non-empty list of ints into sorted unique ticks."""
    if isinstance(value, int) and not isinstance(value, bool):
        raw = [value]
    elif isinstance(value, list) and value:
        raw = value
    else:
        raise RuleError(code, repr(value))
    result = []
    for item in raw:
        require(type(item) is int and not isinstance(item, bool)
                and -100000 <= item <= 100000, code, repr(value))
        if item not in result:
            result.append(item)
    require(result, code)
    return sorted(result)


def _reading_dicts(rows):
    return [{'id': row['id'], 'at': row['at'], 'temperature': row['temperature']} for row in rows]


def chain_key(slow, handoff_at):
    return f'slow={slow}|handoff={handoff_at}'


def evaluate_chain(*, slow, handoff_at, old_readings, new_readings, spec):
    """Evaluate one legal (clock offset, handoff time) chain."""
    opens, closes = spec['opens'], spec['closes']
    low_t, high_t, max_gap = spec['minimum'], spec['maximum'], spec['max_gap']

    # Old monitor A: its stamps are already on the transport scale and its
    # responsibility ends at the handoff tick (inclusive).
    old_samples = [r for r in old_readings if opens <= r['at'] <= handoff_at]
    old_window = analyze_window(opens, handoff_at, old_samples, low_t, high_t, max_gap)

    # New monitor B: convert local stamps to the transport scale
    # (transport = local + slow; a slow clock has a positive offset) and keep
    # only samples at or after the handoff tick.
    converted = [{'id': r['id'], 'local_at': r['at'], 'at': r['at'] + slow,
                  'temperature': r['temperature']} for r in new_readings]
    new_samples = [r for r in converted if handoff_at <= r['at'] <= closes]
    new_window = analyze_window(handoff_at, closes, new_samples, low_t, high_t, max_gap)

    defects = []
    for interval in old_window['intervals']:
        defects.append({**interval, 'chain': None, 'segment': 'old', 'meter': 'A'})
    for interval in new_window['intervals']:
        defects.append({**interval, 'chain': None, 'segment': 'new', 'meter': 'B'})

    excluded = []
    for reading in old_readings:
        if reading['at'] > handoff_at:
            excluded.append({'reading': reading['id'], 'meter': 'A', 'at': reading['at'],
                             'reason': 'after_handoff_responsibility'})
        elif reading['at'] < opens:
            excluded.append({'reading': reading['id'], 'meter': 'A', 'at': reading['at'],
                             'reason': 'outside_journey'})
    for reading in converted:
        if reading['at'] < handoff_at:
            reason = ('before_handoff_responsibility' if reading['at'] >= opens
                      else 'outside_journey')
            excluded.append({'reading': reading['id'], 'meter': 'B', 'local_at': reading['local_at'],
                             'transport_at': reading['at'], 'reason': reason})
        elif reading['at'] > closes:
            excluded.append({'reading': reading['id'], 'meter': 'B', 'local_at': reading['local_at'],
                             'transport_at': reading['at'], 'reason': 'outside_journey'})

    if old_window['outcome'] == 'excursion' or new_window['outcome'] == 'excursion':
        outcome = 'excursion'
    elif old_window['outcome'] == 'gap' or new_window['outcome'] == 'gap':
        outcome = 'gap'
    else:
        outcome = 'within_limits'

    return {
        'chain': chain_key(slow, handoff_at),
        'slow': slow,
        'handoff_at': handoff_at,
        'outcome': outcome,
        'old_window': {'start': opens, 'end': handoff_at, 'outcome': old_window['outcome'],
                       'spine': old_window['spine'], 'gaps': old_window['gaps'],
                       'excursions': old_window['excursions']},
        'new_window': {'start': handoff_at, 'end': closes, 'slow': slow,
                       'outcome': new_window['outcome'], 'spine': new_window['spine'],
                       'gaps': new_window['gaps'], 'excursions': new_window['excursions']},
        'defects': [{**d, 'chain': chain_key(slow, handoff_at)} for d in defects],
        'effective_evidence': [*old_window['effective'], *new_window['effective']],
        'excluded': excluded,
    }


def build_quarantine_regions(chains):
    """Merge every defect possible across feasible chains into minimal spans.

    Excursion points produced by the same archived reading under different
    clock candidates collapse to the hull of their possible transport
    positions (the shortest interval that could contain the violation).  Gap
    defects are already spans.  Overlapping/touching spans are merged into
    disjoint quarantine regions.
    """
    by_reading = {}
    regions = []
    for chain in chains:
        for defect in chain['defects']:
            if defect['kind'] == 'excursion':
                by_reading.setdefault(defect['reading'], []).append((chain['chain'], defect))
            else:
                regions.append({
                    'start': defect['start'], 'end': defect['end'],
                    'reason': 'gap', 'kind': 'gap',
                    'chain': chain['chain'], 'limit': defect.get('limit'),
                    'empty': defect.get('empty', False),
                    'chains': [chain['chain']], 'readings': []})
    for reading_id, items in by_reading.items():
        positions = [d['at'] for _, d in items]
        temperatures = sorted({d['temperature'] for _, d in items})
        regions.append({
            'start': min(positions), 'end': max(positions),
            'reason': 'possible_excursion', 'kind': 'excursion',
            'reading': reading_id,
            'temperature': temperatures[0] if len(temperatures) == 1 else temperatures,
            'chains': sorted({chain_id for chain_id, _ in items}), 'readings': [reading_id]})
    regions.sort(key=lambda region: (region['start'], region['end']))
    merged = []
    for region in regions:
        if merged and region['start'] <= merged[-1]['end']:
            current = merged[-1]
            current['end'] = max(current['end'], region['end'])
            current['chains'] = sorted(set(current.get('chains', []) + region.get('chains', [])))
            current['readings'] = sorted(set(current.get('readings', []) + region.get('readings', [])))
            current['reason'] = 'possible_violation' if current['reason'] != region['reason'] else current['reason']
            if 'kind' in current and 'kind' in region and current['kind'] != region['kind']:
                current['kind'] = 'mixed'
        else:
            merged.append(dict(region))
    return merged


def accepted_spans(opens, closes, regions):
    """Complement of the quarantine regions as certified journey spans."""
    spans = []
    cursor = opens
    for region in sorted(regions, key=lambda r: (r['start'], r['end'])):
        if cursor < region['start']:
            spans.append({'start': cursor, 'end': region['start']})
        cursor = max(cursor, region['end'])
    if cursor < closes:
        spans.append({'start': cursor, 'end': closes})
    return spans


def plan_acceptance(spec, chains):
    """Aggregate per-chain verdicts into one receiver decision."""
    outcomes = [chain['outcome'] for chain in chains]
    regions = build_quarantine_regions(chains)
    clean_chains = [chain for chain in chains if chain['outcome'] == 'within_limits']
    clean_keys = [{'slow': c['slow'], 'handoff_at': c['handoff_at'], 'chain': c['chain']}
                  for c in clean_chains]
    base = {'chains': chains, 'chain_count': len(chains),
            'release_chains': clean_keys, 'release_candidates': clean_keys,
            'quarantine': regions, 'quarantine_intervals': regions,
            'blocked_intervals': regions,
            'accepted_intervals': accepted_spans(spec['opens'], spec['closes'], regions)}

    if len(chains) == 1:
        chain = chains[0]
        if chain['outcome'] == 'within_limits':
            return {**base, 'decision': DECISION_RELEASE, 'outcome': 'within_limits',
                    'can_unload': True, 'unloadable': True, 'intervals': [],
                    'quarantine': [], 'quarantine_intervals': [], 'blocked_intervals': [],
                    'accepted_intervals': [{'start': spec['opens'], 'end': spec['closes']}],
                    'shortest_quarantine': None}
        decision = (DECISION_EXCURSION if chain['outcome'] == 'excursion'
                    else DECISION_INSUFFICIENT)
        intervals = chain['defects']
        shortest = min(intervals, key=lambda iv: iv['end'] - iv['start']) if intervals else None
        return {**base, 'decision': decision, 'outcome': chain['outcome'],
                'can_unload': False, 'unloadable': False, 'intervals': intervals,
                'shortest_quarantine': shortest}

    if all(outcome == 'gap' for outcome in outcomes):
        decision = DECISION_INSUFFICIENT
    elif all(outcome == 'excursion' for outcome in outcomes):
        decision = DECISION_EXCURSION
    elif all(outcome == 'within_limits' for outcome in outcomes):
        decision = DECISION_RELEASE
    else:
        decision = DECISION_PARTIAL

    shortest = min(regions, key=lambda r: r['end'] - r['start']) if regions else None
    return {**base, 'decision': decision,
            'outcome': 'within_limits' if decision == DECISION_RELEASE else decision,
            'can_unload': decision == DECISION_RELEASE,
            'unloadable': decision == DECISION_RELEASE,
            'intervals': regions, 'shortest_quarantine': shortest}


def _candidate_from_args(args, names, code):
    for name in names:
        if name in args and args[name] is not None:
            return candidate_ints(args[name], code)
    return None


def _resolve_acceptance(db, args):
    fields(args, ('instance', 'opens', 'closes', 'minimum', 'maximum', 'max_gap'),
           optional=('handoff', 'handoff_record', 'old_calibration', 'old_cal', 'old',
                      'from_calibration', 'new_calibration', 'new_cal', 'new', 'to_calibration',
                      'handoff_times', 'handoffs', 'handoff_at', 'slow_offsets', 'offsets',
                      'slows', 'slow', 'clock_sync', 'clock_credential', 'authority', 'policy'))
    instance = identifier(args['instance'])
    one(db, 'SELECT id FROM instances WHERE id=?', (instance,), 'unknown_instance')

    record = None
    handoff_ref = args.get('handoff') or args.get('handoff_record')
    if handoff_ref is not None:
        handoff_ref = identifier(handoff_ref)
        record = one(db, 'SELECT * FROM handoff_records WHERE id=?', (handoff_ref,),
                     'unknown_handoff_record')
        require(record['instance'] == instance, 'handoff_instance_mismatch')

    old_ref = (args.get('old_calibration') or args.get('old_cal') or args.get('old')
               or (record['old_calibration'] if record is not None else None))
    new_ref = (args.get('new_calibration') or args.get('new_cal') or args.get('new')
               or (record['new_calibration'] if record is not None else None))
    require(old_ref is not None and new_ref is not None, 'calibration_required')
    old_ref, new_ref = identifier(old_ref), identifier(new_ref)
    one(db, 'SELECT id FROM monitor_calibrations WHERE id=?', (old_ref,), 'unknown_calibration')
    one(db, 'SELECT id FROM monitor_calibrations WHERE id=?', (new_ref,), 'unknown_calibration')
    require(old_ref != new_ref, 'same_calibration')

    handoff_times = _candidate_from_args(
        args, ('handoff_times', 'handoffs', 'handoff_at'), 'invalid_handoff_times')
    if handoff_times is None:
        require(record is not None, 'handoff_times_required')
        handoff_times = candidate_ints(json.loads(record['handoff_times']), 'invalid_handoff_times')

    offsets = _candidate_from_args(args, ('slow_offsets', 'offsets', 'slows', 'slow'),
                                   'invalid_clock_offsets')
    if offsets is None:
        clock_ref = args.get('clock_sync') or args.get('clock_credential')
        if clock_ref is None and record is not None:
            clock_ref = record['clock_sync']
        require(clock_ref is not None, 'clock_offset_unknown')
        clock_ref = identifier(clock_ref)
        sync = one(db, 'SELECT * FROM monitor_clock_syncs WHERE id=?', (clock_ref,),
                   'unknown_clock_sync')
        require(sync['calibration'] == new_ref, 'clock_sync_calibration_mismatch')
        offsets = candidate_ints(json.loads(sync['slow_offsets']), 'invalid_clock_offsets')

    opens, closes = integer(args['opens']), integer(args['closes'])
    low = integer(args['minimum'], -2000, 2000)
    high = integer(args['maximum'], -2000, 2000)
    max_gap = integer(args['max_gap'], 1)
    require(opens < closes and low <= high, 'invalid_travel_limits')
    for handoff_at in handoff_times:
        require(opens < handoff_at < closes, 'handoff_outside_journey', repr(handoff_at))

    authority = args.get('authority') or (record['authority'] if record is not None else 'evidence')
    require(authority in ('evidence', 'credential', 'original'), 'invalid_acceptance_authority')

    spec = {'opens': opens, 'closes': closes, 'minimum': low, 'maximum': high, 'max_gap': max_gap}
    return {'instance': instance, 'handoff_ref': handoff_ref, 'record': record,
            'old_ref': old_ref, 'new_ref': new_ref, 'handoff_times': handoff_times,
            'offsets': offsets, 'authority': authority, 'spec': spec}


def register_handoff(db, key, args):
    """Register one legal thermometer-swap handoff chain record.

    The record binds the old (A) and new (B) calibration batches, the allowed
    handoff ticks on the transport scale, and optionally the clock-sync
    credential that converts B's local stamps.  ``evidence`` carries the pair
    of transfer evidence identities backing the handoff.
    """
    fields(args, ('instance', 'old_calibration', 'new_calibration'),
           optional=('handoff_times', 'handoffs', 'handoff_at', 'clock_sync',
                    'authority', 'evidence'))
    instance = identifier(args['instance'])
    one(db, 'SELECT id FROM instances WHERE id=?', (instance,), 'unknown_instance')
    old_ref = identifier(args['old_calibration'])
    new_ref = identifier(args['new_calibration'])
    one(db, 'SELECT id FROM monitor_calibrations WHERE id=?', (old_ref,), 'unknown_calibration')
    one(db, 'SELECT id FROM monitor_calibrations WHERE id=?', (new_ref,), 'unknown_calibration')
    require(old_ref != new_ref, 'same_calibration')

    handoff_times = _candidate_from_args(
        args, ('handoff_times', 'handoffs', 'handoff_at'), 'invalid_handoff_times')
    require(handoff_times is not None, 'handoff_times_required')

    clock_ref = args.get('clock_sync')
    if clock_ref is not None:
        clock_ref = identifier(clock_ref)
        sync = one(db, 'SELECT * FROM monitor_clock_syncs WHERE id=?', (clock_ref,),
                   'unknown_clock_sync')
        require(sync['calibration'] == new_ref, 'clock_sync_calibration_mismatch')

    authority = args.get('authority', 'evidence')
    require(authority in ('evidence', 'original'), 'invalid_handoff_authority')
    evidence = unique_ids(args.get('evidence', []))

    db.execute('INSERT INTO handoff_records VALUES (?,?,?,?,?,?,?,?)',
               (key, instance, old_ref, new_ref, encoded(handoff_times), clock_ref,
                authority, encoded(evidence)))
    return {'status': 'handoff_registered', 'handoff': key, 'instance': instance,
            'old_calibration': old_ref, 'new_calibration': new_ref,
            'handoff_times': handoff_times, 'clock_sync': clock_ref,
            'authority': authority, 'evidence': evidence}


def accept_handoff(db, key, args):
    """Run the receiver's one swap acceptance and persist the verdict."""
    resolved = _resolve_acceptance(db, args)
    spec = resolved['spec']
    old_rows = list(db.execute(
        'SELECT id,at,temperature FROM monitor_readings WHERE calibration=? ORDER BY at,id',
        (resolved['old_ref'],)))
    new_rows = list(db.execute(
        'SELECT id,at,temperature FROM monitor_readings WHERE calibration=? ORDER BY at,id',
        (resolved['new_ref'],)))
    old_readings, new_readings = _reading_dicts(old_rows), _reading_dicts(new_rows)

    chains = [
        evaluate_chain(slow=slow, handoff_at=handoff_at,
                       old_readings=old_readings, new_readings=new_readings, spec=spec)
        for slow in resolved['offsets'] for handoff_at in resolved['handoff_times']
    ]
    report = plan_acceptance(spec, chains)
    effective = sorted({evidence_id for chain in chains for evidence_id in chain['effective_evidence']})
    excluded = [item for chain in chains for item in chain['excluded']]
    report.update({
        'status': 'handoff_accepted',
        'id': key,
        'instance': resolved['instance'],
        'handoff_record': resolved['handoff_ref'],
        'authority': resolved['authority'],
        'old_calibration': resolved['old_ref'],
        'new_calibration': resolved['new_ref'],
        'opens': spec['opens'], 'closes': spec['closes'],
        'minimum': spec['minimum'], 'maximum': spec['maximum'], 'max_gap': spec['max_gap'],
        'candidate_slow_offsets': resolved['offsets'],
        'candidate_handoff_times': resolved['handoff_times'],
        'evidence': effective,
        'archived_evidence': [row['id'] for row in old_rows + new_rows],
        'excluded_evidence': excluded,
    })
    db.execute('INSERT INTO handoff_verdicts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
               (key, resolved['instance'], resolved['handoff_ref'],
                resolved['old_ref'], resolved['new_ref'], spec['opens'], spec['closes'],
                spec['minimum'], spec['maximum'], spec['max_gap'],
                report['decision'], encoded(report)))
    return report


HANDLERS = {
    'register_handoff': register_handoff,
    'accept_handoff': accept_handoff,
    # Common alternative spellings for the same receiver swap acceptance.
    'accept_swap': accept_handoff,
    'accept_swap_travel': accept_handoff,
    'accept_device_swap': accept_handoff,
    'assess_handoff': accept_handoff,
    'assess_swap': accept_handoff,
    'handoff_acceptance': accept_handoff,
    'handoff_accept': accept_handoff,
    'verify_handoff': accept_handoff,
}

# Module-level aliases for direct imports.
assess_handoff = accept_handoff
accept_swap = accept_handoff

