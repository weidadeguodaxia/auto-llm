"""Managed integration API. Reading existing Key values requires a separate grant."""
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field, SecretStr, StrictBool, model_validator

from backend.access_api import access_validator
from backend.access_runtime import permitted_models
from backend.access_store import AccessStoreError
from backend.config_store import ConfigStoreError, IntegrationToken
from backend.quota import DEFAULT_PLAN_ID
from backend.quota_api import Input, Selection, errors
from backend.quota_pricing import enabled


TOKEN_PREFIX = "allm-integration-"
TOKEN_FORMAT = re.compile(TOKEN_PREFIX + r"(?P<provision>provision-)?(?P<reveal>reveal-)?[A-Za-z0-9_-]{43}")
KeyId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_-]{0,59}$")]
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


class TokenOptions(Input):
    provision_keys: StrictBool = False
    reveal_keys: StrictBool = False


class KeyFields(Input):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    provider_ids: list[str] | None = Field(default=None, min_length=1)
    model_ids: list[str] | None = None
    model_bindings: dict[str, list[str]] | None = None
    auto_enabled: StrictBool | None = None
    policy_id: str | None = None
    enabled: StrictBool | None = None


class CreateKey(KeyFields):
    name: str = Field(min_length=1, max_length=120)
    provider_ids: list[str] = Field(min_length=1)


def _identity(row):
    return {field: row[field] for field in ("id", "name", "enabled", "created_at")}


def _status(row: IntegrationToken | None):
    if row is None:
        return {"configured": False, "updated_at": None}
    return {"configured": True, "updated_at": row.updated_at,
            "provision_keys": None if row.provision_keys is None else bool(row.provision_keys),
            "reveal_keys": None if row.reveal_keys is None else bool(row.reveal_keys)}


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
    def rotate_token(payload: TokenOptions | None = None):
        payload = payload or TokenOptions()
        prefix = TOKEN_PREFIX
        if payload.provision_keys:
            prefix += "provision-"
        if payload.reveal_keys:
            prefix += "reveal-"
        token = prefix + secrets.token_urlsafe(32)
        row = IntegrationToken(hashlib.sha256(token.encode("ascii")).digest(), datetime.now(timezone.utc).isoformat(),
                               payload.provision_keys, payload.reveal_keys)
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
        match = TOKEN_FORMAT.fullmatch(token)
        if not match:
            raise denied
        with token_errors():
            store = main._store()
            row = store.integration_token()
        if row is None or not hmac.compare_digest(row.digest, hashlib.sha256(token.encode("ascii")).digest()):
            raise denied
        # The digest covers both grants. The fixed-length suffix prevents any
        # random bytes in an existing token from being interpreted as a grant.
        grants = TokenOptions(provision_keys=match["provision"] is not None,
                              reveal_keys=match["reveal"] is not None)
        if row.provision_keys is None and row.reveal_keys is None:
            # Only UI metadata. A failed write can retry on the next authenticated request.
            with suppress(ConfigStoreError, sqlite3.Error, OSError):
                store.backfill_integration_grants(row.digest, grants.provision_keys, grants.reveal_keys)
        return grants

    def require_provision(grants: TokenOptions = Depends(require_token)):
        if not grants.provision_keys:
            raise HTTPException(403, "此集成 Token 未获授权创建或更新虚拟凭证")

    def require_reveal(grants: TokenOptions = Depends(require_token)):
        if not grants.reveal_keys:
            raise HTTPException(403, "此集成 Token 未获授权读取虚拟 API Key 明文")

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
    provisioning = [Depends(require_provision)]

    @router.get(prefix + "/virtual-keys", dependencies=external)
    def virtual_keys():
        with errors():
            return {"virtual_keys": [_identity(key) for key in main._access_store().snapshot()["virtual_keys"]]}

    @router.post(prefix + "/virtual-keys/{key_id}/reveal", dependencies=[Depends(require_reveal)])
    def reveal_key(key_id: KeyId):
        with main._access_config_lock:
            try:
                return {"api_key": main._access_store().reveal_key(key_id)}
            except AccessStoreError as error:
                raise main._access_failure(error) from None

    @router.get(prefix + "/plans", dependencies=external)
    def plans():
        with errors():
            return {"currency": "USD", "default_plan_id": DEFAULT_PLAN_ID, "plans": main._quota_store().plans()}

    @router.get(prefix + "/virtual-key-options", dependencies=provisioning)
    def virtual_key_options(provider_ids: Annotated[list[str] | None, Query()] = None):
        selected = provider_ids or []
        with errors(), main._access_config_lock:
            snapshot = main._access_store().snapshot()
            available = {p["id"]: {"id": p["id"], "name": p["name"]} for p in snapshot["providers"]
                         if p["enabled"] and p["api_key"]}
            if len(selected) != len(set(selected)) or not set(selected) <= available.keys():
                raise HTTPException(422, "请选择有效且不重复的可用服务商 ID")
            policies = []
            if selected:
                config, _ = main._config_snapshot()
                for policy in config.policies:
                    key = {"auto_enabled": True, "provider_ids": selected, "policy_id": policy.id}
                    if set(policy.allowed_models) <= permitted_models(config, snapshot, key).keys():
                        policies.append({"id": policy.id, "name": policy.name})
            return {"providers": list(available.values()), "policies": policies}

    def save_key(payload, key_id=None):
        values = payload.model_dump(exclude_unset=True)
        if not values or any(value is None and field != "policy_id" for field, value in values.items()):
            raise HTTPException(422, "请提供有效的凭证修改字段")
        with main._access_config_lock:
            try:
                store = main._access_store()
                config, _ = main._config_snapshot()
                if key_id is None:
                    key, raw = store.create_key(values, store.revision, access_validator(config, "create_key", None))
                    return {"virtual_key": _identity(key), "api_key": raw}
                key = store.update_key(key_id, values, store.revision, access_validator(config, "update_key", key_id))
                return {"virtual_key": _identity(key)}
            except AccessStoreError as error:
                raise main._access_failure(error) from None

    @router.post(prefix + "/virtual-keys", dependencies=provisioning, status_code=201)
    def create_key(payload: CreateKey):
        return save_key(payload)

    @router.patch(prefix + "/virtual-keys/{key_id}", dependencies=provisioning)
    def update_key(key_id: KeyId, payload: Selection | KeyFields):
        # Access metadata and quota live in separate stores. Accept one atomic
        # mutation at a time, never a partially successful mixed patch.
        if isinstance(payload, Selection):
            with errors(), main._access_config_lock:
                key = select(Selector(key_id=key_id))
                main._quota_store().assign(key["id"], payload.plan_id, actor="integration-api")
                return {"virtual_key": _identity(key), "plan_id": payload.plan_id,
                        "effective_plan_id": payload.plan_id or DEFAULT_PLAN_ID}
        return save_key(payload, key_id)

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
