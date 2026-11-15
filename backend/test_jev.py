import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from backend.classification import ClassificationInput, Rubric, TIERS
from backend.jev import JevError, JevSettings, async_classify, classify, load_settings


class JevTests(unittest.TestCase):
    def setUp(self):
        self.settings = JevSettings(api_key="test-only-secret", base_url="https://example.test/v1/systemone")
        self.classification = ClassificationInput(task="修复这个服务")

    def answer(self, **updates):
        return {"answers": {"route": {"type": "choice", "choice": "COMPLEX", "confidence": 0.8,
                                     "probabilities": {"SIMPLE": 0.05, "MEDIUM": 0.1,
                                                       "COMPLEX": 0.8, "REASONING": 0.05}, **updates}}}

    def test_env_file_and_process_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text('typeai_api_key="test-file-${NO_EXPANSION}"\ntypeai_base_url=https://example.test/v1/systemone\n')
            with patch.dict("os.environ", {}, clear=True):
                settings = load_settings(path)
                self.assertEqual(settings.api_key, "test-file-${NO_EXPANSION}")
                self.assertTrue(settings.configured)
            with patch.dict("os.environ", {"typeai_api_key": "test-process", "typeai_timeout_seconds": "nan"}, clear=True):
                settings = load_settings(path)
                self.assertEqual(settings.api_key, "test-process")
                self.assertEqual(settings.timeout_seconds, 6)

    def test_status_and_repr_never_return_secret(self):
        self.assertNotIn(self.settings.api_key, repr(self.settings))
        self.assertNotIn(self.settings.api_key, json.dumps(self.settings.public_status()))
        self.assertTrue(self.settings.public_status()["api_key_configured"])

    def test_endpoint_is_not_chat_completions_and_full_endpoint_is_preserved(self):
        for url in ["https://example.test", "https://example.test/v1", "https://example.test/v1/systemone/"]:
            self.assertEqual(JevSettings(base_url=url).endpoint, "https://example.test/v1/systemone")

    def test_choice_payload_and_candidate_scope(self):
        def handle(request):
            self.assertEqual(str(request.url), self.settings.endpoint)
            self.assertEqual(request.headers["authorization"], "Bearer test-only-secret")
            payload = json.loads(request.content)
            self.assertEqual(payload["state"], {"current_task": "修复这个服务"})
            self.assertEqual(payload["questions"]["route"]["type"], "choice")
            self.assertEqual(payload["questions"]["route"]["criteria"], TIERS)
            self.assertEqual(payload["model"], "jev-latest")
            return httpx.Response(200, json=self.answer())
        result = classify(self.settings, self.classification, transport=httpx.MockTransport(handle))
        self.assertEqual(result.tier, "COMPLEX")
        self.assertEqual(result.source, "jev")
        self.assertEqual(result.rubric_version, "v1")
        self.assertNotIn("selected_model", result.model_dump())

    def test_editable_rubric_is_shared_without_hardcoded_descriptions(self):
        descriptions = {tier: f"自定义职责 {tier}" for tier in TIERS}
        classification = ClassificationInput(task="任务", rubric=Rubric(version="v2", tiers=descriptions))

        def handle(request):
            question = json.loads(request.content)["questions"]["route"]
            self.assertEqual(question["criteria"], descriptions)
            self.assertNotIn(TIERS["SIMPLE"], question["instructions"])
            return httpx.Response(200, json=self.answer())

        result = classify(self.settings, classification, transport=httpx.MockTransport(handle))
        self.assertEqual(result.rubric_version, "v2")

    def test_errors_are_safe_and_never_echo_body(self):
        for status, code in [(401, "authentication"), (403, "authentication"), (402, "payment"),
                             (429, "rate_limit"), (503, "unavailable"), (422, "request_rejected"), (302, "request_rejected")]:
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda _: httpx.Response(status, text="sensitive-upstream-body"))
                with self.assertRaises(JevError) as raised:
                    classify(self.settings, self.classification, transport=transport)
                self.assertEqual(raised.exception.code, code)
                self.assertNotIn("sensitive", str(raised.exception))
                self.assertNotIn("private-task", str(raised.exception))

    def test_timeout_and_network_failures(self):
        for error, code in [(httpx.ReadTimeout("test-timeout"), "timeout"), (httpx.ConnectError("test-network"), "network")]:
            def handle(request):
                raise error
            with self.assertRaises(JevError) as raised:
                classify(self.settings, self.classification, transport=httpx.MockTransport(handle))
            self.assertEqual(raised.exception.code, code)

    def test_invalid_or_unauthorized_choice_is_not_accepted(self):
        for data in [self.answer(choice="astra"), self.answer(choice="UNKNOWN"), self.answer(confidence=float("nan")),
                     self.answer(confidence=True), self.answer(confidence=10**1000), self.answer(type="noul"),
                     self.answer(probabilities={"SIMPLE": 0.8, "MEDIUM": 0.1,
                                                "COMPLEX": 0.05, "REASONING": 0.05}),
                     self.answer(probabilities={"COMPLEX": 0.7}), {"answers": []}, [], {"error": "sensitive"}]:
            body = json.dumps(data).encode()
            with self.assertRaises(JevError) as raised:
                classify(self.settings, self.classification,
                         transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)))
            self.assertEqual(raised.exception.code, "invalid_response")

    def test_truncated_json_and_nonobject_answers_are_safe(self):
        for body in [b'{"answers":', b'null', b'{"answers":{"route":null}}']:
            with self.assertRaises(JevError) as raised:
                classify(self.settings, self.classification,
                         transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)))
            self.assertEqual(raised.exception.code, "invalid_response")

    def test_omitted_numeric_fields_remain_null(self):
        response = {"answers": {"route": {"type": "choice", "choice": "COMPLEX"}}}
        result = classify(self.settings, self.classification,
                          transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response)))
        self.assertIsNone(result.confidence)
        self.assertIsNone(result.probabilities)

    def test_busy_does_not_make_network_request(self):
        with patch("backend.jev._slots.acquire", return_value=False):
            with self.assertRaises(JevError) as raised:
                classify(self.settings, self.classification, transport=httpx.MockTransport(
                    lambda _: self.fail("busy classifier must not send a request")))
        self.assertEqual(raised.exception.code, "busy")

    def test_slot_is_released_after_failure_and_next_request_can_recover(self):
        responses = iter([httpx.Response(503), httpx.Response(200, json=self.answer())])
        transport = httpx.MockTransport(lambda _: next(responses))
        with self.assertRaises(JevError):
            classify(self.settings, self.classification, transport=transport)
        self.assertEqual(classify(self.settings, self.classification, transport=transport).tier, "COMPLEX")

    def test_invalid_configuration_never_sends_key(self):
        for url in ["http://example.test", "https://user:pass@example.test", "https://example.test?token=test", "not-a-url"]:
            settings = JevSettings(api_key="test-only-secret", base_url=url)
            self.assertFalse(settings.configured)
            self.assertEqual(settings.public_status()["base_url"], "")
            with self.assertRaises(JevError):
                classify(settings, self.classification, transport=httpx.MockTransport(
                    lambda _: self.fail("invalid address must not receive a request")))


class TrackingAsyncTransport(httpx.MockTransport):
    def __init__(self, handler):
        super().__init__(handler)
        self.closed = False

    async def aclose(self):
        self.closed = True
        await super().aclose()


class AsyncJevTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = JevSettings(api_key="synthetic-async-key", base_url="https://example.test/v1")
        self.classification = ClassificationInput(task="synthetic-task")
        self.answer = {"answers": {"route": {"type": "choice", "choice": "COMPLEX", "confidence": 0.8,
                       "probabilities": {"SIMPLE": 0.05, "MEDIUM": 0.1, "COMPLEX": 0.8, "REASONING": 0.05}}}}

    async def test_async_success_uses_shared_protocol_and_safe_client_options(self):
        calls = []
        rubric = Rubric(version="async-v2", tiers={tier: f"custom {tier}" for tier in TIERS})
        classification = ClassificationInput(task="current task only", rubric=rubric)

        def handle(request):
            calls.append(request)
            self.assertEqual(str(request.url), "https://example.test/v1/systemone")
            self.assertEqual(request.headers["authorization"], "Bearer synthetic-async-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["state"], {"current_task": classification.task})
            self.assertEqual(payload["questions"]["route"]["criteria"], rubric.tiers)
            self.assertNotIn("upstream_model", payload)
            return httpx.Response(200, json=self.answer)

        transport = TrackingAsyncTransport(handle)
        with patch("backend.jev.httpx.AsyncClient", wraps=httpx.AsyncClient) as factory:
            result = await async_classify(self.settings, classification, transport=transport)
        self.assertEqual((result.tier, result.source, result.rubric_version), ("COMPLEX", "jev", "async-v2"))
        self.assertEqual(result.confidence, 0.8)
        self.assertEqual(len(calls), 1)
        self.assertFalse(factory.call_args.kwargs["follow_redirects"])
        self.assertFalse(factory.call_args.kwargs["trust_env"])
        self.assertTrue(transport.closed)

    async def test_async_status_failures_are_safe_without_retries_or_redirects(self):
        for status, code in [(401, "authentication"), (402, "payment"), (429, "rate_limit"),
                             (503, "unavailable"), (302, "request_rejected")]:
            with self.subTest(status=status):
                calls = []

                def handle(request):
                    calls.append(request)
                    return httpx.Response(status, text="private-upstream-body", headers={"Location": "https://other.test"})

                transport = TrackingAsyncTransport(handle)
                with self.assertRaises(JevError) as raised:
                    await async_classify(self.settings, self.classification, transport=transport)
                self.assertEqual(raised.exception.code, code)
                self.assertNotIn("private", str(raised.exception))
                self.assertNotIn(self.settings.api_key, str(raised.exception))
                self.assertEqual(len(calls), 1)
                self.assertTrue(transport.closed)

    async def test_async_network_and_http_timeouts_are_safe_and_release_slots(self):
        for error, code in [(httpx.ReadTimeout("private-timeout"), "timeout"),
                            (httpx.ConnectError("private-network"), "network")]:
            with self.subTest(code=code):
                def handle(request):
                    raise error

                transport = TrackingAsyncTransport(handle)
                with self.assertRaises(JevError) as raised:
                    await async_classify(self.settings, self.classification, transport=transport)
                self.assertEqual(raised.exception.code, code)
                self.assertTrue(transport.closed)
                self.assertNotIn("private", str(raised.exception))
        result = await async_classify(self.settings, self.classification,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=self.answer)))
        self.assertEqual(result.tier, "COMPLEX")

    async def test_absolute_timeout_cancels_transport_and_closes_client(self):
        entered = asyncio.Event()
        interrupted = asyncio.Event()

        async def handle(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                interrupted.set()

        settings = JevSettings(api_key="synthetic-key", base_url="https://example.test", timeout_seconds=0.02)
        transport = TrackingAsyncTransport(handle)
        with self.assertRaises(JevError) as raised:
            await async_classify(settings, self.classification, transport=transport)
        self.assertEqual(raised.exception.code, "timeout")
        self.assertTrue(entered.is_set())
        self.assertTrue(interrupted.is_set())
        self.assertTrue(transport.closed)

    async def test_cancellation_propagates_and_releases_stream_client_and_slot(self):
        entered = asyncio.Event()
        stream_closed = asyncio.Event()

        class PendingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"answers":'
                entered.set()
                await asyncio.Event().wait()

            async def aclose(self):
                stream_closed.set()

        transport = TrackingAsyncTransport(lambda _: httpx.Response(200, stream=PendingStream()))
        task = asyncio.create_task(async_classify(self.settings, self.classification, transport=transport))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(stream_closed.is_set())
        self.assertTrue(transport.closed)
        result = classify(self.settings, self.classification,
                          transport=httpx.MockTransport(lambda _: httpx.Response(200, json=self.answer)))
        self.assertEqual(result.tier, "COMPLEX")

    async def test_async_capacity_rejects_without_network_when_queue_disabled(self):
        from backend.outbound import Admission
        started, release = asyncio.Event(), asyncio.Event()
        entered = 0
        async def handle(request):
            nonlocal entered
            entered += 1
            if entered == 4:
                started.set()
            await release.wait()
            return httpx.Response(200, json=self.answer)
        with patch('backend.jev._admission', Admission(4, waiting=0)):
            tasks = [asyncio.create_task(async_classify(self.settings, self.classification,
                     transport=TrackingAsyncTransport(handle))) for _ in range(4)]
            try:
                await asyncio.wait_for(started.wait(), 1)
                with self.assertRaises(JevError) as raised:
                    await async_classify(self.settings, self.classification,
                        transport=httpx.MockTransport(lambda _: self.fail('busy must not send')))
                self.assertEqual(raised.exception.code, 'busy')
            finally:
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertTrue(all(getattr(result, 'tier', None) == 'COMPLEX' for result in results))

    async def test_async_invalid_outputs_and_omitted_numeric_fields(self):
        for body in [b'{"answers":', b'null', b'{"answers":{"route":null}}',
                     b'{"answers":{"route":{"type":"choice","choice":"sol"}}}',
                     b'{"answers":{"route":{"type":"choice","choice":"SIMPLE","confidence":true}}}']:
            with self.subTest(body=body), self.assertRaises(JevError) as raised:
                await async_classify(self.settings, self.classification,
                    transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)))
            self.assertEqual(raised.exception.code, "invalid_response")
        body = {"answers": {"route": {"type": "choice", "choice": "REASONING"}}}
        result = await async_classify(self.settings, self.classification,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)))
        self.assertEqual(result.tier, "REASONING")
        self.assertIsNone(result.confidence)
        self.assertIsNone(result.probabilities)

    async def test_async_unconfigured_or_invalid_settings_never_send_credentials(self):
        for settings in [JevSettings(), JevSettings(api_key="synthetic-key", base_url="http://example.test"),
                         JevSettings(api_key="synthetic-key", base_url="https://example.test", timeout_seconds=float("nan")),
                         JevSettings(api_key="synthetic-key", base_url="https://example.test", timeout_seconds=True)]:
            with self.subTest(settings=settings), self.assertRaises(JevError) as raised:
                await async_classify(settings, self.classification,
                    transport=httpx.MockTransport(lambda _: self.fail("invalid settings must not receive a request")))
            self.assertEqual(raised.exception.code, "not_configured")


if __name__ == "__main__":
    unittest.main()
