"""Key-scoped quota ledger in the usage database, independent of usage retention.

Public amounts are decimal USD strings; all limits are positive. Windows
start on the first admission, not on inspection. Limits are checked against actual
settlements; concurrent in-flight work can therefore overshoot a limit. The caller
owns the global pricing/enable switch and must call recover() only at single-worker
startup, before accepting traffic. IDs identify internal objects, not credentials.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3
import time
from threading import Lock
from uuid import uuid4

from backend.migrations import migrate_database
from backend.sqlite_writer import open_database

DEFAULT_PLAN_ID = 'default'
PERIODS = {'5h': 5 * 3600, '7d': 7 * 86400}


class QuotaError(Exception):
    def __init__(self, code, status, detail=None):
        self.code, self.status, self.detail = code, status, detail
        super().__init__(code)


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise QuotaError('quota_invalid', 400, {'field': field})
    return value


def _amount(value):
    # Reject rather than round. Bound the exponent *before* expanding user input.
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation):
        number = None
    if number is None or not number.is_finite() or number < 0 or number.adjusted() >= 30:
        raise QuotaError('quota_invalid', 400, {'field': 'amount_usd'})
    if not number:
        return '0'
    _, digits, exponent = number.as_tuple()
    if exponent < -18 and any(digits[exponent + 18:]):
        raise QuotaError('quota_invalid', 400, {'field': 'amount_usd'})
    whole, _, fraction = format(number, 'f').partition('.')
    return (whole + '.' + fraction.rstrip('0')).rstrip('.')


def _units(text):
    # Integer arithmetic bypasses both SQLite numeric coercion and Decimal's
    # ambient precision/rounding context, including when totals exceed a limit.
    whole, _, fraction = text.partition('.')
    return int(whole + fraction.ljust(18, '0'))


def _usd(units):
    total = str(units).zfill(19)
    return (total[:-18] + '.' + total[-18:].rstrip('0')).rstrip('.')


def _limit(value):
    amount = _amount(value)
    if amount == '0':
        raise QuotaError('quota_invalid', 400, {'field': 'limit_usd'})
    return amount


def _audit(db, key_id, action, *, actor=None, reason=None, **details):
    db.execute('INSERT INTO quota_audit(key_id,action,created_at,actor,reason,document) VALUES(?,?,?,?,?,?)',
               (key_id, action, int(time.time()), actor, reason, json.dumps(details, ensure_ascii=False)))


class QuotaStore:
    def __init__(self, path):
        self.path = Path(path)
        self._unwritten = {}
        self._lock = Lock()
        try:
            migrate_database('usage', self.path, create=True)
        except sqlite3.Error:
            raise QuotaError('quota_storage', 503) from None

    @contextmanager
    def _transaction(self, *, write=False):
        try:
            with closing(open_database(self.path, readonly=not write)) as db, db:
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('PRAGMA busy_timeout=5000')
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
        except sqlite3.Error:
            raise QuotaError('quota_storage', 503) from None

    @staticmethod
    def _plan(db, plan_id):
        row = db.execute('SELECT * FROM quota_plans WHERE id=?', (_text(plan_id, 'plan_id'),)).fetchone()
        if row is None:
            raise QuotaError('quota_plan_not_found', 404)
        return dict(row)

    def plans(self):
        with self._transaction() as db:
            return [dict(r) for r in db.execute("SELECT * FROM quota_plans ORDER BY id!='default', name, id")]

    def save_plan(self, plan_id, name, limit_5h_usd, limit_7d_usd):
        plan = dict(id=uuid4().hex if plan_id is None else _text(plan_id, 'plan_id'),
                    name=_text(name, 'name').strip(),
                    limit_5h_usd=_limit(limit_5h_usd),
                    limit_7d_usd=_limit(limit_7d_usd))
        with self._transaction(write=True) as db:
            before = None if plan_id is None else self._plan(db, plan_id)
            db.execute('INSERT INTO quota_plans VALUES(:id,:name,:limit_5h_usd,:limit_7d_usd) '
                       'ON CONFLICT(id) DO UPDATE SET name=excluded.name, limit_5h_usd=excluded.limit_5h_usd, '
                       'limit_7d_usd=excluded.limit_7d_usd', plan)
            _audit(db, None, 'save_plan', before=before, after=plan)
        return plan

    def delete_plan(self, plan_id, *, live_key_ids=None):
        with self._transaction(write=True) as db:
            plan = self._plan(db, plan_id)
            if plan_id == DEFAULT_PLAN_ID:
                raise QuotaError('quota_plan_protected', 409)
            if live_key_ids is not None:
                if not isinstance(live_key_ids, (set, frozenset)) or not all(isinstance(k, str) for k in live_key_ids):
                    raise QuotaError('quota_invalid', 400, {'field': 'live_key_ids'})
                bound = db.execute('SELECT key_id FROM quota_assignments WHERE plan_id=?', (plan_id,)).fetchall()
                for (key_id,) in bound:
                    if key_id not in live_key_ids:
                        db.execute('DELETE FROM quota_assignments WHERE key_id=? AND plan_id=?', (key_id, plan_id))
                        _audit(db, key_id, 'detach_deleted_key', before=plan_id, after=None)
            if db.execute('SELECT 1 FROM quota_assignments WHERE plan_id=? LIMIT 1', (plan_id,)).fetchone():
                raise QuotaError('quota_plan_protected', 409)
            db.execute('DELETE FROM quota_plans WHERE id=?', (plan_id,))
            _audit(db, None, 'delete_plan', before=plan)

    @staticmethod
    def _assignment(db, key_id):
        row = db.execute('SELECT plan_id FROM quota_assignments WHERE key_id=?', (_text(key_id, 'key_id'),)).fetchone()
        return row[0] if row else None

    def assign(self, key_id, plan_id, *, actor=None):
        with self._transaction(write=True) as db:
            before = self._assignment(db, key_id)
            if plan_id is None:
                db.execute('DELETE FROM quota_assignments WHERE key_id=?', (key_id,))
            else:
                self._plan(db, plan_id)
                db.execute('INSERT INTO quota_assignments VALUES(?,?) ON CONFLICT(key_id) DO UPDATE SET '
                           'plan_id=excluded.plan_id', (key_id, plan_id))
            _audit(db, key_id, 'assign', actor=actor, before=before, after=plan_id)

    def _snapshot(self, db, key_id, now, *, include_plan=False):
        assigned = self._assignment(db, key_id)
        plan = self._plan(db, assigned or DEFAULT_PLAN_ID)
        active = {r['period']: r for r in db.execute('SELECT * FROM quota_windows WHERE key_id=? AND active=1 '
                                                     'AND (expires_at=0 OR expires_at>?)', (key_id, now))}
        windows = {p: dict(used_usd=active[p]['used_usd'] if p in active else '0',
                           limit_usd=plan['limit_' + p + '_usd'],
                           expires_at=active[p]['expires_at'] if p in active and active[p]['expires_at'] > 0 else None)
                   for p in PERIODS}
        counts = dict(db.execute("SELECT state,count(*) FROM quota_requests WHERE key_id=? AND state IN ('pending','inflight') GROUP BY state", (key_id,)))
        status = dict(key_id=key_id, plan_id=assigned, effective_plan_id=plan['id'], windows=windows,
                      pending_count=counts.get('pending', 0), inflight_count=counts.get('inflight', 0))
        if include_plan:
            status['effective_plan'] = plan
        return status, active

    def status(self, key_id, *, include_plan=False):
        with self._transaction() as db:
            return self._snapshot(db, key_id, int(time.time()), include_plan=include_plan)[0]

    @staticmethod
    def _enforce(status):
        exceeded = [{'period': period, **window} for period, window in status['windows'].items()
                    if Decimal(window['used_usd']) >= Decimal(window['limit_usd'])]
        if exceeded:
            raise QuotaError('quota_exceeded', 429, {'windows': exceeded})

    def _retry_pending(self, key_id):
        # A failed finalization must not turn into an apparently healthy in-flight
        # record after a transient write failure. Restart has its own recover barrier.
        with self._lock:
            deferred = tuple(self._unwritten.get(key_id, ()))
        for request_id in deferred:
            self.pending(request_id)
            with self._lock:
                waiting = self._unwritten.get(key_id)
                if waiting is not None:
                    waiting.discard(request_id)
                    if not waiting:
                        del self._unwritten[key_id]

    def hold(self, key_id, request_id):
        with self._lock:
            self._unwritten.setdefault(key_id, set()).add(request_id)

    def check(self, key_id):
        self._retry_pending(key_id)
        status = self.status(key_id)
        self._enforce(status)
        return status

    def admit(self, key_id, request_id):
        self._retry_pending(key_id)
        _text(request_id, 'request_id')
        with self._transaction(write=True) as db:
            now = int(time.time())
            status, active = self._snapshot(db, key_id, now)
            self._enforce(status)
            if db.execute('SELECT 1 FROM quota_requests WHERE request_id=?', (request_id,)).fetchone():
                raise QuotaError('quota_request_conflict', 409)
            ids = {}
            for period, seconds in PERIODS.items():
                if period in active:
                    ids[period] = active[period]['id']
                else:
                    db.execute('UPDATE quota_windows SET active=0 WHERE key_id=? AND period=? AND active=1', (key_id, period))
                    ids[period] = db.execute('INSERT INTO quota_windows(key_id,period,expires_at,used_usd,active) '
                                             "VALUES(?,?,0,'0',1)", (key_id, period)).lastrowid
            db.execute("INSERT INTO quota_requests VALUES(?,?,?,?,?,'inflight',NULL)",
                       (request_id, key_id, now, ids['5h'], ids['7d']))
            return status['windows']

    def _reset_period(self, db, key_id, period, reason, actor, now):
        before = self._snapshot(db, key_id, now)[0]['windows'][period]
        db.execute('UPDATE quota_windows SET active=0 WHERE key_id=? AND period=? AND active=1', (key_id, period))
        remaining = _usd(max(0, _units(before['limit_usd']) - _units(before['used_usd'])))
        _audit(db, key_id, 'reset', actor=actor, reason=reason, period=period, before=before,
               before_remaining_usd=remaining, after_remaining_usd=before['limit_usd'])

    def reset(self, key_id, period, reason, actor):
        if period not in PERIODS:
            raise QuotaError('quota_invalid', 400, {'field': 'period'})
        _text(reason, 'reason')
        _text(actor, 'actor')
        _text(key_id, 'key_id')
        with self._transaction(write=True) as db:
            self._reset_period(db, key_id, period, reason, actor, int(time.time()))

    def reset_keys(self, key_ids, reason, actor, *, plan_id=None):
        """Reset both active windows atomically for live keys matching their effective plan."""
        _text(reason, 'reason')
        _text(actor, 'actor')
        ids = sorted({_text(key_id, 'key_id') for key_id in key_ids})
        with self._transaction(write=True) as db:
            if plan_id is not None:
                self._plan(db, plan_id)
            now = int(time.time())
            selected = [key_id for key_id in ids
                        if plan_id is None or (self._assignment(db, key_id) or DEFAULT_PLAN_ID) == plan_id]
            for key_id in selected:
                for period in PERIODS:
                    self._reset_period(db, key_id, period, reason, actor, now)
            return {'count': len(selected)}

    @staticmethod
    def _request(db, request_id, key_id=None):
        row = db.execute('SELECT * FROM quota_requests WHERE request_id=?', (_text(request_id, 'request_id'),)).fetchone()
        if row is None or (key_id is not None and row['key_id'] != key_id):
            raise QuotaError('quota_request_not_found', 404)
        return row

    def pending(self, request_id):
        with self._transaction(write=True) as db:
            row = self._request(db, request_id)
            if row['state'] == 'inflight':
                db.execute("UPDATE quota_requests SET state='pending' WHERE request_id=?", (request_id,))
                _audit(db, row['key_id'], 'pending', request_id=request_id)

    def recover(self):
        """Explicit startup barrier; never run alongside live requests."""
        with self._transaction(write=True) as db:
            db.execute("INSERT INTO quota_audit(key_id,action,created_at,document) "
                       "SELECT key_id,'recover',?,json_object('request_id',request_id) "
                       "FROM quota_requests WHERE state='inflight'", (int(time.time()),))
            return db.execute("UPDATE quota_requests SET state='pending' WHERE state='inflight'").rowcount

    def list_pending(self, key_id):
        with self._transaction() as db:
            return [dict(r) for r in db.execute("SELECT request_id,key_id,created_at FROM quota_requests "
                                                "WHERE key_id=? AND state='pending' ORDER BY created_at,request_id",
                                                (_text(key_id, 'key_id'),))]

    def _finish(self, db, row, amount, required_state):
        if row['state'] == 'settled' and row['amount_usd'] == amount:
            return False
        if row['state'] != required_state:
            raise QuotaError('quota_request_conflict', 409)
        now = int(time.time())
        for period in PERIODS:
            window_id = row['window_' + period]
            used, = db.execute('SELECT used_usd FROM quota_windows WHERE id=?', (window_id,)).fetchone()
            db.execute('UPDATE quota_windows SET used_usd=? WHERE id=?', (_usd(_units(used) + _units(amount)), window_id))
        db.execute("UPDATE quota_requests SET state='settled',amount_usd=? WHERE request_id=?", (amount, row['request_id']))
        for period, seconds in PERIODS.items():
            window_id = row['window_' + period]
            active, expires_at = db.execute('SELECT active,expires_at FROM quota_windows WHERE id=?',
                                            (window_id,)).fetchone()
            if active and expires_at == 0 and _units(amount) > 0:
                db.execute('UPDATE quota_windows SET expires_at=? WHERE id=?', (now + seconds, window_id))
            elif active and expires_at == 0:
                outstanding, = db.execute(
                    "SELECT count(*) FROM quota_requests WHERE state IN ('inflight','pending') "
                    "AND (window_5h=? OR window_7d=?)", (window_id, window_id)).fetchone()
                if outstanding == 0:
                    db.execute('UPDATE quota_windows SET active=0 WHERE id=?', (window_id,))
        return True

    def settle(self, request_id, amount_usd):
        with self._transaction(write=True) as db:
            self._finish(db, self._request(db, request_id), _amount(amount_usd), 'inflight')

    def settle_background(self, request_id, amount_usd):
        """Idempotently settle a background request from inflight or pending."""
        amount = _amount(amount_usd)
        with self._transaction(write=True) as db:
            row = self._request(db, request_id)
            if row['state'] == 'settled':
                return False
            previous = row['state']
            changed = self._finish(db, row, amount, previous)
            if changed and previous == 'pending':
                _audit(db, row['key_id'], 'settle_background', request_id=request_id, amount_usd=amount)
            return changed

    def reconcile(self, request_id, amount_usd, reason, actor, *, key_id=None):
        _text(reason, 'reason')
        _text(actor, 'actor')
        with self._transaction(write=True) as db:
            row = self._request(db, request_id, key_id)
            amount = _amount(amount_usd)
            if self._finish(db, row, amount, 'pending'):
                _audit(db, row['key_id'], 'reconcile', reason=reason, actor=actor, request_id=request_id, amount_usd=amount)

    def reconcile_free(self, key_id, request_ids, actor):
        _text(key_id, 'key_id')
        _text(actor, 'actor')
        if not request_ids or len(set(request_ids)) != len(request_ids):
            raise QuotaError('quota_invalid', 400)
        with self._transaction(write=True) as db:
            rows = [self._request(db, request_id, key_id) for request_id in request_ids]
            if any(row['state'] != 'pending' for row in rows):
                raise QuotaError('quota_request_conflict', 409)
            for row in rows:
                self._finish(db, row, '0', 'pending')
                _audit(db, key_id, 'reconcile', reason='管理员一键核账：不扣费', actor=actor,
                       request_id=row['request_id'], amount_usd='0')
        return {'count': len(rows)}

    def audit(self, key_id, limit=50):
        """Newest first; key_id=None selects global plan changes only."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise QuotaError('quota_invalid', 400, {'field': 'limit'})
        with self._transaction() as db:
            result = []
            for row in db.execute('SELECT * FROM quota_audit WHERE key_id IS ? ORDER BY id DESC LIMIT ?',
                                  (None if key_id is None else _text(key_id, 'key_id'), limit)):
                entry = dict(row)
                entry.update(json.loads(entry.pop('document')))
                result.append(entry)
            return result
