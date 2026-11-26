import itertools
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from workflowdesk import GROUPS, open_store
from workflowdesk.journal import RuleError

FIXTURES = Path(__file__).resolve().parents[1] / 'workflowdesk' / 'fixtures'


def command(key, op, **args):
    return {'id': key, 'op': op, 'args': args}


def wait(signal, delay, tie, on_signal, on_timer):
    return dict(kind='wait', signal=signal, delay=delay, tie=tie,
                on_signal=on_signal, on_timer=on_timer)


def effect(provider, action, undo, target):
    return dict(kind='effect', provider=provider, action=action, undo=undo, next=target)


def publish(version, tie=None, family='folio'):
    if version == 1:
        start, required = 'reserve', ['crate']
        steps = {
            'reserve': effect('vault', 'reserve_v1', 'release_v1', 'permit'),
            'permit': wait('permit', 10, tie or 'signal', 'pack', 'undo'),
            'pack': effect('case-shop', 'pack_v1', 'unpack_v1', 'handoff'),
            'handoff': wait('handoff', 8, 'timer', 'done', 'undo'),
        }
    else:
        start, required = 'reserve_new', ['case', 'lane']
        steps = {
            'reserve_new': effect('vault-v2', 'reserve_v2', 'release_v2', 'permit_new'),
            'permit_new': wait('permit', 30, tie or 'timer', 'seal', 'undo'),
            'seal': effect('case-shop-v2', 'seal_v2', 'break_seal_v2', 'handoff_new'),
            'handoff_new': wait('handoff', 6, 'signal', 'done', 'undo'),
        }
    steps.update(done=dict(kind='end', outcome='complete'), undo=dict(kind='end', outcome='unwind'))
    return command(f'publish-{family}-{version}', 'publish', family=family, version=version,
                   start=start, required=required, steps=steps)


def permit_map(**changes):
    args = dict(family='folio', source=1, target=2, approver='registry',
                wait_map={'permit': 'permit_new'}, data_map={'case': {'from': 'crate'}, 'lane': {'const': 'glass'}})
    args.update(changes)
    return command('authorize', 'authorize', **args)


def at_wait(instance='folio-17', family='folio'):
    return [command(f'{instance}-start', 'start', instance=instance, family=family, version=1,
                    at=0, data={'crate': 'C-17', 'unused': 'v1-only'}),
            command(f'{instance}-reserve', 'dispatch', instance=instance, direction='forward', visit=1, at=0),
            command(f'{instance}-reserved', 'receipt', token=f'{instance}-reserve',
                    provider='vault', result='applied', at=2)]


def sig(key='signal', at=12, instance='folio-17', visit=2, name='permit'):
    return command(key, 'signal', instance=instance, visit=visit, signal=name, at=at, payload={'permit': 'P-7'})


def close_wait(key='advance', through=12, instance='folio-17'):
    return command(key, 'advance', instance=instance, through=through)


def migrate(key='migrate', instance='folio-17', **extra):
    args = dict(instance=instance, expect_version=1, expect_visit=2, target=2)
    args.update(extra)
    return command(key, 'migrate', **args)


def dispatch(key, direction, visit, at, instance='folio-17'):
    return command(key, 'dispatch', direction=direction, visit=visit, at=at, instance=instance)


def receipt(key, token, provider, result, at, op='receipt'):
    return command(key, op, token=token, provider=provider, result=result, at=at)


class DeskTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'desk.sqlite'
        self.reopen()

    def reopen(self):
        if hasattr(self, 'desk'):
            self.desk.close()
        self.desk = open_store(self.path)
        self.addCleanup(self.desk.close)

    def apply(self, *items):
        return [self.desk.apply(item) for item in items]

    def assert_statuses(self, items, *expected):
        self.assertEqual([r['status'] for r in self.apply(*items)], list(expected))

    def code(self, item, expected):
        value = self.desk.apply(item)
        self.assertEqual((value['status'], value['code']), ('rejected', expected))

    def ready(self):
        self.assert_statuses([publish(1), publish(2), permit_map(), *at_wait()],
                             'definition_published', 'definition_published', 'upgrade_authorized',
                             'started', 'dispatched', 'forward_applied')

    def row(self, table, **attrs):
        found = [r for r in self.desk.read_state()[table] if all(r.get(k) == v for k, v in attrs.items())]
        self.assertEqual(len(found), 1, (table, attrs))
        return found[0]

    def enter_second_wait(self):
        self.ready()
        self.apply(sig(at=11), migrate(), close_wait(), dispatch('seal', 'forward', 3, 12),
                   receipt('sealed', 'seal', 'case-shop-v2', 'applied', 13))
        self.assertEqual(self.row('instances')['step'], 'handoff_new')

    def test_definition_rejects_cycles_and_publication_gap(self):
        early = publish(2)
        early['id'] = 'premature'
        self.code(early, 'nonconsecutive_definition')
        broken = publish(1)
        broken['id'] = 'cyclic'
        broken['args']['steps']['pack']['next'] = 'permit'
        self.code(broken, 'definition_cycle')
        self.assert_statuses([publish(1), publish(2)], 'definition_published', 'definition_published')
        duplicate = publish(1)
        duplicate['id'] = 'publish-again'
        self.code(duplicate, 'nonconsecutive_definition')
        self.assertEqual(sorted(r['version'] for r in self.desk.read_state()['definitions']), [1, 2])

    def test_definition_rejects_unreachable_and_dangling_steps(self):
        unreachable = publish(1)
        unreachable['id'] = 'unreachable'
        unreachable['args']['steps']['spare'] = dict(kind='end', outcome='complete')
        self.code(unreachable, 'unreachable_steps')
        dangling = publish(1)
        dangling['args']['steps']['handoff']['on_timer'] = 'missing'
        self.code(dangling, 'dangling_edge')
        self.assertEqual(self.desk.read_state()['steps'], [])

    def test_map_checks_signal_and_guaranteed_data(self):
        self.apply(publish(1), publish(2))
        bad = permit_map(wait_map={'handoff': 'permit_new'})
        bad['id'] = 'changed-signal'
        self.code(bad, 'signal_contract_changed')
        bad = permit_map(data_map={'case': {'from': 'optional'}, 'lane': {'const': 'glass'}})
        bad['id'] = 'unguaranteed'
        self.code(bad, 'source_field_not_guaranteed')
        bad = permit_map(data_map={'case': {'from': 'crate'}})
        bad['id'] = 'missing-field'
        self.code(bad, 'target_field_unmapped')
        self.assert_statuses([permit_map()], 'upgrade_authorized')

    def test_starts_pin_explicit_definition_and_require_data(self):
        self.apply(publish(1), publish(2))
        bad = command('bad', 'start', instance='bad', family='folio', version=2, at=0, data={'crate': 'C'})
        self.code(bad, 'instance_data_missing')
        self.apply(at_wait()[0])
        self.assertEqual((self.row('instances')['version'], self.row('forwards')['provider']), (1, 'vault'))

    def test_first_signal_by_event_time_then_receipt_not_arrival(self):
        inputs = [sig('a-at-8', 8), sig('z-at-8', 8), sig('earliest-arriving', 10)]
        for permutation in itertools.permutations(inputs):
            with self.subTest(order=[x['id'] for x in permutation]), closing(open_store(':memory:')) as store:
                for item in [publish(1), *at_wait(), *permutation]:
                    self.assertNotEqual(store.apply(item)['status'], 'rejected')
                result = store.apply(close_wait(through=11))
                self.assertEqual((result['evidence'], result['winner'], result['settled_at']),
                                 ('a-at-8', 'signal', 8))

    def test_frontier_refuses_late_and_wrong_visit(self):
        self.ready()
        self.assert_statuses([close_wait(through=8)], 'frontier_advanced')
        self.code(sig('sealed', 8), 'signal_behind_frontier')
        self.code(sig('stale', 9, visit=1), 'stale_wait_address')
        self.code(sig('wrong', 9, name='handoff'), 'wrong_signal')
        self.code(sig('late', 13), 'signal_after_deadline')
        self.assertEqual(self.apply(close_wait('timer'))[0]['winner'], 'timer')

    def test_two_authorized_tie_policies_change_folio_outcome(self):
        for tie, outcome, phase in [('signal', 'signal', 'effect'), ('timer', 'timer', 'compensating')]:
            with self.subTest(tie=tie), closing(open_store(':memory:')) as store:
                for item in [publish(1, tie=tie), *at_wait(), sig()]:
                    store.apply(item)
                result = store.apply(close_wait())
                self.assertEqual((result['winner'], result['phase']), (outcome, phase))

    def test_migration_preserves_queued_tie_evidence_and_enters_new_graph(self):
        self.ready()
        self.apply(sig())
        moved, settled = self.apply(migrate(), close_wait())
        self.assertEqual((moved['deadline'], moved['tie'], moved['origin_version']), (12, 'signal', 1))
        self.assertEqual((settled['winner'], settled['evidence'], settled['step']), ('signal', 'signal', 'seal'))
        self.assertEqual(json.loads(self.row('forwards', visit=3)['payload']), {'case': 'C-17', 'lane': 'glass'})
        self.assertEqual(self.row('migration_receipts')['old_step'], 'permit')
        self.assertTrue(self.desk.audit()['verified'])

    def test_pinned_and_mapped_contracts_dispatch_different_work_for_same_signal(self):
        raw_input = [publish(1), publish(2), permit_map(), *at_wait(), sig()]
        outcomes = []
        for move in (False, True):
            with closing(open_store(':memory:')) as store:
                for item in raw_input:
                    store.apply(item)
                if move:
                    store.apply(migrate())
                verdict = store.apply(close_wait())
                issued = store.apply(dispatch('package', 'forward', 3, 12))
                outcomes.append((verdict['winner'], issued['provider'], issued['operation'], issued['payload']))
        self.assertEqual(outcomes, [
            ('signal', 'case-shop', 'pack_v1', {'crate': 'C-17', 'unused': 'v1-only'}),
            ('signal', 'case-shop-v2', 'seal_v2', {'case': 'C-17', 'lane': 'glass'}),
        ])

    def test_migrate_cas_blocks_intervening_close_and_duplicate_migration(self):
        self.ready()
        self.apply(migrate())
        self.code(migrate('old-read'), 'stale_instance_version_or_visit')
        self.apply(close_wait())
        self.code(migrate('closed-read', expect_version=2, expect_visit=3), 'upgrade_at_wait_only')
        self.assertEqual(len(self.desk.read_state()['migration_receipts']), 1)

    def test_wait_only_and_unmapped_checkpoints_are_separate(self):
        self.ready()
        self.apply(sig(at=11), close_wait())
        self.code(migrate('effect-upgrade', expect_visit=3), 'upgrade_at_wait_only')
        self.apply(dispatch('pack', 'forward', 3, 12), receipt('packed', 'pack', 'case-shop', 'applied', 15))
        self.code(migrate('handoff-upgrade', expect_visit=4), 'active_wait_unmapped')
        self.assertEqual(self.row('instances')['version'], 1)
        self.apply(sig('handoff', 17, visit=4, name='handoff'), close_wait('handoff-close', 18))
        self.assertEqual(self.row('instances')['phase'], 'completed')

    def test_following_wait_uses_new_version_clock_and_semantics(self):
        self.enter_second_wait()
        latest = self.row('waits', visit=4)
        self.assertEqual((latest['due'], latest['origin_version'], latest['tie']), (19, 2, 'signal'))
        self.code(sig('old-address', 14), 'stale_wait_address')
        self.apply(sig('handoff', 19, visit=4, name='handoff'), close_wait('handoff-close', 19))
        self.assertEqual(self.row('instances')['phase'], 'completed')

    def test_failed_new_forward_creates_only_confirmed_original_undo(self):
        self.ready()
        self.apply(sig(), migrate(), close_wait(), dispatch('seal', 'forward', 3, 12))
        self.apply(receipt('unknown', 'seal', 'case-shop-v2', 'unknown', 13))
        self.code(dispatch('duplicate-send', 'forward', 3, 14), 'forward_not_dispatchable')
        self.assertEqual(self.desk.read_state()['undos'], [])
        self.reopen()
        result = self.apply(receipt('confirmed-fail', 'seal', 'case-shop-v2', 'failed', 14, 'reconcile'))[0]
        self.assertEqual((result['status'], result['undo_count']), ('compensating', 1))
        old = self.apply(dispatch('release', 'undo', 1, 14))[0]
        self.assertEqual((old['operation'], old['payload']['crate'], old['original_receipt']),
                         ('release_v1', 'C-17', 'folio-17-reserved'))
        self.apply(receipt('released', 'release', 'vault', 'applied', 15))
        self.assertEqual(self.row('instances')['phase'], 'compensated')
        self.assertTrue(self.desk.audit()['verified'])

    def test_reverse_compensation_unknown_and_retry_survive_reopen(self):
        self.enter_second_wait()
        self.apply(close_wait('handoff-timer', 19))
        self.code(dispatch('release-too-early', 'undo', 1, 19), 'undo_out_of_order')
        first = self.apply(dispatch('undo-seal-1', 'undo', 3, 19))[0]
        self.code(receipt('wrong-provider', 'undo-seal-1', 'vault', 'applied', 20), 'wrong_effect_provider')
        self.apply(receipt('uncertain-undo', 'undo-seal-1', 'case-shop-v2', 'unknown', 20))
        self.reopen()
        self.code(dispatch('unsafe-retry', 'undo', 3, 21), 'undo_not_dispatchable')
        failed = self.apply(receipt('resolved-undo', 'undo-seal-1', 'case-shop-v2', 'failed', 21, 'reconcile'))[0]
        self.assertEqual(failed['status'], 'undo_retryable')
        second = self.apply(dispatch('undo-seal-2', 'undo', 3, 21))[0]
        self.assertEqual((second['attempt'], second['effect_key'], second['operation']),
                         (2, first['effect_key'], 'break_seal_v2'))
        self.code(receipt('stale-provider', 'undo-seal-1', 'case-shop-v2', 'applied', 22), 'attempt_not_awaiting_receipt')
        self.apply(receipt('unsealed', 'undo-seal-2', 'case-shop-v2', 'applied', 22))
        self.apply(dispatch('release', 'undo', 1, 22), receipt('released', 'release', 'vault', 'applied', 23))
        self.assertEqual(self.row('instances')['phase'], 'compensated')
        self.assertTrue(self.desk.audit()['verified'])

    def test_reconcile_applied_forward_preserves_actual_confirmation(self):
        self.ready()
        self.apply(sig(), migrate(), close_wait(), dispatch('seal', 'forward', 3, 12))
        self.apply(receipt('uncertain', 'seal', 'case-shop-v2', 'unknown', 12))
        self.code(receipt('direct', 'seal', 'case-shop-v2', 'applied', 13), 'attempt_not_awaiting_receipt')
        self.apply(receipt('applied-after-query', 'seal', 'case-shop-v2', 'applied', 14, 'reconcile'))
        self.apply(close_wait('timeout', 20))
        undo = self.apply(dispatch('unseal', 'undo', 3, 20))[0]
        self.assertEqual(undo['original_receipt'], 'applied-after-query')

    def test_cancel_refuses_buffered_signal_or_due_timer(self):
        self.ready()
        self.apply(sig(at=11))
        self.code(command('cancel-at-signal', 'cancel', instance='folio-17', visit=2, at=11), 'resolve_wait_first')
        self.code(command('cancel-at-deadline', 'cancel', instance='folio-17', visit=2, at=12), 'resolve_wait_first')
        result = self.apply(command('earlier-cancel', 'cancel', instance='folio-17', visit=2, at=10))[0]
        self.assertEqual(result['status'], 'compensating')
        self.code(sig('after-cancel', 11), 'stale_wait_address')

    def test_interruption_and_raw_replay_detect_projection_corruption(self):
        self.ready()
        self.apply(sig())
        before = self.desk.read_state()
        with self.assertRaisesRegex(RuntimeError, 'interruption'):
            self.desk.apply(migrate(), crash=True)
        self.reopen()
        self.assertEqual(before, self.desk.read_state())
        self.apply(migrate(), close_wait())
        self.assertTrue(self.desk.audit()['verified'])
        self.desk.db.execute("UPDATE waits SET due=99 WHERE visit=2")
        self.assertEqual(self.desk.audit()['changed'], ['waits'])

    def test_command_identity_and_raw_spelling_is_preserved(self):
        item = publish(1)
        raw = '  ' + json.dumps(item, ensure_ascii=False) + '  \r\n'
        first = self.desk.apply_raw(raw)
        self.assertEqual(first, self.desk.apply(item))
        self.assertEqual(self.row('command_log')['raw'], raw)
        item['args']['required'] = []
        with self.assertRaisesRegex(RuleError, 'publish-folio-1'):
            self.desk.apply(item)
        self.assertTrue(self.desk.audit()['verified'])

    def test_concurrent_migration_and_frontier_never_double_move(self):
        self.ready()
        self.apply(sig())
        start = Barrier(2)

        def submit(item):
            with closing(open_store(self.path)) as desk:
                start.wait(timeout=5)
                return desk.apply(item)

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(submit, migrate())
            two = pool.submit(submit, close_wait())
            upgrade, resolved = one.result(), two.result()
        self.assertEqual(resolved['winner'], 'signal')
        if upgrade['status'] == 'migrated':
            self.assertEqual(self.row('instances')['step'], 'seal')
        else:
            self.assertEqual(upgrade['code'], 'stale_instance_version_or_visit')
            self.assertEqual(self.row('instances')['step'], 'pack')
        self.assertTrue(self.desk.audit()['verified'])

    def test_fixtures_and_fresh_process_audit(self):
        root = self.path.parent
        for group in GROUPS:
            for flavor in ('normal', 'failure'):
                with self.subTest(group=group, flavor=flavor), closing(open_store(root / f'{group}-{flavor}.sqlite')) as store:
                    store.load(FIXTURES / f'{group}-setup.jsonl')
                    values = store.load(FIXTURES / f'{group}-{flavor}.jsonl', GROUPS[group])
                    self.assertTrue(values)
                    self.assertEqual(any(x['status'] == 'rejected' for x in values), flavor == 'failure')
                    self.assertTrue(store.audit()['verified'])
        db = root / 'external.sqlite'
        self.assertFalse(db.exists())
        call = [sys.executable, '-B', '-m', 'workflowdesk', '--db', str(db)]
        demo = subprocess.run([*call, 'demo'], check=True, capture_output=True, text=True)
        self.assertIn('compensated', demo.stdout)
        audit = subprocess.run([*call, 'audit'], check=True, capture_output=True, text=True)
        self.assertTrue(json.loads(audit.stdout)['verified'])


if __name__ == '__main__':
    unittest.main()
