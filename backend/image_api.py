"""Synchronous Images API (generations & edits) used by Codex native imagegen and OpenAI SDKs."""
from __future__ import annotations

import email.parser
import email.policy
import json
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import Literal

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from backend.access_runtime import AUTOMATIC_MODEL, resolve_direct_target
from backend.proxy import ProxyError, UPSTREAM_FAILURES, _finite_float, _invalid_constant, _unique_object
from backend.quota_runtime import RequestQuota
from backend.usage import clean

DEFAULT_IMAGE_REQUEST_BYTES = 64 * 1024 * 1024
MAX_EDIT_IMAGES = 16
MAX_MULTIPART_PARTS = 64
_INT_FIELDS = frozenset({"n", "output_compression", "partial_images"})
_FILE_FIELDS = frozenset({"image", "image[]", "mask"})
_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}$")
_HEADER_PARSER = email.parser.BytesHeaderParser(policy=email.policy.HTTP)


class _ImageOptions(BaseModel):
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


class ImageGenerationRequest(_ImageOptions):
    pass


class ImageInputRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    image_url: str | None = Field(default=None, min_length=1)
    file_id: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def _validate_reference(self):
        if (self.image_url is None) == (self.file_id is None):
            raise ValueError("image reference must provide exactly one of image_url or file_id")
        if self.file_id is not None and any(ord(c) < 32 or ord(c) == 127 for c in self.file_id):
            raise ValueError("invalid file_id")
        return self


class ImageEditRequest(_ImageOptions):
    images: list[ImageInputRef] = Field(min_length=1, max_length=MAX_EDIT_IMAGES)
    mask: ImageInputRef | None = None
    input_fidelity: Literal["high", "low"] | None = None


class ImageEditFormFields(_ImageOptions):
    input_fidelity: Literal["high", "low"] | None = None


def _max_request_bytes(ctx) -> int:
    raw = os.environ.get("AUTO_LLM_IMAGE_MAX_REQUEST_BYTES", "").strip()
    if raw:
        try:
            limit = int(raw)
        except ValueError:
            raise HTTPException(503, "生图请求大小限制配置无效") from None
        if limit < 1:
            raise HTTPException(503, "生图请求大小限制配置无效")
        return limit
    return max(DEFAULT_IMAGE_REQUEST_BYTES, ctx.PROXY.settings.stream_max_event_bytes)


async def _read_limited_body(request: Request, limit: int) -> bytes:
    header = request.headers.get("content-length")
    if header is not None:
        try:
            declared = int(header.strip())
        except ValueError:
            raise HTTPException(400, "Content-Length 无效") from None
        if declared < 0:
            raise HTTPException(400, "Content-Length 无效")
        if declared > limit:
            raise HTTPException(413, "生图请求体过大")
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > limit:
            raise HTTPException(413, "生图请求体过大")
        buf.extend(chunk)
    return bytes(buf)


def _safe_filename(raw: str | None, default: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return default
    name = PureWindowsPath(PurePosixPath(raw).name).name
    name = "".join(c for c in name if ord(c) >= 32 and ord(c) != 127 and c not in {'"', "\\", ";"})
    name = name.strip().lstrip(".")
    return name[:128] if name else default


def _safe_part_media_type(headers) -> str:
    if "content-type" not in headers:
        return "application/octet-stream"
    raw = headers.get_content_type().strip().lower()
    if not _MEDIA_TYPE_RE.fullmatch(raw):
        raise HTTPException(422, "改图附件的 Content-Type 无效")
    return raw


def _parse_json_edit(raw: bytes) -> ImageEditRequest:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant, parse_float=_finite_float)
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return ImageEditRequest.model_validate(data)
    except (UnicodeError, ValueError, ValidationError):
        raise HTTPException(422, "改图请求参数无效") from None


def _extract_boundary(content_type: str) -> bytes:
    if "\r" in content_type or "\n" in content_type:
        raise HTTPException(422, "无效的 multipart 请求头")
    try:
        parsed = _HEADER_PARSER.parsebytes(("Content-Type: " + content_type + "\r\n\r\n").encode("latin-1"))
    except UnicodeEncodeError:
        raise HTTPException(422, "无效的 multipart 请求头") from None
    boundary = parsed.get_param("boundary")
    if (not isinstance(boundary, str) or not 1 <= len(boundary) <= 70
            or any(not 32 <= ord(c) <= 126 for c in boundary)):
        raise HTTPException(422, "multipart 缺少有效 boundary")
    return boundary.encode("ascii")


def _split_multipart(body: bytes, boundary: bytes) -> list[tuple[bytes, bytes]]:
    delim = b"--" + boundary
    if body.startswith(delim + b"\r\n"):
        pos = len(delim) + 2
    elif body.startswith(delim + b"--"):
        return []
    else:
        marker = b"\r\n" + delim + b"\r\n"
        idx = body.find(marker)
        if idx < 0:
            raise HTTPException(422, "multipart 请求体格式无效")
        pos = idx + len(marker)

    parts: list[tuple[bytes, bytes]] = []
    next_delim = b"\r\n" + delim
    while True:
        if len(parts) >= MAX_MULTIPART_PARTS:
            raise HTTPException(422, "multipart 字段数量超出限制")
        end = body.find(next_delim, pos)
        if end < 0:
            raise HTTPException(422, "multipart 请求体未正常结束")
        segment = body[pos:end]
        header_end = segment.find(b"\r\n\r\n")
        if header_end < 0:
            raise HTTPException(422, "multipart 分段头无效")
        parts.append((segment[:header_end], segment[header_end + 4:]))
        after = end + len(next_delim)
        if body[after:after + 2] == b"\r\n":
            pos = after + 2
            continue
        if body[after:after + 2] == b"--":
            return parts
        raise HTTPException(422, "multipart 边界分隔无效")


def _parse_multipart_edit(
    content_type: str, raw: bytes
) -> tuple[ImageEditFormFields, dict[str, str], list[tuple[str, tuple[str, bytes, str]]]]:
    boundary = _extract_boundary(content_type)
    raw_parts = _split_multipart(raw, boundary)
    scalars: dict[str, object] = {}
    files: list[tuple[str, tuple[str, bytes, str]]] = []
    image_count = 0
    mask_count = 0

    for raw_headers, content in raw_parts:
        headers = _HEADER_PARSER.parsebytes(raw_headers + b"\r\n\r\n")
        if headers.get_content_disposition() != "form-data":
            raise HTTPException(422, "multipart 仅支持 form-data")
        name = headers.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            raise HTTPException(422, "multipart 字段缺少名称")
        filename = headers.get_filename()
        if name in _FILE_FIELDS:
            if not content:
                raise HTTPException(422, "改图附件不能为空")
            if name == "mask":
                mask_count += 1
                if mask_count > 1:
                    raise HTTPException(422, "最多只能上传一张 mask 图片")
                default_name = "mask.png"
            else:
                image_count += 1
                if image_count > MAX_EDIT_IMAGES:
                    raise HTTPException(422, f"单次最多支持 {MAX_EDIT_IMAGES} 张输入图片")
                default_name = "image.png"
            files.append((name, (_safe_filename(filename, default_name), content, _safe_part_media_type(headers))))
            continue
        if filename is not None or name in scalars:
            raise HTTPException(422, "改图表单字段重复或类型无效")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(422, "改图表单文本必须为 UTF-8") from None
        if name in _INT_FIELDS:
            if not re.fullmatch(r"[0-9]{1,9}", text):
                raise HTTPException(422, "改图数值参数无效")
            scalars[name] = int(text)
        elif name == "stream":
            lowered = text.lower()
            if lowered in ("true", "1"):
                scalars[name] = True
            elif lowered in ("false", "0"):
                scalars[name] = False
            else:
                raise HTTPException(422, "改图 stream 参数无效")
        else:
            scalars[name] = text

    if image_count < 1:
        raise HTTPException(422, "改图请求至少需要提供一张输入图片")
    try:
        fields = ImageEditFormFields.model_validate(scalars)
    except ValidationError:
        raise HTTPException(422, "改图请求参数无效") from None
    dumped = fields.model_dump(exclude_unset=True, exclude_none=True)
    form_data = {
        k: ("true" if v else "false") if isinstance(v, bool) else str(v)
        for k, v in dumped.items()
    }
    return fields, form_data, files


def _pricing_body(fields: dict) -> dict:
    return {k: v for k, v in fields.items() if k not in ("images", "mask", "prompt")}


def build_router(ctx):
    router = APIRouter()

    async def _dispatch(
        request: Request,
        *,
        config,
        snapshot,
        key,
        options: _ImageOptions,
        pricing_fields: dict,
        send_upstream,
    ):
        if options.stream or options.partial_images:
            raise HTTPException(501, "当前独立生图接口只支持非流式完整图片")
        if options.model == AUTOMATIC_MODEL:
            raise HTTPException(422, "独立生图需要指定图像模型")
        target = resolve_direct_target(config, snapshot, key, options.model)
        if target is None:
            raise HTTPException(403, "服务商白名单不允许此模型，或虚拟 Key 未授权对应服务商")

        async def forward():
            capture = getattr(request.state, "usage_capture", None)
            provider = target.provider
            proxy = ctx.PROXY.for_provider(provider["base_url"], prohibited_origins=(ctx._request_origin(request),))
            pricing = {**_pricing_body(pricing_fields), "model": target.upstream_model}
            if capture is not None:
                capture.fields.update(requested_model=clean(options.model), upstream_model=clean(target.upstream_model),
                                      provider_name=clean(provider["name"], 120))
                capture.cost_supported = False  # Never fall back to a text-only estimate.
                try:
                    capture.outbound(pricing)
                except Exception:
                    pass  # Optional statistics cannot replace or block quota admission.
            quota = await anyio.to_thread.run_sync(RequestQuota.check, ctx._usage_store, ctx._quota_store, key["id"],
                                                   capture.fields["id"] if capture else None, True)
            image_extension = request.headers.get("x-openai-actor-authorization") == "local-image-extension"
            try:
                result = await send_upstream(proxy, proxy.base_url("provider"), provider["api_key"],
                                             target.upstream_model, quota, image_extension, pricing)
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
                result.body["model"] = options.model
            return JSONResponse(result.body, status_code=result.status_code, headers={
                **result.headers, **(await quota.settled_headers() if quota else {}), "Cache-Control": "no-store"})

        return await ctx._run_connected(forward(), request)

    @router.post("/v1/images/generations")
    async def generate(payload: ImageGenerationRequest, request: Request):
        if ctx.SECURITY.settings.mode != "managed":
            raise HTTPException(501, "Demo 不调用生图上游")
        config, _, snapshot, key = ctx._virtual_context(request)
        body = payload.model_dump(exclude_unset=True, exclude_none=True)

        async def send(proxy, base_url, api_key, upstream_model, quota, image_extension, pricing):
            outbound = {**body, "model": upstream_model}
            return await proxy.generate_images(base_url, api_key, outbound, quota=quota,
                                               image_extension=image_extension, quota_payload=pricing)

        return await _dispatch(request, config=config, snapshot=snapshot, key=key,
                               options=payload, pricing_fields=body, send_upstream=send)

    @router.post("/v1/images/edits")
    async def edit(request: Request):
        if ctx.SECURITY.settings.mode != "managed":
            raise HTTPException(501, "Demo 不调用生图上游")
        config, _, snapshot, key = ctx._virtual_context(request)
        content_type = request.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type not in ("application/json", "multipart/form-data"):
            raise HTTPException(415, "独立改图接口仅支持 application/json 或 multipart/form-data")
        raw = await _read_limited_body(request, _max_request_bytes(ctx))

        if media_type == "application/json":
            payload = _parse_json_edit(raw)
            body = payload.model_dump(exclude_unset=True, exclude_none=True)

            async def send_json(proxy, base_url, api_key, upstream_model, quota, image_extension, pricing):
                outbound = {**body, "model": upstream_model}
                return await proxy.edit_images(base_url, api_key, outbound, quota=quota,
                                               image_extension=image_extension, quota_payload=pricing)

            return await _dispatch(request, config=config, snapshot=snapshot, key=key,
                                   options=payload, pricing_fields=body, send_upstream=send_json)

        fields, form_data, files = _parse_multipart_edit(content_type, raw)
        pricing_fields = fields.model_dump(exclude_unset=True, exclude_none=True)

        async def send_multipart(proxy, base_url, api_key, upstream_model, quota, image_extension, pricing):
            outbound_form = {**form_data, "model": upstream_model}
            return await proxy.edit_images(base_url, api_key, quota=quota, image_extension=image_extension,
                                           form_data=outbound_form, files=files, quota_payload=pricing)

        return await _dispatch(request, config=config, snapshot=snapshot, key=key,
                               options=fields, pricing_fields=pricing_fields, send_upstream=send_multipart)

    return router
