"""Automatic-route affinity: persist only digests and routing IDs, never input."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, asdict, replace
from decimal import Decimal
import asyncio
import hashlib
import json
import re
from threading import RLock
import time
import sqlite3

import anyio

from backend.sqlite_writer import SQLiteWriter
from backend.migrations import migrate_database
from backend.quota_web_search import observes_search

from fastapi import HTTPException

CALL_OUTPUTS = {"function_call_output": "function_call", "custom_tool_call_output": "custom_tool_call",
                "computer_call_output": "computer_call", "local_shell_call_output": "local_shell_call"}
VALID_RESPONSE_ID = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
DEFAULT_BACKGROUND_TTL = 7 * 24 * 3600


def valid_response_id(value: object) -> bool:
    return isinstance(value, str) and bool(VALID_RESPONSE_ID.fullmatch(value))


def encode_quota_rate(rate: dict | None) -> str | None:
    if rate is None:
        return None
    def normalize(value):
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        return value
    return json.dumps(normalize(rate), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def decode_quota_rate(raw: str | None) -> dict | None:
    if not raw:
        return None
    rate = json.loads(raw)
    if isinstance(rate, dict) and isinstance(rate.get("web_search"), str):
        rate["web_search"] = Decimal(rate["web_search"])
    return rate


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


@dataclass(frozen=True)
class BackgroundResponseRecord:
    key_id: str
    response_id: str
    key_digest: str
    provider_id: str
    connection_hash: str
    public_model: str
    upstream_model: str
    mapping_id: str | None = None
    provider_name: str | None = None
    route_scope: str | None = None
    route_binding: str | None = None
    quota_request_id: str | None = None
    quota_rate: str | None = None
    usage_request_id: str | None = None
    usage_meta: str | None = None
    saw_search: bool = False
    settled: bool = False
    deleted: bool = False
    created_at: float = 0.0
    expires_at: float = 0.0


def _same_background_identity(a: BackgroundResponseRecord, b: BackgroundResponseRecord) -> bool:
    return (a.key_digest == b.key_digest and a.provider_id == b.provider_id
            and a.connection_hash == b.connection_hash and a.public_model == b.public_model
            and a.upstream_model == b.upstream_model)


def connection_digest(provider) -> str:
    return digest({name: provider[name] for name in ("id", "type", "base_url", "api_key")})


class ContinuationRoutes:
    def __init__(self, *, ttl=21600, background_ttl=DEFAULT_BACKGROUND_TTL, capacity=50000, clock=time.monotonic):
        self.ttl, self.background_ttl, self.capacity, self.clock = ttl, background_ttl, capacity, clock
        self._entries = OrderedDict()
        self._backgrounds: OrderedDict[tuple[str, str], BackgroundResponseRecord] = OrderedDict()
        self._lock = RLock()

    def _prune(self, now):
        while self._entries:
            _, (at, _, _) = next(iter(self._entries.items()))
            if now - at < self.ttl and len(self._entries) <= self.capacity:
                break
            self._entries.popitem(last=False)
        while self._backgrounds:
            _, record = next(iter(self._backgrounds.items()))
            if record.expires_at > now and len(self._backgrounds) <= self.capacity:
                break
            self._backgrounds.popitem(last=False)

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

    async def asave_background(self, record: BackgroundResponseRecord) -> BackgroundResponseRecord:
        if not valid_response_id(record.response_id):
            from backend.proxy import ProxyError
            raise ProxyError(502, "invalid_response")
        with self._lock:
            now = self.clock()
            self._prune(now)
            identity = (record.key_id, record.response_id)
            previous = self._backgrounds.get(identity)
            if previous is not None and previous.expires_at > now and not previous.deleted:
                if not _same_background_identity(previous, record):
                    from backend.proxy import ProxyError
                    raise ProxyError(502, "invalid_response")
                updated = replace(
                    previous,
                    saw_search=previous.saw_search or record.saw_search,
                    settled=previous.settled or record.settled,
                    expires_at=max(previous.expires_at, now + self.background_ttl),
                )
            else:
                updated = replace(record, created_at=now, expires_at=now + self.background_ttl)
            self._backgrounds.pop(identity, None)
            self._backgrounds[identity] = updated
            self._prune(now)
            return updated

    async def aget_background(self, key_id: str, key_digest: str, response_id: str) -> BackgroundResponseRecord | None:
        if not valid_response_id(response_id):
            return None
        with self._lock:
            now = self.clock()
            self._prune(now)
            record = self._backgrounds.get((key_id, response_id))
            if record is None or record.expires_at <= now or record.deleted or record.key_digest != key_digest:
                return None
            return record

    async def amark_background_search(self, key_id: str, response_id: str) -> None:
        with self._lock:
            identity = (key_id, response_id)
            record = self._backgrounds.get(identity)
            if record is not None and not record.saw_search:
                self._backgrounds[identity] = replace(record, saw_search=True)

    async def amark_background_settled(self, key_id: str, response_id: str) -> bool:
        with self._lock:
            identity = (key_id, response_id)
            record = self._backgrounds.get(identity)
            if record is None or record.settled:
                return False
            self._backgrounds[identity] = replace(record, settled=True)
            return True

    async def amark_background_deleted(self, key_id: str, response_id: str) -> None:
        with self._lock:
            identity = (key_id, response_id)
            record = self._backgrounds.get(identity)
            if record is not None and not record.deleted:
                self._backgrounds[identity] = replace(record, deleted=True)


class PersistentContinuationRoutes:
    """Separate WAL database; no size-based eviction of unexpired ownership."""
    def __init__(self, path, *, ttl=21600, background_ttl=DEFAULT_BACKGROUND_TTL, clock=time.time):
        if not 0 < ttl < float('inf') or not 0 < background_ttl < float('inf'):
            raise ValueError('Continuation TTL must be positive and finite')
        self.ttl, self.background_ttl, self.clock = ttl, background_ttl, clock
        migrate_database("continuations", path, create=True)
        self.writer = SQLiteWriter(path)

    async def aprune(self):
        cutoff = self.clock()
        removed = 0
        for table, keys in (
            ("route_bindings", "scope,call_hash"),
            ("background_responses", "key_id,response_id"),
        ):
            while True:
                count = await self.writer.arun(lambda db, t=table, k=keys: db.execute(
                    f"DELETE FROM {t} WHERE ({k}) IN "
                    f"(SELECT {k} FROM {t} WHERE expires_at <= ? LIMIT 2000)",
                    (cutoff,)).rowcount)
                removed += count
                if count < 2000:
                    break
                await asyncio.sleep(0.01)
        return removed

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

    async def asave_background(self, record: BackgroundResponseRecord) -> BackgroundResponseRecord:
        if not valid_response_id(record.response_id):
            from backend.proxy import ProxyError
            raise ProxyError(502, "invalid_response")

        def write(db):
            now = self.clock()
            existing = db.execute(
                "SELECT * FROM background_responses WHERE key_id=? AND response_id=?",
                (record.key_id, record.response_id),
            ).fetchone()
            if existing is not None and existing["expires_at"] > now and not existing["deleted"]:
                old = _row_to_background(existing)
                if not _same_background_identity(old, record):
                    return "conflict"
                updated = replace(
                    old,
                    saw_search=old.saw_search or record.saw_search,
                    settled=old.settled or record.settled,
                    expires_at=max(old.expires_at, now + self.background_ttl),
                )
                db.execute(
                    "UPDATE background_responses SET saw_search=?, settled=?, expires_at=? "
                    "WHERE key_id=? AND response_id=?",
                    (int(updated.saw_search), int(updated.settled), updated.expires_at,
                     updated.key_id, updated.response_id),
                )
                return updated
            updated = replace(record, created_at=now, expires_at=now + self.background_ttl)
            db.execute(
                "INSERT INTO background_responses ("
                "key_id,response_id,key_digest,provider_id,connection_hash,"
                "public_model,upstream_model,mapping_id,provider_name,"
                "route_scope,route_binding,quota_request_id,quota_rate,"
                "usage_request_id,usage_meta,saw_search,settled,deleted,created_at,expires_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(key_id,response_id) DO UPDATE SET "
                "key_digest=excluded.key_digest,provider_id=excluded.provider_id,"
                "connection_hash=excluded.connection_hash,public_model=excluded.public_model,"
                "upstream_model=excluded.upstream_model,mapping_id=excluded.mapping_id,"
                "provider_name=excluded.provider_name,route_scope=excluded.route_scope,"
                "route_binding=excluded.route_binding,quota_request_id=excluded.quota_request_id,"
                "quota_rate=excluded.quota_rate,usage_request_id=excluded.usage_request_id,"
                "usage_meta=excluded.usage_meta,saw_search=excluded.saw_search,"
                "settled=excluded.settled,deleted=excluded.deleted,"
                "created_at=excluded.created_at,expires_at=excluded.expires_at",
                (
                    updated.key_id, updated.response_id, updated.key_digest, updated.provider_id,
                    updated.connection_hash, updated.public_model, updated.upstream_model,
                    updated.mapping_id, updated.provider_name, updated.route_scope,
                    updated.route_binding, updated.quota_request_id, updated.quota_rate,
                    updated.usage_request_id, updated.usage_meta,
                    int(updated.saw_search), int(updated.settled), int(updated.deleted),
                    updated.created_at, updated.expires_at,
                ),
            )
            return updated

        try:
            result = await self.writer.arun(write)
        except sqlite3.Error:
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None
        if result == "conflict":
            from backend.proxy import ProxyError
            raise ProxyError(502, "invalid_response")
        return result

    async def aget_background(self, key_id: str, key_digest: str, response_id: str) -> BackgroundResponseRecord | None:
        if not valid_response_id(response_id):
            return None

        def read(db):
            now = self.clock()
            row = db.execute(
                "SELECT * FROM background_responses WHERE key_id=? AND response_id=?",
                (key_id, response_id),
            ).fetchone()
            if row is None or row["expires_at"] <= now or row["deleted"] or row["key_digest"] != key_digest:
                return None
            return _row_to_background(row)

        try:
            return await self.writer.arun(read)
        except (sqlite3.Error, ValueError, TypeError):
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None

    async def amark_background_search(self, key_id: str, response_id: str) -> None:
        try:
            await self.writer.arun(lambda db: db.execute(
                "UPDATE background_responses SET saw_search=1 WHERE key_id=? AND response_id=?",
                (key_id, response_id),
            ))
        except sqlite3.Error:
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None

    async def amark_background_settled(self, key_id: str, response_id: str) -> bool:
        def write(db):
            return db.execute(
                "UPDATE background_responses SET settled=1 WHERE key_id=? AND response_id=? AND settled=0",
                (key_id, response_id),
            ).rowcount > 0
        try:
            return await self.writer.arun(write)
        except sqlite3.Error:
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None

    async def amark_background_deleted(self, key_id: str, response_id: str) -> None:
        try:
            await self.writer.arun(lambda db: db.execute(
                "UPDATE background_responses SET deleted=1 WHERE key_id=? AND response_id=?",
                (key_id, response_id),
            ))
        except sqlite3.Error:
            from backend.proxy import ProxyError
            raise ProxyError(503, 'continuation_storage') from None

    def close(self):
        self.writer.close()


def _row_to_background(row) -> BackgroundResponseRecord:
    return BackgroundResponseRecord(
        key_id=row["key_id"],
        response_id=row["response_id"],
        key_digest=row["key_digest"],
        provider_id=row["provider_id"],
        connection_hash=row["connection_hash"],
        public_model=row["public_model"],
        upstream_model=row["upstream_model"],
        mapping_id=row["mapping_id"],
        provider_name=row["provider_name"],
        route_scope=row["route_scope"],
        route_binding=row["route_binding"],
        quota_request_id=row["quota_request_id"],
        quota_rate=row["quota_rate"],
        usage_request_id=row["usage_request_id"],
        usage_meta=row["usage_meta"],
        saw_search=bool(row["saw_search"]),
        settled=bool(row["settled"]),
        deleted=bool(row["deleted"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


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


class BackgroundCapture:
    """Persist background response ownership as soon as the stream reveals response.id."""
    def __init__(self, routes, template: BackgroundResponseRecord):
        self.routes = routes
        self.template = template
        self.response_id: str | None = None
        self.registered = False
        self.saw_search = template.saw_search
        self._pending_save: BackgroundResponseRecord | None = None
        self._pending_search = False
        self._pending_settled = False

    def event(self, body):
        if not isinstance(body, dict):
            return
        if observes_search(body):
            if not self.saw_search:
                self.saw_search = True
                if self.registered and self.response_id is not None:
                    self._pending_search = True
        kind = body.get("type", "")
        response = body.get("response") if isinstance(body.get("response"), dict) else None
        if response is not None and response.get("object") == "response":
            ident = response.get("id")
            if self.response_id is None and valid_response_id(ident):
                self.response_id = ident
                self._pending_save = replace(self.template, response_id=ident, saw_search=self.saw_search)
        if kind in ("response.completed", "response.failed", "response.incomplete", "response.cancelled"):
            if self.response_id is not None:
                self._pending_settled = True

    async def commit(self):
        with anyio.CancelScope(shield=True):
            if self._pending_save is not None:
                record, self._pending_save = self._pending_save, None
                await self.routes.asave_background(record)
                self.registered = True
            if self._pending_search and self.response_id is not None:
                self._pending_search = False
                await self.routes.amark_background_search(self.template.key_id, self.response_id)
            if self._pending_settled and self.response_id is not None:
                self._pending_settled = False
                await self.routes.amark_background_settled(self.template.key_id, self.response_id)
