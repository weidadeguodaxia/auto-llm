"""Incremental Responses SSE forwarding with explicit upstream ownership."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Callable

import anyio
import httpx

from backend.proxy import UPSTREAM_FAILURES, ProxyError, _MESSAGES, _finite_float, _invalid_constant, _unique_object
from backend.tls import is_certificate_error
from backend.quota_web_search import observes_search


_NEWLINE = re.compile(rb"[\r\n]")
_TERMINAL = {"response.completed": "completed", "response.failed": "failed", "response.incomplete": "incomplete", "response.cancelled": "cancelled"}
# Reuse is best-effort, never a reason to wait indefinitely after completion.
_DRAIN_TIMEOUT_SECONDS = 0.1
_DRAIN_MAX_BYTES = 64 * 1024


def _json_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class SSEDecoder:
    """Buffer one bounded event; network chunks and UTF-8 can split anywhere."""

    def __init__(self, public_model: str, api_key: str, max_event_bytes: int, *, quota=None):
        self.public_model = public_model
        self.api_key = api_key
        self.max_event_bytes = max_event_bytes
        self._line = bytearray()
        self._lines: list[str] = []
        self._size = 0
        self._skip_lf = False
        self._first_line = True
        self.sequence_number = -1
        self.terminal_outcome: str | None = None
        self.terminal_error_code: str | None = None
        self.terminal_tail_bytes = 0
        self.usage_capture = None
        self.route_capture = None
        self.background_capture = None
        self.background_finalizer = None
        self.saw_search = False
        self._pending_terminal_response = None
        self.quota = quota
        self.codex_images = False
        self._image_added: set[str] = set()
        self._image_done: set[str] = set()

    def _image_events(self, body: dict) -> list[bytes]:
        """Codex persists output-item events, not images found only in the terminal summary."""
        kind = body["type"]
        item = body.get("item")
        if isinstance(item, dict) and item.get("type") == "image_generation_call":
            ident = item.get("id")
            if isinstance(ident, str) and 0 < len(ident) <= 512:
                if len(self._image_added) + len(self._image_done) >= 4096:
                    self.codex_images = False  # Preserve upstream events; don't grow state indefinitely.
                    return []
                if kind == "response.output_item.added":
                    self._image_added.add(ident)
                elif kind == "response.output_item.done" and item.get("status") == "completed" and item.get("result"):
                    self._image_done.add(ident)
        if kind != "response.completed":
            return []
        frames = []
        sequence = max(self.sequence_number + 1, body.get("sequence_number")
                       if type(body.get("sequence_number")) is int else 0)
        for index, image in enumerate(body["response"]["output"]):
            if not isinstance(image, dict) or image.get("type") != "image_generation_call":
                continue
            ident = image.get("id")
            if (not isinstance(ident, str) or not 0 < len(ident) <= 512 or ident in self._image_done
                    or image.get("status") != "completed" or not isinstance(image.get("result"), str)
                    or not image["result"]):
                continue
            events = []
            if ident not in self._image_added:
                events.append(("response.output_item.added", {**image, "result": None, "status": "in_progress"}))
            events.append(("response.output_item.done", image))
            for name, value in events:
                frame = {"type": name, "sequence_number": sequence, "output_index": index, "item": value}
                frames.append(b"event: " + name.encode() + b"\ndata: " + _json_bytes(frame) + b"\n\n")
                sequence += 1
            self._image_done.add(ident)
        if frames:
            body["sequence_number"] = sequence
        return frames

    def feed(self, chunk: bytes):
        offset = 0
        while offset < len(chunk):
            if self._skip_lf:
                self._skip_lf = False
                if chunk[offset] == 10:
                    offset += 1
                    continue
            ending = _NEWLINE.search(chunk, offset)
            stop = ending.start() if ending is not None else len(chunk)
            self._size += stop - offset + (1 if ending is not None else 0)
            if self._size > self.max_event_bytes:
                raise ProxyError(502, "event_too_large")
            self._line.extend(chunk[offset:stop])
            if ending is None:
                return
            self._skip_lf = chunk[stop] == 13
            raw = bytes(self._line)
            self._line.clear()
            if self._first_line:
                raw = raw.removeprefix(b"\xef\xbb\xbf")
                self._first_line = False
            line = raw.decode("utf-8")
            offset = stop + 1
            if line:
                self._lines.append(line)
                continue
            lines, self._lines = self._lines, []
            self._size = 0
            if lines:
                event = self._event(lines)
                if event[1]:
                    self.terminal_tail_bytes = len(chunk) - offset
                yield event

    def error_event(self, code: str) -> bytes:
        if code not in _MESSAGES:
            code = "invalid_response"
        return b"event: error\ndata: " + _json_bytes({
            "type": "error", "code": code, "message": _MESSAGES[code],
            "param": None, "sequence_number": self.sequence_number + 1,
        }) + b"\n\n"

    def _event(self, lines: list[str]) -> tuple[bytes, bool]:
        data: list[str] = []
        fields: list[tuple[str, str, str]] = []
        event_type = ""
        for line in lines:
            name, separator, value = line.partition(":")
            value = value.removeprefix(" ") if separator else ""
            fields.append((name, value, line))
            if name == "data":
                data.append(value)
            elif name == "event":
                event_type = value
        if not data:
            return ("\n".join(lines) + "\n\n").encode("utf-8"), False
        raw_data = "\n".join(data)
        # A compatibility sentinel is not a typed Responses terminal event.
        if raw_data.strip() == "[DONE]":
            raise ProxyError(502, "stream_incomplete")
        body = json.loads(raw_data, object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant, parse_float=_finite_float)
        if not isinstance(body, dict) or not isinstance(body.get("type"), str) or not body["type"]:
            raise ProxyError(502, "invalid_response")
        kind = body["type"]
        if event_type not in ("", "message", kind):
            raise ProxyError(502, "invalid_response")
        sequence = body.get("sequence_number")
        response = body.get("response")
        if observes_search(body):
            self.saw_search = True
            if self.quota is not None:
                self.quota.saw_search = True
        if self.background_capture is not None:
            self.background_capture.event(body)
        if kind in _TERMINAL:
            if (not isinstance(response, dict) or response.get("object") != "response"
                    or not isinstance(response.get("id"), str) or not response["id"]
                    or response.get("status") != _TERMINAL[kind]
                    or not isinstance(response.get("model"), str) or not response["model"]
                    or not isinstance(response.get("output"), list)):
                raise ProxyError(502, "invalid_response")
            if self.background_finalizer is not None:
                self._pending_terminal_response = dict(response)
            if self.quota is not None:
                self.quota.terminal(response)
        prefix = self._image_events(body) if self.codex_images else []
        if kind != "keepalive" and type(body.get("sequence_number")) is int:
            self.sequence_number = max(self.sequence_number, body["sequence_number"])
        if isinstance(response, dict):
            if response.get("object") == "response" and "model" in response:
                response["model"] = self.public_model
            if response.get("error") is not None:
                response["error"] = {"code": "upstream_error", "message": _MESSAGES["upstream_error"]}
        if body.get("error") is not None:
            body["error"] = {"code": "upstream_error", "message": _MESSAGES["upstream_error"]}
        is_error = kind == "error"
        is_failure = kind == "response.failed"
        if is_error:
            if self.quota is not None:
                self.quota.waive()
            # Upstream error extensions and free-form text are never reflected.
            body = {"type": "error", "code": "upstream_error", "message": _MESSAGES["upstream_error"], "param": None}
            if type(sequence) is int and sequence >= 0:
                body["sequence_number"] = sequence
        elif is_failure:
            # Preserve the typed failed response, not free-form error extensions.
            body = {"type": kind, "response": response}
            if type(sequence) is int and sequence >= 0:
                body["sequence_number"] = sequence
        if self.usage_capture is not None:
            try:
                self.usage_capture.event(body)
            except Exception:
                pass  # Statistics must not interrupt the protocol stream.
        encoded = _json_bytes(body)
        if self.route_capture is not None:
            self.route_capture.event(body)
        output: list[bytes] = []
        emitted_data = False
        for name, value, line in fields:
            if name == "data":
                if not emitted_data:
                    output.append(b"data: " + encoded)
                    emitted_data = True
            elif is_error or is_failure:
                # Keep useful control metadata, never arbitrary error comments.
                if name == "event":
                    output.append(b"event: " + kind.encode("utf-8"))
                elif name == "id" and re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value) and self.api_key not in value:
                    output.append(line.encode("utf-8"))
                elif name == "retry" and re.fullmatch(r"[0-9]{1,8}", value) and self.api_key not in value:
                    output.append(line.encode("utf-8"))
            else:
                output.append(line.encode("utf-8"))
        if kind in _TERMINAL or is_error:
            self.terminal_outcome = _TERMINAL.get(kind, "failed")
            self.terminal_error_code = "upstream_error" if is_error or is_failure else None
        return b"".join([*prefix, b"\n".join(output), b"\n\n"]), kind in _TERMINAL or is_error


class OwnedStream:
    """Closeable async iterator, including before the first downstream read."""

    def __init__(self, client: httpx.AsyncClient, response: httpx.Response, public_model: str,
                 api_key: str, idle_timeout_seconds: float, max_event_bytes: int, release: Callable[[], None],
                 headers: dict[str, str], *, send_timeout_seconds: float, quota=None):
        self.status_code = response.status_code
        self.headers = headers
        self.idle_timeout_seconds = idle_timeout_seconds
        self.send_timeout_seconds = send_timeout_seconds
        self._client = client
        self._response = response
        self._release = release
        self._closed = False
        self._terminal = False
        self.outcome: str | None = None
        self.error_code: str | None = None
        self._decoder = SSEDecoder(public_model, api_key, max_event_bytes, quota=quota)
        self._chunks = self._response.aiter_bytes()
        self._events = self._read_events()

    def __aiter__(self):
        return self

    async def _read_events(self):
        while True:
            try:
                # Each received chunk (including heartbeats and partial SSE frames)
                # starts a new idle window. Downstream backpressure is timed separately.
                async with asyncio.timeout(self.idle_timeout_seconds):
                    chunk = await anext(self._chunks)
            except StopAsyncIteration:
                return
            for event in self._decoder.feed(chunk):
                if event[1] and self._decoder.quota is not None:
                    # Commit before forwarding the terminal event (or any continuation I/O).
                    await self._decoder.quota.finish()
                if event[1] and self._decoder.background_finalizer is not None and self._decoder._pending_terminal_response is not None:
                    raw_response, self._decoder._pending_terminal_response = self._decoder._pending_terminal_response, None
                    await self._decoder.background_finalizer(raw_response, self._decoder.saw_search)
                if self._decoder.background_capture is not None:
                    await self._decoder.background_capture.commit()
                if self._decoder.route_capture is not None:
                    await self._decoder.route_capture.commit()
                yield event

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        if self._terminal:
            # The previous iteration already delivered the terminal event. Keep
            # ownership/admission until EOF or bounded cleanup, without a detached
            # task that could outlive the ASGI request or service shutdown.
            await self._drain_and_close()
            raise StopAsyncIteration
        try:
            body, terminal = await anext(self._events)
            if terminal:
                self.outcome = self._decoder.terminal_outcome
                self.error_code = self._decoder.terminal_error_code
                self._terminal = True
                if self.outcome not in {"completed", "incomplete"}:
                    await self.aclose()
            return body
        except StopAsyncIteration:
            code = "stream_incomplete"
        except asyncio.CancelledError:
            self.outcome, self.error_code = "cancelled", "cancelled"
            await self.aclose()
            raise
        except (TimeoutError, httpx.TimeoutException):
            code = "timeout"
        except httpx.RequestError as error:
            code = "tls_certificate" if is_certificate_error(error) else "network"
        except ProxyError as error:
            code = error.code
        except (ValueError, TypeError, OverflowError, RecursionError):
            code = "invalid_response"
        if code in UPSTREAM_FAILURES and self._decoder.quota is not None:
            self._decoder.quota.waive()
        if self._decoder.usage_capture is not None:
            self._decoder.usage_capture.stream_failure(code)
        self.outcome, self.error_code = "failed", code
        await self.aclose()
        return self._decoder.error_event(code)

    async def _drain_and_close(self) -> None:
        try:
            # Do not parse/forward trailing events or change already-committed
            # usage and continuation state. Include bytes in the terminal chunk.
            remaining = _DRAIN_MAX_BYTES - self._decoder.terminal_tail_bytes
            if remaining < 0:
                return
            async with asyncio.timeout(_DRAIN_TIMEOUT_SECONDS):
                while True:
                    try:
                        chunk = await anext(self._chunks)
                    except StopAsyncIteration:
                        return
                    remaining -= len(chunk)
                    if remaining < 0:
                        return
        except (TimeoutError, httpx.HTTPError):
            pass  # Completion was delivered; failed reuse must not rewrite it.
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        with anyio.CancelScope(shield=True):
            try:
                await self._response.aclose()
            finally:
                try:
                    await self._client.aclose()
                finally:
                    try:
                        await self._events.aclose()
                        await self._chunks.aclose()
                    finally:
                        self._release()
                        if self._decoder.quota is not None:
                            await self._decoder.quota.finish()
