"""Durable, administrator-only business metadata. Never persist bodies or credentials."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

import anyio

from backend.quota_web_search import observes_search
from backend.sqlite_writer import SQLiteWriter, open_database
from backend.migrations import USAGE_COLUMNS, migrate_database
from backend import usage_rollup

logger = logging.getLogger(__name__)


def clean(value, limit=512):
    if not isinstance(value, str):
        return None
    value = re.sub(r"(?i)(bearer\s+\S+|sk-[\w-]+|(?:api[_-]?key|token|password|secret)\s*[=:]\s*\S+)", "[已隐藏]", value)
    return "".join(c for c in value if ord(c) >= 32 and ord(c) != 127)[:limit]


def count(value):
    return value if type(value) is int and 0 <= value <= 10**12 else None


COLUMNS = USAGE_COLUMNS.copy()


class PriceReplayError(ValueError):
    """The stored signed catalogue is newer or conflicts with this revision."""


def _collected_at(document):
    stamp = datetime.fromisoformat(document["collected_at"])
    if stamp.tzinfo is None or not document.get("version"):
        raise ValueError("无效的目录时间或版本")
    return stamp


class UsageStore:
    def __init__(self, path: Path | str, *, retention_days=0):
        if type(retention_days) is not int or retention_days < 0:
            raise ValueError("Usage retention days must be nonnegative")
        self.path = Path(path)
        self.retention_days = retention_days
        migrate_database("usage", self.path, create=True)
        self.writer = SQLiteWriter(self.path)

    def connect(self):
        return open_database(self.path, readonly=True)

    def record(self, row):
        values = [row.get(name) for name in COLUMNS]
        def insert(db):
            cursor = db.execute("INSERT INTO requests (" + ",".join(COLUMNS) + ") VALUES (" + ",".join("?" for _ in COLUMNS) + ") ON CONFLICT(id) DO NOTHING", values)
            if cursor.rowcount:
                usage_rollup.record(db, row['id'])
        return self.writer.run(insert)

    def update_background(self, request_id, updates):
        allowed = (
            "outcome", "input_tokens", "output_tokens", "reasoning_tokens",
            "cached_tokens", "cache_write_tokens", "cost_usd", "cost_note",
            "price_version", "error_summary",
        )
        fields = [(col, updates[col]) for col in allowed if col in updates]
        if not fields:
            return False

        def apply(db):
            row = db.execute("SELECT created_at, outcome FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None or row["outcome"] not in ("queued", "in_progress"):
                return False
            assignments = ",".join(f"{col}=?" for col, _ in fields)
            db.execute(f"UPDATE requests SET {assignments} WHERE id=?", [val for _, val in fields] + [request_id])
            usage_rollup.rebuild(db, {int(row["created_at"] // 3600)})
            return True

        return self.writer.run(apply)

    def prices(self):
        import json
        with closing(self.connect()) as db:
            row = db.execute("SELECT document FROM prices WHERE singleton=1").fetchone()
        return json.loads(row[0]) if row else None

    def save_prices(self, document):
        import json
        collected = _collected_at(document) if "collected_at" in document else None

        def replace(db):
            # SQLiteWriter holds BEGIN IMMEDIATE across both the check and the write,
            # including when another process is syncing against the same database.
            row = db.execute("SELECT document FROM prices WHERE singleton=1").fetchone()
            previous = json.loads(row[0]) if row else {}
            snapshot = dict(document)
            if "collected_at" in previous:
                prior_time = _collected_at(previous)
                if (collected is None or collected < prior_time
                        or (collected == prior_time and previous["version"] != document["version"])):
                    return None  # Normal policy rejection, not a SQLiteWriter health failure.
                if collected == prior_time:
                    snapshot = previous  # Same revision: never replace the price payload.
            if collected is not None:
                snapshot["synced_at"] = datetime.now(timezone.utc).isoformat()
            value = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
            db.execute("INSERT INTO prices VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET document=excluded.document", (value,))
            return snapshot

        snapshot = self.writer.run(replace)
        if snapshot is None:
            raise PriceReplayError
        return snapshot

    def _clear_batch(self, before, limit):
        def remove(db):
            rows = db.execute('SELECT id,created_at FROM requests WHERE created_at <= ? ORDER BY created_at LIMIT ?', (before,limit)).fetchall()
            if not rows:
                return 0
            hours = {int(row['created_at']//3600) for row in rows}
            db.executemany('DELETE FROM requests WHERE id=?', [(row['id'],) for row in rows])
            usage_rollup.rebuild(db, hours)
            return len(rows)
        return self.writer.run(remove)

    def clear(self, before):
        removed = 0
        while count := self._clear_batch(before, 1000):
            removed += count
        return removed

    def prune(self):
        if not self.retention_days:
            return 0
        return self._clear_batch(time.time()-self.retention_days*86400, 1000)

    async def aprune(self):
        if not self.retention_days:
            return 0
        cutoff = time.time()-self.retention_days*86400
        removed = 0
        while True:
            count = await anyio.to_thread.run_sync(lambda: self._clear_batch(cutoff, 1000))
            removed += count
            if count < 1000:
                return removed
            await asyncio.sleep(0.01)

    def close(self):
        self.writer.close()

    def key_stats(self, key_id, *, start, end):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            return usage_rollup.stats(db, start, end, " AND key_id = ?", [key_id])

    def query(self, *, start, end, status="all", search="", model="", key_id="", endpoint="", request_type="", page=1, page_size=50):
        where, args = ["created_at >= ?", "created_at <= ?"], [start, end]
        # Statistics use exactly the same predicates as the visible rows.
        if status == "success":
            where.append("status >= 200 AND status < 300 AND outcome = 'completed'")
        elif status == "errors":
            where.append("(status < 200 OR status >= 300 OR outcome != 'completed')")
        elif status in {"4xx", "5xx"}:
            where.append("status >= ? AND status < ?")
            args += [int(status[0]) * 100, (int(status[0]) + 1) * 100]
        elif status.isdigit():
            where.append("status = ?")
            args.append(int(status))
        for column, value in (("requested_model", model), ("key_id", key_id), ("endpoint", endpoint), ("request_type", request_type)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        if search:
            where.append("(" + " OR ".join(f"instr(lower(coalesce({col},'')),lower(?)) > 0" for col in (
                "requested_model", "upstream_model", "key_name", "provider_name", "source_ip", "user_agent", "endpoint", "error_summary")) + ")")
            args.extend([search] * 8)
        predicate = " AND ".join(where)
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            filters = ''.join(' AND '+condition for condition in where[2:])
            stats = usage_rollup.stats(db, start, end, filters, args[2:], search=bool(search))
            rows = [dict(row) for row in db.execute(f"SELECT * FROM requests WHERE {predicate} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                                                  [*args, page_size, (page-1)*page_size])]
            options = usage_rollup.options(db, start, end)
        for row in rows:
            row["created_at"] = datetime.fromtimestamp(row["created_at"], timezone.utc).isoformat()
        return {"records": rows, "stats": stats, "options": options, "page": page, "page_size": page_size,
                "storage": "sqlite", "storage_health": self.writer.status(), "retention_days": self.retention_days,
                "aggregation": "hourly" if not search else "details", "updated_at": datetime.now(timezone.utc).isoformat()}


class UsageCapture:
    def __init__(self, scope, key):
        self.started = time.perf_counter()
        headers = dict(scope.get("headers", []))
        self.fields = dict.fromkeys(COLUMNS)
        self.fields.update(id=uuid.uuid4().hex, created_at=time.time(), key_id=key["id"], key_name=clean(key["name"], 120),
                           source_ip=clean((scope.get("client") or (None,))[0], 80),
                           user_agent=clean(headers.get(b"user-agent", b"").decode("latin-1"), 1024),
                           endpoint=clean(scope.get("path"), 256), request_type="sync", status=500, outcome="failed")
        self.price_snapshot = None
        self.cost_supported = True
        self.pinned_rate = None
        self.saw_search = False
        self.terminal = False

    def outbound(self, body):
        """Pin official tier/tool rates after routing; never keep the request body."""
        from backend.pricing import catalog_name
        from backend.gemini_efforts import is_gemini_model
        from backend.quota_pricing import QuotaPriceError, quote
        from backend.vision_inputs import media_types

        document = self.price_snapshot
        if not document:
            return
        model = body["model"]
        name = catalog_name(document, model)
        tools = body.get("tools")
        dedicated = name in document.get("image_models", {})
        tool = isinstance(tools, list) and any(isinstance(t, dict) and t.get("type") == "image_generation" for t in tools)
        fast = body.get('service_tier') in ('fast', 'priority')
        search = isinstance(tools, list) and any(isinstance(t, dict) and t.get('type') == 'web_search' for t in tools)
        bg_options = body.get('background_options')
        bg_discount = isinstance(bg_options, dict) and bg_options.get('completion_window') in ('2h', '8h')
        if not dedicated and not tool and not fast and not search and not bg_discount and not is_gemini_model(model) and not media_types(body.get('input')):
            return  # Ordinary text statistics keep their existing estimation rules.
        self.fields["price_version"] = document.get("version")
        if search:
            self.fields["cost_note"] = "缺少可核对的搜索用量或官方费率，无法估价"
        if not dedicated and name not in document.get("models", {}):
            self.fields["cost_note"] = "缺少主模型官方文本价格，无法估算工具费用"
            return
        if not search:
            self.fields["cost_note"] = "Fast 费率或计费条件不满足，无法估价" if fast else "图像计费条件不满足，无法估价"
        try:
            self.pinned_rate = quote(document, model, body)
        except QuotaPriceError:
            return
        except Exception:
            logger.warning("usage_quote_unavailable")
            return
        if not search:
            self.fields["cost_note"] = "缺少可核对的 Fast 终止用量或实际等级，无法估价" if fast else "缺少可核对的图像终止用量，无法估价"

    def pin_gemini_quota_rate(self, rate):
        if rate and (rate.get("gemini_media") or rate.get("image_tool", {}).get("gemini_media")):
            self.pinned_rate = rate
            self.fields["cost_note"] = "缺少可核对的 Gemini 终止用量，无法估价"

    def request(self, payload):
        extra = payload.model_extra or {}
        background = extra.get("background") is True
        kind = ("background_stream" if payload.stream else "background") if background else ("stream" if payload.stream else "sync")
        self.fields.update(requested_model=clean(payload.model), request_type=kind)
        self.cost_supported = extra.get("service_tier", "auto") in ("auto", "default", "standard")
        bg_options = extra.get("background_options")
        if isinstance(bg_options, dict) and bg_options.get("completion_window") in ("2h", "8h"):
            self.cost_supported = False
        tools = extra.get("tools", [])
        if not isinstance(tools, list) or any(isinstance(tool, dict) and tool.get("type") in ("image_generation", "web_search", "web_search_preview", "file_search", "code_interpreter") for tool in tools):
            self.cost_supported = False
        from backend.vision_inputs import media_types
        if media_types(payload.input):
            self.cost_supported = False

    def stream_failure(self, code):
        # The HTTP 200 headers may already be on the wire. Record the failed
        # SSE outcome instead of mislabelling missing terminal usage as a 499.
        self.terminal = True
        self.fields.update(outcome="failed", error_summary=f"流请求失败（{code}）")

    def image_result(self, body):
        self.terminal = True
        self.fields["outcome"] = "completed"
        if isinstance(body.get("usage"), dict):
            self.read_usage(body["usage"])
        if self.pinned_rate and self.pinned_rate.get("kind") == "image":
            self._charge_pinned(body)

    def event(self, body):
        if not isinstance(body, dict):
            return
        kind = body.get("type", "")
        if not isinstance(kind, str):
            return
        self.saw_search |= observes_search(body)
        if self.fields["ttft_ms"] is None and kind in {
            "response.output_text.delta", "response.reasoning_text.delta", "response.reasoning_summary_text.delta",
            "response.function_call_arguments.delta", "response.output_audio.delta", "response.audio.delta",
        } and body.get("delta"):
            self.fields["ttft_ms"] = (time.perf_counter() - self.started) * 1000
        response = body.get("response", body)
        if not isinstance(response, dict):
            return
        if response.get("service_tier", "default") not in ("default", "standard", "auto"):
            self.cost_supported = False
        usage = response.get("usage")
        if isinstance(usage, dict):
            self.read_usage(usage)
        if response is body:
            is_bg = self.fields["request_type"] == "background"
            accepted_bg = is_bg and response.get("object") == "response" and response.get("status") in ("queued", "in_progress")
            terminal_response = (self.fields["request_type"] in ("sync", "background") and response.get("object") == "response"
                                 and response.get("status") in ("completed", "failed", "incomplete", "cancelled"))
        else:
            accepted_bg = False
            terminal_response = kind in ("response.completed", "response.failed", "response.incomplete", "response.cancelled")
        if accepted_bg:
            self.terminal = True
            self.fields["outcome"] = response["status"]
        elif terminal_response or kind == "error":
            self.terminal = True
            self.fields["outcome"] = {"error": "failed"}.get(kind, response.get("status", "failed"))
            if self.pinned_rate is not None and terminal_response:
                self._charge_pinned(response)
        if kind == "error" or response.get("error") is not None:
            # Free-form upstream errors can contain arbitrary dialogue and secrets.
            # Persist the safe error already exposed by our protocol layer only.
            self.fields["error_summary"] = "上游流返回错误（upstream_error）；敏感原文未保存"

    def _charge_pinned(self, response):
        from backend.quota_pricing import QuotaPriceError, charge
        rate, self.pinned_rate = self.pinned_rate, None
        try:
            self.fields["cost_usd"] = float(charge(rate, response, saw_search=self.saw_search))
        except QuotaPriceError:
            return  # Incomplete/ambiguous usage is unknown, never zero.
        except Exception:
            logger.warning("usage_charge_unavailable")
            return
        if "web_search" in rate:
            self.fields["cost_note"] = "按模型 Token 和实际计费搜索次数估算（USD），非上游账单"
            return
        if rate.get("gemini_media") or rate.get("image_tool", {}).get("gemini_media"):
            self.fields["cost_note"] = "Gemini 图文按模型文本 Token 费率估算（USD），非上游账单"
            return
        if rate.get("vision_input"):
            self.fields["cost_note"] = "按模型总输入（含图文）、缓存和输出 Token 估算（USD），非上游账单"
            return
        if rate.get("background_discount"):
            self.fields["cost_note"] = "按后台完成窗口折扣及官方 Token 价格估算（USD），非上游账单"
            return
        self.fields["cost_note"] = ("按实际服务等级及官方 Token 价格估算（USD），非上游账单" if "fast" in rate
                                    else "按官方图像及适用的文本 Token 价格估算（USD），非上游账单")

    def read_usage(self, usage):
        inp = usage.get("input_tokens", usage.get("prompt_tokens"))
        out = usage.get("output_tokens", usage.get("completion_tokens"))
        details = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
        output_details = usage.get("output_tokens_details", usage.get("completion_tokens_details")) or {}
        if not isinstance(details, dict) or not isinstance(output_details, dict):
            return
        self.fields.update(input_tokens=count(inp), output_tokens=count(out),
                           cached_tokens=count(details.get("cached_tokens")),
                           reasoning_tokens=count(output_details.get("reasoning_tokens")),
                           cache_write_tokens=count(details.get("cache_write_tokens", usage.get("cache_creation_input_tokens"))))
        if any(details.get(name) or output_details.get(name) for name in ("audio_tokens", "image_tokens", "video_tokens")):
            self.cost_supported = False

    def finish(self):
        from backend.pricing import estimate
        elapsed = (time.perf_counter() - self.started) * 1000
        self.fields["duration_ms"] = round(elapsed, 2)
        out, first = self.fields["output_tokens"], self.fields["ttft_ms"]
        if out is not None:
            # End-to-end throughput includes routing/wait; also defined for sync.
            self.fields["tokens_per_second"] = round(out / (elapsed / 1000), 2) if elapsed > 0 else None
        if first is not None:
            self.fields["ttft_ms"] = round(first, 2)
        if self.fields["outcome"] not in ("completed", "queued", "in_progress") and not self.fields["error_summary"]:
            self.fields["error_summary"] = f"响应未完成（{self.fields['outcome']}）"
        if self.fields["cost_note"] is None and self.fields["outcome"] not in ("queued", "in_progress"):
            estimate(self.fields, self.price_snapshot, self.cost_supported)
        return self.fields


_TRACKED_USAGE_PATHS = frozenset({"/v1/responses", "/v1/images/generations", "/v1/images/edits"})


class UsageMiddleware:
    def __init__(self, app, identity, store):
        self.app, self.identity, self.store = app, identity, store

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path", "") not in _TRACKED_USAGE_PATHS:
            return await self.app(scope, receive, send)
        received_at, started = time.time(), time.perf_counter()
        key = self.identity(scope)
        if key is None:
            return await self.app(scope, receive, send)
        capture = UsageCapture(scope, key)
        capture.started = started
        capture.fields["created_at"] = received_at
        scope.setdefault("state", {})["usage_capture"] = capture
        try:
            store = self.store()
        except Exception:
            store = None
            logger.warning("usage_storage_unavailable")
        if store is not None:
            try:
                capture.price_snapshot = await anyio.to_thread.run_sync(store.prices)
            except Exception:
                # Price availability must not suppress recording the business request.
                logger.warning("usage_prices_unavailable")
        async def track_send(message):
            if message["type"] == "http.response.start":
                capture.fields["status"] = message["status"]
                if not 200 <= message["status"] < 300 and capture.fields["error_summary"] is None:
                    capture.fields["error_summary"] = f"HTTP {message['status']}：请求被拒绝或执行失败"
            await send(message)
        try:
            await self.app(scope, receive, track_send)
        except asyncio.CancelledError:
            if not capture.terminal:
                capture.fields.update(status=499, outcome="cancelled", error_summary="终止事件前连接已取消，未收到最终用量")
            raise
        finally:
            if not capture.terminal and 200 <= capture.fields["status"] < 300:
                capture.fields.update(status=499, outcome="cancelled", error_summary="响应未完成，连接已中断")
            if store is not None:
                with anyio.CancelScope(shield=True):
                    try:
                        await anyio.to_thread.run_sync(store.record, capture.finish())
                    except Exception:
                        logger.warning("usage_record_write_failed")
