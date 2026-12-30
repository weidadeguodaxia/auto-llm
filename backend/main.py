"""Routing console, explicit Demo mode, and managed Responses proxy."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from decimal import Decimal
import json
import logging
import math
import os
import re
import time
from contextlib import asynccontextmanager
from functools import lru_cache
import uuid
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from urllib.parse import urlsplit

import anyio
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from backend.classification import ClassificationError, ClassificationInput, ClassificationResult, Rubric, TIERS
from backend.classifier_context import context_budget, fit_context
from backend.jev import async_classify as classify, load_settings, close_transport as close_jev_transport
from backend import jev as jev_adapter
from backend.outbound import integer_setting, seconds_setting
from backend.decision_chain import run_decision_chain
from backend.luna import LunaClassifier, load_settings as load_luna_settings
from backend.config_store import ConfigStore, ConfigStoreError
from backend.security import ADMIN_COOKIE, Security, load_security_settings
from backend.version import __version__
from backend.update_gate import UpdateGate, UpdateGateMiddleware
from backend.proxy import UPSTREAM_FAILURES, BusinessProxy, ProxyError, load_settings as load_proxy_settings
from backend.observability import ObservationStore, load_settings as load_observation_settings
from backend.classifier_store import ClassifierConnectionStore, ClassifierStoreError
from backend.access_store import AccessStore, AccessStoreError
from backend.key_vault import KeyVault
from backend.access_runtime import AUTOMATIC_MODEL, catalog as virtual_catalog
from backend.access_runtime import effort_default, effort_families, effort_groups, mapping_target, mapping_upstream, model_id, permitted_targets, public_model_id, resolve_direct_target, validate_references
from backend.effort_variants import WIRE_EFFORTS, WireEffort, valid_upstream_efforts
from backend.gemini_efforts import is_gemini_model
from backend.usage import UsageStore, UsageMiddleware, clean, count as usage_count
from backend.quota import QuotaStore
from backend.quota_runtime import RequestQuota, _write as _quota_write, codex_headers
from backend import quota_pricing
from backend.pricing import estimate as estimate_usage_cost
from backend.model_catalog import ModelCatalog, UnsupportedEffort
from backend.route_continuations import (
    BackgroundCapture, BackgroundResponseRecord, ContinuationRoutes,
    PersistentContinuationRoutes, RouteBinding, RouteCapture,
    connection_digest, decode_quota_rate, digest, encode_quota_rate,
    turn_context, valid_response_id,
)

JEV_SETTINGS = load_settings()
LUNA_CLASSIFIER = LunaClassifier(load_luna_settings())
CLASSIFIER_CONTEXT_TOKENS = context_budget()
try:
    CLASSIFICATION_TIMEOUT_SECONDS = float(os.environ.get("AUTO_LLM_CLASSIFICATION_TIMEOUT_SECONDS", "26"))
    if not math.isfinite(CLASSIFICATION_TIMEOUT_SECONDS) or not 0 < CLASSIFICATION_TIMEOUT_SECONDS <= 120:
        raise ValueError
except (ValueError, OverflowError):
    raise RuntimeError("分类总预算需要 0 到 120 秒以内的正数") from None
SECURITY = Security(load_security_settings())
PROXY = BusinessProxy(load_proxy_settings())
OBSERVATIONS = ObservationStore(load_observation_settings())
CONFIG_STORE: ConfigStore | None = None
_CONFIG_REVISION = 0
_config_lock = RLock()
_access_config_lock = RLock()
ACCESS_STORE: AccessStore | None = None
CLASSIFIER_STORE: ClassifierConnectionStore | None = None
_classifier_lock = RLock()
_luna_connection_cache = None
CONTINUATIONS = ContinuationRoutes()
UPDATE_GATE = UpdateGate()


class DemoModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    upstream: str | None = Field(default=None, max_length=120)
    enabled: bool = True
    description: str = Field(max_length=200)
    provider_type: Literal["openai"] = "openai"
    name: str | None = Field(default=None, min_length=1, max_length=120)
    upstream_efforts: list[WireEffort] | None = Field(default=None, min_length=1, max_length=len(WIRE_EFFORTS))
    upstream_bare_none: Literal[True] | None = None
    context_window: int | None = Field(default=None, ge=1000, le=10_000_000)
    auto_compact_token_limit: int | None = Field(default=None, ge=1000, le=10_000_000)

    @model_validator(mode="before")
    @classmethod
    def legacy_provider_binding(cls, value):
        # Historical OpenAI mappings become type-wide; never carry a connection
        # identity into a shared mapping or write it back to new revisions.
        if isinstance(value, dict) and "provider_id" in value:
            value = {key: item for key, item in value.items() if key != "provider_id"}
        return value

    @model_validator(mode="after")
    def valid_upstream_efforts(self) -> DemoModel:
        if ((self.upstream_efforts is not None or self.upstream_bare_none)
                and not valid_upstream_efforts(self.upstream, self.upstream_efforts, bool(self.upstream_bare_none))):
            raise ValueError("思考等级必须与上游基础模型匹配且不能重复")
        if (self.context_window is not None and self.auto_compact_token_limit is not None
                and self.auto_compact_token_limit > self.context_window):
            raise ValueError("自动压缩阈值不能大于上下文窗口")
        return self


class Fallback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    jev_base_url: str = Field(default="", max_length=2048)
    llm_base_url: str = Field(default="", max_length=2048)
    classifier: str = Field(default="luna", min_length=1, max_length=120)

    @model_validator(mode="after")
    def valid_connection_settings(self) -> Fallback:
        for url in (self.jev_base_url, self.llm_base_url):
            if url:
                try:
                    parts = urlsplit(url)
                    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
                        raise ValueError()
                    _ = parts.port
                except ValueError:
                    raise ValueError("Base URL 必须是有效的 HTTP(S) 地址，且不能包含凭据、查询参数或片段")
        if self.classifier.strip().lower() in {"", "auto"}:
            raise ValueError("备用大模型名称不能为空或 auto")
        return self


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=300)
    allowed_models: list[str] = Field(min_length=1)
    tier_models: dict[Literal["SIMPLE", "MEDIUM", "COMPLEX", "REASONING"], str]
    final_default: str
    upstream_overrides: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_rules(cls, value):
        # Read old revisions without reviving keyword routing or rewriting storage.
        if isinstance(value, dict) and "rules" in value:
            return {key: item for key, item in value.items() if key != "rules"}
        return value

    @model_validator(mode="after")
    def valid_policy(self) -> Policy:
        allowed = set(self.allowed_models)
        if len(allowed) != len(self.allowed_models) or "auto" in allowed:
            raise ValueError("策略候选必须唯一且为具体模型")
        if set(self.tier_models) != set(TIERS) or not set(self.tier_models.values()) <= allowed:
            raise ValueError("策略需配置四种分类，目标必须在策略候选内")
        if self.final_default not in allowed:
            raise ValueError("策略默认模型必须在策略候选内")
        if (not set(self.upstream_overrides) <= allowed
                or any(not value.strip() or len(value) > 120 for value in self.upstream_overrides.values())):
            raise ValueError("策略上游映射需引用候选模型且别名不能为空或超过 120 字符")
        return self

class DemoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    models: list[DemoModel] = Field(default_factory=list)
    policies: list[Policy] = Field(min_length=1, max_length=30)
    default_policy: str
    fallback: Fallback
    rubric: Rubric = Field(default_factory=Rubric)

    @model_validator(mode="after")
    def valid_references(self) -> DemoConfig:
        ids = [model.id for model in self.models]
        if len(ids) != len(set(ids)):
            raise ValueError("模型 ID 必须唯一")
        names = [(item.provider_type, item.name or item.id) for item in self.models if item.id != "auto"]
        if len(names) != len(set(names)):
            raise ValueError("同一厂商类型内客户端模型名称必须唯一")
        for model in self.models:
            if model.id != "auto":
                name = public_model_id(model)
                if name in {"auto", AUTOMATIC_MODEL} or (name in ids and name != model.id):
                    raise ValueError("客户端模型名称不能与自动优选或其他模型 ID 冲突")
        enabled = {model.id for model in self.models if model.enabled and model.id != "auto"}
        if any(model.id != "auto" and not (model.upstream or "").strip() for model in self.models):
            raise ValueError("具体模型需要非空上游别名")
        if any(not set(policy.allowed_models) <= enabled for policy in self.policies):
            raise ValueError("策略候选必须是已启用的具体模型")
        policy_ids = [policy.id for policy in self.policies]
        if len(set(policy_ids)) != len(policy_ids) or self.default_policy not in policy_ids:
            raise ValueError("策略 ID 必须唯一，默认策略必须存在")
        if set(policy_ids) & set(ids):
            raise ValueError("策略 ID 不能与模型名称重名")
        return self


CONFIG = DemoConfig.model_validate({
    "models": [
        {"id": "auto", "description": "根据任务自动选择"},
        {"id": "astra", "upstream": "auto-astra", "description": "架构、安全与疑难分析"},
        {"id": "sol", "upstream": "auto-sol", "description": "完整开发流程与常规排障"},
        {"id": "terra", "upstream": "auto-terra", "description": "短小明确的执行、视觉与文案"},
        {"id": "luna", "upstream": "auto-luna", "description": "精确修改与简单独立任务"},
    ],
    "default_policy": "dev-auto",
    "policies": [
        {"id": "dev-auto", "name": "开发策略", "description": "开发用四档模型；分类映射来自 LiteLLM dev-auto。",
         "allowed_models": ["astra", "sol", "terra", "luna"],
         "tier_models": {"SIMPLE": "luna", "MEDIUM": "terra", "COMPLEX": "sol", "REASONING": "astra"},
         "upstream_overrides": {"astra": "gpt-6-astra", "sol": "gpt-6.1-sol", "terra": "gpt-6.1-terra", "luna": "gpt-6-luna"},
         "final_default": "sol"},
        {"id": "hermes-auto", "name": "Hermes 策略", "description": "Hermes 用三档模型；高复杂度与推理都使用 Sol，不提供 Astra。",
         "allowed_models": ["sol", "terra", "luna"],
         "tier_models": {"SIMPLE": "luna", "MEDIUM": "terra", "COMPLEX": "sol", "REASONING": "sol"},
         "upstream_overrides": {"sol": "hermes-sol", "terra": "hermes-terra", "luna": "hermes-luna"},
         "final_default": "sol"},
    ],
    "fallback": {"classifier": "luna"},
})
_rubric_versions = {CONFIG.rubric.version: dict(CONFIG.rubric.tiers)}


class _RouteRequest(BaseModel):
    input: str = Field(min_length=1)
    previous_task: str = Field(default="", max_length=20000)
    model: str = "auto"
    policy: str | None = None
    allowed_models: list[str] | None = None
    jev_failed: bool = False
    fallback_failed: bool = False
    fallback_invalid: bool = False
    decision_mode: Literal["configured", "simulation"] = "configured"

    @model_validator(mode="before")
    @classmethod
    def reject_removed_controls(cls, value):
        if isinstance(value, dict) and "skip_rules" in value:
            raise ValueError("关键词选路已移除，不再支持 skip_rules")
        return value

    @model_validator(mode="after")
    def simulation_flags_require_simulation(self) -> _RouteRequest:
        if self.decision_mode != "simulation" and (self.jev_failed or self.fallback_failed or self.fallback_invalid):
            raise ValueError("故障模拟仅能在仅模拟分类模式使用")
        return self


class PreviewRequest(_RouteRequest):
    input: str = Field(min_length=1, max_length=20000)


class ResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = "auto"
    policy: str | None = None
    input: str | list[dict[str, Any]]
    stream: bool = Field(default=False, strict=True)
    allowed_models: list[str] | None = None

    @model_validator(mode="after")
    def valid_json_numbers(self) -> ResponsesRequest:
        try:
            json.dumps(self.model_dump(), allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise ValueError("请求必须是有效 UTF-8 JSON，不能包含非有限数值") from None
        return self


@asynccontextmanager
async def lifespan(app: FastAPI):
    global CONFIG, CONFIG_STORE, _rubric_versions, _CONFIG_REVISION, CLASSIFIER_STORE, ACCESS_STORE, CONTINUATIONS
    owned_store = None
    if SECURITY.settings.mode == "managed" and (JEV_SETTINGS.api_key or LUNA_CLASSIFIER.settings.api_key):
        raise RuntimeError("受保护模式不接受环境中的明文分类 API Key；请先迁移到加密凭据库")
    if SECURITY.settings.mode == "managed" and SECURITY.configured and CONFIG_STORE is None:
        path = os.environ.get("AUTO_LLM_CONFIG_DB") or str(Path(__file__).resolve().parent.parent / "var" / "config.sqlite3")
        owned_store = ConfigStore(path)
        try:
            current_revision = owned_store.revision
            if current_revision == 0:
                current_revision = owned_store.save(CONFIG.model_dump(), expected_revision=0)
            else:
                CONFIG = DemoConfig.model_validate(owned_store.get_revision(current_revision))
            _rubric_versions = owned_store.known_rubrics()
            _CONFIG_REVISION = current_revision
            CONFIG_STORE = owned_store
        except (ConfigStoreError, ValidationError):
            owned_store.close()
            raise RuntimeError("配置存储无效，拒绝启动；请检查受保护的本地配置") from None
    owned_classifier_store = False
    if SECURITY.settings.mode == "managed" and SECURITY.configured and CLASSIFIER_STORE is None:
        try:
            CLASSIFIER_STORE = ClassifierConnectionStore(_classifier_store_path(), vault=_key_vault())
            CLASSIFIER_STORE.snapshot(JEV_SETTINGS, LUNA_CLASSIFIER.settings)
            owned_classifier_store = True
        except ClassifierStoreError:
            if owned_store is not None:
                owned_store.close()
                CONFIG_STORE = None
            CLASSIFIER_STORE = None
            raise RuntimeError("分类连接配置无效，拒绝启动；请检查受保护的本地配置") from None
    owned_access_store = False
    try:
        if SECURITY.settings.mode == "managed" and SECURITY.configured and ACCESS_STORE is None:
            ACCESS_STORE = AccessStore(_access_store_path(), vault=_key_vault())
            validate_references(CONFIG, ACCESS_STORE.snapshot())
            owned_access_store = True
    except (AccessStoreError, HTTPException):
        ACCESS_STORE = None
        if owned_store is not None:
            owned_store.close()
            CONFIG_STORE = None
        if owned_classifier_store:
            CLASSIFIER_STORE = None
        raise RuntimeError("服务商或虚拟 Key 配置无效，拒绝启动；请检查私有配置和映射引用") from None
    catalog_task = None
    if SECURITY.settings.mode == "managed":
        catalog = _model_catalog()
        if os.environ.get("AUTO_LLM_MODEL_SYNC_ENABLED", "true").lower() != "false":
            catalog_task = asyncio.create_task(catalog.run())
    owned_continuations = None
    owned_usage = None
    maintenance_task = None
    try:
        if SECURITY.settings.mode == "managed" and SECURITY.configured:
            continuation_path = os.environ.get("AUTO_LLM_CONTINUATIONS_DB") or _access_store_path().parent / "continuations.sqlite3"
            owned_continuations = await anyio.to_thread.run_sync(lambda: PersistentContinuationRoutes(
                continuation_path,
                ttl=integer_setting("AUTO_LLM_CONTINUATION_TTL_SECONDS", 21600),
                background_ttl=integer_setting("AUTO_LLM_BACKGROUND_RESPONSE_TTL_SECONDS", 604800),
            ))
            CONTINUATIONS = owned_continuations
            owned_usage = await anyio.to_thread.run_sync(_usage_store)
            # Single-worker lifespan barrier: no new admission can race recovery.
            await anyio.to_thread.run_sync(lambda: _quota_store().recover())
            async def maintain():
                while True:
                    await asyncio.sleep(60)
                    results = await asyncio.gather(owned_continuations.aprune(), owned_usage.aprune(),
                                                   return_exceptions=True)
                    for name, result in zip(("continuation", "usage"), results):
                        if isinstance(result, Exception):
                            import logging
                            logging.getLogger(__name__).warning("%s_retention_failed", name)
            maintenance_task = asyncio.create_task(maintain())
        update_gate_task = asyncio.create_task(UPDATE_GATE.report())
        try:
            yield
        finally:
            update_gate_task.cancel()
            await asyncio.gather(update_gate_task, return_exceptions=True)
    finally:
        if maintenance_task is not None:
            maintenance_task.cancel()
            await asyncio.gather(maintenance_task, return_exceptions=True)
        if owned_continuations is not None:
            await anyio.to_thread.run_sync(owned_continuations.close)
            CONTINUATIONS = ContinuationRoutes()
        if owned_usage is not None:
            await anyio.to_thread.run_sync(owned_usage.close)
            _cached_usage_store.cache_clear()
            _cached_quota_store.cache_clear()
        await PROXY.aclose()
        await LUNA_CLASSIFIER.aclose()
        await close_jev_transport()
        if catalog_task is not None:
            catalog_task.cancel()
            await asyncio.gather(catalog_task, return_exceptions=True)
        if owned_store is not None:
            owned_store.close()
            CONFIG_STORE = None
        if owned_classifier_store:
            CLASSIFIER_STORE = None
        if owned_access_store:
            ACCESS_STORE = None


app = FastAPI(title="Auto LLM — Routing Console", version=__version__, lifespan=lifespan)


@app.exception_handler(UnsupportedEffort)
async def unsupported_effort_response(request: Request, error: UnsupportedEffort):
    capture = getattr(request.state, "usage_capture", None)
    if capture is not None:
        capture.fields["error_summary"] = "请求的思考等级不受支持（reasoning.effort / unsupported_value）"
    return JSONResponse(status_code=error.status_code, content=error.detail,
                        headers={"Cache-Control": "no-store"})


def require_admin(request: Request) -> None:
    SECURITY.require_admin(request)


def require_managed_admin(request: Request) -> None:
    if SECURITY.settings.mode != "managed":
        raise HTTPException(409, "运行记录和连接测试需要受保护管理模式")
    SECURITY.require_admin(request)


class RouteObservation:
    """Build metadata from validated configuration, never from arbitrary input."""

    def __init__(self, kind: str, *, stream: bool = False):
        self.started = time.perf_counter()
        self.done = False
        self.outcome = "completed"
        self.error_code: str | None = None
        self.fields = {"kind": kind, "mode": SECURITY.settings.mode, "stream": stream}

    def bind(self, config: DemoConfig, revision: int, model: str | None = None,
             policy_id: str | None = None):
        self.fields.update(config_revision=revision, rubric_version=config.rubric.version)
        if model in {item.id for item in config.models} | {item.id for item in config.policies}:
            self.fields.setdefault("requested_model", model)
        if policy_id in {item.id for item in config.policies}:
            self.fields["policy"] = policy_id

    def route(self, route: dict):
        for key in ("policy", "decision_tier", "rubric_version", "selected_model", "upstream_model", "source",
                    "failure_code", "classification_attempts", "classification_simulated",
                    "external_classifier_called"):
            if key in route:
                self.fields[key] = route[key]

    def finish(self, outcome: str, *, http_status: int | None = None, error_code: str | None = None):
        if self.done:
            return
        self.done = True
        try:
            OBSERVATIONS.record({**self.fields, "outcome": outcome, "http_status": http_status,
                                 "error_code": error_code, "latency_ms": (time.perf_counter() - self.started) * 1000})
        except Exception:
            pass  # Optional diagnostics must never change a business response.

    def failed(self, error: BaseException):
        if isinstance(error, asyncio.CancelledError) or isinstance(error, HTTPException) and error.status_code == 499:
            self.finish("cancelled", http_status=499, error_code="cancelled")
        elif isinstance(error, ClassificationError):
            self.finish("failed", http_status=503 if error.code == "busy" else 502, error_code=error.code)
        elif isinstance(error, ProxyError):
            self.finish("failed", http_status=error.status_code, error_code=error.code)
        elif isinstance(error, HTTPException):
            code = {401: "authentication", 403: "permission", 404: "not_found", 409: "conflict",
                    422: "invalid_request", 501: "unsupported", 503: "unavailable"}.get(error.status_code, "request_rejected")
            self.finish("failed", http_status=error.status_code, error_code=code)
        else:
            self.finish("failed", http_status=500, error_code="internal_error")


class NoCacheMiddleware:
    """A header-only ASGI wrapper; do not buffer or own streaming tasks."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def no_cache_send(message):
            if (message["type"] == "http.response.start"
                    and scope.get("path", "").startswith(("/api/", "/v1/"))):
                headers = [(key, value) for key, value in message.get("headers", [])
                           if key.lower() != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store")]}
            await send(message)

        await self.app(scope, receive, no_cache_send)


app.add_middleware(NoCacheMiddleware)


class ManagedStreamingResponse(StreamingResponse):
    """Own the opened upstream even before iteration or when headers fail to send."""

    def __init__(self, upstream, observation: RouteObservation | None = None):
        self.upstream = upstream
        self.observation = observation
        super().__init__(upstream, status_code=upstream.status_code, media_type="text/event-stream",
                         headers={**upstream.headers, "Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def aclose(self):
        with anyio.CancelScope(shield=True):
            await self.upstream.aclose()

    async def __call__(self, scope, receive, send):
        outcome, error_code = "cancelled", "cancelled"
        async def bounded_send(message):
            # Bound each downstream write independently of upstream reading.
            # An active long stream must not expire, nor may a stalled reader
            # retain an upstream slot indefinitely.
            async with asyncio.timeout(self.upstream.send_timeout_seconds):
                await send(message)

        body = asyncio.create_task(self.stream_response(bounded_send))
        disconnected = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait({body, disconnected}, return_when=asyncio.FIRST_COMPLETED)
            if body in done:
                await body
                outcome = self.upstream.outcome or "failed"
                error_code = self.upstream.error_code
            else:
                await disconnected
        except (OSError, TimeoutError) as error:
            # The downstream is gone or cannot accept output; never replay.
            if isinstance(error, TimeoutError):
                outcome, error_code = "failed", "downstream_timeout"
        except Exception:
            outcome, error_code = "failed", "internal_error"
            raise
        finally:
            with anyio.CancelScope(shield=True):
                for task in (body, disconnected):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(body, disconnected, return_exceptions=True)
                await self.aclose()
                bg_capture = getattr(self.upstream._decoder, "background_capture", None)
                if outcome == "cancelled" and bg_capture is not None and bg_capture.registered:
                    outcome, error_code = "in_progress", None
                if self.observation is not None:
                    self.observation.finish(outcome, http_status=self.status_code, error_code=error_code)
                capture = scope.get("state", {}).get("usage_capture")
                if capture is not None:
                    capture.terminal = True
                    capture.fields["outcome"] = outcome
                    if outcome == "cancelled":
                        capture.fields.update(status=499, error_summary="客户端已断开，请求已取消")
                    elif error_code:
                        capture.fields["error_summary"] = f"流式响应失败（{error_code}）"



@app.exception_handler(RequestValidationError)
async def safe_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Never echo inputs or Pydantic's context, which may include submitted text.
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": list(error["loc"]), "msg": error["msg"]} for error in exc.errors()
    ]})


@app.exception_handler(HTTPException)
async def usage_http_error(request: Request, exc: HTTPException) -> JSONResponse:
    capture = getattr(request.state, "usage_capture", None)
    if capture is not None:
        detail = exc.detail if isinstance(exc.detail, str) else "请求参数或授权检查未通过"
        if isinstance(exc.detail, dict) and exc.detail.get("code") in {
                "unsupported_input_modality", "quota_price_unavailable", "quota_unavailable", "quota_exceeded", "quota_pending", "quota_storage"}:
            detail = f"{exc.detail['code']}：{exc.detail['message']}"
        capture.fields["error_summary"] = clean(f"HTTP {exc.status_code}：{detail}", 4096)
        if exc.status_code == 499:
            capture.fields["outcome"] = "cancelled"
    if (isinstance(exc.detail, dict) and isinstance(exc.detail.get("code"), str)
            and isinstance(exc.detail.get("message"), str)):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.detail, "detail": exc.detail},
            headers=exc.headers,
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)


@app.exception_handler(ClassificationError)
async def safe_classification_error(request: Request, exc: ClassificationError) -> JSONResponse:
    return JSONResponse(status_code=503 if exc.code == "busy" else 502,
                        content={"error": {"code": exc.code, "message": str(ClassificationError(exc.code, exc.source))}},
                        headers={"Cache-Control": "no-store", **({"Retry-After": "1"} if exc.code == "busy" else {})})


@app.exception_handler(ProxyError)
async def safe_proxy_error(request: Request, exc: ProxyError) -> JSONResponse:
    capture = getattr(request.state, "usage_capture", None)
    if capture is not None:
        capture.fields.update(outcome="failed", error_summary=f"{exc.message}（{exc.code}）")
    return JSONResponse(status_code=exc.status_code,
                        content={"error": {"type": "upstream_error", "code": exc.code,
                                           "message": exc.message}},
                        headers={**exc.headers, "Cache-Control": "no-store"})


def mock_classify_tier(text: str) -> str:
    """Transparent local stand-in for a classifier; returns a tier, never a business model."""
    lowered = text.lower()
    if any(word in lowered for word in ["架构", "安全", "未知", "威胁", "权衡", "architecture", "security"]):
        preferred = "REASONING"
    elif any(word in lowered for word in ["拼写", "格式", "翻译", "改一行", "转换", "translate", "rename"]):
        preferred = "SIMPLE"
    elif any(word in lowered for word in ["只运行", "只执行", "一次测试", "文案", "样式", "run test"]):
        preferred = "MEDIUM"
    else:
        preferred = "COMPLEX"
    return preferred


def simulate_classification(classification: ClassificationInput, source: Literal["jev", "luna"]) -> ClassificationResult:
    """Use the shared protocol for offline decisions without inventing confidence."""
    return ClassificationResult(tier=mock_classify_tier(classification.task), source=source,
                                rubric_version=classification.rubric.version)


def select_from_classification(result: ClassificationResult, policy: Policy, candidates: set[str]) -> tuple[str, str]:
    """Map a validated tier without converting authorization failures into classifier failures."""
    selected = policy.tier_models[result.tier]
    if selected not in candidates:
        raise HTTPException(403, "分类等级对应的模型不在当前演示允许范围内，已拒绝")
    return result.tier, selected


def resolve_policy(config: DemoConfig, policy_id: str | None) -> Policy:
    policy = next((item for item in config.policies if item.id == (policy_id if policy_id is not None else config.default_policy)), None)
    if policy is None:
        raise HTTPException(404, "策略不存在")
    return policy


async def choose_route(payload: _RouteRequest, request_origin: str | None = None,
                       config_snapshot: DemoConfig | None = None, *, config_revision: int | None = None,
                       observation: RouteObservation | None = None, classifier_snapshot=None) -> dict[str, Any]:
    started = time.perf_counter()
    if config_snapshot is None:
        config, config_revision = _config_snapshot()
    else:
        config = config_snapshot
    if observation is not None:
        observation.bind(config, config_revision or 0, payload.model,
                         payload.policy if payload.policy is not None else config.default_policy)
    policy = resolve_policy(config, payload.policy)
    if payload.model == "auto" and payload.decision_mode == "configured" and classifier_snapshot is None:
        classifier_snapshot = _classifier_snapshot()
    models = {model.id: model for model in config.models if model.enabled}
    allowed = set(payload.allowed_models) if payload.allowed_models is not None else set(models) - {"auto"}
    candidates = (set(models) - {"auto"}) & allowed & set(policy.allowed_models)
    if payload.model not in models:
        raise HTTPException(403, "请求模型未启用或不存在")
    if not candidates or (payload.model != "auto" and payload.model not in candidates):
        raise HTTPException(403, "当前演示允许范围内没有可用模型")
    automatic_targets = set(policy.tier_models.values()) | {policy.final_default}
    if payload.model == "auto" and not candidates.intersection(automatic_targets):
        raise HTTPException(403, "当前演示允许范围没有自动路由目标；可直接请求允许的模型")
    trace: list[dict[str, str]] = []

    def step(title: str, detail: str, state: str = "ok") -> None:
        trace.append({"title": title, "detail": detail, "state": state})

    step("选择策略", f"{policy.name} · {policy.id}")
    step("检查模型范围", "、".join(sorted(candidates)))
    task = payload.input.strip()
    if not task:
        raise HTTPException(422, "请输入任务内容")
    continuation = task.rstrip("。！! ") in {"继续", "继续吧", "按方案实施", "执行吧", "continue"}
    inherited = continuation and bool(payload.previous_task.strip())
    if inherited:
        task = payload.previous_task.strip()
        step("继承当前任务", "使用本次显式提供的上一任务；没有服务端会话缓存")
    elif continuation:
        step("缺少任务上下文", "Demo 未提供上一任务，使用最终默认策略", "warning")

    source, selected, failure, failure_code = "direct", payload.model, None, None
    decision_tier = None
    external_called = False
    classification_simulated = False
    confidence = None
    probabilities = None
    attempts: list[dict[str, Any]] = []
    if observation is not None:
        observation.fields["classification_attempts"] = attempts
    classification_input = ClassificationInput(task=task, rubric=config.rubric)

    def map_result(result: ClassificationResult) -> tuple[str, str]:
        if observation is not None:
            observation.fields.update(decision_tier=result.tier,
                source="jev" if result.source == "jev" else "fallback",
                selected_model=policy.tier_models[result.tier], failure_code=failure_code,
                classification_simulated=classification_simulated)
        return select_from_classification(result, policy, candidates)

    def attempt(source: str, simulated: bool, status: str, start: float, error_code: str | None = None) -> None:
        attempts.append({"source": source, "simulated": simulated, "status": status,
                         "latency_ms": round((time.perf_counter() - start) * 1000, 2), "error_code": error_code})

    if payload.model == "auto":
        if continuation and not inherited:
            source, selected = "final_default", policy.final_default
            failure = "缺少上一任务上下文"
            failure_code = "missing_context"
        else:
            step("决策模型分类", "由决策模型判断任务等级，再按当前策略映射业务模型")
            if payload.decision_mode == "configured":
                settings, classifier, _, _ = classifier_snapshot

                async def jev_call(data: ClassificationInput) -> ClassificationResult:
                    return await tracked_call("jev", classify(settings, data))

                async def luna_call(data: ClassificationInput) -> ClassificationResult:
                    return await tracked_call("luna", classifier.classify(data,
                        prohibited_models=tuple(item.id for item in config.policies),
                        prohibited_origins=(request_origin,) if request_origin else ()))

                async def tracked_call(source, operation):
                    called_at = time.perf_counter()
                    status, error_code = "success", None
                    try:
                        return await operation
                    except ClassificationError as error:
                        status, error_code = "failed", error.code
                        raise
                    except asyncio.CancelledError:
                        status, error_code = "failed", "cancelled"
                        raise
                    except Exception:
                        status, error_code = "failed", "internal_error"
                        raise
                    finally:
                        if observation is not None and error_code not in {"not_configured", "invalid_configuration", "busy"}:
                            observation.fields["external_classifier_called"] = True
                            attempts.append({"source": source, "simulated": False, "status": status,
                                             "error_code": error_code,
                                             "latency_ms": (time.perf_counter() - called_at) * 1000})

                decision = await run_decision_chain(classification_input, jev_call,
                    luna_call if classifier.settings.enabled else None,
                    total_timeout_seconds=CLASSIFICATION_TIMEOUT_SECONDS)
                attempts[:] = decision.attempts
                external_called = bool(decision.attempts)
                failure_code, failure = decision.failure_code, decision.failure_reason
                if observation is not None:
                    observation.fields.update(failure_code=failure_code, external_classifier_called=external_called)
                for entry in decision.attempts:
                    label = "Jev" if entry["source"] == "jev" else "Luna"
                    if entry["status"] == "failed":
                        step(f"{label} 决策失败", f"安全错误码：{entry['error_code']}", "warning")
                if decision.result is None:
                    source, selected = "final_default", policy.final_default
                    step("分类链不可用", failure or "未得到有效任务等级，使用最终默认", "warning")
                else:
                    result = decision.result
                    if observation is not None:
                        observation.fields.update(decision_tier=result.tier,
                            source="jev" if result.source == "jev" else "fallback",
                            selected_model=policy.tier_models[result.tier])
                    decision_tier, selected = map_result(result)
                    source = "jev" if result.source == "jev" else "fallback"
                    confidence, probabilities = result.confidence, result.probabilities
                    label = "Jev" if result.source == "jev" else "Luna"
                    confidence_detail = f"；置信度 {confidence:.2f}" if confidence is not None else ""
                    step(f"{label} 真实决策", f"判断为 {decision_tier}，策略映射到 {selected}{confidence_detail}")
            elif not payload.jev_failed:
                call_started = time.perf_counter()
                result = simulate_classification(classification_input, "jev")
                source = "jev"
                classification_simulated = True
                attempt("jev", True, "success", call_started)
                decision_tier, selected = map_result(result)
                step("模拟 Jev 分类", f"本地启发式判断为 {decision_tier}，策略映射到 {selected}；未调用真实 Jev")
            else:
                classification_simulated = True
                failure = "模拟 Jev 超时"
                failure_code = "timeout"
                attempt("jev", True, "failed", time.perf_counter(), "timeout")
                step("模拟 Jev 超时", "转交独立备用分类器", "warning")
                call_started = time.perf_counter()
                if payload.fallback_failed or payload.fallback_invalid:
                    failure += "；模拟备用分类器" + ("无效输出" if payload.fallback_invalid else "不可用")
                    failure_code = "invalid_response" if payload.fallback_invalid else "unavailable"
                    attempt("luna", True, "failed", call_started, failure_code)
                    step("模拟备用分类失败", "采用最终默认策略", "warning")
                    source, selected = "final_default", policy.final_default
                else:
                    result = simulate_classification(classification_input, "luna")
                    decision_tier, selected = map_result(result)
                    source = "fallback"
                    attempt("luna", True, "success", call_started)
                    step("模拟备用 Luna 决策", f"大模型 {config.fallback.classifier} 判断为 {decision_tier}，策略映射到 {selected}；未调用真实模型")

    if observation is not None:
        observation.fields.update(source=source, selected_model=selected, decision_tier=decision_tier,
                                  failure_code=failure_code, classification_simulated=classification_simulated)
    if selected not in candidates:
        raise HTTPException(403, "路由目标模型不在当前演示允许范围内，已拒绝")
    target = models[selected]
    upstream = (target.upstream if SECURITY.settings.mode == "managed"
                else policy.upstream_overrides.get(selected, target.upstream))
    step("映射上游别名", str(upstream))
    labels = {"direct": "直接指定", "jev": "模拟 Jev", "fallback": "模拟 Luna 决策", "final_default": "最终默认"}
    if not classification_simulated:
        labels["jev"] = "Jev 真实决策"
        labels["fallback"] = "Luna 真实决策"
    result = {
        "requested_model": payload.model, "selected_model": selected,
        "decision_tier": decision_tier,
        "policy": policy.id, "policy_name": policy.name,
        "upstream_model": upstream, "source": source, "source_label": labels[source],
        "failure_reason": failure, "failure_code": failure_code, "trace": trace,
        "rubric_version": config.rubric.version, "classification_attempts": attempts,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "simulated": True, "context_inherited": inherited,
        "classification_simulated": classification_simulated,
        "external_classifier_called": external_called,
        "confidence": confidence, "probabilities": probabilities,
    }
    if observation is not None:
        observation.route(result)
    return result


class AdminLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=4096, repr=False)


class RestoreConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)
    expected_revision: int | None = Field(default=None, ge=0, strict=True)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok" if SECURITY.settings.mode == "demo" or SECURITY.configured else "blocked",
            "mode": SECURITY.settings.mode}


@app.get("/health/version")
def health_version() -> dict:
    from backend.update_state import read_json
    manifest = read_json(Path(__file__).resolve().parent.parent / "manifest.json", {})
    return {"version": __version__, "commit": manifest.get("commit")}


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict:
    return SECURITY.status(request)


@app.post("/api/auth/login")
def login(payload: AdminLogin, request: Request, response: Response) -> dict:
    token, csrf_token = SECURITY.login(request, payload.password)
    response.set_cookie(ADMIN_COOKIE, token, max_age=SECURITY.settings.session_ttl_seconds,
                        httponly=True, secure=SECURITY.settings.cookie_secure,
                        samesite="strict", path="/")
    return {"mode": SECURITY.settings.mode, "configured": SECURITY.configured,
            "authenticated": True, "csrf_token": csrf_token}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict:
    SECURITY.logout(request)
    response.delete_cookie(ADMIN_COOKIE, path="/", secure=SECURITY.settings.cookie_secure,
                           httponly=True, samesite="strict")
    return SECURITY.status(request)


def _store() -> ConfigStore:
    if CONFIG_STORE is None:
        raise HTTPException(503, "配置存储未就绪")
    return CONFIG_STORE


def _store_failure(error: ConfigStoreError) -> HTTPException:
    status = {"conflict": 409, "rubric_conflict": 422, "not_found": 404, "invalid_config": 422}.get(error.code, 503)
    return HTTPException(status, str(error))


def _expected_revision(request: Request, value: int | None = None) -> int | None:
    if SECURITY.settings.mode == "demo":
        return None
    header = request.headers.get("if-match")
    if header is not None:
        text = header.strip()
        if text.startswith('"') and text.endswith('"'):
            text = text[1:-1]
        if not text.isascii() or not text.isdecimal() or len(text) > 18:
            raise HTTPException(400, "配置修订条件无效")
        header_revision = int(text)
        if value is not None and value != header_revision:
            raise HTTPException(400, "配置修订条件不一致")
        value = header_revision
    if value is None:
        raise HTTPException(428, "保存或恢复配置需要当前修订条件")
    return value


def _config_snapshot() -> tuple[DemoConfig, int]:
    global CONFIG, _CONFIG_REVISION, _rubric_versions
    with _config_lock:
        if SECURITY.settings.mode == "managed":
            try:
                store = _store()
                current_revision = store.revision
                if current_revision != _CONFIG_REVISION:
                    stored = store.get_revision(current_revision)
                    refreshed = DemoConfig.model_validate(stored)
                    versions = store.known_rubrics()
                    CONFIG, _rubric_versions, _CONFIG_REVISION = refreshed, versions, current_revision
            except ConfigStoreError as error:
                raise _store_failure(error) from None
            except ValidationError:
                raise HTTPException(503, "配置存储未通过当前版本校验") from None
        return CONFIG, _CONFIG_REVISION if SECURITY.settings.mode == "managed" else 0


@app.get("/api/config", dependencies=[Depends(require_admin)])
def get_config(response: Response) -> DemoConfig:
    config, revision = _config_snapshot()
    response.headers["ETag"] = f'"{revision}"'
    return config


@app.get("/api/decision-settings", dependencies=[Depends(require_admin)])
def decision_settings() -> dict[str, Any]:
    return _public_classifier_settings(*_classifier_snapshot())


def _classifier_store_path() -> Path:
    configured = os.environ.get("AUTO_LLM_CLASSIFIER_CONNECTIONS_FILE")
    if configured:
        return Path(configured)
    config_db = os.environ.get("AUTO_LLM_CONFIG_DB")
    return (Path(config_db).parent if config_db else Path(__file__).resolve().parent.parent / "var") / "classifier-connections.json"


def _classifier_store_error(error: ClassifierStoreError) -> HTTPException:
    status = {"conflict": 409, "key_required": 422, "invalid_configuration": 422}.get(error.code, 503)
    return HTTPException(status, str(error))


def _connection_state(snapshot):
    global _luna_connection_cache
    if snapshot.luna == LUNA_CLASSIFIER.settings:
        classifier = LUNA_CLASSIFIER
    else:
        cached = _luna_connection_cache
        if cached is None or cached[0] != snapshot.luna or cached[1] is not LUNA_CLASSIFIER:
            classifier = LunaClassifier(snapshot.luna, slots=LUNA_CLASSIFIER._slots,
                                        admission=LUNA_CLASSIFIER.admission, pool=LUNA_CLASSIFIER._pool)
            _luna_connection_cache = (snapshot.luna, LUNA_CLASSIFIER, classifier)
        else:
            classifier = cached[2]
    return snapshot.jev, classifier, snapshot.revision, snapshot.overrides


def _classifier_snapshot():
    with _classifier_lock:
        if SECURITY.settings.mode != "managed" or CLASSIFIER_STORE is None:
            return JEV_SETTINGS, LUNA_CLASSIFIER, 0, ()
        try:
            return _connection_state(CLASSIFIER_STORE.snapshot(JEV_SETTINGS, LUNA_CLASSIFIER.settings))
        except ClassifierStoreError as error:
            raise _classifier_store_error(error) from None


def _public_classifier_settings(jev, classifier, revision, overrides):
    def status(settings, source):
        result = settings.public_status()
        # Return editable base URLs, never Luna's derived /chat/completions endpoint.
        try:
            _ = settings.endpoint
            base_url = settings.base_url
        except (ClassificationError, ValueError):
            base_url = ""
        if settings.api_key and settings.api_key in base_url:
            base_url = ""
        model = result["model"]
        if settings.api_key and settings.api_key in model:
            model = ""
        result.update(base_url=base_url, model=model,
                      source="managed_file" if source in overrides else "server_environment")
        return result
    return {**status(jev, "jev"), "luna": status(classifier.settings, "luna"),
            "classification_timeout_seconds": CLASSIFICATION_TIMEOUT_SECONDS,
            "connection_revision": revision, "editable": SECURITY.settings.mode == "managed"}


class ClassifierConnectionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(max_length=2048)
    model: str = Field(min_length=1, max_length=120)
    timeout_seconds: float = Field(gt=0, le=120, allow_inf_nan=False, strict=True)
    json_mode: bool | None = Field(default=None, strict=True)
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    clear_api_key: bool = Field(default=False, strict=True)
    expected_revision: int = Field(ge=0, strict=True)


@app.put("/api/decision-settings/{source}", dependencies=[Depends(require_managed_admin)])
def update_classifier_connection(source: Literal["jev", "luna"], payload: ClassifierConnectionUpdate,
                                 request: Request) -> dict:
    if CLASSIFIER_STORE is None:
        raise HTTPException(503, "分类连接配置存储未就绪")
    config, _ = _config_snapshot()
    with _classifier_lock:
        try:
            snapshot = CLASSIFIER_STORE.save(source, payload.model_dump(exclude={"expected_revision"}, exclude_unset=True),
                JEV_SETTINGS, LUNA_CLASSIFIER.settings, expected_revision=payload.expected_revision,
                prohibited_models=tuple(item.id for item in config.policies),
                prohibited_origins=(_request_origin(request), *LUNA_CLASSIFIER.settings.prohibited_origins))
            return _public_classifier_settings(*_connection_state(snapshot))
        except ClassifierStoreError as error:
            raise _classifier_store_error(error) from None


@app.get("/api/observability", dependencies=[Depends(require_managed_admin)])
def observability(limit: int = 50, before: str | None = None) -> dict:
    if not 1 <= limit <= 200:
        raise HTTPException(422, "每页记录数必须为 1 到 200")
    if before is not None:
        try:
            uuid.UUID(before)
        except ValueError:
            raise HTTPException(422, "记录游标无效") from None
    result = OBSERVATIONS.snapshot(limit=limit, before=before)
    jev, classifier, _, _ = _classifier_snapshot()
    result["health"] = {"basis": "configuration_only", "jev_configured": jev.configured,
                        "luna_configured": classifier.settings.configured}
    result["runtime"] = {"business": PROXY.admission.status(), "jev": jev_adapter._admission.status(),
                         "luna": classifier.admission.status(),
                         "continuations": CONTINUATIONS.writer.status() if isinstance(CONTINUATIONS, PersistentContinuationRoutes) else None}
    try:
        result["runtime"]["usage"] = _usage_store().writer.status()
    except Exception:
        result["runtime"]["usage"] = {"pending": 0, "failed": 0, "last_error": "unavailable"}
    return result


@app.get("/api/evaluation-suite", dependencies=[Depends(require_admin)])
def evaluation_suite() -> dict:
    from backend.evaluation import suite_summary
    summary = suite_summary()
    return {**summary, "case_count": summary["sample_count"], "categories": list(summary["categories"]),
            "live_runs_available": False}


class ClassifierTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["jev", "luna"]
    mode: Literal["configuration", "live"] = "configuration"
    allow_paid_requests: bool = Field(default=False, strict=True)


@app.post("/api/classifiers/test", dependencies=[Depends(require_managed_admin)])
async def test_classifier(payload: ClassifierTestRequest, request: Request) -> dict:
    if payload.mode == "live" and not payload.allow_paid_requests:
        raise HTTPException(422, "真实连接测试可能计费，需要显式允许该次请求")
    observation = RouteObservation("connection_test")

    async def operation():
        config, revision = _config_snapshot()
        observation.bind(config, revision)
        observation.fields["source"] = "jev" if payload.source == "jev" else "fallback"
        jev, classifier, _, _ = _classifier_snapshot()
        settings = jev if payload.source == "jev" else classifier.settings
        configured = settings.configured
        configuration_error = None if configured else "not_configured"
        if payload.source == "luna":
            try:
                settings.validate(prohibited_models=tuple(item.id for item in config.policies),
                                  prohibited_origins=(_request_origin(request),))
            except ClassificationError as error:
                configured, configuration_error = False, error.code
        response = {"source": payload.source, "mode": payload.mode, "configured": configured,
                    "status": "configured" if configured else "not_configured", "tier": None,
                    "latency_ms": 0.0, "error_code": configuration_error,
                    "rubric_version": config.rubric.version, "external_called": False}
        if payload.mode == "configuration":
            observation.outcome = "completed" if configured else "failed"
            observation.error_code = response["error_code"]
            return response
        # The browser cannot supply a URL, model, Key or prompt to this endpoint.
        data = ClassificationInput(task="仅将给定文本 hello 转为大写，不修改其他内容。", rubric=config.rubric)
        started = time.perf_counter()
        code = None
        result = None
        try:
            async with asyncio.timeout(CLASSIFICATION_TIMEOUT_SECONDS):
                if payload.source == "jev":
                    raw = await classify(settings, data)
                else:
                    raw = await classifier.classify(data,
                        prohibited_models=tuple(item.id for item in config.policies),
                        prohibited_origins=(_request_origin(request),))
                result = ClassificationResult.model_validate(raw.model_dump())
                if result.source != payload.source or result.rubric_version != config.rubric.version:
                    raise ClassificationError("invalid_response", payload.source)
        except ClassificationError as error:
            code = error.code
        except TimeoutError:
            code = "timeout"
        except (ValidationError, ValueError, TypeError, AttributeError):
            code = "invalid_response"
        except asyncio.CancelledError:
            observation.fields["classification_attempts"] = [{"source": payload.source, "simulated": False,
                "status": "failed", "error_code": "cancelled", "latency_ms": (time.perf_counter() - started) * 1000}]
            observation.fields["external_classifier_called"] = True
            raise
        except Exception:
            code = "invalid_response"
        elapsed = (time.perf_counter() - started) * 1000
        called = code not in {"not_configured", "invalid_configuration", "busy"}
        observation.fields.update(external_classifier_called=called, decision_tier=result.tier if code is None and result else None)
        if called:
            observation.fields["classification_attempts"] = [{"source": payload.source, "simulated": False,
                "status": "failed" if code else "success", "error_code": code, "latency_ms": elapsed}]
        response.update(status="failed" if code else "success", tier=result.tier if code is None and result else None,
                        latency_ms=round(elapsed, 2), error_code=code, external_called=called)
        observation.outcome, observation.error_code = ("failed" if code else "completed"), code
        return response

    try:
        result = await _run_connected(operation(), request)
        observation.finish(observation.outcome, http_status=200, error_code=observation.error_code)
        return result
    except BaseException as error:
        observation.failed(error)
        raise


def _save_config(payload: DemoConfig, expected_revision: int | None) -> int:
    global CONFIG, _CONFIG_REVISION
    with _access_config_lock, _config_lock:
        known_tiers = _rubric_versions.get(payload.rubric.version)
        if known_tiers is not None and payload.rubric.tiers != known_tiers:
            raise HTTPException(422, "等级职责与现有职责版本不一致，请使用新版本")
        revision = 0
        if SECURITY.settings.mode == "managed":
            try:
                # Keep historical Demo overrides readable, but never apply or
                # add them to managed type-wide mappings.
                previous = {policy.id: policy.upstream_overrides for policy in CONFIG.policies}
                if any(policy.upstream_overrides and policy.upstream_overrides != previous.get(policy.id)
                       for policy in payload.policies):
                    raise HTTPException(422, "厂商类型全局映射不能被策略覆盖上游名称")
                validate_references(payload, _access_store().snapshot())
                revision = _store().save(payload.model_dump(), expected_revision=expected_revision)
            except ConfigStoreError as error:
                raise _store_failure(error) from None
            except AccessStoreError as error:
                raise _access_failure(error) from None
        CONFIG = payload
        if SECURITY.settings.mode == "managed":
            _CONFIG_REVISION = revision
        _rubric_versions[payload.rubric.version] = dict(payload.rubric.tiers)
        return revision


@app.put("/api/config", dependencies=[Depends(require_admin)])
def update_config(payload: DemoConfig, request: Request, response: Response) -> DemoConfig:
    revision = _save_config(payload, _expected_revision(request))
    response.headers["ETag"] = f'"{revision}"'
    return payload


@app.get("/api/config/revisions", dependencies=[Depends(require_admin)])
def config_revisions() -> dict:
    if SECURITY.settings.mode == "demo":
        return {"revision": 0, "revisions": []}
    with _config_lock:
        try:
            return {"revision": _store().revision, "revisions": _store().history()}
        except ConfigStoreError as error:
            raise _store_failure(error) from None


@app.post("/api/config/restore", dependencies=[Depends(require_admin)])
def restore_config(payload: RestoreConfig, request: Request, response: Response) -> DemoConfig:
    if SECURITY.settings.mode == "demo":
        raise HTTPException(409, "演示模式没有持久修订记录")
    expected = _expected_revision(request, payload.expected_revision)
    try:
        config = DemoConfig.model_validate(_store().get_revision(payload.revision))
    except ConfigStoreError as error:
        raise _store_failure(error) from None
    except ValidationError:
        raise HTTPException(422, "历史配置未通过当前版本校验") from None
    revision = _save_config(config, expected)
    response.headers["ETag"] = f'"{revision}"'
    return config


@app.post("/api/route-preview", dependencies=[Depends(require_admin)])
async def route_preview(payload: PreviewRequest, request: Request) -> dict[str, Any]:
    observation = RouteObservation("preview")
    try:
        result = await _run_connected(choose_route(payload, _request_origin(request), observation=observation), request)
        observation.finish("completed", http_status=200)
        return result
    except BaseException as error:
        observation.failed(error)
        raise


@app.get("/v1/quota")
def my_quota(request: Request):
    if SECURITY.settings.mode != "managed":
        raise HTTPException(404, "仅 managed 虚拟 Key 可查询额度")
    supplied = SECURITY.proxy_context(request)
    try:
        key = _access_store().authenticate(supplied.api_key)
    except AccessStoreError as error:
        raise _access_failure(error) from None
    from backend.quota_api import own_quota
    value, headers = own_quota(_usage_store, _quota_store, key["id"])
    return JSONResponse(value, headers={**headers, "Cache-Control": "no-store"})


@app.get("/v1/models")
async def list_models(request: Request, policy: str | None = None) -> dict[str, Any]:
    if SECURITY.settings.mode == "managed":
        config, _, snapshot, key = _virtual_context(request)
        if policy is not None and (not key["auto_enabled"] or policy != key["policy_id"]):
            raise HTTPException(403, "虚拟 Key 未授权此路由策略")
        targets = permitted_targets(config, snapshot, key, directory=True)
        families = effort_families(config)
        groups = effort_groups(families, targets)
        policy = next((p for p in config.policies if key["auto_enabled"] and p.id == key["policy_id"]), None)
        automatic_models = [m for m in config.models if policy and m.id in policy.allowed_models]
        automatic_upstreams = [mapping_upstream(m, level) for m in automatic_models
                               for level in m.upstream_efforts or (None,)]
        return _model_catalog().enrich(virtual_catalog(config, key, targets, groups, families), targets, groups,
                                       automatic_upstreams=automatic_upstreams, automatic_models=automatic_models)
    SECURITY.proxy_context(request)
    config, _ = _config_snapshot()
    selected = resolve_policy(config, policy)
    return {"object": "list", "data": [
        {"id": model.id, "object": "model", "owned_by": "auto-llm"}
        for model in config.models if model.enabled and (model.id == "auto" or model.id in selected.allowed_models)
    ]}


@app.post("/v1/responses")
async def create_response(payload: ResponsesRequest, request: Request):
    capture = getattr(request.state, "usage_capture", None)
    if capture is not None:
        capture.request(payload)
    if SECURITY.settings.mode == "managed":
        observation = RouteObservation("business", stream=payload.stream)
        try:
            context = _virtual_context(request)
            result = await _run_connected(_managed_response(payload, request, context, observation), request)
            if not isinstance(result, ManagedStreamingResponse):
                observation.finish(observation.outcome, http_status=result.status_code, error_code=observation.error_code)
            return result
        except BaseException as error:
            observation.failed(error)
            raise
    SECURITY.proxy_context(request)
    if (payload.model_extra or {}).get("background"):
        raise HTTPException(501, "Demo 暂不支持后台 Responses；请使用 background=false")
    if payload.stream:
        raise HTTPException(501, "Demo 暂不支持流式 Responses；请使用 stream=false")
    text = payload.input if isinstance(payload.input, str) else extract_latest_user_text(payload.input)
    if not text.strip() or len(text) > 20000:
        raise HTTPException(422, "Demo 需要 1 到 20000 字符的文本输入")
    route = await _route_for_request(PreviewRequest(input=text, model=payload.model, policy=payload.policy), request)
    return {
        "id": f"resp_{uuid.uuid4().hex}", "object": "response", "created_at": int(time.time()),
        "model": payload.model, "status": "completed", "error": None, "incomplete_details": None,
        "output": [{"id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "annotations": [],
                                 "text": f"[业务响应模拟] 请求选中 {route['selected_model']} → {route['upstream_model']}，来源：{route['source_label']}。未调用业务上游；分类 API 是否已调用：{'是' if route['external_classifier_called'] else '否'}。"}]}],
        "metadata": {"demo": "true", "policy": route["policy"], "route_source": route["source"], "selected_model": route["selected_model"]},
    }


_VALID_INCLUDE_ITEM = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_VALID_CURSOR = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def _validate_background_options(extra: dict[str, Any], *, background: bool, stream: bool) -> None:
    if "background_options" not in extra or extra["background_options"] is None:
        return
    options = extra["background_options"]
    if not isinstance(options, dict):
        raise HTTPException(422, "background_options 必须为对象")
    window = options.get("completion_window")
    if window is not None:
        if not isinstance(window, str) or window not in ("soonest", "2h", "8h"):
            raise HTTPException(422, "background_options.completion_window 仅支持 soonest、2h 或 8h")
        if window in ("2h", "8h"):
            if not background:
                raise HTTPException(422, "仅后台 Responses 支持 completion_window 折扣窗口")
            if stream:
                raise HTTPException(422, "后台折扣完成窗口不支持流式响应")
    continuation_id = options.get("continuation_id")
    if continuation_id is not None:
        if (not isinstance(continuation_id, str) or not 1 <= len(continuation_id) <= 256
                or not continuation_id.isprintable()):
            raise HTTPException(422, "background_options.continuation_id 必须为有效字符串")


def _extract_include_params(request: Request) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = []
    values = [v for k, v in request.query_params.multi_items() if k in ("include", "include[]")]
    if len(values) > 32:
        raise HTTPException(422, "include 参数数量超过上限")
    for item in values:
        if not _VALID_INCLUDE_ITEM.fullmatch(item):
            raise HTTPException(422, "include 参数格式无效")
        params.append(("include[]", item))
    return params


async def _resolve_background_access(request: Request, response_id: str):
    if SECURITY.settings.mode != "managed":
        raise HTTPException(501, "Demo 暂不支持后台 Responses 接口")
    _, _, snapshot, key = _virtual_context(request)
    if not valid_response_id(response_id):
        raise HTTPException(404, {"code": "not_found", "message": "未找到对应的后台响应，或已过期"})
    record = await CONTINUATIONS.aget_background(key["id"], key["key_digest"], response_id)
    if record is None:
        raise HTTPException(404, {"code": "not_found", "message": "未找到对应的后台响应，或已过期"})
    provider = next((p for p in snapshot["providers"]
                     if p["id"] == record.provider_id and p["enabled"] and p["id"] in key["provider_ids"]), None)
    if provider is None:
        raise HTTPException(403, "后台响应原服务商已不在当前授权范围内")
    if connection_digest(provider) != record.connection_hash:
        raise HTTPException(409, "后台响应原服务商连接已变化，无法继续访问")
    proxy = PROXY.for_provider(provider["base_url"], prohibited_origins=(_request_origin(request),))
    base_url = proxy.base_url("provider")
    return record, provider, proxy, base_url, key


async def _background_quota_headers(key_id: str) -> dict[str, str]:
    try:
        usage = _usage_store()
        if quota_pricing.enabled(usage.path) is not True:
            return {}
        status = await anyio.to_thread.run_sync(_quota_store().status, key_id)
        return codex_headers(status["windows"])
    except Exception:
        return {}


async def _finalize_background_terminal(record: BackgroundResponseRecord, raw_response: dict[str, Any],
                                        saw_search: bool = False) -> None:
    if record.settled:
        return
    effective_search = record.saw_search or saw_search
    status = raw_response.get("status", "failed")
    if record.quota_request_id and record.quota_rate:
        if status in ("failed", "cancelled") or raw_response.get("error") is not None:
            amount: Decimal | None = Decimal(0)
        else:
            try:
                amount = quota_pricing.charge(decode_quota_rate(record.quota_rate), raw_response,
                                              saw_search=effective_search)
            except quota_pricing.QuotaPriceError:
                amount = None
        if amount is not None:
            def settle():
                try:
                    _quota_store().settle_background(record.quota_request_id, amount)
                except Exception:
                    raise ProxyError(503, "quota_unavailable") from None
            await _quota_write(settle)
    if record.usage_request_id:
        try:
            updates: dict[str, Any] = {"outcome": status}
            if raw_response.get("error") is not None:
                updates["error_summary"] = "上游后台响应返回错误（upstream_error）；敏感原文未保存"
            elif status != "completed":
                updates["error_summary"] = f"响应未完成（{status}）"
            else:
                updates["error_summary"] = None
            usage = raw_response.get("usage")
            meta = json.loads(record.usage_meta) if record.usage_meta else {}
            cost_supported = bool(meta.get("cost_supported", True))
            if raw_response.get("service_tier", "default") not in ("default", "standard", "auto"):
                cost_supported = False
            if isinstance(usage, dict):
                inp = usage.get("input_tokens", usage.get("prompt_tokens"))
                out = usage.get("output_tokens", usage.get("completion_tokens"))
                details = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
                out_details = usage.get("output_tokens_details", usage.get("completion_tokens_details")) or {}
                if isinstance(details, dict) and isinstance(out_details, dict):
                    updates.update(
                        input_tokens=usage_count(inp),
                        output_tokens=usage_count(out),
                        cached_tokens=usage_count(details.get("cached_tokens")),
                        reasoning_tokens=usage_count(out_details.get("reasoning_tokens")),
                        cache_write_tokens=usage_count(details.get("cache_write_tokens",
                                                                   usage.get("cache_creation_input_tokens"))),
                    )
                    if any(details.get(name) or out_details.get(name)
                           for name in ("audio_tokens", "image_tokens", "video_tokens")):
                        cost_supported = False
            pinned_rate = decode_quota_rate(meta.get("pinned_rate"))
            if pinned_rate is not None:
                try:
                    updates["cost_usd"] = float(quota_pricing.charge(pinned_rate, raw_response,
                                                                     saw_search=effective_search))
                    updates["price_version"] = meta.get("price_version")
                    if "web_search" in pinned_rate:
                        updates["cost_note"] = "按模型 Token 和实际计费搜索次数估算（USD），非上游账单"
                    elif pinned_rate.get("gemini_media") or pinned_rate.get("image_tool", {}).get("gemini_media"):
                        updates["cost_note"] = "Gemini 图文按模型文本 Token 费率估算（USD），非上游账单"
                    elif pinned_rate.get("vision_input"):
                        updates["cost_note"] = "按模型总输入（含图文）、缓存和输出 Token 估算（USD），非上游账单"
                    elif pinned_rate.get("background_discount"):
                        updates["cost_note"] = "按后台完成窗口折扣及官方 Token 价格估算（USD），非上游账单"
                    else:
                        updates["cost_note"] = ("按实际服务等级及官方 Token 价格估算（USD），非上游账单"
                                                if "fast" in pinned_rate
                                                else "按官方图像及适用的文本 Token 价格估算（USD），非上游账单")
                except quota_pricing.QuotaPriceError:
                    pass
            else:
                def backfill_estimate():
                    store = _usage_store()
                    snapshot = store.prices()
                    row_fields = {
                        "upstream_model": meta.get("upstream_model") or record.upstream_model,
                        "input_tokens": updates.get("input_tokens"),
                        "output_tokens": updates.get("output_tokens"),
                        "cached_tokens": updates.get("cached_tokens"),
                        "cache_write_tokens": updates.get("cache_write_tokens"),
                        "cost_usd": None,
                        "price_version": None,
                        "cost_note": None,
                    }
                    estimate_usage_cost(row_fields, snapshot, cost_supported)
                    updates["cost_usd"] = row_fields["cost_usd"]
                    updates["price_version"] = row_fields["price_version"]
                    updates["cost_note"] = row_fields["cost_note"]
                    store.update_background(record.usage_request_id, updates)
                await anyio.to_thread.run_sync(backfill_estimate)
                updates = {}
            if updates:
                await anyio.to_thread.run_sync(_usage_store().update_background, record.usage_request_id, updates)
        except Exception:
            logging.getLogger(__name__).warning("background_usage_update_failed")
    if record.route_scope and record.route_binding and status == "completed":
        rc = RouteCapture(CONTINUATIONS, record.route_scope, RouteBinding(**json.loads(record.route_binding)))
        rc.event(raw_response)
        with anyio.CancelScope(shield=True):
            await rc.commit()
    with anyio.CancelScope(shield=True):
        await CONTINUATIONS.amark_background_settled(record.key_id, record.response_id)


@app.get("/v1/responses/{response_id}")
async def retrieve_response(
    response_id: str,
    request: Request,
    stream: bool = False,
    starting_after: int | None = None,
    include_obfuscation: bool | None = None,
):
    if starting_after is not None:
        if not stream:
            raise HTTPException(422, "starting_after 仅在 stream=true 时可用")
        if starting_after < 0 or starting_after > 10**12:
            raise HTTPException(422, "starting_after 必须为非负整数")
    params = _extract_include_params(request)
    if include_obfuscation is not None:
        params.append(("include_obfuscation", "true" if include_obfuscation else "false"))
    if stream:
        params.append(("stream", "true"))
        if starting_after is not None:
            params.append(("starting_after", str(starting_after)))

    async def execute():
        record, provider, proxy, base_url, key = await _resolve_background_access(request, response_id)
        if stream:
            upstream = await proxy.open_retrieve_stream(
                base_url, provider["api_key"], response_id, record.public_model, params=params or None,
            )
            upstream._decoder.background_finalizer = (
                lambda raw, saw: _finalize_background_terminal(record, raw, saw)
            )
            upstream._decoder.codex_images = (
                "codex" in request.headers.get("originator", "").lower()
                or "codex" in request.headers.get("user-agent", "").lower()
                or request.headers.get("x-autollm-image-delivery") == "1"
            )
            return ManagedStreamingResponse(upstream)
        result = await proxy.retrieve_response(
            base_url, provider["api_key"], response_id, record.public_model,
            params=params or None,
            on_terminal=lambda raw: _finalize_background_terminal(record, raw, False),
        )
        q_headers = await _background_quota_headers(key["id"])
        return JSONResponse(status_code=result.status_code, content=result.body,
                            headers={**result.headers, **q_headers, "Cache-Control": "no-store"})

    return await _run_connected(execute(), request)


@app.post("/v1/responses/{response_id}/cancel")
async def cancel_response(response_id: str, request: Request):
    async def execute():
        record, provider, proxy, base_url, key = await _resolve_background_access(request, response_id)
        result = await proxy.cancel_response(
            base_url, provider["api_key"], response_id, record.public_model,
            on_terminal=lambda raw: _finalize_background_terminal(record, raw, False),
        )
        q_headers = await _background_quota_headers(key["id"])
        return JSONResponse(status_code=result.status_code, content=result.body,
                            headers={**result.headers, **q_headers, "Cache-Control": "no-store"})

    return await _run_connected(execute(), request)


@app.delete("/v1/responses/{response_id}")
async def delete_response(response_id: str, request: Request):
    async def execute():
        record, provider, proxy, base_url, _ = await _resolve_background_access(request, response_id)
        result = await proxy.delete_response(base_url, provider["api_key"], response_id)
        if result.body.get("deleted") is True:
            with anyio.CancelScope(shield=True):
                await CONTINUATIONS.amark_background_deleted(record.key_id, record.response_id)
        return JSONResponse(status_code=result.status_code, content=result.body,
                            headers={**result.headers, "Cache-Control": "no-store"})

    return await _run_connected(execute(), request)


@app.get("/v1/responses/{response_id}/input_items")
async def list_response_input_items(
    response_id: str,
    request: Request,
    after: str | None = None,
    before: str | None = None,
    limit: int | None = None,
    order: Literal["asc", "desc"] | None = None,
):
    params = _extract_include_params(request)
    if after is not None:
        if not _VALID_CURSOR.fullmatch(after):
            raise HTTPException(422, "after 参数格式无效")
        params.append(("after", after))
    if before is not None:
        if not _VALID_CURSOR.fullmatch(before):
            raise HTTPException(422, "before 参数格式无效")
        params.append(("before", before))
    if limit is not None:
        if not 1 <= limit <= 100:
            raise HTTPException(422, "limit 必须在 1 到 100 之间")
        params.append(("limit", str(limit)))
    if order is not None:
        params.append(("order", order))

    async def execute():
        _, provider, proxy, base_url, _ = await _resolve_background_access(request, response_id)
        result = await proxy.list_input_items(base_url, provider["api_key"], response_id, params=params or None)
        return JSONResponse(status_code=result.status_code, content=result.body,
                            headers={**result.headers, "Cache-Control": "no-store"})

    return await _run_connected(execute(), request)


def _request_origin(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}"


def _key_vault() -> KeyVault:
    config_path = CONFIG_STORE.path if CONFIG_STORE is not None else Path(
        os.environ.get("AUTO_LLM_CONFIG_DB") or Path(__file__).resolve().parent.parent / "var" / "config.sqlite3")
    return KeyVault(os.environ.get("AUTO_LLM_SECRETS_DB") or config_path.parent / "api-keys.sqlite3",
                    os.environ.get("AUTO_LLM_SECRETS_KEY_FILE") or config_path.parent / ".keys" / "api-keys.master")


def _access_store_path() -> Path:
    configured = os.environ.get("AUTO_LLM_ACCESS_FILE")
    if configured:
        return Path(configured)
    if CONFIG_STORE is not None:
        return CONFIG_STORE.path.parent / "connections-access.json"
    config_path = os.environ.get("AUTO_LLM_CONFIG_DB")
    directory = Path(config_path).parent if config_path else Path(__file__).resolve().parent.parent / "var"
    return directory / "connections-access.json"


def _access_store() -> AccessStore:
    # Test clients without ASGI lifespan still resolve beside their own config DB.
    # Do not cache that fallback across unrelated application/test lifetimes.
    return ACCESS_STORE if ACCESS_STORE is not None else AccessStore(_access_store_path(), vault=_key_vault())


@lru_cache(maxsize=32)
def _cached_model_catalog(path: str) -> ModelCatalog:
    return ModelCatalog(path)


def _model_catalog() -> ModelCatalog:
    path = os.environ.get("AUTO_LLM_MODEL_CATALOG_FILE") or _access_store_path().parent / "model-catalog.json"
    return _cached_model_catalog(str(path))


def _access_failure(error: AccessStoreError) -> HTTPException:
    status = {"invalid_configuration": 422, "conflict": 409, "key_required": 422,
              "not_found": 404, "invalid_key": 401, "in_use": 409, "key_unavailable": 409}.get(error.code, 503)
    return HTTPException(status, {"code": error.code, "message": error.message},
                         headers={"WWW-Authenticate": "Bearer"} if status == 401 else None)


def _virtual_context(request: Request) -> tuple:
    supplied = SECURITY.proxy_context(request)
    with _access_config_lock:
        try:
            store = _access_store()
            snapshot = store.snapshot()
            key = store.authenticate(supplied.api_key, snapshot)
        except AccessStoreError as error:
            raise _access_failure(error) from None
        config, revision = _config_snapshot()
        validate_references(config, snapshot)
        return config, revision, snapshot, key


def _managed_task(payload: ResponsesRequest, rubric: Rubric) -> str | None:
    """Build bounded, text-only classifier context without changing the business input."""
    if isinstance(payload.input, str):
        text = payload.input
        history = []
    else:
        last_user = next((index for index in range(len(payload.input) - 1, -1, -1)
                          if payload.input[index].get("role") == "user"), -1)
        if any(item.get("role") in ("assistant", "tool")
               or item.get("type") not in (None, "message", "configuration_update")
               for item in payload.input[last_user + 1:]):
            raise HTTPException(409, "自动优选未找到可关联的工具结果；请提供完整上下文或重新开始任务")
        text = extract_latest_user_text(payload.input)
        history = []
        for item in payload.input[:last_user]:
            role = item.get("role")
            if role not in ("user", "assistant") or item.get("type") not in (None, "message"):
                continue
            content = item.get("content", "")
            if isinstance(content, str):
                prior_text = content
            elif isinstance(content, list):
                text_types = ("input_text", "text", "output_text") if role == "assistant" else ("input_text", "text")
                prior_text = " ".join(
                    part["text"] for part in content
                    if isinstance(part, dict) and part.get("type") in text_types
                    and isinstance(part.get("text"), str))
            else:
                continue
            if prior_text.strip():
                history.append({"role": role, "content": prior_text})
    if not text.strip():
        raise HTTPException(422, "自动路由需要非空的用户任务文本")
    if not history and text.strip().rstrip("。！! ").casefold() in {
        "继续", "继续吧", "按方案实施", "执行吧", "continue",
    }:
        raise HTTPException(409, {
            "code": "missing_context",
            "message": "这条续聊指令缺少此前的任务上下文；请让客户端发送相关对话历史，或补充完整任务。",
        })

    return fit_context(text, history, jev_adapter.route_question(rubric), CLASSIFIER_CONTEXT_TOKENS)


async def _new_automatic_route(payload, request, config, revision, policy, allowed, observation):
    task = await anyio.to_thread.run_sync(_managed_task, payload, config.rubric)
    if task is None:
        # Only configured mappings are eligible; never submit "sol" as a raw upstream name.
        candidates = allowed.intersection(policy.allowed_models)
        target = next((m for m in config.models if m.id in candidates and public_model_id(m).casefold() == "sol"), None)
        if target is None:
            target = next((m for m in config.models if m.id in candidates and m.id == policy.final_default), None)
        if target is None:
            raise HTTPException(403, "长上下文的 Sol 和策略默认模型均不在本次允许范围内")
        route = {"selected_model": target.id, "upstream_model": target.upstream, "source": "long_context",
                 "external_classifier_called": False, "classification_simulated": False}
        if observation is not None:
            observation.route(route)
        return route

    routing_config = config
    if not any(model.id == "auto" and model.enabled for model in config.models):
        routing_config = config.model_copy(deep=True)
        routing_config.models = [model for model in routing_config.models if model.id != "auto"]
        routing_config.models.insert(0, DemoModel(id="auto", description="自动优选"))
    return await choose_route(_RouteRequest(input=task, model="auto", policy=policy.id, allowed_models=sorted(allowed)),
                              _request_origin(request), config_snapshot=routing_config, config_revision=revision,
                              observation=observation, classifier_snapshot=_classifier_snapshot())


def _requested_effort(extra):
    reasoning = extra.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, dict):
        raise HTTPException(422, "reasoning 必须为对象")
    return (reasoning or {}).get("effort")


def _select_effort(effort, family, usable, visible=None):
    if not usable:
        raise HTTPException(403, "当前服务商未授权此模型的任何思考等级")
    if effort is None:
        return effort_default(visible or usable)
    if not isinstance(effort, str) or effort not in family:
        raise UnsupportedEffort(list(usable))
    if effort not in usable:
        raise HTTPException(403, "当前服务商未授权此思考等级")
    return effort


def _bound_effort(family, binding, effort):
    original = next((level for level, model in family.items()
                     if model.id == binding.mapping_id and mapping_upstream(model, level) == binding.upstream), None)
    if original is None:
        raise HTTPException(409, "工具续轮原模型或思考等级已变化，请重新开始任务")
    if effort is not None and effort != original:
        raise HTTPException(409, "工具续轮不能更换思考等级")
    return original


def _requested_family(config, snapshot, requested_model):
    families = effort_families(config)
    if requested_model in families:
        return families[requested_model], False
    # Retain the historical ID and connection-specific aliases for explicit imports.
    for model in config.models:
        if model.upstream_efforts and (model.id == requested_model or any(
                model_id(model, provider) == requested_model and model.provider_type == provider["type"]
                for provider in snapshot["providers"])):
            return families[public_model_id(model)], True
    return None, False


async def _resolve_effort_request(payload, request, config, snapshot, key, family, targets, use_alias):
    """Translate a published base + effort to its configured mapping; pin tool calls."""
    effort = _requested_effort(payload.model_extra or {})
    # Directory checkboxes control discovery, not direct-request authorization.
    usable = {level: target for level, model in family.items()
              if (target := resolve_direct_target(config, snapshot, key,
                                                  payload.model if use_alias else model.id, effort=level)) is not None}
    if not usable:
        raise HTTPException(403, "当前服务商未授权此模型的任何思考等级")
    scope = digest(["effort-group", payload.model, key["id"], key["key_digest"], request.headers.get("session_id", "")])
    task, outputs = turn_context(payload.input)
    binding = await CONTINUATIONS.aresolve(scope, task, outputs) if outputs else None
    if binding:
        original = _bound_effort(family, binding, effort)
        requested_target = resolve_direct_target(config, snapshot, key,
                                                 f"{binding.provider_id}--{binding.mapping_id}", effort=original)
        if (requested_target is None or requested_target.provider["id"] != binding.provider_id or
                requested_target.mapping_id != binding.mapping_id):
            raise HTTPException(403, "工具续轮原服务商不在当前授权范围内")
        if (requested_target.upstream_model != binding.upstream or
                connection_digest(requested_target.provider) != binding.connection):
            raise HTTPException(409, "工具续轮原连接已变化，请重新开始任务")
    else:
        visible = effort_groups({payload.model: family}, targets).get(payload.model, {})
        requested_target = usable[_select_effort(effort, family, usable,
                                                 {level: usable[level] for level in visible if level in usable})]
        binding = RouteBinding(task, scope, requested_target.provider["id"], requested_target.mapping_id,
                               requested_target.upstream_model, connection_digest(requested_target.provider))
    return requested_target, RouteCapture(CONTINUATIONS, scope, binding)


async def _managed_response(payload: ResponsesRequest, request: Request, context: tuple,
                            observation: RouteObservation | None = None) -> Response:
    config, revision, snapshot, key = context
    capture = getattr(request.state, "usage_capture", None)
    quota = await anyio.to_thread.run_sync(RequestQuota.check, _usage_store, _quota_store, key["id"],
                                          capture.fields["id"] if capture is not None else None)
    if observation is not None:
        observation.bind(config, revision)
        observation.fields.update(virtual_key_id=key["id"], access_revision=snapshot["revision"])
    extra = payload.model_extra or {}
    if extra.get("previous_response_id") is not None or extra.get("conversation") is not None:
        raise HTTPException(501, "当前仅支持无状态 Responses；响应状态归属与续接尚未支持")
    if payload.stream and request.headers.get("last-event-id"):
        raise HTTPException(501, "尚未支持按 Last-Event-ID 重连或重放流事件")
    if "background" in extra and type(extra["background"]) is not bool:
        raise HTTPException(422, "background 必须为布尔值")
    background = bool(extra.get("background"))
    _validate_background_options(extra, background=background, stream=payload.stream)
    if set(extra) & {"decision_mode", "skip_rules", "previous_task", "jev_failed", "fallback_failed", "fallback_invalid"}:
        raise HTTPException(422, "业务接口不接受演示分类参数")

    automatic = payload.model == AUTOMATIC_MODEL
    if payload.policy is not None and (not key["auto_enabled"] or payload.policy != key["policy_id"]):
        raise HTTPException(403, "虚拟 Key 未授权此路由策略")
    targets = permitted_targets(config, snapshot, key, directory=not automatic)
    models = {target.model.id: target.model for target in targets.values()}
    policy = None
    if automatic:
        if not key["auto_enabled"]:
            raise HTTPException(403, "虚拟 Key 未启用自动优选")
        policy = resolve_policy(config, key["policy_id"])
        if not set(policy.allowed_models) <= models.keys():
            raise HTTPException(403, "策略候选中存在不可用或未授权模型，请检查服务商与白名单")
    family, use_alias = _requested_family(config, snapshot, payload.model) if not automatic else (None, False)
    encoded_effort = bool(family)
    route_capture = None
    if family:
        requested_target, route_capture = await _resolve_effort_request(payload, request, config, snapshot, key,
                                                                       family, targets, use_alias)
    else:
        requested_target = None if automatic else resolve_direct_target(config, snapshot, key, payload.model)
    if not automatic and requested_target is None:
        raise HTTPException(403, "服务商白名单不允许此模型，或虚拟 Key 未授权对应服务商")
    if observation is not None:
        if automatic or requested_target.mapping_id is not None:
            observation.fields["requested_model"] = payload.model
        if policy is not None:
            observation.fields["policy"] = policy.id
    if payload.allowed_models is not None:
        if not automatic and payload.model not in payload.allowed_models:
            raise HTTPException(403, "请求模型不在本次允许范围内")
        targets = {identity: target for identity, target in targets.items()
                   if target.model.id in payload.allowed_models or public_model_id(target.model) in payload.allowed_models
                   or identity in payload.allowed_models}
    allowed = {target.model.id for target in targets.values()}
    if automatic and not allowed:
        raise HTTPException(403, "请求模型不在本次允许范围内")
    if automatic:
        task_digest, outputs = turn_context(payload.input)
        scope = digest([key["id"], key["key_digest"], request.headers.get("session_id", "")])
        binding = await CONTINUATIONS.aresolve(scope, task_digest, outputs) if outputs else None
        if binding is not None:
            identity = f"{binding.provider_id}--{binding.mapping_id}"
            resolved = targets.get(identity)
            if resolved is None:
                raise HTTPException(403, "工具续轮原模型或服务商已不在当前授权范围内")
            if (binding.policy != digest(policy.model_dump())
                    or binding.connection != connection_digest(resolved.provider)):
                raise HTTPException(409, "工具续轮策略、模型或连接已变化；请重新开始任务")
            if resolved.model.upstream_efforts:
                family = dict.fromkeys(resolved.model.upstream_efforts, resolved.model)
                original = _bound_effort(family, binding, _requested_effort(extra))
                if not mapping_target(resolved.model, resolved.provider, original):
                    raise HTTPException(403, "工具续轮原服务商不再授权此思考等级")
                encoded_effort = True
            elif binding.upstream != resolved.model.upstream:
                raise HTTPException(409, "工具续轮原模型已变化；请重新开始任务")
            route = {"selected_model": resolved.model.id, "upstream_model": binding.upstream,
                     "source": "continuation", "classification_simulated": False, "external_classifier_called": False}
            if observation is not None:
                observation.route(route)
        else:
            _model_catalog().validate_effort(extra, [mapping_upstream(target.model, level) for target in targets.values()
                                                    for level in target.model.upstream_efforts or (None,)])
            route = await _new_automatic_route(payload, request, config, revision, policy, allowed, observation)
            resolved = next(target for target in targets.values() if target.model.id == route["selected_model"])
            if resolved.model.upstream_efforts:
                name = public_model_id(resolved.model)
                family = dict.fromkeys(resolved.model.upstream_efforts, resolved.model)
                usable = effort_groups({name: family}, targets).get(name, {})
                destination = usable[_select_effort(_requested_effort(extra), family, usable)]
                resolved = targets[model_id(resolved.model, destination.provider)]
                route["upstream_model"] = destination.upstream_model
                if observation is not None:
                    observation.route(route)
                encoded_effort = True
            binding = RouteBinding(task_digest, digest(policy.model_dump()), resolved.provider["id"],
                                   resolved.model.id, route["upstream_model"], connection_digest(resolved.provider))
        route_capture = RouteCapture(CONTINUATIONS, scope, binding)
    else:
        provider = requested_target.provider
        route = {"selected_model": requested_target.mapping_id, "upstream_model": requested_target.upstream_model,
                 "source": "direct",
                 "classification_simulated": False, "external_classifier_called": False}
        if observation is not None:
            observation.route(route if requested_target.mapping_id is not None else {
                "source": "direct", "classification_simulated": False, "external_classifier_called": False,
            })
    if automatic:
        target, provider = resolved.model, resolved.provider
    else:
        target, provider = None, requested_target.provider
    proxy = PROXY.for_provider(provider["base_url"], prohibited_origins=(_request_origin(request),))
    base_url = proxy.base_url("provider")
    api_key = provider["api_key"]
    if observation is not None:
        observation.fields.update(provider_id=provider["id"],
                                  mapping_id=target.id if target is not None else requested_target.mapping_id)
    body = payload.model_dump(exclude_unset=True, exclude={"policy", "allowed_models"})
    body["model"] = route["upstream_model"]
    if body["model"] == "gemini-4" or body["model"].startswith("gemini-4-"):
        # Some Gemini 4 gateways impose a lower default when the client omits it.
        body.setdefault("max_output_tokens", 32768)
    if encoded_effort and isinstance(body.get("reasoning"), dict) and "effort" in body["reasoning"]:
        # This gateway encodes effort in the model ID. Preserve all other reasoning fields.
        body["reasoning"].pop("effort")
        if not body["reasoning"]:
            del body["reasoning"]
    _model_catalog().validate_effort(body, [body["model"]])
    tools = body.get("tools")
    if isinstance(tools, list):
        default_image_model = os.environ.get("AUTO_LLM_DEFAULT_IMAGE_MODEL", "").strip()
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") == "image_generation" and "model" not in tool:
                if default_image_model:
                    tool["model"] = default_image_model
                elif quota is not None and not is_gemini_model(body["model"]):
                    raise HTTPException(422, {"code": "quota_price_unavailable",
                                              "message": "未配置默认生图模型；请配置 AUTO_LLM_DEFAULT_IMAGE_MODEL 或显式指定图像工具模型"})
    if capture is not None:
        capture.fields.update(upstream_model=clean(body["model"]), provider_name=clean(provider["name"], 120))
        try:
            capture.outbound(body)
        except Exception:
            # A statistics failure may not block the business request or bypass the quota ledger.
            capture.cost_supported = False
    def _background_template() -> BackgroundResponseRecord:
        usage_meta = None
        if capture is not None:
            usage_meta = json.dumps({
                "cost_supported": capture.cost_supported,
                "pinned_rate": encode_quota_rate(capture.pinned_rate),
                "price_version": capture.fields.get("price_version"),
                "upstream_model": clean(body["model"]),
                "request_type": capture.fields.get("request_type"),
            }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return BackgroundResponseRecord(
            key_id=key["id"],
            response_id="",
            key_digest=key["key_digest"],
            provider_id=provider["id"],
            connection_hash=connection_digest(provider),
            public_model=payload.model,
            upstream_model=body["model"],
            mapping_id=target.id if target is not None else requested_target.mapping_id,
            provider_name=clean(provider["name"], 120),
            route_scope=route_capture.scope if route_capture is not None else None,
            route_binding=json.dumps(asdict(route_capture.binding), sort_keys=True, separators=(",", ":"))
            if route_capture is not None else None,
            quota_request_id=quota.request_id if quota is not None else None,
            quota_rate=encode_quota_rate(quota.rate) if quota is not None else None,
            usage_request_id=capture.fields["id"] if capture is not None else None,
            usage_meta=usage_meta,
        )

    upstream = None
    handed_off = False
    try:
        if payload.stream:
            upstream = await proxy.open_stream(base_url, api_key, body, payload.model, quota=quota)
            if capture is not None and quota is not None:
                capture.pin_gemini_quota_rate(quota.rate)
            upstream._decoder.usage_capture = capture
            upstream._decoder.route_capture = route_capture
            if background:
                upstream._decoder.background_capture = BackgroundCapture(CONTINUATIONS, _background_template())
            upstream._decoder.codex_images = (
                "codex" in request.headers.get("originator", "").lower()
                or "codex" in request.headers.get("user-agent", "").lower()
                or request.headers.get("x-autollm-image-delivery") == "1"
            )
            response = ManagedStreamingResponse(upstream, observation)
            if quota is not None:
                response.headers.update(quota.headers)
            handed_off = True
            return response
        result = await proxy.create_response(base_url, api_key, body, payload.model, quota=quota,
                                             allow_background=background)
        if capture is not None and quota is not None:
            capture.pin_gemini_quota_rate(quota.rate)
        if background:
            is_terminal = result.body["status"] in ("completed", "incomplete", "failed", "cancelled")
            with anyio.CancelScope(shield=True):
                await CONTINUATIONS.asave_background(replace(
                    _background_template(),
                    response_id=result.body["id"],
                    settled=is_terminal,
                ))
    except ProxyError as error:
        if quota is not None and error.code in UPSTREAM_FAILURES:
            quota.waive()
        raise
    finally:
        if not handed_off:
            try:
                if upstream is not None:
                    await upstream.aclose()
            finally:
                if quota is not None:
                    await quota.finish()
    is_terminal = result.body["status"] in ("completed", "incomplete", "failed", "cancelled")
    if capture is not None:
        if quota is not None:
            capture.pin_gemini_quota_rate(quota.rate)
        capture.event(result.body)
    if route_capture is not None and is_terminal:
        route_capture.event(result.body)
        await route_capture.commit()
    if observation is not None:
        observation.outcome = result.body["status"]
        observation.error_code = "upstream_error" if result.body.get("error") is not None else None
    return JSONResponse(status_code=result.status_code, content=result.body,
                        headers={**result.headers, **(await quota.settled_headers() if quota is not None else {}), "Cache-Control": "no-store"})


async def _route_for_request(payload: PreviewRequest, request: Request) -> dict[str, Any]:
    return await _run_connected(choose_route(payload, _request_origin(request)), request)


async def _run_connected(operation, request: Request):
    """Cancel the whole operation on disconnect, including upstream I/O."""

    async def disconnected() -> None:
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return

    decision = asyncio.create_task(operation)
    disconnect = asyncio.create_task(disconnected())
    try:
        try:
            completed, _ = await asyncio.wait({decision, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in completed:
                disconnect.result()
                raise HTTPException(499, "客户端已断开，请求已取消")
            result = decision.result()
        finally:
            with anyio.CancelScope(shield=True):
                for task in (decision, disconnect):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(decision, disconnect, return_exceptions=True)
    except BaseException:
        # Opening upstream may have completed in the same turn as disconnect or
        # cancellation. A response that was never handed to ASGI still owns I/O.
        if decision.done() and not decision.cancelled() and decision.exception() is None:
            opened = decision.result()
            if isinstance(opened, ManagedStreamingResponse):
                await opened.aclose()
        raise
    return result


def extract_latest_user_text(items: list[dict[str, Any]]) -> str:
    for item in reversed(items):
        if item.get("role") != "user":
            continue
        content = item.get("content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(part["text"] for part in content if isinstance(part, dict)
                            and part.get("type") in ("input_text", "text") and isinstance(part.get("text"), str))
    raise HTTPException(422, "Demo 仅支持字符串或含 user 文本消息的 input")


# Build first, then start the app. One origin serves both UI and API.
import sys
from backend.image_api import build_router as build_image_router
app.include_router(build_image_router(sys.modules[__name__]))
from backend.access_api import build_router as build_access_router
app.include_router(build_access_router(sys.modules[__name__]))


@lru_cache(maxsize=16)
def _cached_usage_store(path: str) -> UsageStore:
    return UsageStore(path, retention_days=integer_setting("AUTO_LLM_USAGE_RETENTION_DAYS", 0, minimum=0))


def _usage_store() -> UsageStore:
    return _cached_usage_store(str(os.environ.get("AUTO_LLM_USAGE_DB") or _access_store_path().parent / "usage.sqlite3"))


@lru_cache(maxsize=16)
def _cached_quota_store(path: Path) -> QuotaStore:
    return QuotaStore(path)


def _quota_store() -> QuotaStore:
    return _cached_quota_store(_usage_store().path)


def _usage_identity(scope):
    if SECURITY.settings.mode != "managed":
        return None
    try:
        request = Request(scope)
        supplied = SECURITY.proxy_context(request)
        return _access_store().authenticate(supplied.api_key)
    except (AccessStoreError, HTTPException):
        return None


from backend.quota_api import build_router as build_quota_router
app.include_router(build_quota_router(sys.modules[__name__]))

from backend.usage_api import build_usage_router
app.include_router(build_usage_router(sys.modules[__name__]))

from backend.integration_api import build_router as build_integration_router
app.include_router(build_integration_router(sys.modules[__name__]))

from backend.model_catalog_api import build_model_catalog_router
app.include_router(build_model_catalog_router(sys.modules[__name__]))
app.add_middleware(UsageMiddleware, identity=_usage_identity, store=lambda: _usage_store())
from backend.update_api import build_update_router
app.include_router(build_update_router(sys.modules[__name__]))
app.add_middleware(UpdateGateMiddleware, gate=UPDATE_GATE)

web_dist = Path(__file__).resolve().parent.parent / "web" / "dist"
if web_dist.is_dir():
    app.mount("/", StaticFiles(directory=web_dist, html=True), name="demo-web")
