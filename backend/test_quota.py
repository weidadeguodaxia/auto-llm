"""Quota contracts using only temporary usage databases, fixed clocks and synthetic IDs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal, localcontext
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from backend.quota import QuotaError, QuotaStore
from backend.usage import UsageStore


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'usage.db'
        self.q = QuotaStore(self.path)
        clock = patch('backend.quota.time.time', return_value=1000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def error(self, code, status, fn, *args, **kwargs):
        with self.assertRaises(QuotaError) as caught:
            fn(*args, **kwargs)
        self.assertEqual((caught.exception.code, caught.exception.status), (code, status))
        return caught.exception.detail

    def sql(self, query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchall()

    def test_default_plan_follow_and_positive_limits_only(self):
        self.assertEqual(self.q.plans(), [dict(id='default', name='默认套餐', limit_5h_usd='25', limit_7d_usd='100')])
        for bad in (None, 0, -1, False, 'NaN', 'Infinity', '1e-19'):
            for args in [(bad, '1'), ('1', bad)]:
                self.error('quota_invalid', 400, self.q.save_plan, None, 'plan', *args)
        self.assertEqual(len(self.q.plans()), 1)
        self.assertIsNone(self.q.check('k')['plan_id'])
        self.assertEqual(self.q.status('k')['effective_plan_id'], 'default')
        self.assertEqual(self.q.status('k')['windows']['7d'], dict(used_usd='0', limit_usd='100', expires_at=None))
        self.assertFalse(self.sql('SELECT * FROM quota_windows'))
        plan = self.q.save_plan(None, 'trial', '0.1', 6)
        self.q.assign('k', plan['id'])
        self.q.admit('k', 'a')
        self.q.settle('a', Decimal('.10'))
        self.q.save_plan(plan['id'], 'raised', 3, 7)
        self.assertEqual(self.q.check('k')['windows']['5h']['used_usd'], '0.1')
        self.q.assign('k', None)
        self.assertEqual(self.q.check('k')['windows']['5h']['limit_usd'], '25')
        self.q.delete_plan(plan['id'])
        self.error('quota_plan_not_found', 404, self.q.assign, 'k', plan['id'])
        self.error('quota_plan_protected', 409, self.q.delete_plan, 'default', live_key_ids=set())

    def test_reset_restarts_both_cycles_on_first_positive_settlement(self):
        self.q.admit('k', 'old')
        self.q.admit('k', 'paid')
        self.q.settle('paid', '100')
        self.clock.return_value += 200
        detail = self.error('quota_exceeded', 429, self.q.admit, 'k', 'denied')
        self.assertEqual([(w['period'], w['expires_at']) for w in detail['windows']], [('5h', 19000), ('7d', 605800)])
        self.assertEqual(self.sql("SELECT count(*) FROM quota_requests WHERE request_id='denied'"), [(0,)])
        self.q.reset('k', '5h', 'emergency', 'admin')
        self.assertEqual(self.q.status('k')['windows']['5h'], dict(used_usd='0', limit_usd='25', expires_at=None))
        self.assertEqual([w['period'] for w in self.error('quota_exceeded', 429, self.q.check, 'k')['windows']], ['7d'])
        self.q.settle('old', 3)
        self.assertEqual(self.q.status('k')['windows']['7d']['used_usd'], '103')
        self.assertEqual(self.q.status('k')['windows']['5h']['used_usd'], '0')
        self.assertEqual(self.sql("SELECT used_usd FROM quota_windows WHERE active=0 AND period='5h'"), [('103',)])
        self.q.reset('k', '7d', 'emergency', 'admin')
        self.q.admit('k', 'zero')
        self.clock.return_value += 100
        self.q.settle('zero', 0)
        self.assertIsNone(self.q.status('k')['windows']['5h']['expires_at'])
        self.assertIsNone(self.q.status('k')['windows']['7d']['expires_at'])
        self.q.admit('k', 'new')
        self.clock.return_value += 123
        self.q.settle('new', 1)
        self.assertEqual(self.q.status('k')['windows']['5h']['expires_at'], 19423)
        self.assertEqual(self.q.status('k')['windows']['7d']['expires_at'], 606223)
        self.q.reset('k', '5h', 'second grant', 'reviewer')
        record = self.q.audit('k', limit=1)[0]
        self.assertEqual((record['period'], record['before_remaining_usd'], record['after_remaining_usd'],
                          record['reason'], record['actor'], record['created_at']), ('5h', '24', '25', 'second grant', 'reviewer', 1423))
        self.assertEqual(self.q.check('k')['windows']['7d']['expires_at'], 606223)
        self.assertIsNone(self.q.check('k')['windows']['5h']['expires_at'])

    def test_reset_keys_filters_effective_plan_and_is_atomic(self):
        plan = self.q.save_plan(None, 'team', 25, 100)
        for key in ('default-key', 'team-key', 'pending-key'):
            self.q.admit(key, key + '-paid')
            self.q.settle(key + '-paid', 5)
        self.q.assign('team-key', plan['id'])
        self.q.admit('default-key', 'old-inflight')
        self.q.admit('pending-key', 'pending')
        self.q.pending('pending')
        before = self.q.status('default-key')['windows']
        audit = __import__('backend.quota', fromlist=['_audit'])._audit
        calls = 0
        def fail_on_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise sqlite3.OperationalError('synthetic failure')
            return audit(*args, **kwargs)
        with patch('backend.quota._audit', side_effect=fail_on_second):
            self.error('quota_storage', 503, self.q.reset_keys,
                       ['default-key', 'team-key'], 'batch', 'admin')
        self.assertEqual(self.q.status('default-key')['windows'], before)
        self.assertEqual(self.q.reset_keys(['default-key', 'team-key', 'pending-key'], 'batch', 'admin',
                                           plan_id='default'), {'count': 2})
        for period in ('5h', '7d'):
            after = self.q.status('default-key')['windows'][period]
            self.assertEqual((after['used_usd'], after['expires_at']), ('0', None))
        self.assertEqual(self.q.status('team-key')['windows']['5h']['used_usd'], '5')
        self.assertEqual(self.q.status('pending-key')['pending_count'], 1)
        self.q.settle('old-inflight', 2)
        self.assertEqual(self.q.status('default-key')['windows']['5h']['used_usd'], '0')
        self.assertEqual(len([event for event in self.q.audit('default-key') if event['action'] == 'reset']), 2)
        self.error('quota_plan_not_found', 404, self.q.reset_keys, ['team-key'], 'batch', 'admin', plan_id='missing')
        self.assertEqual(self.q.reset_keys(['default-key', 'team-key', 'pending-key'], 'all', 'admin'), {'count': 3})
        self.assertEqual(self.q.status('team-key')['windows']['7d']['used_usd'], '0')

    def test_exact_expiry_and_idle_time_only_admission_starts_a_new_cycle(self):
        self.q.admit('k', 'old')
        self.q.admit('k', 'paid')
        self.q.settle('paid', 25)
        self.clock.return_value = 18999
        self.error('quota_exceeded', 429, self.q.check, 'k')
        self.clock.return_value = 19000
        self.assertIsNone(self.q.check('k')['windows']['5h']['expires_at'])
        self.q.reset('k', '5h', 'idle', 'admin')
        self.clock.return_value = 30000
        self.q.admit('k', 'new')
        self.q.settle('old', 2)
        self.q.settle('new', 3)
        self.assertEqual(self.q.status('k')['windows']['5h'], dict(used_usd='3', limit_usd='25', expires_at=48000))
        self.assertEqual(self.q.status('k')['windows']['7d']['used_usd'], '30')
        self.clock.return_value = 605800
        self.assertTrue(all(w['expires_at'] is None for w in self.q.check('k')['windows'].values()))

    def test_temporary_finalization_failure_does_not_leave_a_free_inflight(self):
        self.q.admit('a', 'lost-write')
        self.q.hold('a', 'lost-write')
        self.q.check('other')
        self.q.admit('a', 'next')
        self.assertEqual(self.q.list_pending('a')[0]['request_id'], 'lost-write')

    def test_batch_free_reconciliation_is_atomic_and_scoped(self):
        for key, request in [('a', 'one'), ('a', 'two'), ('b', 'other')]:
            self.q.admit(key, request)
            self.q.pending(request)
        self.error('quota_request_not_found', 404, self.q.reconcile_free, 'a', ['one', 'other'], 'admin')
        self.assertEqual(self.q.status('a')['pending_count'], 2)
        self.error('quota_invalid', 400, self.q.reconcile_free, 'a', ['one', 'one'], 'admin')
        self.assertEqual(self.q.reconcile_free('a', ['one', 'two'], 'admin'), {'count': 2})
        self.assertEqual(self.q.status('a')['pending_count'], 0)
        self.assertEqual(self.q.status('b')['pending_count'], 1)
        self.assertEqual(self.q.status('a')['windows']['5h']['used_usd'], '0')
        events = [event for event in self.q.audit('a') if event['action'] == 'reconcile']
        self.assertEqual(len(events), 2)
        self.assertTrue(all(event['amount_usd'] == '0' and event['actor'] == 'admin' for event in events))
        self.error('quota_request_conflict', 409, self.q.reconcile_free, 'a', ['one'], 'admin')

    def test_pending_reconcile_ownership_and_explicit_recovery(self):
        self.q.admit('a', 'first')
        self.q.admit('a', 'second')
        self.q.admit('b', 'other')
        self.q.pending('first')
        self.q.pending('first')
        self.q.check('a')
        self.q.check('b')
        self.error('quota_request_not_found', 404, self.q.reconcile, 'first', 9, 'fix', 'admin', key_id='b')
        self.error('quota_request_conflict', 409, self.q.settle, 'first', 9)
        self.assertEqual(self.q.status('a')['pending_count'], 1)
        self.q = QuotaStore(self.path)
        self.assertEqual(self.q.status('b')['pending_count'], 0)
        self.assertEqual(self.q.recover(), 2)
        self.assertEqual(self.q.recover(), 0)
        self.assertEqual([r['request_id'] for r in self.q.list_pending('a')], ['first', 'second'])
        self.q.reset('a', '5h', 'grant', 'admin')
        self.q.reconcile('first', 9, 'verified', 'admin', key_id='a')
        self.q.reconcile('first', '9.00', 'retry', 'admin', key_id='a')
        self.error('quota_request_not_found', 404, self.q.reconcile, 'first', 9, 'retry', 'admin', key_id='b')
        self.error('quota_request_conflict', 409, self.q.reconcile, 'first', 10, 'retry', 'admin')
        self.q.reconcile('second', 0, 'verified', 'admin')
        windows = self.q.check('a')['windows']
        self.assertEqual((windows['5h']['used_usd'], windows['7d']['used_usd']), ('0', '9'))
        self.assertEqual([r['action'] for r in self.q.audit('a')], ['reconcile', 'reconcile', 'reset', 'recover', 'pending'])
        self.assertEqual(self.q.status('b')['pending_count'], 1)

    def test_exact_arithmetic_and_concurrent_admission_and_idempotent_settlement(self):
        barrier = Barrier(8)
        def admit(i):
            barrier.wait()
            self.q.admit('k', str(i))
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(admit, range(8)))
            self.assertEqual(self.sql('SELECT COUNT(*) FROM quota_windows'), [(2,)])
            list(pool.map(lambda i: self.q.settle(str(i % 8), '0.100000000000000001'), range(32)))
        self.assertEqual(self.q.check('k')['windows']['7d']['used_usd'], '0.800000000000000008')
        self.error('quota_request_conflict', 409, self.q.admit, 'b', '1')
        self.error('quota_request_conflict', 409, self.q.settle, '1', 0)
        self.q.admit('k', 'last')
        with localcontext() as ctx:
            ctx.prec = 4
            self.q.settle('last', '24.199999999999999992')
        self.error('quota_exceeded', 429, self.q.admit, 'k', 'after_precheck')
        self.assertEqual(self.q.status('k')['windows']['5h']['used_usd'], '25')

    def test_deleting_plan_detaches_only_its_stale_bindings_and_preserves_history(self):
        p = self.q.save_plan(None, 'custom', 1, 2)['id']
        other = self.q.save_plan(None, 'other', 3, 4)['id']
        self.q.assign('deleted', p)
        self.q.assign('live', p)
        self.q.assign('unrelated', other)
        self.q.admit('deleted', 'paid')
        self.q.settle('paid', '.9')
        self.error('quota_plan_protected', 409, self.q.delete_plan, p)
        self.error('quota_plan_protected', 409, self.q.delete_plan, p, live_key_ids={'live'})
        self.assertEqual(self.q.status('deleted')['plan_id'], p)  # failed operation rolled back
        self.q.assign('live', None)
        self.q.delete_plan(p, live_key_ids={'live'})
        self.assertIsNone(self.q.status('deleted')['plan_id'])
        self.assertEqual(self.q.status('deleted')['windows']['5h']['used_usd'], '0.9')
        self.assertEqual(self.q.status('unrelated')['plan_id'], other)
        self.assertEqual([r['action'] for r in self.q.audit('deleted')], ['detach_deleted_key', 'assign'])
        self.assertEqual(self.q.audit(None)[0]['before']['id'], p)

    def test_statistics_clear_does_not_clear_ledger_or_audit(self):
        stats = UsageStore(self.path)
        self.addCleanup(stats.close)
        self.q.admit('k', 'shared-id')
        self.q.pending('shared-id')
        self.q.reconcile('shared-id', 2, 'verified', 'admin', key_id='k')
        stats.record(dict(id='shared-id', created_at=1000, key_id='k', key_name='k'))
        self.assertEqual(stats.clear(1001), 1)
        self.assertEqual(QuotaStore(self.path).check('k')['windows']['7d']['used_usd'], '2')
        self.assertEqual(self.q.audit('k')[0]['request_id'], 'shared-id')
        self.q.settle('shared-id', 2)
        self.assertEqual(self.q.check('k')['windows']['7d']['used_usd'], '2')

    def test_invalid_admin_metadata_and_failed_audit_roll_back_money(self):
        self.q.admit('k', 'r')
        for period, reason, actor in [('all', 'why', 'admin'), ('5h', ' ', 'admin'), ('7d', 'why', '')]:
            self.error('quota_invalid', 400, self.q.reset, 'k', period, reason, actor)
        self.q.pending('r')
        with patch('backend.quota._audit', side_effect=sqlite3.OperationalError('private data')):
            self.error('quota_storage', 503, self.q.reconcile, 'r', 3, 'fix', 'admin')
        self.assertEqual(self.q.status('k')['pending_count'], 1)
        self.assertEqual(self.q.status('k')['windows']['5h']['used_usd'], '0')
