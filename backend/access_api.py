"""Managed-only provider and virtual-key administration; no implicit live tests."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from backend.access_runtime import permitted_models, provider_allows, validate_references
from backend.access_store import AccessStoreError
from backend.effort_variants import group_upstream_models


def access_validator(config, method, identity):
    def validate(proposed):
        validate_references(config, proposed)
        if method not in {"create_key", "update_key"}:
            return
        key = (next(item for item in proposed["virtual_keys"] if item["id"] == identity)
               if identity is not None else proposed["virtual_keys"][-1])
        if not key["enabled"]:
            return
        models = {m.id: m for m in config.models}
        providers = {p["id"]: p for p in proposed["providers"]}
        for mid, ids in key.get("model_bindings", {}).items():
            if not models[mid].enabled or any(not providers[pid]["enabled"] or not providers[pid].get("api_key")
                    or not provider_allows(models[mid], providers[pid]) for pid in ids):
                raise HTTPException(422, "勾选的模型与服务商组合不可用，请检查状态和白名单")
        ids = (next(policy.allowed_models for policy in config.policies if policy.id == key["policy_id"])
               if key["auto_enabled"] else [])
        if key["auto_enabled"] and not set(ids) <= permitted_models(config, proposed, key).keys():
            raise HTTPException(422, "请先启用所选模型的服务商并配置 API Key，再启用虚拟 Key")
        if not key["auto_enabled"] and not any(
                item["enabled"] and item.get("api_key")
                for item in proposed["providers"] if item["id"] in key["provider_ids"]):
            raise HTTPException(422, "请先启用至少一个所选服务商并配置 API Key，再启用虚拟 Key")
    return validate


def build_router(application) -> APIRouter:
    router = APIRouter(dependencies=[Depends(application.require_managed_admin)])

    def mutation(request, data):
        values = dict(data)
        expected = application._expected_revision(request, values.pop("expected_revision", None))
        return values, expected

    def save(request, data, method, *, identity=None, field=None):
        values, expected = mutation(request, data)
        with application._access_config_lock:
            config, _ = application._config_snapshot()
            store = application._access_store()
            try:
                operation = getattr(store, method)
                args = [identity] if identity is not None else []
                if not method.startswith("delete_"):
                    args.append(values)
                elif values:
                    raise HTTPException(422, "删除操作只接受修订条件")
                result = operation(*args, expected_revision=expected, validate=access_validator(config, method, identity))
                output = {"revision": store.revision}
                if method == "create_key":
                    output.update(virtual_key=result[0], api_key=result[1])
                elif field is not None:
                    output[field] = result
                return output
            except AccessStoreError as error:
                raise application._access_failure(error) from None

    @router.get("/api/access")
    def get_access():
        with application._access_config_lock:
            try:
                return application._access_store().public_snapshot()
            except AccessStoreError as error:
                raise application._access_failure(error) from None

    @router.post("/api/providers")
    def create_provider(request: Request, data: dict = Body(...)):
        # Validate the target against this instance's known origins even before a
        # credential is saved. Saving still never sends any network request.
        _validate_target(data.get("base_url"), request)
        return save(request, data, "create_provider", field="provider")

    @router.put("/api/providers/{identity}")
    def update_provider(identity: str, request: Request, data: dict = Body(...)):
        if "base_url" in data:
            _validate_target(data["base_url"], request)
        return save(request, data, "update_provider", identity=identity, field="provider")

    def _validate_target(value, request):
        if not isinstance(value, str) or not value:
            raise HTTPException(422, "服务商 BASE_URL 无效")
        try:
            application.PROXY.for_provider(value, prohibited_origins=(application._request_origin(request),))
        except application.ProxyError:
            raise HTTPException(422, "服务商地址无效或指向本服务") from None

    @router.delete("/api/providers/{identity}")
    def delete_provider(identity: str, request: Request, data: dict = Body(...)):
        return save(request, data, "delete_provider", identity=identity)

    async def fetch_models(identity: str, request: Request, *, group_efforts: bool):
        with application._access_config_lock:
            try:
                snapshot = application._access_store().snapshot()
            except AccessStoreError as error:
                raise application._access_failure(error) from None
            provider = next((item for item in snapshot["providers"] if item["id"] == identity), None)
        if provider is None:
            raise HTTPException(404, "服务商不存在")
        if not provider["api_key"]:
            raise HTTPException(409, "请先配置服务商 API Key")
        proxy = application.PROXY.for_provider(provider["base_url"],
                    prohibited_origins=(application._request_origin(request),))
        base = proxy.base_url("provider")
        async def fetch():
            models = await proxy.list_models(base, provider["api_key"])
            if group_efforts:
                return {"data": group_upstream_models(models)}
            return {"data": [{"id": name} for name in sorted(models)]}
        await request.body()
        return await application._run_connected(fetch(), request)

    @router.post("/api/providers/{identity}/models")
    async def raw_models(identity: str, request: Request, group_efforts: bool = False):
        return await fetch_models(identity, request, group_efforts=group_efforts)

    @router.post("/api/providers/{identity}/grouped-models")
    async def grouped_models(identity: str, request: Request):
        return await fetch_models(identity, request, group_efforts=True)

    @router.post("/api/virtual-keys")
    def create_key(request: Request, data: dict = Body(...)):
        return save(request, data, "create_key", field="virtual_key")

    @router.put("/api/virtual-keys/{identity}")
    def update_key(identity: str, request: Request, data: dict = Body(...)):
        return save(request, data, "update_key", identity=identity, field="virtual_key")

    @router.post("/api/virtual-keys/{identity}/reveal")
    def reveal_key(identity: str):
        with application._access_config_lock:
            try:
                return {"api_key": application._access_store().reveal_key(identity)}
            except AccessStoreError as error:
                raise application._access_failure(error) from None

    @router.delete("/api/virtual-keys/{identity}")
    def delete_key(identity: str, request: Request, data: dict = Body(...)):
        return save(request, data, "delete_key", identity=identity)

    return router
