"""Synchronous, JSON Images API used by the Codex native imagegen tool."""
from typing import Literal

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from backend.access_runtime import AUTOMATIC_MODEL, resolve_direct_target
from backend.proxy import ProxyError, UPSTREAM_FAILURES
from backend.quota_runtime import RequestQuota
from backend.usage import clean


class ImageGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1)
    n: int = Field(default=1, ge=1, le=10)
    size: str | None = None
    quality: str | None = None
    background: Literal["auto", "opaque", "transparent"] | None = None
    moderation: str | None = None
    output_format: Literal["png", "jpeg", "webp"] | None = None
    output_compression: int | None = Field(default=None, ge=0, le=100)
    response_format: Literal["b64_json", "url"] | None = None
    user: str | None = None
    stream: bool = False
    partial_images: int = 0


def build_router(ctx):
    router = APIRouter()

    @router.post("/v1/images/generations")
    async def generate(payload: ImageGenerationRequest, request: Request):
        if ctx.SECURITY.settings.mode != "managed":
            raise HTTPException(501, "Demo 不调用生图上游")
        config, _, snapshot, key = ctx._virtual_context(request)
        if payload.stream or payload.partial_images:
            raise HTTPException(501, "当前独立生图接口只支持非流式完整图片")
        if payload.model == AUTOMATIC_MODEL:
            raise HTTPException(422, "独立生图需要指定图像模型")
        target = resolve_direct_target(config, snapshot, key, payload.model)
        if target is None:
            raise HTTPException(403, "服务商白名单不允许此模型，或虚拟 Key 未授权对应服务商")

        async def forward():
            capture = getattr(request.state, "usage_capture", None)
            provider = target.provider
            proxy = ctx.PROXY.for_provider(provider["base_url"], prohibited_origins=(ctx._request_origin(request),))
            body = payload.model_dump(exclude_unset=True)
            body["model"] = target.upstream_model
            if capture is not None:
                capture.fields.update(requested_model=clean(payload.model), upstream_model=clean(target.upstream_model),
                                      provider_name=clean(provider["name"], 120))
                capture.cost_supported = False  # Never fall back to a text-only estimate.
                try:
                    capture.outbound(body)
                except Exception:
                    pass  # Optional statistics cannot replace or block quota admission.
            quota = await anyio.to_thread.run_sync(RequestQuota.check, ctx._usage_store, ctx._quota_store, key["id"],
                                                   capture.fields["id"] if capture else None, True)
            try:
                result = await proxy.generate_images(proxy.base_url("provider"), provider["api_key"], body, quota=quota,
                    image_extension=request.headers.get("x-openai-actor-authorization") == "local-image-extension")
                if quota is not None:
                    quota.terminal(result.body)
            except ProxyError as error:
                if quota is not None and error.code in UPSTREAM_FAILURES:
                    quota.waive()
                raise
            finally:
                if quota is not None:
                    await quota.finish()
            if capture is not None:
                capture.image_result(result.body)
            if "model" in result.body:
                result.body["model"] = payload.model
            return JSONResponse(result.body, status_code=result.status_code, headers={
                **result.headers, **(await quota.settled_headers() if quota else {}), "Cache-Control": "no-store"})

        return await ctx._run_connected(forward(), request)

    return router
