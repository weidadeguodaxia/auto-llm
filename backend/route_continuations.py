"""Automatic-route affinity: persist only digests and routing IDs, never input."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, asdict
import asyncio
import hashlib
import json
from threading import RLock
import time
import sqlite3

from backend.sqlite_writer import SQLiteWriter, initialize_database

from fastapi import HTTPException

CALL_OUTPUTS = {"function_call_output": "function_call", "custom_tool_call_output": "custom_tool_call",
                "computer_call_output": "computer_call", "local_shell_call_output": "local_shell_call"}


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _task_digest(content):
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    return digest(content)


def turn_context(items):
    if isinstance(items, str):
        return _task_digest(items), []
    if any(name in item and not isinstance(item[name], str) for item in items for name in ("role", "type")):
        raise HTTPException(422, "自动优选上下文的 role/type 必须为字符串")
    last = next((i for i in range(len(items) - 1, -1, -1) if items[i].get("role") == "user"), -1)
    if last < 0:
        raise HTTPException(409, "自动优选续轮需要包含原用户任务的完整无状态上下文")
    tail = items[last + 1:]
    outputs = [item for item in tail if item.get("type") in CALL_OUTPUTS]
    return _task_digest(items[last].get("content")), outputs


@dataclass(frozen=True)
class RouteBinding:
    task: str
    policy: str
    provider_id: str
    mapping_id: str
    upstream: str
    connection: str


def connection_digest(provider) -> str:
    return digest({name: provider[name] for name in ("id", "type", "base_url", "api_key")})


class ContinuationRoutes:
    def __init__(self, *, ttl=21600, capacity=50000, clock=time.monotonic):
        self.ttl, self.capacity, self.clock = ttl, capacity, clock
        self._entries = OrderedDict()
        self._lock = RLock()

    def _prune(self, now):
        while self._entries:
            _, (at, _, _) = next(iter(self._entries.items()))
            if now - at < self.ttl and len(self._entries) <= self.capacity:
                break
            self._entries.popitem(last=False)

    def remember(self, scope, call_id, kind, binding):
        if not isinstance(call_id, str) or not 1 <= len(call_id) <= 512:
            return
        identity = (scope, digest(call_id))
        with self._lock:
            now = self.clock()
            self._prune(now)
            previous = self._entries.pop(identity, None)
            # Conflicting upstream call IDs are ambiguous; never overwrite their route.
            if previous is not None and previous[1:] != (kind, binding):
                kind, binding = None, None
            self._entries[identity] = (now, kind, binding)
            self._prune(now)

    def resolve(self, scope, task, outputs):
        resolved = None
        with self._lock:
            now = self.clock()
            self._prune(now)
            for output in outputs:
                call_id = output.get("call_id")
                if not isinstance(call_id, str) or not 1 <= len(call_id) <= 512:
                    raise HTTPException(409, "工具续轮缺少有效的 call_id")
                entry = self._entries.get((scope, digest(call_id)))
                if (entry is None or entry[1] != CALL_OUTPUTS[output["type"]] or entry[2] is None
                        or entry[2].task != task or resolved is not None and resolved != entry[2]):
                    raise HTTPException(409, "工具续轮归属不明、已过期或上下文不匹配；请重新开始任务")
                resolved = entry[2]
            for output in outputs:
                identity = (scope, digest(output["call_id"]))
                _, kind, binding = self._entries.pop(identity)
                self._entries[identity] = (now, kind, binding)
        return resolved


    async def aresolve(self, scope, task, outputs):
        return self.resolve(scope, task, outputs)

    async def aremember_many(self, scope, calls, binding):
        for call_id, kind in calls.items():
            self.remember(scope, call_id, kind, binding)


class PersistentContinuationRoutes:
    """Separate WAL database; no size-based eviction of unexpired ownership."""
    def __init__(self, path, *, ttl=21600, clock=time.time):
        if not 0 < ttl < float('inf'):
            raise ValueError('Continuation TTL must be positive and finite')
        self.ttl, self.clock = ttl, clock
        def initialize(db):
            db.execute("CREATE TABLE IF NOT EXISTS route_bindings (scope TEXT NOT NULL, call_hash TEXT NOT NULL, "
                       "kind TEXT, binding TEXT, expires_at REAL NOT NULL, PRIMARY KEY(scope,call_hash)) WITHOUT ROWID")
            db.execute("CREATE INDEX IF NOT EXISTS route_expiry ON route_bindings(expires_at)")
        initialize_database(path, initialize)
        self.writer = SQLiteWriter(path)

    async def aprune(self):
        cutoff = self.clock()
        removed = 0
        while True:
            count = await self.writer.arun(lambda db: db.execute(
                "DELETE FROM route_bindings WHERE (scope,call_hash) IN "
                "(SELECT scope,call_hash FROM route_bindings WHERE expires_at <= ? LIMIT 2000)",
                (cutoff,)).rowcount)
            removed += count
            if count < 2000:
                return removed
            await asyncio.sleep(0.01)

    async def aremember_many(self, scope, calls, binding):
        encoded = json.dumps(asdict(binding), sort_keys=True, separators=(',', ':'))
        rows = [(digest(call_id), kind) for call_id, kind in calls.items()
                if isinstance(call_id, str) and 1 <= len(call_id) <= 512]
        if not rows:
            return
        def write(db):
            now = self.clock()
            for call_hash, kind in rows:
                old = db.execute('SELECT kind,binding,expires_at FROM route_bindings WHERE scope=? AND call_hash=?',
                                 (scope, call_hash)).fetchone()
                value = encoded
                if old is not None and old['expires_at'] > now and (old['kind'], old['binding']) != (kind, value):
                    kind, value = None, None  # Persist ambiguity across restarts.
                db.execute('INSERT INTO route_bindings VALUES (?,?,?,?,?) ON CONFLICT(scope,call_hash) DO UPDATE SET '
                           'kind=excluded.kind,binding=excluded.binding,expires_at=excluded.expires_at',
                           (scope, call_hash, kind, value, now+self.ttl))
        try:
            await self.writer.arun(write)
        except sqlite3.Error:
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None

    async def aresolve(self, scope, task, outputs):
        def resolve(db):
            now = self.clock()
            resolved = None
            identities = []
            for output in outputs:
                call_id = output.get('call_id')
                if not isinstance(call_id, str) or not 1 <= len(call_id) <= 512:
                    return HTTPException(409, '工具续轮缺少有效的 call_id')
                call_hash = digest(call_id)
                row = db.execute('SELECT kind,binding,expires_at FROM route_bindings WHERE scope=? AND call_hash=?',
                                 (scope, call_hash)).fetchone()
                if row is None or row['expires_at'] <= now or row['kind'] != CALL_OUTPUTS[output['type']] or row['binding'] is None:
                    return HTTPException(409, '工具续轮归属不明、已过期或上下文不匹配；请重新开始任务')
                binding = RouteBinding(**json.loads(row['binding']))
                if binding.task != task or resolved is not None and resolved != binding:
                    return HTTPException(409, '工具续轮归属不明、已过期或上下文不匹配；请重新开始任务')
                resolved = binding
                identities.append(call_hash)
            db.executemany('UPDATE route_bindings SET expires_at=? WHERE scope=? AND call_hash=?',
                           [(now+self.ttl, scope, call_hash) for call_hash in identities])
            return resolved
        try:
            result = await self.writer.arun(resolve)
            if isinstance(result, HTTPException):
                raise result
            return result
        except (sqlite3.Error, ValueError, TypeError):
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None

    def close(self):
        self.writer.close()


class RouteCapture:
    """Commit only tool calls from a completed upstream response."""
    def __init__(self, routes, scope, binding):
        self.routes, self.scope, self.binding = routes, scope, binding
        self.calls = {}
        self.pending = None

    def _item(self, item):
        if isinstance(item, dict) and item.get("type") in CALL_OUTPUTS.values():
            call_id = item.get("call_id")
            if isinstance(call_id, str) and 1 <= len(call_id) <= 512:
                self.calls[call_id] = item["type"]

    def event(self, body):
        kind = body.get("type")
        if kind == "response.output_item.done":
            self._item(body.get("item"))
        response = body.get("response") if kind == "response.completed" else body if body.get("object") == "response" else None
        if isinstance(response, dict) and response.get("status") == "completed":
            for item in response.get("output", []):
                self._item(item)
            self.pending, self.calls = self.calls, {}
        elif kind in ("error", "response.failed", "response.incomplete"):
            self.calls.clear()

    async def commit(self):
        if self.pending is not None:
            calls, self.pending = self.pending, None
            await self.routes.aremember_many(self.scope, calls, self.binding)
