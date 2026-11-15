"""Single writer per store, bounded batching, durable commits, safe health metadata."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
import logging
import os
from pathlib import Path
from queue import Queue, Empty, Full
import sqlite3
from threading import Lock, Thread
import time

logger = logging.getLogger(__name__)


def open_database(path, *, readonly=False):
    path = Path(path)
    db = sqlite3.connect(path.resolve().as_uri() + ('?mode=ro' if readonly else '?mode=rw'),
                         uri=True, timeout=0.2, isolation_level=None)
    db.row_factory = sqlite3.Row
    if readonly:
        db.execute('PRAGMA query_only=ON')
    else:
        db.execute('PRAGMA synchronous=FULL')
    return db


def initialize_database(path, initialize):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    path.chmod(0o600)
    db = open_database(path)
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('BEGIN IMMEDIATE')
        initialize(db)
        db.execute('COMMIT')
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


class SQLiteWriter:
    def __init__(self, path, *, capacity=4096, batch_size=64, batch_wait=0.005, retry_seconds=5):
        self.path = Path(path)
        self.queue = Queue(maxsize=capacity)
        self.batch_size, self.batch_wait, self.retry_seconds = batch_size, batch_wait, retry_seconds
        self._lock = Lock()
        self._thread = None
        self._closed = False
        self._pending = self._written = self._failed = self._retried = 0
        self._last_error = None
        self._last_failure_at = None
        self._last_commit_at = None

    def status(self):
        with self._lock:
            return {'pending': self._pending, 'written': self._written, 'failed': self._failed,
                    'retries': self._retried, 'last_error': self._last_error,
                    'last_failure_at': self._last_failure_at, 'last_commit_at': self._last_commit_at}

    def _failure(self, count, code):
        with self._lock:
            self._failed += count
            self._last_error, self._last_failure_at = code, time.time()
        logger.warning('sqlite_write_failed code=%s', code)

    def submit(self, operation):
        future = Future()
        with self._lock:
            if self._closed:
                raise sqlite3.OperationalError('storage_closed')
            try:
                self.queue.put_nowait((operation, future))
            except Full:
                self._failed += 1
                self._last_error, self._last_failure_at = 'queue_full', time.time()
                logger.warning('sqlite_write_failed code=queue_full')
                raise sqlite3.OperationalError('storage_queue_full') from None
            self._pending += 1
            if self._thread is None:
                self._thread = Thread(target=self._run, name='sqlite-writer', daemon=True)
                self._thread.start()
        return future

    def run(self, operation):
        return self.submit(operation).result()

    async def arun(self, operation):
        # Cancellation never cancels an accepted durable transaction halfway through.
        return await asyncio.shield(asyncio.wrap_future(self.submit(operation)))

    def _commit(self, db, jobs):
        deadline = time.monotonic() + self.retry_seconds
        while True:
            results = []
            try:
                db.execute('BEGIN IMMEDIATE')
                for operation, _ in jobs:
                    db.execute('SAVEPOINT operation')
                    try:
                        result = operation(db)
                    except sqlite3.OperationalError:
                        raise  # Retry the whole uncommitted batch on a lock conflict.
                    except Exception as error:
                        db.execute('ROLLBACK TO operation')
                        results.append((None, error))
                    else:
                        results.append((result, None))
                    db.execute('RELEASE operation')
                db.execute('COMMIT')
                return results
            except sqlite3.OperationalError as error:
                if db.in_transaction:
                    db.execute('ROLLBACK')
                code = getattr(error, 'sqlite_errorcode', 0) & 255
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                    raise
                with self._lock:
                    self._retried += 1
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            except BaseException:
                if db.in_transaction:
                    db.execute('ROLLBACK')
                raise

    def _run(self):
        db = None
        try:
            while True:
                try:
                    job = self.queue.get(timeout=0.5)
                except Empty:
                    with self._lock:
                        if self.queue.empty():
                            self._thread = None
                            return
                    continue
                jobs = [job]
                deadline = time.monotonic() + self.batch_wait
                while len(jobs) < self.batch_size:
                    try:
                        jobs.append(self.queue.get(timeout=max(0, deadline-time.monotonic())))
                    except Empty:
                        break
                try:
                    if db is None:
                        db = open_database(self.path)
                    results = self._commit(db, jobs)
                except Exception:
                    # No arbitrary SQLite exception text in logs, status, or API errors.
                    results = [(None, sqlite3.OperationalError('storage_write_failed')) for _ in jobs]
                    if db is not None:
                        db.close()
                        db = None
                failures = sum(error is not None for _, error in results)
                if failures:
                    self._failure(failures, 'write_failed')
                with self._lock:
                    self._pending -= len(jobs)
                    self._written += len(jobs)-failures
                    if len(jobs) > failures:
                        self._last_commit_at = time.time()
                for (_, future), (result, error) in zip(jobs, results):
                    if not future.done():
                        if error is None:
                            future.set_result(result)
                        else:
                            future.set_exception(error)
                    self.queue.task_done()
        finally:
            if db is not None:
                db.close()

    def close(self):
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            thread.join()  # All accepted jobs either commit or fail visibly before shutdown.
