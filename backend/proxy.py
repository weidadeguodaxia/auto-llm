"""Business transport. Credentials belong only to each request."""
from __future__ import annotations

import asyncio
import json
import ipaddress
import math
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

import httpx
from backend.tls import TLSConfigurationError, is_certificate_error, system_ssl_context
from backend.outbound import Admission, AdmissionBusy, TransportPool, integer_setting, seconds_setting
import anyio


_MESSAGES = {
    "not_configured": "业务上游尚未配置",
    "invalid_configuration": "业务上游配置无效或目标地址被禁止",
    "invalid_request": "业务请求包含无效的 JSON 数据",
    "invalid_credentials": "客户端业务 Bearer Key 格式无效",
    "busy": "业务请求排队已满或等待超时，请稍后重试",
    "continuation_storage": "工具续轮归属保存或读取失败，请稍后重试",
    "quota_unavailable": "额度结算暂不可用",
    "timeout": "业务上游请求超时",
    "network": "无法连接业务上游",
    "tls_certificate": "业务上游 TLS 证书校验失败，请检查操作系统信任链",
    "redirect": "业务上游返回重定向，已拒绝发送凭据到其他地址",
    "authentication": "业务上游拒绝了当前客户端凭据",
    "permission": "业务上游拒绝了当前请求权限",
    "payment": "业务上游账户额度不可用",
    "rate_limit": "业务上游请求受到限流",
    "upstream_error": "业务上游拒绝请求或暂时不可用",
    "invalid_response": "业务上游返回了不支持的响应格式",
    "stream_incomplete": "业务上游流在结束事件前中断",
    "event_too_large": "业务上游单个流事件超过配置的缓存限额",
}


class ProxyError(Exception):
    def __init__(self, status_code: int, code: str, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.code = code if code in _MESSAGES else "upstream_error"
        self.message = _MESSAGES[self.code]
        self.headers = headers or {}
        super().__init__(self.message)


@dataclass(frozen=True)
class ProxyResult:
    body: dict[str, Any]
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)


def _origin(value: str) -> tuple[str, str, int]:
    try:
        if (not isinstance(value, str) or not value or "?" in value or "#" in value
                or "\\" in value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError
        host = httpx.URL(value).raw_host.decode("ascii").lower().rstrip(".")
        port = parsed.port
        if not host or port == 0:
            raise ValueError
        return parsed.scheme, host, port if port is not None else (443 if parsed.scheme == "https" else 80)
    except (ValueError, UnicodeError, AttributeError, httpx.InvalidURL):
        raise ProxyError(503, "invalid_configuration") from None


def _api_base(value: str) -> str:
    scheme, hostname, _ = _origin(value)
    try:
        loopback = ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        loopback = hostname == "localhost"
    if scheme != "https" and not loopback:
        raise ProxyError(503, "invalid_configuration")
    path = urlsplit(value).path.rstrip("/")
    # A deployment can have a fixed prefix before /v1; query, fragments,
    # encoded path components and dot segments cannot select another target.
    if (path and not path.endswith("/v1") or "%" in path
            or any(part in {".", ".."} for part in path.split("/"))):
        raise ProxyError(503, "invalid_configuration")
    return value.rstrip("/") + ("" if path else "/v1")


@dataclass(frozen=True)
class ProxySettings:
    base_url: str = field(default="", repr=False)
    policy_upstreams: dict[str, str] = field(default_factory=dict, repr=False)
    timeout_seconds: float = 120.0
    prohibited_origins: tuple[str, ...] = ()
    valid_environment: bool = field(default=True, repr=False)
    stream_max_event_bytes: int = 32 * 1024 * 1024
    stream_idle_timeout_seconds: float = 300.0

    def validate(self) -> None:
        if (not self.valid_environment or type(self.timeout_seconds) not in {int, float}
                or not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 600
                or type(self.stream_idle_timeout_seconds) not in {int, float}
                or not math.isfinite(self.stream_idle_timeout_seconds) or self.stream_idle_timeout_seconds <= 0
                or not isinstance(self.base_url, str) or not isinstance(self.policy_upstreams, dict)
                or type(self.stream_max_event_bytes) is not int or self.stream_max_event_bytes < 1):
            raise ProxyError(503, "invalid_configuration")
        if any(not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,59}", key)
               or not isinstance(value, str) or not value for key, value in self.policy_upstreams.items()):
            raise ProxyError(503, "invalid_configuration")
        prohibited = {_origin(value) for value in self.prohibited_origins}
        for target in ([self.base_url] if self.base_url else []) + list(self.policy_upstreams.values()):
            if _origin(_api_base(target)) in prohibited:
                raise ProxyError(503, "invalid_configuration")


def load_settings() -> ProxySettings:
    """Server-only destinations, with no business credential setting."""
    valid = True
    try:
        timeout = float(os.environ.get("AUTO_LLM_UPSTREAM_TIMEOUT_SECONDS", "120"))
        stream_idle_timeout = float(os.environ.get("AUTO_LLM_STREAM_IDLE_TIMEOUT_SECONDS", "300"))
        policies = json.loads(os.environ.get("AUTO_LLM_POLICY_UPSTREAMS", "{}"))
        event_limit = int(os.environ.get("AUTO_LLM_STREAM_MAX_EVENT_BYTES", str(32 * 1024 * 1024)))
    except (ValueError, TypeError, OverflowError, RecursionError):
        timeout, stream_idle_timeout, policies, event_limit, valid = float("nan"), float("nan"), {}, 0, False
    origins = os.environ.get("AUTO_LLM_SERVICE_ORIGINS", "").strip()
    return ProxySettings(base_url=os.environ.get("AUTO_LLM_UPSTREAM_BASE_URL", "").strip(),
                         policy_upstreams=policies, timeout_seconds=timeout,
                         prohibited_origins=tuple(item.strip() for item in origins.split(",")) if origins else (),
                         valid_environment=valid, stream_max_event_bytes=event_limit,
                         stream_idle_timeout_seconds=stream_idle_timeout)


def _safe_headers(response: httpx.Response, api_key: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    retry_after = response.headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,8}", retry_after) and api_key not in retry_after:
        headers["Retry-After"] = retry_after
    request_id = response.headers.get("x-request-id", "")
    # Only recognizable opaque IDs; arbitrary upstream text never becomes a header.
    if (re.fullmatch(r"(?:req_[0-9a-fA-F]{16,64}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})", request_id)
            and api_key not in request_id):
        headers["X-Request-ID"] = request_id
    return headers


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate property")
        result[name] = value
    return result


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite JSON number")
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


# Only errors attributable to the upstream affect its customer's quota. Storage
# failures, downstream cancellation and restart recovery keep their own semantics.
UPSTREAM_FAILURES = frozenset({
    "authentication", "permission", "payment", "rate_limit", "upstream_error", "redirect",
    "timeout", "network", "tls_certificate", "invalid_response", "stream_incomplete", "event_too_large",
})


_IMAGE_PATHS = frozenset({"/images/generations", "/images/edits"})
_TERMINAL_RESPONSE_STATUSES = frozenset({"completed", "incomplete", "failed", "cancelled"})
_BACKGROUND_RESPONSE_STATUSES = _TERMINAL_RESPONSE_STATUSES | frozenset({"queued", "in_progress"})


def _validate_response_object(body: dict, headers: dict[str, str], *,
                              expected_id: str | None = None, allow_non_terminal: bool = False) -> None:
    allowed = _BACKGROUND_RESPONSE_STATUSES if allow_non_terminal else _TERMINAL_RESPONSE_STATUSES
    status = body.get("status")
    output = body.get("output")
    output_ok = isinstance(output, list) if (isinstance(status, str) and status in _TERMINAL_RESPONSE_STATUSES) else (output is None or isinstance(output, list))
    if (body.get("object") != "response" or not isinstance(body.get("id"), str) or not body["id"]
            or (expected_id is not None and body["id"] != expected_id)
            or not isinstance(body.get("model"), str) or not body["model"]
            or not isinstance(status, str) or status not in allowed or not output_ok):
        raise ProxyError(502, "invalid_response", headers)


def _finalize_public_response(body: dict, public_model: str) -> dict:
    body["model"] = public_model
    if body.get("error") is not None:
        body["error"] = {"code": "upstream_error", "message": _MESSAGES["upstream_error"]}
    return body


def _validate_image_response(body: dict, headers: dict[str, str]) -> None:
    data = body.get("data")
    if (body.get("error") is not None or body.get("status", "completed") != "completed"
            or "response" in body or "output" in body or not isinstance(data, list) or not data
            or any(not isinstance(item, dict) or not any(isinstance(item.get(k), str) and item[k]
                   for k in ("b64_json", "url")) for item in data)):
        raise ProxyError(502, "invalid_response", headers)


async def _send(client, request, payload, quota, *, stream=False):
    if quota is not None:
        await quota.admit(payload)
    return await client.send(request, stream=stream)


class BusinessProxy:
    """No shared auth headers, cookies, retries, or cross-key model cache."""

    def __init__(self, settings: ProxySettings, *, transport: httpx.AsyncBaseTransport | None = None,
                 max_concurrent: int | None = None, max_waiting: int | None = None, queue_timeout: float | None = None):
        max_concurrent = max_concurrent if max_concurrent is not None else integer_setting("AUTO_LLM_BUSINESS_CONCURRENCY", 256)
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be positive")
        self.settings = settings
        self.transport = transport
        self._slots = asyncio.Semaphore(max_concurrent)
        self.admission = Admission(max_concurrent, slots=self._slots,
            waiting=max_waiting if max_waiting is not None else integer_setting("AUTO_LLM_BUSINESS_QUEUE_SIZE", 512, minimum=0),
            timeout=queue_timeout if queue_timeout is not None else seconds_setting("AUTO_LLM_BUSINESS_QUEUE_TIMEOUT_SECONDS", 5))
        self._pool = TransportPool(max_concurrent)

    async def aclose(self):
        await self._pool.aclose()

    def _client(self, *, stream: bool = False):
        transport = self.transport if self.transport is not None else self._pool.borrow(system_ssl_context)
        timeout = httpx.Timeout(self.settings.timeout_seconds,
                                read=self.settings.stream_idle_timeout_seconds if stream else self.settings.timeout_seconds)
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                verify=system_ssl_context() if self.transport is not None else True,
                                trust_env=False, transport=transport)

    async def _admit(self):
        try:
            await self.admission.acquire()
        except AdmissionBusy:
            raise ProxyError(503, "busy", {"Retry-After": "1"}) from None

    def for_provider(self, base_url: str, *, prohibited_origins: tuple[str, ...] = ()) -> BusinessProxy:
        """Bind a private provider snapshot while sharing the instance-wide limit."""
        settings = replace(self.settings, base_url=base_url, policy_upstreams={},
                           prohibited_origins=tuple(set(self.settings.prohibited_origins + prohibited_origins)))
        settings.validate()
        bound = BusinessProxy(settings, transport=self.transport)
        bound._slots = self._slots
        bound.admission = self.admission
        bound._pool = self._pool
        return bound

    def base_url(self, policy_id: str, *, prohibited_origins: tuple[str, ...] = ()) -> str:
        self.settings.validate()
        target = self.settings.policy_upstreams.get(policy_id, self.settings.base_url)
        if not target:
            raise ProxyError(503, "not_configured")
        base = _api_base(target)
        if _origin(base) in {_origin(value) for value in prohibited_origins}:
            raise ProxyError(503, "invalid_configuration")
        return base

    def _validate_request(self, base_url: str, api_key: str) -> None:
        self.settings.validate()
        # Do not accept arbitrary destinations supplied by a caller of this module.
        approved = {_api_base(value) for value in
                    ([self.settings.base_url] if self.settings.base_url else []) + list(self.settings.policy_upstreams.values())}
        if base_url not in approved:
            raise ProxyError(503, "invalid_configuration")
        if (not isinstance(api_key, str) or not api_key or len(api_key) > 8192
                or any(not 33 <= ord(char) <= 126 for char in api_key)):
            raise ProxyError(401, "invalid_credentials")

    async def _request(self, method: str, base_url: str, api_key: str,
                       path: str, payload: dict | None = None, *, quota=None, image_extension=False,
                       form_data: dict[str, str] | None = None,
                       files: list[tuple[str, tuple[str, bytes, str]]] | None = None,
                       quota_payload: dict | None = None,
                       params: list[tuple[str, str]] | None = None) -> tuple[dict, int, dict[str, str]]:
        self._validate_request(base_url, api_key)
        await self._admit()
        try:
            try:
                async with asyncio.timeout(self.settings.timeout_seconds):
                    async with self._client() as client:
                        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
                        images = path in _IMAGE_PATHS
                        if images and image_extension:
                            headers["x-openai-actor-authorization"] = "local-image-extension"
                        if files is not None or form_data is not None:
                            request = client.build_request(method, base_url + path, headers=headers,
                                                           data=form_data, files=files, params=params)
                        else:
                            request = client.build_request(method, base_url + path, headers=headers,
                                                           json=payload, params=params)
                        response = await _send(client, request,
                                               quota_payload if quota_payload is not None else payload,
                                               quota, stream=images)
                        if images:
                            content = bytearray()
                            try:
                                if response.is_success:
                                    async for chunk in response.aiter_bytes():
                                        if len(content) + len(chunk) > self.settings.stream_max_event_bytes:
                                            raise ProxyError(502, "invalid_response")
                                        content.extend(chunk)
                            finally:
                                await response.aclose()
                        else:
                            content = response.content
            except (TimeoutError, httpx.TimeoutException):
                raise ProxyError(504, "timeout") from None
            except TLSConfigurationError:
                raise ProxyError(503, "invalid_configuration") from None
            except (httpx.RequestError, httpx.InvalidURL) as error:
                raise ProxyError(502, "tls_certificate" if is_certificate_error(error) else "network") from None
            except (ValueError, TypeError, OverflowError, RecursionError):
                raise ProxyError(422, "invalid_request") from None
        finally:
            self.admission.release()
        headers = _safe_headers(response, api_key)
        status = response.status_code
        if 300 <= status < 400:
            raise ProxyError(502, "redirect", headers)
        if not 200 <= status < 300:
            code = {401: "authentication", 403: "permission", 402: "payment", 429: "rate_limit"}.get(status, "upstream_error")
            raise ProxyError(status if 400 <= status <= 599 else 502, code, headers)
        try:
            media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                raise ValueError
            body = json.loads(content, object_pairs_hook=_unique_object, parse_constant=_invalid_constant, parse_float=_finite_float)
            if not isinstance(body, dict):
                raise ValueError
            # JSON permits escaped surrogate code units, but response encoding
            # requires valid Unicode scalar values throughout unknown fields too.
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ProxyError(502, "invalid_response", headers) from None
        return body, status, headers

    async def list_models(self, base_url: str, api_key: str) -> set[str]:
        body, _, headers = await self._request("GET", base_url, api_key, "/models")
        entries = body.get("data")
        if (body.get("object") != "list" or not isinstance(entries, list)
                or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                       or not item["id"] or len(item["id"]) > 512
                       or any(ord(char) < 32 or ord(char) == 127 for char in item["id"]) for item in entries)):
            raise ProxyError(502, "invalid_response", headers)
        names = {item["id"] for item in entries}
        if any(api_key in name for name in names):
            raise ProxyError(502, "invalid_response", headers)
        return names

    async def create_response(self, base_url: str, api_key: str, payload: dict[str, Any],
                              public_model: str, *, quota=None, allow_background: bool = False) -> ProxyResult:
        body, status, headers = await self._request("POST", base_url, api_key, "/responses", payload, quota=quota)
        _validate_response_object(body, headers, allow_non_terminal=allow_background)
        if quota is not None and body.get("status") in _TERMINAL_RESPONSE_STATUSES:
            quota.terminal(body)
        _finalize_public_response(body, public_model)
        return ProxyResult(body=body, status_code=status, headers=headers)

    async def retrieve_response(self, base_url: str, api_key: str, response_id: str, public_model: str, *,
                                params: list[tuple[str, str]] | None = None, on_terminal=None) -> ProxyResult:
        body, status, headers = await self._request("GET", base_url, api_key, f"/responses/{response_id}",
                                                    params=params)
        _validate_response_object(body, headers, expected_id=response_id, allow_non_terminal=True)
        if on_terminal is not None and body.get("status") in _TERMINAL_RESPONSE_STATUSES:
            await on_terminal(body)
        _finalize_public_response(body, public_model)
        return ProxyResult(body=body, status_code=status, headers=headers)

    async def cancel_response(self, base_url: str, api_key: str, response_id: str, public_model: str, *,
                              on_terminal=None) -> ProxyResult:
        body, status, headers = await self._request("POST", base_url, api_key, f"/responses/{response_id}/cancel")
        _validate_response_object(body, headers, expected_id=response_id, allow_non_terminal=True)
        if on_terminal is not None and body.get("status") in _TERMINAL_RESPONSE_STATUSES:
            await on_terminal(body)
        _finalize_public_response(body, public_model)
        return ProxyResult(body=body, status_code=status, headers=headers)

    async def delete_response(self, base_url: str, api_key: str, response_id: str) -> ProxyResult:
        body, status, headers = await self._request("DELETE", base_url, api_key, f"/responses/{response_id}")
        if (not isinstance(body.get("deleted"), bool)
                or ("id" in body and body.get("id") != response_id)):
            raise ProxyError(502, "invalid_response", headers)
        return ProxyResult(body=body, status_code=status, headers=headers)

    async def list_input_items(self, base_url: str, api_key: str, response_id: str, *,
                               params: list[tuple[str, str]] | None = None) -> ProxyResult:
        body, status, headers = await self._request("GET", base_url, api_key, f"/responses/{response_id}/input_items",
                                                    params=params)
        if body.get("object") != "list" or not isinstance(body.get("data"), list):
            raise ProxyError(502, "invalid_response", headers)
        return ProxyResult(body=body, status_code=status, headers=headers)

    async def _image_request(self, path: str, base_url: str, api_key: str, payload: dict | None = None, *,
                             quota=None, image_extension=False, form_data: dict[str, str] | None = None,
                             files: list[tuple[str, tuple[str, bytes, str]]] | None = None,
                             quota_payload: dict | None = None) -> ProxyResult:
        body, status, headers = await self._request("POST", base_url, api_key, path, payload,
                                                    quota=quota, image_extension=image_extension,
                                                    form_data=form_data, files=files, quota_payload=quota_payload)
        _validate_image_response(body, headers)
        return ProxyResult(body=body, status_code=status, headers=headers)

    async def generate_images(self, base_url, api_key, payload, *, quota=None, image_extension=False,
                              quota_payload=None):
        return await self._image_request("/images/generations", base_url, api_key, payload,
                                         quota=quota, image_extension=image_extension, quota_payload=quota_payload)

    async def edit_images(self, base_url, api_key, payload=None, *, quota=None, image_extension=False,
                          form_data=None, files=None, quota_payload=None):
        return await self._image_request("/images/edits", base_url, api_key, payload,
                                         quota=quota, image_extension=image_extension,
                                         form_data=form_data, files=files, quota_payload=quota_payload)

    async def _open_sse(self, method: str, base_url: str, api_key: str, path: str, public_model: str, *,
                        payload: dict[str, Any] | None = None, params: list[tuple[str, str]] | None = None,
                        quota=None):
        """Return an owned stream only after the upstream status and headers pass."""
        from backend.streaming import OwnedStream

        self._validate_request(base_url, api_key)
        await self._admit()
        deadline = asyncio.get_running_loop().time() + self.settings.timeout_seconds
        client = None
        response = None
        transferred = False
        try:
            client = self._client(stream=True)
            async with asyncio.timeout_at(deadline):
                request = client.build_request(method, base_url + path, json=payload, params=params,
                    headers={"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"})
                response = await _send(client, request, payload, quota, stream=True)
            headers = _safe_headers(response, api_key)
            status = response.status_code
            if 300 <= status < 400:
                raise ProxyError(502, "redirect", headers)
            if not 200 <= status < 300:
                code = {401: "authentication", 403: "permission", 402: "payment", 429: "rate_limit"}.get(status, "upstream_error")
                raise ProxyError(status if 400 <= status <= 599 else 502, code, headers)
            media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != "text/event-stream":
                raise ProxyError(502, "invalid_response", headers)
            result = OwnedStream(client, response, public_model, api_key, self.settings.stream_idle_timeout_seconds,
                                 self.settings.stream_max_event_bytes, self._slots.release, headers,
                                 send_timeout_seconds=self.settings.timeout_seconds, quota=quota)
            transferred = True
            return result
        except (TimeoutError, httpx.TimeoutException):
            raise ProxyError(504, "timeout") from None
        except TLSConfigurationError:
            raise ProxyError(503, "invalid_configuration") from None
        except (httpx.RequestError, httpx.InvalidURL) as error:
            raise ProxyError(502, "tls_certificate" if is_certificate_error(error) else "network") from None
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise ProxyError(422, "invalid_request") from None
        finally:
            if not transferred:
                with anyio.CancelScope(shield=True):
                    try:
                        if response is not None:
                            await response.aclose()
                    finally:
                        try:
                            if client is not None:
                                await client.aclose()
                        finally:
                            self._slots.release()

    async def open_stream(self, base_url: str, api_key: str, payload: dict[str, Any], public_model: str, *, quota=None):
        return await self._open_sse("POST", base_url, api_key, "/responses", public_model, payload=payload, quota=quota)

    async def open_retrieve_stream(self, base_url: str, api_key: str, response_id: str, public_model: str, *,
                                   params: list[tuple[str, str]] | None = None):
        return await self._open_sse("GET", base_url, api_key, f"/responses/{response_id}", public_model, params=params)
