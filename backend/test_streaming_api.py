"""Streaming API acceptance using gated mock upstreams and actual ASGI messages."""
from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from starlette.requests import Request

from backend.proxy import BusinessProxy, ProxySettings
from backend.test_access_api import AccessApiFixture, main


def sse(event_type, *, event_id=None, **fields):
    prefix = f"event: {event_type}\n"
    if event_id is not None:
        prefix += f"id: {event_id}\n"
    return (prefix + "data: " + json.dumps({"type": event_type, **fields}, ensure_ascii=False) + "\n\n").encode()


def response_event(event_type="response.completed", *, model="up-a-sol", response_id="resp_synthetic", **extra):
    status = {"response.created": "in_progress", "response.completed": "completed",
              "response.failed": "failed", "response.incomplete": "incomplete"}[event_type]
    return sse(event_type, sequence_number=0 if status == "in_progress" else 5, response={
        "id": response_id, "object": "response", "model": model, "status": status,
        "output": [], **extra,
    })


def data_events(raw):
    result = []
    for frame in raw.decode().replace("\r\n", "\n").split("\n\n"):
        lines = [line[5:].lstrip(" ") for line in frame.split("\n") if line.startswith("data:")]
        if lines and "\n".join(lines) != "[DONE]":
            result.append(json.loads("\n".join(lines)))
    return result


class SyntheticStream(httpx.AsyncByteStream):
    def __init__(self, producer):
        self.producer = producer
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()
        self.finished = asyncio.Event()

    async def __aiter__(self):
        self.entered.set()
        try:
            async for chunk in self.producer():
                yield chunk
        finally:
            self.finished.set()

    async def aclose(self):
        self.closed.set()


class AsgiExchange:
    """Capture send calls immediately; unlike ASGITransport, never buffer the stream."""

    def __init__(self, app, body, *, key="synthetic-client-key-a", spec_version="2.3", headers=(),
                 send_delay=0, block_body=False):
        self.disconnected = asyncio.Event()
        self.changed = asyncio.Queue()
        self.messages = []
        self.sent_request = False
        self.send_delay = send_delay
        self.block_body = block_body
        self.body = json.dumps(body).encode()
        self.scope = {
            "type": "http", "http_version": "1.1", "asgi": {"version": "3.0", "spec_version": spec_version},
            "method": "POST", "scheme": "https", "path": "/v1/responses", "raw_path": b"/v1/responses",
            "query_string": b"", "root_path": "", "server": ("console.example.test", 443),
            "client": ("127.0.0.1", 43210),
            "headers": [(b"host", b"console.example.test"), (b"content-type", b"application/json"),
                        (b"authorization", f"Bearer {key}".encode()), *headers],
        }
        self.task = asyncio.create_task(app(self.scope, self.receive, self.send))

    async def receive(self):
        if not self.sent_request:
            self.sent_request = True
            return {"type": "http.request", "body": self.body, "more_body": False}
        await self.disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        if self.block_body and message["type"] == "http.response.body":
            await asyncio.Future()
        if self.send_delay:
            await asyncio.sleep(self.send_delay)
        self.messages.append(dict(message))
        self.changed.put_nowait(None)

    @property
    def content(self):
        return b"".join(message.get("body", b"") for message in self.messages
                        if message["type"] == "http.response.body")

    @property
    def start(self):
        return next((message for message in self.messages if message["type"] == "http.response.start"), None)

    async def wait_for(self, predicate):
        async def poll():
            while not predicate():
                await self.changed.get()
        await asyncio.wait_for(poll(), timeout=2)

    async def finish(self):
        await asyncio.wait_for(asyncio.shield(self.task), timeout=2)

    async def close(self):
        if not self.task.done():
            self.disconnected.set()
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


class StreamingApiTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        default_key, self.token = self.access.create_key({
            "name": "甲流式调用", "provider_ids": ["alpha"], "model_ids": [],
            "auto_enabled": True, "policy_id": "policy-alpha", "enabled": True,
        }, self.access.revision)
        second_key, self.second_token = self.access.create_key({
            "name": "乙流式调用", "provider_ids": ["beta"], "model_ids": ["sol-b"],
            "auto_enabled": False, "policy_id": None, "enabled": True,
        }, self.access.revision)
        self.streams = []
        self.install_proxy(self.upstream)

    def install_proxy(self, handler, *, timeout=120, stream_idle_timeout=300, max_concurrent=1):
        self.proxy = BusinessProxy(ProxySettings(base_url="https://business.example.test/v1",
            policy_upstreams={"hermes-auto": "https://hermes.example.test/v1"}, timeout_seconds=timeout,
            stream_idle_timeout_seconds=stream_idle_timeout),
            transport=httpx.MockTransport(handler), max_concurrent=max_concurrent)
        self.stack.enter_context(patch.object(main, "PROXY", self.proxy))

    def stream_response(self, producer):
        stream = SyntheticStream(producer)
        self.streams.append(stream)
        return httpx.Response(200, stream=stream, headers={"Content-Type": "text/event-stream",
            "X-Request-ID": "req_1234567890abcdef", "Set-Cookie": "private-upstream-cookie=value"})

    def upstream(self, request):
        self.calls.append(request)
        model = json.loads(request.content)["model"]
        async def chunks():
            yield response_event("response.created", model=model)
            yield response_event(model=model)
        return self.stream_response(chunks)

    def exchange(self, body=None, **kwargs):
        kwargs.setdefault("key", self.token)
        exchange = AsgiExchange(main.app, body or {"model": "alpha--sol-a", "input": "example", "stream": True}, **kwargs)
        self.addAsyncCleanup(exchange.close)
        return exchange

    async def test_first_event_reaches_client_before_upstream_finishes(self):
        release = asyncio.Event()
        async def chunks():
            yield response_event("response.created")
            await release.wait()
            yield response_event()
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange()
        await exchange.wait_for(lambda: b"response.created" in exchange.content)
        self.assertFalse(release.is_set())
        self.assertFalse(exchange.task.done())
        self.assertFalse(self.streams[0].closed.is_set())
        self.assertEqual(exchange.start["status"], 200)
        self.assertNotIn(b"response.completed", exchange.content)
        release.set()
        await exchange.finish()
        self.assertEqual([item["type"] for item in data_events(exchange.content)],
                         ["response.created", "response.completed"])
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())

    async def test_terminal_reaches_client_before_eof_cleanup_without_detached_work(self):
        release = asyncio.Event()
        async def chunks():
            yield response_event()
            await release.wait()
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange()
        await exchange.wait_for(lambda: b"response.completed" in exchange.content)
        self.assertFalse(release.is_set())
        self.assertFalse(self.streams[0].closed.is_set())
        self.assertTrue(self.proxy._slots.locked())
        await exchange.finish()  # Bounded drain must finish even without EOF.
        self.assertEqual([item["type"] for item in data_events(exchange.content)], ["response.completed"])
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertTrue(self.streams[0].finished.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual(len(self.calls), 1)

    async def test_disconnect_after_terminal_cancels_cleanup_and_releases_capacity(self):
        release = asyncio.Event()
        async def chunks():
            yield response_event()
            await release.wait()
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange()
        await exchange.wait_for(lambda: b"response.completed" in exchange.content)
        exchange.disconnected.set()
        await exchange.finish()
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertTrue(self.streams[0].finished.is_set())
        self.assertEqual(self.proxy._slots._value, 1)
        self.assertEqual(len(self.calls), 1)

    async def test_tools_images_model_mapping_and_request_fields_are_preserved(self):
        events = [
            response_event("response.created", model="up-a-sol"),
            sse("response.function_call_arguments.delta", event_id="evt_synthetic", sequence_number=1,
                item_id="fc_synthetic", output_index=0, delta='{"city":"北'),
            sse("response.function_call_arguments.delta", sequence_number=2,
                item_id="fc_synthetic", output_index=0, delta='京"}'),
            sse("response.image_generation_call.partial_image", sequence_number=3, item_id="img_synthetic",
                output_index=1, partial_image_index=0, partial_image_b64="c3ludGhldGlj", model="tool-model"),
            response_event(model="up-a-sol", output=[{"type": "image_generation_call", "id": "img_synthetic",
                "status": "completed", "result": "c3ludGhldGlj", "model": "tool-model"}],
                usage={"input_tokens": 3, "output_tokens": 5}),
        ]
        async def chunks():
            raw = b"".join(events).replace(b"\n", b"\r\n")
            for offset in range(0, len(raw), 7):
                yield raw[offset:offset + 7]
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        body = {"model": "自动优选", "policy": "policy-alpha", "allowed_models": ["alpha--sol-a"], "stream": True,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "检视此项工作的范围"},
                {"type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj"}]}],
            "reasoning": {"effort": "xhigh"}, "tools": [{"type": "image_generation"}],
            "vendor_extension": {"retain": True}, "store": False}
        exchange = self.exchange(body)
        await exchange.finish()
        self.assertEqual(exchange.start["status"], 200, exchange.content)
        sent = json.loads(self.calls[-1].content)
        expected = {key: value for key, value in body.items() if key not in {"policy", "allowed_models"}}
        expected["model"] = "up-a-sol"
        self.assertEqual(sent, expected)
        decoded = data_events(exchange.content)
        self.assertEqual(decoded[0]["response"]["model"], "自动优选")
        self.assertEqual(decoded[-1]["response"]["model"], "自动优选")
        self.assertEqual(decoded[1]["delta"] + decoded[2]["delta"], '{"city":"北京"}')
        self.assertIn(b"id: evt_synthetic", exchange.content)
        self.assertEqual(decoded[3]["partial_image_b64"], "c3ludGhldGlj")
        self.assertEqual(decoded[3]["model"], "tool-model")
        self.assertEqual(decoded[-1]["response"]["output"][0]["model"], "tool-model")
        self.assertEqual(decoded[-1]["response"]["usage"], {"input_tokens": 3, "output_tokens": 5})
        headers = dict(exchange.start["headers"])
        self.assertIn(b"text/event-stream", headers[b"content-type"])
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertNotIn(b"set-cookie", headers)
        self.assertNotIn(b"content-length", headers)
        self.assertEqual(self.classify.await_count, 1)

    async def test_upstream_errors_before_stream_are_safe_http_errors(self):
        for status in (401, 429, 302):
            with self.subTest(status=status):
                self.calls.clear()
                def upstream(request):
                    self.calls.append(request)
                    return httpx.Response(status, json={"error": {"message": "synthetic-client-key-a private-task"}},
                        headers={"Location": "https://untrusted.example/", "Retry-After": "5"})
                self.install_proxy(upstream)
                exchange = self.exchange()
                await exchange.finish()
                self.assertEqual(exchange.start["status"], 502 if status == 302 else status)
                self.assertNotIn(b"synthetic-client-key-a", exchange.content)
                self.assertNotIn(b"private-task", exchange.content)
                self.assertEqual([call.method for call in self.calls], ["POST"])
                self.assertFalse(self.proxy._slots.locked())
        self.classify.assert_not_awaited()

    async def test_midstream_failure_is_safe_error_without_replay(self):
        async def chunks():
            yield response_event("response.created")
            yield sse("response.output_text.delta", sequence_number=1, delta="synthetic-answer",
                      item_id="msg_synthetic", output_index=0, content_index=0)
            raise httpx.ReadError("synthetic-client-key-a private-task")
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange({"model": "自动优选", "input": "检视此项工作的范围", "stream": True})
        await exchange.finish()
        self.assertEqual(exchange.start["status"], 200)
        decoded = data_events(exchange.content)
        self.assertEqual(decoded[-1]["type"], "error")
        self.assertNotIn("response.completed", [item["type"] for item in decoded])
        self.assertNotIn(b"private-task", exchange.content)
        self.assertNotIn(b"synthetic-client-key-a", exchange.content)
        self.assertIn(b"synthetic-answer", exchange.content)
        self.assertEqual([call.method for call in self.calls], ["POST"])
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.classify.assert_awaited_once()

    async def test_premature_eof_does_not_synthesize_completion(self):
        async def chunks():
            yield response_event("response.created")
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange()
        await exchange.finish()
        types = [item["type"] for item in data_events(exchange.content)]
        self.assertEqual(types[-1], "error")
        self.assertNotIn("response.completed", types)
        self.assertEqual([call.method for call in self.calls], ["POST"])
        self.assertTrue(self.streams[0].closed.is_set())

    async def test_concurrent_streams_keep_keys_and_output_isolated(self):
        both_started = asyncio.Event()
        count = 0
        def upstream(request):
            self.calls.append(request)
            if request.method == "GET":
                return self.catalog()
            suffix = "a" if request.url.host == "alpha.example.test" else "b"
            async def chunks():
                nonlocal count
                count += 1
                if count == 2:
                    both_started.set()
                yield response_event("response.created", response_id=f"resp_{suffix}")
                await both_started.wait()
                yield sse("response.output_text.delta", sequence_number=1, delta=f"answer-{suffix}",
                          item_id=f"msg_{suffix}", output_index=0, content_index=0)
                yield response_event(response_id=f"resp_{suffix}")
            return self.stream_response(chunks)
        self.install_proxy(upstream, max_concurrent=2)
        left = self.exchange(key=self.token)
        right = self.exchange({"model": "beta--sol-b", "input": "example", "stream": True}, key=self.second_token)
        await asyncio.gather(left.finish(), right.finish())
        self.assertIn(b"answer-a", left.content)
        self.assertNotIn(b"answer-b", left.content)
        self.assertIn(b"answer-b", right.content)
        self.assertNotIn(b"answer-a", right.content)
        self.assertEqual(sorted(call.headers["authorization"] for call in self.calls if call.method == "POST"),
                         ["Bearer synthetic-provider-alpha-secret", "Bearer synthetic-provider-beta-secret"])
        self.assertTrue(all(stream.closed.is_set() for stream in self.streams))

    async def test_disconnect_before_first_event_and_during_stream_closes_upstream(self):
        for first_event, spec in ((False, "2.3"), (True, "2.3"), (False, "2.4"), (True, "2.4")):
            with self.subTest(first_event=first_event, asgi_spec=spec):
                blocked = asyncio.Event()
                async def chunks():
                    if first_event:
                        yield response_event("response.created")
                    blocked.set()
                    await asyncio.Future()
                def upstream(request):
                    self.calls.append(request)
                    return self.stream_response(chunks)
                self.install_proxy(upstream)
                exchange = self.exchange(spec_version=spec)
                await asyncio.wait_for(blocked.wait(), 2)
                if first_event:
                    await exchange.wait_for(lambda: b"response.created" in exchange.content)
                exchange.disconnected.set()
                await exchange.finish()
                self.assertTrue(self.streams[-1].closed.is_set())
                self.assertFalse(self.proxy._slots.locked())
                self.assertNotIn(b"response.completed", exchange.content)

    async def test_application_cancellation_closes_stream_without_replay(self):
        blocked = asyncio.Event()
        async def chunks():
            yield response_event("response.created")
            blocked.set()
            await asyncio.Future()
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange(spec_version="2.4")
        await asyncio.wait_for(blocked.wait(), 2)
        await exchange.wait_for(lambda: b"response.created" in exchange.content)
        exchange.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await exchange.task
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual([request.method for request in self.calls], ["POST"])
        self.assertNotIn(b"response.completed", exchange.content)

    async def test_send_failure_before_body_iteration_closes_opened_upstream(self):
        async def receive():
            await asyncio.Future()

        scope = {"type": "http", "http_version": "1.1", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "POST", "scheme": "https", "path": "/v1/responses", "query_string": b"",
            "server": ("console.example.test", 443),
            "headers": [(b"authorization", f"Bearer {self.token}".encode())]}
        response = await main.create_response(main.ResponsesRequest(model="alpha--sol-a", input="example", stream=True),
                                              Request(scope, receive=receive))
        self.assertEqual(len(self.streams), 1)
        self.assertFalse(self.streams[0].entered.is_set())

        async def failed_send(message):
            raise RuntimeError("synthetic disconnected sender")

        with self.assertRaises((RuntimeError, BaseExceptionGroup)):
            await response(scope, receive, failed_send)
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.streams[0].entered.is_set())
        self.assertFalse(self.proxy._slots.locked())

    async def test_blocked_sender_timeout_closes_unconsumed_upstream(self):
        async def receive():
            await asyncio.Future()

        scope = {"type": "http", "http_version": "1.1", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": "POST", "scheme": "https", "path": "/v1/responses", "query_string": b"",
            "server": ("console.example.test", 443),
            "headers": [(b"authorization", f"Bearer {self.token}".encode())]}
        response = await main.create_response(main.ResponsesRequest(model="alpha--sol-a", input="example", stream=True),
                                              Request(scope, receive=receive))
        response.upstream.send_timeout_seconds = .02
        sending = asyncio.Event()
        send_cancelled = asyncio.Event()

        async def blocked_send(message):
            sending.set()
            try:
                await asyncio.Future()
            finally:
                send_cancelled.set()

        await asyncio.wait_for(response(scope, receive, blocked_send), timeout=1)
        self.assertTrue(sending.is_set())
        self.assertTrue(send_cancelled.is_set())
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.streams[0].entered.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual([request.method for request in self.calls], ["POST"])

    async def test_disconnect_racing_opened_response_closes_before_handoff(self):
        async def waiting_receive():
            await asyncio.Future()

        scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
            "path": "/v1/responses", "query_string": b"", "server": ("console.example.test", 443),
            "headers": [(b"authorization", f"Bearer {self.token}".encode())]}
        response = await main.create_response(main.ResponsesRequest(model="alpha--sol-a", input="example", stream=True),
                                              Request(scope, receive=waiting_receive))

        async def opened_response():
            return response

        async def disconnected_receive():
            return {"type": "http.disconnect"}

        with self.assertRaises(HTTPException) as caught:
            await main._run_connected(opened_response(), Request(scope, receive=disconnected_receive))
        self.assertEqual(caught.exception.status_code, 499)
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.streams[0].entered.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual([request.method for request in self.calls], ["POST"])

    async def test_last_event_id_replay_is_rejected_without_upstream_calls(self):
        exchange = self.exchange(headers=[(b"last-event-id", b"evt_synthetic_previous")])
        await exchange.finish()
        self.assertEqual(exchange.start["status"], 501)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_invalid_virtual_key_does_not_classify_or_open_business_stream(self):
        exchange = self.exchange({"model": "自动优选", "input": "检视此项工作的范围", "stream": True}, key="sk-auto-invalid")
        await exchange.finish()
        self.assertEqual(exchange.start["status"], 401)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.streams, [])
        self.classify.assert_not_awaited()

    async def test_stream_timeout_sends_error_and_releases_connection(self):
        async def chunks():
            yield response_event("response.created")
            await asyncio.Future()
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream, stream_idle_timeout=0.05)
        exchange = self.exchange()
        await exchange.finish()
        self.assertEqual(exchange.start["status"], 200)
        decoded = data_events(exchange.content)
        self.assertEqual(decoded[-1]["type"], "error")
        self.assertIn("timeout", json.dumps(decoded[-1]))
        self.assertNotIn("response.completed", [event["type"] for event in decoded])
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual([request.method for request in self.calls], ["POST"])

    async def test_active_long_stream_reaches_client_without_total_deadline(self):
        async def chunks():
            yield response_event("response.created")
            for _ in range(10):
                await asyncio.sleep(.03)
                yield sse("response.output_text.delta", delta="part")
            yield response_event()

        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)

        self.install_proxy(upstream, timeout=.1, stream_idle_timeout=.2)
        exchange = self.exchange()
        await exchange.finish()
        decoded = data_events(exchange.content)
        self.assertEqual(decoded[-1]["type"], "response.completed")
        self.assertEqual(sum(item["type"] == "response.output_text.delta" for item in decoded), 10)
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual(len(self.calls), 1)

    async def test_downstream_progress_has_separate_per_write_timeout(self):
        self.install_proxy(self.upstream, timeout=.2, stream_idle_timeout=.03)
        exchange = self.exchange(send_delay=.08)
        await exchange.finish()
        self.assertEqual(data_events(exchange.content)[-1]["type"], "response.completed")
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual(len(self.calls), 1)

    async def test_blocked_body_send_closes_upstream_without_replay(self):
        self.install_proxy(self.upstream, timeout=.03)
        exchange = self.exchange(block_body=True)
        await exchange.finish()
        self.assertEqual(exchange.start["status"], 200)
        self.assertEqual(exchange.content, b"")
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.assertEqual(len(self.calls), 1)

    async def test_upstream_failed_event_keeps_terminal_type_but_sanitizes_error(self):
        async def chunks():
            yield response_event("response.created")
            yield response_event("response.failed", error={"code": "private-task", "message": "synthetic-client-key-a"})
            yield sse("response.output_text.delta", sequence_number=9, delta="must-not-forward-after-terminal")
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        exchange = self.exchange()
        await exchange.finish()
        decoded = data_events(exchange.content)
        self.assertEqual(decoded[-1]["type"], "response.failed")
        self.assertEqual(decoded[-1]["response"]["status"], "failed")
        self.assertEqual(decoded[-1]["response"]["model"], "alpha--sol-a")
        for secret in (b"private-task", b"synthetic-client-key-a", b"must-not-forward-after-terminal"):
            self.assertNotIn(secret, exchange.content)
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())

    async def test_cancelled_automatic_stream_does_not_publish_tool_affinity(self):
        waiting = asyncio.Event()
        item = {"type": "function_call", "call_id": "cancelled-call", "name": "synthetic_tool", "arguments": "{}"}
        async def chunks():
            yield sse("response.output_item.done", item=item)
            await waiting.wait()
            yield response_event(output=[item])
        def upstream(request):
            self.calls.append(request)
            return self.stream_response(chunks)
        self.install_proxy(upstream)
        inputs = [{"role": "user", "content": "inspect synthetic task"}]
        exchange = self.exchange({"model": "自动优选", "input": inputs, "stream": True})
        await exchange.wait_for(lambda: b"cancelled-call" in exchange.content)
        await exchange.close()
        self.assertTrue(self.streams[0].closed.is_set())
        self.assertFalse(self.proxy._slots.locked())
        self.classify.reset_mock()
        followup = self.exchange({"model": "自动优选", "input": inputs + [item, {
            "type": "function_call_output", "call_id": "cancelled-call", "output": "done"}], "stream": True})
        await followup.finish()
        self.assertEqual(followup.start["status"], 409)
        self.assertEqual(len(self.calls), 1)
        self.classify.assert_not_awaited()

    async def test_stream_still_rejects_background_and_stateful_continuations(self):
        for extra in ({"previous_response_id": "resp_other_user"}, {"conversation": "conv_other_user"},
                      {"background": True}):
            with self.subTest(extra=extra):
                exchange = self.exchange({"model": "alpha--sol-a", "input": "example", "stream": True, **extra})
                await exchange.finish()
                self.assertEqual(exchange.start["status"], 501)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
