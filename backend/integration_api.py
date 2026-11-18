"""Managed integration API: separate bearer credential, no virtual Key disclosure."""
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field, SecretStr, StrictBool, model_validator

from backend.config_store import ConfigStoreError
from backend.quota_api import Input, errors
from backend.quota_pricing import enabled


TOKEN_PREFIX = "allm-integration-"
TOKEN_FORMAT = re.compile(TOKEN_PREFIX + r"[A-Za-z0-9_-]{43}")
UNIX_SECONDS = Annotated[float, Field(ge=0, le=253402300799, allow_inf_nan=False)]
bearer = HTTPBearer(scheme_name="IntegrationToken", auto_error=False)


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError:
                # Default validation errors can include the entire input (including api_key).
                raise HTTPException(422, "请求参数无效，请检查接口文档",
                                    headers={"Cache-Control": "no-store"}) from None
            except HTTPException as error:
                error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
                raise
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


class Selector(Input):
    key_id: str | None = Field(default=None, min_length=1, max_length=60)
    key_name: str | None = Field(default=None, min_length=1, max_length=120)
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def require_one(self):
        if sum(value is not None for value in (self.key_id, self.key_name, self.api_key)) != 1:
            raise ValueError("必须且只能指定一个虚拟 Key 查询条件")
        return self


class Usage(Selector):
    start: UNIX_SECONDS | None = None
    end: UNIX_SECONDS | None = None


class ResetConfirmation(Input):
    confirm: StrictBool
    reason: str = Field(min_length=1, max_length=300)


class Reset(Selector, ResetConfirmation):
    period: Literal["5h", "7d", "all"]


class ResetAll(ResetConfirmation):
    plan_id: str | None = Field(min_length=1, max_length=60)


def _identity(row):
    return {field: row[field] for field in ("id", "name", "enabled", "created_at")}


def _status(row):
    return {"configured": row is not None, "updated_at": row[1] if row else None}


@contextmanager
def token_errors():
    try:
        yield
    except (ConfigStoreError, sqlite3.Error, OSError):
        raise HTTPException(503, "集成 Token 存储暂不可用") from None


def build_router(main):
    router = APIRouter(route_class=PrivateRoute)
    settings_path = "/api/settings/integration-token"
    admin = [Depends(main.require_managed_admin)]

    @router.get(settings_path, dependencies=admin)
    def token_status():
        with token_errors():
            return _status(main._store().integration_token())

    @router.post(settings_path, dependencies=admin)
    def rotate_token():
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        row = (hashlib.sha256(token.encode("ascii")).digest(), datetime.now(timezone.utc).isoformat())
        with token_errors():
            main._store().set_integration_token(row)
        return {**_status(row), "token": token}

    @router.delete(settings_path, dependencies=admin)
    def revoke_token():
        with token_errors():
            main._store().set_integration_token(None)
        return _status(None)

    def require_token(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        if main.SECURITY.settings.mode != "managed" or not main.SECURITY.configured:
            raise HTTPException(404, "集成 API 不可用")
        denied = HTTPException(401, "需要有效的专用 API Token", headers={"WWW-Authenticate": "Bearer"})
        if credentials is None or len(request.headers.getlist("authorization")) != 1:
            raise denied
        token = credentials.credentials
        if not TOKEN_FORMAT.fullmatch(token):
            raise denied
        with token_errors():
            row = main._store().integration_token()
        if row is None or not hmac.compare_digest(row[0], hashlib.sha256(token.encode("ascii")).digest()):
            raise denied

    def select(payload: Selector):
        store = main._access_store()
        snapshot = store.snapshot()
        if payload.api_key is not None:
            key = store.find_key(payload.api_key.get_secret_value(), snapshot)
            if key is not None:
                return key
        else:
            field = "id" if payload.key_id is not None else "name"
            value = payload.key_id if field == "id" else payload.key_name
            matches = [key for key in snapshot["virtual_keys"] if key[field] == value]
            if len(matches) > 1:
                raise HTTPException(409, "虚拟 Key 名称重复，请改用 key_id 或 api_key")
            if matches:
                return matches[0]
        raise HTTPException(404, "虚拟 Key 不存在")

    prefix = "/api/integration"
    external = [Depends(require_token)]

    @router.get(prefix + "/virtual-keys", dependencies=external)
    def virtual_keys():
        with errors():
            return {"virtual_keys": [_identity(key) for key in main._access_store().snapshot()["virtual_keys"]]}

    @router.post(prefix + "/usage", dependencies=external)
    def usage(payload: Usage):
        end = time.time() if payload.end is None else payload.end
        start = max(0, end - 86400) if payload.start is None else payload.start
        if start > end:
            raise HTTPException(422, "开始时间不能晚于结束时间")
        with errors():
            key = select(payload)
            store = main._usage_store()
            return {"virtual_key": _identity(key), "start": start, "end": end,
                    "stats": store.key_stats(key["id"], start=start, end=end),
                    "retention_days": store.retention_days}

    @router.post(prefix + "/quota", dependencies=external)
    def quota(payload: Selector):
        with errors():
            key = select(payload)
            status = main._quota_store().status(key["id"], include_plan=True)
            enforcing = enabled(main._usage_store().path)
            for window in status["windows"].values():
                limit, used = Decimal(window["limit_usd"]), Decimal(window["used_usd"])
                window["remaining_usd"] = str(max(Decimal(0), limit - used))
            return {"virtual_key": _identity(key), "enabled": enforcing, "currency": "USD", **status}

    @router.post(prefix + "/quota/reset", dependencies=external)
    def reset(payload: Reset):
        if not payload.confirm:
            raise HTTPException(422, "必须确认重置额度")
        with errors(), main._access_config_lock:
            key = select(payload)
            store = main._quota_store()
            if payload.period == "all":
                store.reset_keys([key["id"]], payload.reason, "integration-api")
            else:
                store.reset(key["id"], payload.period, payload.reason, "integration-api")
            return {"key_id": key["id"], "period": payload.period, "count": 1}

    @router.post(prefix + "/quota/reset-all", dependencies=external)
    def reset_all(payload: ResetAll):
        if not payload.confirm:
            raise HTTPException(422, "必须确认批量重置额度")
        with errors(), main._access_config_lock:
            rows = main._access_store().snapshot()["virtual_keys"]
            return main._quota_store().reset_keys([key["id"] for key in rows], payload.reason, "integration-api",
                                                  plan_id=payload.plan_id)

    return router
