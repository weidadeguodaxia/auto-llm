"""Business transport checks use synthetic keys and MockTransport exclusively."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from backend.proxy import BusinessProxy, ProxyError, ProxySettings, load_settings


def response_body(**extra):
    return {"id": "resp_synthetic", "object": "response", "status": "completed",
            "model": "upstream-sol", "output": [], "error": None, **extra}


class SettingsTests(unittest.TestCase):
    def test_default_is_unconfigured_and_environment_has_no_key(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = load_settings()
        self.assertEqual(settings.timeout_seconds, 120)
        self.assertEqual(settings.stream_idle_timeout_seconds, 300)
        with self.assertRaises(ProxyError) as raised:
            BusinessProxy(settings).base_url("dev-auto")
        self.assertEqual((raised.exception.status_code, raised.exception.code), (503, "not_configured"))
        self.assertNotIn("api_key", settings.__dict__)

    def test_policy_binding_and_normalization(self):
        proxy = BusinessProxy(ProxySettings(base_url="https://global.example.test/", policy_upstreams={
            "hermes-auto": "https://hermes.example.test/prefix/v1/"}))
        self.assertEqual(proxy.base_url("dev-auto"), "https://global.example.test/v1")
        self.assertEqual(proxy.base_url("hermes-auto"), "https://hermes.example.test/prefix/v1")
        for url in ["http://localhost:9000", "http://127.0.0.1:9000", "http://[::1]:9000/v1"]:
            self.assertTrue(BusinessProxy(ProxySettings(base_url=url)).base_url("dev-auto").endswith("/v1"))

    def test_unsafe_targets_and_aliases_are_rejected(self):
        bad = ["http://external.example.test", "https://user:secret@example.test", "https://example.test?key=x",
               "https://example.test#fragment", "https://example.test?", "https://example.test#", "file:///tmp/foo",
               "https://example.test\n", "https://example.test/../v1", "https://example.test/%2e/v1",
               "https://example.test:0", "https://example.test/not-v1", "https://exa\\mple.test"]
        for url in bad:
            with self.subTest(url=url), self.assertRaises(ProxyError):
                BusinessProxy(ProxySettings(base_url=url)).base_url("dev-auto")
        for url in ["https://SELF.example.test/v1", "https://self.example.test.:443/v1"]:
            with self.subTest(url=url), self.assertRaises(ProxyError):
                BusinessProxy(ProxySettings(base_url=url)).base_url("dev-auto", prohibited_origins=("https://self.example.test",))
        with self.assertRaises(ProxyError):
            BusinessProxy(ProxySettings(base_url="https://self.example.test", prohibited_origins=("https://self.example.test",))).base_url("x")

    def test_invalid_environment_fails_closed_without_leaking_values(self):
        for env in [{"AUTO_LLM_POLICY_UPSTREAMS": "secret-invalid-json"},
                    {"AUTO_LLM_POLICY_UPSTREAMS": '["secret"]'},
                    {"AUTO_LLM_POLICY_UPSTREAMS": '{"dev-auto": 1}'},
                    {"AUTO_LLM_UPSTREAM_TIMEOUT_SECONDS": "nan"},
                    {"AUTO_LLM_UPSTREAM_TIMEOUT_SECONDS": "0"},
                    {"AUTO_LLM_UPSTREAM_TIMEOUT_SECONDS": "601"}]:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ProxyError) as raised:
                    BusinessProxy(load_settings()).base_url("dev-auto")
                self.assertEqual(raised.exception.code, "invalid_configuration")
                self.assertNotIn("secret", str(raised.exception))

    def test_stream_idle_timeout_configuration_is_independent(self):
        with patch.dict(os.environ, {"AUTO_LLM_STREAM_IDLE_TIMEOUT_SECONDS": "900"}, clear=True):
            settings = load_settings()
        settings.validate()
        self.assertEqual(settings.stream_idle_timeout_seconds, 900)
        self.assertEqual(settings.timeout_seconds, 120)
        for value in ["nan", "inf", "-inf", "0", "-1", "secret-invalid"]:
            with self.subTest(value=value), patch.dict(os.environ,
                    {"AUTO_LLM_STREAM_IDLE_TIMEOUT_SECONDS": value}, clear=True):
                with self.assertRaises(ProxyError) as caught:
                    load_settings().validate()
                self.assertEqual(caught.exception.code, "invalid_configuration")
                self.assertNotIn("secret", str(caught.exception))
        for value in [True, "300", None]:
            with self.subTest(value=value), self.assertRaises(ProxyError):
                ProxySettings(stream_idle_timeout_seconds=value).validate()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def proxy(self, handler, **kwargs):
        return BusinessProxy(ProxySettings(base_url="https://business.example.test", **kwargs),
                             transport=httpx.MockTransport(handler))

    async def test_preserves_input_output_and_only_restores_top_level_model(self):
        payload = {"model": "upstream-sol", "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "synthetic task"}, {"type": "input_image", "image_url": "data:image/png;base64,eA=="}]}],
            "reasoning": {"effort": "high"}, "tools": [{"type": "image_generation", "quality": "high"}],
            "parallel_tool_calls": False, "metadata": {"application": "test"}, "future_field": {"nested": True}}
        body = response_body(output=[{"type": "image_generation_call", "result": "image-synthetic"},
                                    {"type": "function_call", "arguments": '{"value": 1}', "model": "nested-model"}],
                             usage={"input_tokens": 7, "output_tokens": 9}, future_field={"value": 1})
        def handler(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://business.example.test/v1/responses")
            self.assertEqual(request.headers["authorization"], "Bearer synthetic-key-a")
            self.assertEqual(json.loads(request.content), payload)
            return httpx.Response(200, json=body)
        proxy = self.proxy(handler)
        result = await proxy.create_response(proxy.base_url("dev-auto"), "synthetic-key-a", payload, "dev-auto")
        self.assertEqual(result.body, {**body, "model": "dev-auto"})
        self.assertEqual(payload["model"], "upstream-sol")

    async def test_model_catalog_is_per_key_uncached_and_parallel_credentials_isolated(self):
        calls = []
        async def handler(request):
            key = request.headers["authorization"]
            calls.append((key, request.url.path))
            await asyncio.sleep(0)
            self.assertEqual(request.headers["authorization"], key)
            self.assertNotIn("cookie", request.headers)
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"object": "list", "data": [{"id": key.rsplit("-", 1)[-1]}]},
                                      headers={"Set-Cookie": "session=unwanted"})
            return httpx.Response(200, json=response_body())
        proxy = self.proxy(handler)
        base = proxy.base_url("dev-auto")
        result = await asyncio.gather(proxy.list_models(base, "synthetic-a"), proxy.list_models(base, "synthetic-b"))
        self.assertEqual(result, [{"a"}, {"b"}])
        await proxy.list_models(base, "synthetic-a")
        await asyncio.gather(proxy.create_response(base, "synthetic-a", {"model": "a"}, "a"),
                             proxy.create_response(base, "synthetic-b", {"model": "b"}, "b"))
        self.assertEqual(len(calls), 5)

    async def test_upstream_errors_preserve_status_and_safe_headers_without_body(self):
        for status in [400, 401, 402, 403, 404, 408, 422, 429, 500, 503]:
            def handler(request):
                return httpx.Response(status, json={"error": {"message": "synthetic-key private-prompt"}}, headers={
                    "Retry-After": "7", "X-Request-ID": "12345678-1234-1234-1234-123456789abc",
                    "Set-Cookie": "unsafe=synthetic-key", "Authorization": "Bearer synthetic-key"})
            with self.subTest(status=status):
                proxy = self.proxy(handler)
                with self.assertRaises(ProxyError) as raised:
                    await proxy.list_models(proxy.base_url("dev-auto"), "synthetic-key")
                error = raised.exception
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.headers, {"Retry-After": "7", "X-Request-ID": "12345678-1234-1234-1234-123456789abc"})
                self.assertNotIn("synthetic-key", str(error))
                self.assertNotIn("private-prompt", str(error))

    async def test_header_values_cannot_echo_key_or_arbitrary_text(self):
        for key, headers in [("123", {"Retry-After": "123"}),
                             ("synthetic-key", {"X-Request-ID": "private-prompt", "Retry-After": "private-prompt"}),
                             ("synthetic-key", {"X-Request-ID": "req_synthetic-key-secretxx"})]:
            proxy = self.proxy(lambda _: httpx.Response(429, headers=headers))
            with self.assertRaises(ProxyError) as raised:
                await proxy.list_models(proxy.base_url("x"), key)
            self.assertEqual(raised.exception.headers, {})

    async def test_redirect_never_replays_request_or_sends_key_elsewhere(self):
        calls = []
        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(307, headers={"Location": "https://unapproved.example.test/v1/models"})
        proxy = self.proxy(handler)
        with self.assertRaises(ProxyError) as raised:
            await proxy.list_models(proxy.base_url("x"), "synthetic-key")
        self.assertEqual(raised.exception.code, "redirect")
        self.assertEqual(calls, ["https://business.example.test/v1/models"])

    async def test_unapproved_destination_or_invalid_credentials_never_sends_request(self):
        def handler(_):
            self.fail("invalid request must not contact upstream")
        proxy = self.proxy(handler)
        with self.assertRaises(ProxyError):
            await proxy.list_models("https://unapproved.example.test/v1", "synthetic-key")
        for key in ["", "two words", "key\nvalue", "中文", "a" * 8193]:
            with self.subTest(key=key[:20]), self.assertRaises(ProxyError):
                await proxy.list_models(proxy.base_url("x"), key)

    async def test_invalid_catalog_and_response_json_are_rejected_safely(self):
        for body in [{}, {"object": "list", "data": "x"}, {"object": "list", "data": [1]},
                     {"object": "list", "data": [{"id": ""}]}, {"object": "list", "data": [{"id": "bad\n"}]}]:
            proxy = self.proxy(lambda _: httpx.Response(200, json=body))
            with self.subTest(body=body), self.assertRaises(ProxyError) as raised:
                await proxy.list_models(proxy.base_url("x"), "synthetic-key")
            self.assertEqual(raised.exception.code, "invalid_response")
        for content in [b'{}', b'{"object": "response", "object": "response"}', b'{"x": NaN}',
                        b'{"x": Infinity}', b'{"x": 1e999}', b'not json', b'[' * 1100 + b'0' + b']' * 1100]:
            proxy = self.proxy(lambda _: httpx.Response(200, content=content, headers={"Content-Type": "application/json"}))
            with self.subTest(content_length=len(content)), self.assertRaises(ProxyError):
                await proxy.create_response(proxy.base_url("x"), "synthetic-key", {}, "auto")
        for content_type in ["text/event-stream", "text/html", ""]:
            proxy = self.proxy(lambda _: httpx.Response(200, content=json.dumps(response_body()).encode(), headers={"Content-Type": content_type}))
            with self.assertRaises(ProxyError):
                await proxy.create_response(proxy.base_url("x"), "synthetic-key", {}, "auto")

    async def test_unpaired_surrogate_in_otherwise_valid_output_is_safe(self):
        for invalid in ["\ud800", "\udfff"]:
            raw = json.dumps(response_body(output=[{"type": "message", "content": [{"text": invalid}]}]))
            proxy = self.proxy(lambda _: httpx.Response(200, content=raw, headers={"Content-Type": "application/json"}))
            with self.subTest(codepoint=ord(invalid)), self.assertRaises(ProxyError) as raised:
                await proxy.create_response(proxy.base_url("x"), "synthetic-key", {}, "auto")
            self.assertEqual((raised.exception.status_code, raised.exception.code), (502, "invalid_response"))

    async def test_overflow_number_in_otherwise_valid_nested_output_is_rejected(self):
        raw = json.dumps(response_body(future_field={"nested": ["overflow-number"]})).replace('"overflow-number"', '1e1000')
        proxy = self.proxy(lambda _: httpx.Response(200, content=raw, headers={"Content-Type": "application/json"}))
        with self.assertRaises(ProxyError) as raised:
            await proxy.create_response(proxy.base_url("x"), "synthetic-key", {}, "auto")
        self.assertEqual(raised.exception.code, "invalid_response")

    async def test_unsupported_async_status_and_malformed_status_are_safe(self):
        for status in ["queued", "in_progress", [], {}, None, 1]:
            proxy = self.proxy(lambda _: httpx.Response(200, json=response_body(status=status)))
            with self.subTest(status=status), self.assertRaises(ProxyError) as raised:
                await proxy.create_response(proxy.base_url("x"), "synthetic-key", {}, "auto")
            self.assertEqual(raised.exception.code, "invalid_response")

    async def test_nonfinite_request_json_is_rejected_before_network(self):
        def handler(_):
            self.fail("invalid JSON cannot be sent upstream")
        proxy = self.proxy(handler)
        with self.assertRaises(ProxyError) as raised:
            await proxy.create_response(proxy.base_url("x"), "synthetic-key", {"temperature": float("nan")}, "auto")
        self.assertEqual((raised.exception.status_code, raised.exception.code), (422, "invalid_request"))

    async def test_incomplete_and_failed_response_preserve_content_but_sanitize_error(self):
        for status in ["failed", "incomplete"]:
            body = response_body(status=status, error={"code": "unsafe-key", "message": "private prompt"},
                                 incomplete_details={"reason": "max_output_tokens"})
            proxy = self.proxy(lambda _: httpx.Response(200, json=body))
            result = await proxy.create_response(proxy.base_url("x"), "synthetic-key", {}, "auto")
            self.assertEqual(result.body["status"], status)
            self.assertEqual(result.body["error"]["code"], "upstream_error")
            self.assertNotIn("private prompt", json.dumps(result.body))
            self.assertEqual(result.body["incomplete_details"], body["incomplete_details"])

    async def test_absolute_timeout_and_network_failure_release_slot_without_retries(self):
        calls = 0
        async def slow(_):
            nonlocal calls
            calls += 1
            await asyncio.sleep(1)
        proxy = self.proxy(slow, timeout_seconds=0.01)
        for _ in range(2):
            with self.assertRaises(ProxyError) as raised:
                await proxy.list_models(proxy.base_url("x"), "synthetic-key")
            self.assertEqual((raised.exception.status_code, raised.exception.code), (504, "timeout"))
        self.assertEqual(calls, 2)
        def unavailable(request):
            raise httpx.ConnectError("unsafe key and prompt", request=request)
        proxy = self.proxy(unavailable)
        with self.assertRaises(ProxyError) as raised:
            await proxy.list_models(proxy.base_url("x"), "synthetic-key")
        self.assertEqual(raised.exception.code, "network")
        self.assertNotIn("unsafe", str(raised.exception))

    async def test_cancel_closes_upstream_and_releases_concurrency_slot(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def hanging(_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        proxy = BusinessProxy(ProxySettings(base_url="https://business.example.test"),
                              transport=httpx.MockTransport(hanging), max_concurrent=1, queue_timeout=0)
        task = asyncio.create_task(proxy.list_models(proxy.base_url("x"), "synthetic-a"))
        await entered.wait()
        with self.assertRaises(ProxyError) as raised:
            await proxy.list_models(proxy.base_url("x"), "synthetic-b")
        self.assertEqual(raised.exception.code, "busy")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cancelled.is_set())
        self.assertFalse(proxy._slots.locked())
        proxy.transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"object": "list", "data": []}))
        self.assertEqual(await proxy.list_models(proxy.base_url("x"), "synthetic-b"), set())


if __name__ == "__main__":
    unittest.main()
