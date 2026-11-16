"""Streaming transport tests: synthetic events and mock HTTP only."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from backend.proxy import BusinessProxy, ProxyError, ProxySettings, load_settings


def event(kind, **values):
    return b"event: " + kind.encode() + b"\ndata: " + json.dumps({"type": kind, **values}, ensure_ascii=False).encode() + b"\n\n"


def terminal(kind="response.completed", **extra):
    return event(kind, sequence_number=7, response={
        "id": "resp_synthetic", "object": "response", "model": "upstream-sol",
        "status": kind.split(".")[1], "output": [], **extra,
    })


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, gate=None, fail=None):
        self.chunks, self.gate, self.fail = chunks, gate, fail
        self.closed = False
        self.reads = 0
        self.delay = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk
        if self.gate is not None:
            await self.gate.wait()
        if self.fail is not None:
            raise self.fail

    async def aclose(self):
        self.closed = True


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    def make_proxy(self, chunks, **settings):
        self.calls = []
        self.stream = Chunks(chunks)

        async def handler(request):
            self.calls.append(request)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=self.stream)

        return BusinessProxy(ProxySettings(base_url="https://business.example.test", **settings),
                             transport=httpx.MockTransport(handler), max_concurrent=1, queue_timeout=0)

    async def open(self, proxy):
        return await proxy.open_stream(proxy.base_url("dev-auto"), "synthetic-business-key",
                                       {"model": "upstream-sol", "input": "synthetic task", "stream": True}, "dev-auto")

    async def test_forwards_incrementally_before_upstream_has_finished(self):
        proxy = self.make_proxy([event("response.output_text.delta", delta="first", sequence_number=1)])
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        first = await asyncio.wait_for(anext(stream), 0.2)
        self.assertIn(b'"delta":"first"', first)
        self.assertFalse(self.stream.closed)
        self.assertTrue(proxy._slots.locked())
        await stream.aclose()
        self.assertTrue(self.stream.closed)
        self.assertFalse(proxy._slots.locked())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].headers["Accept"], "text/event-stream")

    async def test_chunked_utf8_crlf_multiline_and_control_fields(self):
        raw = ('\ufeff: heartbeat\r\n\r\nid: evt_12\r\nretry: 3000\r\nevent: message\r\n'
               'data: {"type":"response.output_text.delta",\r\n'
               'data: "delta":"你好", "sequence_number":2}\r\n\r\n').encode()
        raw += terminal().replace(b"\n", b"\r")
        proxy = self.make_proxy([raw[i:i + 1] for i in range(len(raw))])
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertIn(b": heartbeat\n\n", output)
        self.assertIn(b"id: evt_12\nretry: 3000", output)
        self.assertIn('"delta":"你好"'.encode(), output)
        self.assertIn(b'"model":"dev-auto"', output)
        self.assertNotIn(b"upstream-sol", output)
        self.assertTrue(self.stream.closed)

    async def test_tools_images_and_unknown_fields_are_preserved(self):
        tool = event("response.function_call_arguments.delta", sequence_number=2,
                     delta='{"text":"partial', item_id="fc_synthetic", output_index=0, future={"kept": True})
        image = event("response.image_generation_call.partial_image", sequence_number=3,
                      partial_image_index=0, partial_image_b64="c3ludGhldGlj", model="nested-image-model")
        vendor = event("vendor.custom", response={"object": "tool_result", "model": "vendor-tool-model"})
        proxy = self.make_proxy([tool + image + vendor + terminal(output=[{"type": "function_call", "model": "nested-tool"}])])
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        for expected in [b"partial_image_b64", b"c3ludGhldGlj", b"nested-image-model", b"nested-tool", b"vendor-tool-model", b'"kept":true']:
            self.assertIn(expected, output)

    async def test_terminal_is_delivered_before_bounded_eof_cleanup(self):
        proxy = self.make_proxy([terminal()])
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        result = await asyncio.wait_for(anext(stream), .2)
        self.assertIn(b"response.completed", result)
        self.assertFalse(self.stream.closed)
        self.assertTrue(proxy._slots.locked())
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), .5)
        self.assertTrue(self.stream.closed)
        self.assertFalse(proxy._slots.locked())
        self.assertEqual(stream.outcome, "completed")
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)

    async def test_cancel_during_drain_closes_and_releases_once(self):
        proxy = self.make_proxy([terminal()])
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        await anext(stream)
        cleanup = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        self.assertTrue(proxy._slots.locked())
        cleanup.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cleanup
        await stream.aclose()
        self.assertTrue(self.stream.closed)
        self.assertEqual(proxy._slots._value, 1)

    async def test_explicit_close_after_terminal_does_not_wait_for_drain(self):
        proxy = self.make_proxy([terminal()])
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        await anext(stream)
        await asyncio.wait_for(stream.aclose(), .05)
        self.assertTrue(self.stream.closed)
        self.assertEqual(proxy._slots._value, 1)

    async def test_drain_ignores_tail_without_rewriting_completion(self):
        for chunks in ([terminal(), b"data: [DONE]\n\n"], [terminal() + b"private tail"]):
            with self.subTest(chunks=chunks):
                proxy = self.make_proxy(chunks)
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b"response.completed", output)
                self.assertNotIn(b"[DONE]", output)
                self.assertNotIn(b"private tail", output)
                self.assertEqual(stream.outcome, "completed")
                self.assertIsNone(stream.error_code)
                self.assertTrue(self.stream.closed)

    async def test_drain_byte_limit_includes_terminal_chunk_tail(self):
        for chunks in ([terminal(), b"x" * 65, b"unread"],
                       [terminal() + b"x" * 65, b"unread"]):
            with self.subTest(chunks=chunks), patch("backend.streaming._DRAIN_MAX_BYTES", 64):
                proxy = self.make_proxy(chunks)
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b"response.completed", output)
                self.assertNotIn(b"unread", output)
                self.assertEqual(self.stream.reads, len(chunks) - 1)
                self.assertEqual(stream.outcome, "completed")
                self.assertTrue(self.stream.closed)
                self.assertFalse(proxy._slots.locked())

    async def test_drain_network_error_does_not_rewrite_completed_result(self):
        proxy = self.make_proxy([terminal()])
        self.stream.fail = httpx.ReadError("synthetic private error")
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertIn(b"response.completed", output)
        self.assertNotIn(b"error", output)
        self.assertEqual(stream.outcome, "completed")
        self.assertTrue(self.stream.closed)
        self.assertFalse(proxy._slots.locked())

    async def test_truncated_or_done_only_stream_never_fakes_completion(self):
        for chunks in [[], [event("response.output_text.delta", delta="part")], [b"data: [DONE]\n\n"],
                       [terminal()[:-2]], [b": ping\n\n"]]:
            with self.subTest(chunks=chunks):
                proxy = self.make_proxy(chunks)
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b'"code":"stream_incomplete"', output)
                self.assertNotIn(b"response.completed", output)
                self.assertTrue(self.stream.closed)

    async def test_error_events_are_sanitized_without_replay(self):
        secret = "synthetic-business-key private-task"
        payloads = [event("error", code=secret, message=secret, param=secret, extra=secret, sequence_number=3),
                    terminal("response.failed", error={"message": secret, "code": secret}),
                    terminal("response.incomplete", error={"message": secret})]
        for payload in payloads:
            with self.subTest(payload=payload):
                proxy = self.make_proxy([payload])
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertNotIn(secret.encode(), output)
                self.assertIn(b"upstream_error", output)
                self.assertEqual(len(self.calls), 1)

    async def test_malformed_frames_produce_safe_error(self):
        invalid = [b"data: private-task\n\n", b"data: {\"type\":\"error\",\"x\":NaN}\n\n",
                   b"data: {\"type\":\"error\",\"x\":1e999}\n\n",
                   b"data: {\"type\":\"response.output_text.delta\",\"x\":\"\\ud800\"}\n\n",
                   b"data: \xff\n\n", b"event: response.completed\ndata: {\"type\":\"response.output_text.delta\"}\n\n",
                   event("response.completed", response={"status": "in_progress"}),
                   event("response.failed", response=[]), b"data: {\"type\":\"error\",\"type\":\"error\"}\n\n"]
        for frame in invalid:
            with self.subTest(frame=frame):
                proxy = self.make_proxy([frame])
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b'"code":"invalid_response"', output)
                self.assertNotIn(b"private-task", output)
                self.assertNotIn(b"response.completed", output)

    async def test_error_metadata_does_not_leak_comments_or_key(self):
        raw = b"id: synthetic-business-key\n: private-task\nretry: 3000\nevent: error\ndata: {\"type\":\"error\",\"message\":\"private-task\"}\n\n"
        proxy = self.make_proxy([raw])
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertNotIn(b"synthetic-business-key", output)
        self.assertNotIn(b"private-task", output)
        self.assertIn(b"retry: 3000", output)

    async def test_failed_event_metadata_is_sanitized_and_status_retained(self):
        failure = {"type": "response.failed", "sequence_number": 8,
                   "message": "private-task", "debug": "synthetic-business-key",
                   "response": {"id": "resp_synthetic", "object": "response", "model": "upstream-sol",
                                "status": "failed", "output": [], "error": {"message": "private-task"}}}
        raw = b": private-task\nid: evt_safe\nretry: 3000\nx-private: synthetic-business-key\nevent: response.failed\ndata: "
        proxy = self.make_proxy([raw + json.dumps(failure).encode() + b"\n\n"])
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertNotIn(b"private-task", output)
        self.assertNotIn(b"synthetic-business-key", output)
        self.assertIn(b"event: response.failed", output)
        self.assertIn(b"id: evt_safe", output)
        self.assertIn(b'"status":"failed"', output)

    async def test_event_bound_covers_unterminated_lines_and_comments(self):
        for chunks in [[b"data: " + b"x" * 100], [b": " + b"x" * 100], [b"x: one\n" * 30]]:
            with self.subTest(chunks=chunks):
                proxy = self.make_proxy(chunks, stream_max_event_bytes=64)
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b"event_too_large", output)
                self.assertFalse(proxy._slots.locked())
        proxy = self.make_proxy([b": ping\n\n" * 1000 + terminal()], stream_max_event_bytes=1024)
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertEqual(output.count(b": ping"), 1000)
        self.assertIn(b"response.completed", output)

    async def test_read_timeout_and_network_error_close_and_do_not_retry(self):
        for failure in [None, httpx.ReadError("synthetic-business-key private-task")]:
            with self.subTest(failure=failure):
                proxy = self.make_proxy([event("response.output_text.delta", delta="first")],
                                        stream_idle_timeout_seconds=.03)
                if failure is None:
                    self.stream.gate = asyncio.Event()
                else:
                    self.stream.fail = failure
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b'"code":"timeout"' if failure is None else b'"code":"network"', output)
                self.assertNotIn(b"private-task", output)
                self.assertEqual(len(self.calls), 1)
                self.assertTrue(self.stream.closed)
                self.assertFalse(proxy._slots.locked())

    async def test_active_stream_outlives_both_old_total_and_idle_windows(self):
        proxy = self.make_proxy([event("response.output_text.delta", delta="part")] * 10 + [terminal()],
                                timeout_seconds=.02, stream_idle_timeout_seconds=.2)
        self.stream.delay = .03
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertEqual(output.count(b'"delta":"part"'), 10)
        self.assertIn(b"response.completed", output)
        self.assertNotIn(b'"code":"timeout"', output)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.stream.closed)
        self.assertFalse(proxy._slots.locked())
        timeouts = self.calls[0].extensions["timeout"]
        self.assertEqual(timeouts["read"], .2)
        self.assertEqual(timeouts["connect"], .02)
        self.assertEqual(timeouts["write"], .02)

    async def test_heartbeats_and_partial_frames_refresh_idle_timeout(self):
        raw = terminal()
        # A full frame takes longer than the idle window, but its chunks do not.
        partials = [raw[i:i + 20] for i in range(0, len(raw), 20)]
        for chunks in [[b": ping\n\n"] * 10 + [raw], partials]:
            with self.subTest(heartbeats=chunks[0] == b": ping\n\n"):
                proxy = self.make_proxy(chunks, timeout_seconds=.02, stream_idle_timeout_seconds=.2)
                self.stream.delay = .03
                stream = await self.open(proxy)
                output = b"".join([chunk async for chunk in stream])
                self.assertIn(b"response.completed", output)
                self.assertNotIn(b'"code":"timeout"', output)
                self.assertFalse(proxy._slots.locked())

    async def test_first_body_chunk_has_idle_timeout(self):
        proxy = self.make_proxy([], stream_idle_timeout_seconds=.03)
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertIn(b'"code":"timeout"', output)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.stream.closed)
        self.assertFalse(proxy._slots.locked())

    async def test_partial_frame_stall_has_idle_timeout(self):
        proxy = self.make_proxy([b'data: {"type":'], stream_idle_timeout_seconds=.03)
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        output = b"".join([chunk async for chunk in stream])
        self.assertIn(b'"code":"timeout"', output)
        self.assertFalse(proxy._slots.locked())

    async def test_cancel_and_close_before_first_read_are_idempotent(self):
        proxy = self.make_proxy([])
        self.stream.gate = asyncio.Event()
        stream = await self.open(proxy)
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(self.stream.closed)
        self.assertFalse(proxy._slots.locked())
        self.stream = Chunks([terminal()])
        stream = await self.open(proxy)
        await stream.aclose()
        await stream.aclose()
        self.assertTrue(self.stream.closed)
        self.assertEqual(proxy._slots._value, 1)

    async def test_http_errors_and_wrong_content_type_fail_before_stream(self):
        for status, headers, code in [(401, {}, "authentication"), (429, {"Retry-After": "7"}, "rate_limit"),
                                      (307, {"Location": "https://other.example"}, "redirect"),
                                      (200, {"Content-Type": "application/json"}, "invalid_response")]:
            with self.subTest(status=status):
                upstream = Chunks([b"private-task synthetic-business-key"])
                calls = []
                def handler(request):
                    calls.append(request)
                    return httpx.Response(status, headers=headers, stream=upstream)
                proxy = BusinessProxy(ProxySettings(base_url="https://business.example.test"),
                                     transport=httpx.MockTransport(handler), max_concurrent=1, queue_timeout=0)
                with self.assertRaises(ProxyError) as caught:
                    await self.open(proxy)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn("private-task", str(caught.exception))
                self.assertTrue(upstream.closed)
                self.assertEqual(upstream.reads, 0)
                self.assertEqual(len(calls), 1)
                self.assertFalse(proxy._slots.locked())

    async def test_streams_share_concurrency_slots_with_nonstream_requests(self):
        proxy = self.make_proxy([terminal()])
        stream = await self.open(proxy)
        with self.assertRaises(ProxyError) as caught:
            await proxy.list_models(proxy.base_url("dev-auto"), "synthetic-other-key")
        self.assertEqual(caught.exception.code, "busy")
        await stream.aclose()
        self.assertEqual(len(self.calls), 1)

    async def test_header_timeout_releases_slot(self):
        async def handler(request):
            await asyncio.Future()
        proxy = BusinessProxy(ProxySettings(base_url="https://business.example.test", timeout_seconds=.02),
                              transport=httpx.MockTransport(handler), max_concurrent=1, queue_timeout=0)
        with self.assertRaises(ProxyError) as caught:
            await self.open(proxy)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (504, "timeout"))
        self.assertFalse(proxy._slots.locked())

    def test_event_limit_environment_validation(self):
        with patch.dict(os.environ, {"AUTO_LLM_STREAM_MAX_EVENT_BYTES": "16777216"}, clear=True):
            self.assertEqual(load_settings().stream_max_event_bytes, 16777216)
        for value in ["nan", "0", "-1", "true"]:
            with self.subTest(value=value), patch.dict(os.environ, {"AUTO_LLM_STREAM_MAX_EVENT_BYTES": value}, clear=True):
                with self.assertRaises(ProxyError):
                    load_settings().validate()


if __name__ == "__main__":
    unittest.main()
