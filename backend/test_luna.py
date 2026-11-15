import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from backend.classification import ClassificationInput, Rubric, TIERS
from backend.luna import LunaClassifier, LunaError, LunaSettings, load_settings


def completion(content='{"tier":"REASONING"}', **updates):
    return {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": content, **updates}}]}


class LunaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = LunaSettings(api_key="synthetic-luna-key", base_url="https://language.example.test/v1")
        self.request = ClassificationInput(task="评估未知因素和技术权衡")
        self.classifier = LunaClassifier(self.settings)

    async def test_shared_rubric_payload_and_no_fabricated_probabilities(self):
        tiers = {**TIERS, "MEDIUM": "小范围明确交付"}
        request = ClassificationInput(task="task-data-only", rubric=Rubric(version="v2", tiers=tiers))
        def handle(upstream):
            self.assertEqual(str(upstream.url), "https://language.example.test/v1/chat/completions")
            self.assertEqual(upstream.headers["authorization"], "Bearer synthetic-luna-key")
            payload = json.loads(upstream.content)
            self.assertEqual(payload["model"], "luna")
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertEqual(payload["messages"][1], {"role": "user", "content": "task-data-only"})
            self.assertNotIn("task-data-only", payload["messages"][0]["content"])
            for tier, description in tiers.items():
                self.assertIn(tier, payload["messages"][0]["content"])
                self.assertIn(description, payload["messages"][0]["content"])
            self.assertNotIn("synthetic-luna-key", json.dumps(payload))
            return httpx.Response(200, json=completion())
        result = await self.classifier.classify(request, transport=httpx.MockTransport(handle))
        self.assertEqual((result.tier, result.source, result.rubric_version), ("REASONING", "luna", "v2"))
        self.assertIsNone(result.confidence)
        self.assertIsNone(result.probabilities)
        self.assertNotIn(self.settings.api_key, repr(self.settings))

    async def test_explicit_non_json_mode_keeps_strict_output_validation(self):
        classifier = LunaClassifier(LunaSettings(api_key="synthetic", base_url=self.settings.base_url, json_mode=False))
        def handle(upstream):
            payload = json.loads(upstream.content)
            self.assertNotIn("response_format", payload)
            self.assertIn("JSON", payload["messages"][0]["content"])
            return httpx.Response(200, json=completion())
        result = await classifier.classify(self.request, transport=httpx.MockTransport(handle))
        self.assertEqual(result.tier, "REASONING")
        with self.assertRaises(LunaError) as raised:
            await classifier.classify(self.request, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=completion("I'd choose REASONING"))))
        self.assertEqual(raised.exception.code, "invalid_response")

    async def test_all_tiers_are_independent_business_targets(self):
        for tier in TIERS:
            with self.subTest(tier=tier):
                result = await self.classifier.classify(self.request, transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, json=completion(json.dumps({"tier": tier})))))
                self.assertEqual(result.tier, tier)

    async def test_strict_json_invalid_shape_refusal_and_truncation(self):
        responses = [completion("not-json"), completion('{"tier":'), completion('{"tier":"sol"}'),
                     completion('{"tier":true}'), completion('{"tier":"SIMPLE","confidence":0.9}'),
                     completion('{"tier":"SIMPLE","tier":"REASONING"}'),
                     completion('```json\n{"tier":"SIMPLE"}\n```'), completion('[]'),
                     completion(refusal="cannot classify"), completion(tool_calls=[{"id": "tool"}]),
                     {"choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": '{"tier":"SIMPLE"}'}}]},
                     {"choices": []}, [], {"error": "private-upstream-text"}]
        for response in responses:
            with self.subTest(response=response):
                with self.assertRaises(LunaError) as raised:
                    await self.classifier.classify(self.request, transport=httpx.MockTransport(
                        lambda _: httpx.Response(200, content=json.dumps(response).encode())))
                self.assertEqual(raised.exception.code, "invalid_response")
                self.assertNotIn("private", str(raised.exception))
        with self.assertRaises(LunaError):
            await self.classifier.classify(self.request, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=b'{"choices":')))

    async def test_excessive_json_nesting_is_a_safe_invalid_response(self):
        nested = "[" * 1500 + "0" + "]" * 1500
        for body in (nested.encode(), json.dumps(completion(nested)).encode()):
            with self.subTest(body_length=len(body)), self.assertRaises(LunaError) as raised:
                await self.classifier.classify(self.request, transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, content=body)))
            self.assertEqual(raised.exception.code, "invalid_response")

    async def test_http_failure_codes_are_safe_no_redirect_or_retry(self):
        for status, code in [(401, "authentication"), (403, "authentication"), (402, "payment"),
                             (429, "rate_limit"), (500, "unavailable"), (302, "request_rejected"), (422, "request_rejected")]:
            calls = []
            def handle(request):
                calls.append(request)
                return httpx.Response(status, text="private task synthetic-luna-key", headers={"location": "https://elsewhere.test"})
            with self.subTest(status=status), self.assertRaises(LunaError) as raised:
                await self.classifier.classify(self.request, transport=httpx.MockTransport(handle))
            self.assertEqual(raised.exception.code, code)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("private", str(raised.exception))
            self.assertNotIn(self.settings.api_key, str(raised.exception))

    async def test_network_timeout_and_recovery(self):
        for error, code in [(httpx.ReadTimeout("private"), "timeout"), (httpx.ConnectError("private"), "network")]:
            def handle(request):
                raise error
            with self.assertRaises(LunaError) as raised:
                await self.classifier.classify(self.request, transport=httpx.MockTransport(handle))
            self.assertEqual(raised.exception.code, code)
        result = await self.classifier.classify(self.request, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=completion())))
        self.assertEqual(result.tier, "REASONING")

    async def test_independent_connection_credentials_never_mix(self):
        seen = []
        async def handle(request):
            await asyncio.sleep(0)
            seen.append((str(request.url), request.headers["authorization"]))
            return httpx.Response(200, json=completion())
        first = LunaClassifier(LunaSettings(api_key="synthetic-A", base_url="https://a.example.test/v1"))
        second = LunaClassifier(LunaSettings(api_key="synthetic-B", base_url="https://b.example.test/v1"))
        await asyncio.gather(
            first.classify(self.request, transport=httpx.MockTransport(handle)),
            second.classify(self.request, transport=httpx.MockTransport(handle)))
        self.assertEqual(set(seen), {
            ("https://a.example.test/v1/chat/completions", "Bearer synthetic-A"),
            ("https://b.example.test/v1/chat/completions", "Bearer synthetic-B")})

    async def test_invalid_configuration_does_not_send_any_key(self):
        settings = [LunaSettings(api_key="synthetic", base_url=url) for url in [
            "http://example.test/v1", "https://user:pass@example.test/v1", "https://example.test/v1?key=x",
            "https://example.test/v1#fragment", "https://example.test:bad/v1", "https://example.test/v1/responses",
            "https://@example.test/v1", "https://example.test:0/v1", "https://example.test/v1?",
            "https://example.test/v1#", "https://example.test/\nv1"]]
        settings += [LunaSettings(api_key="synthetic", base_url=self.settings.base_url, model=model)
                     for model in ["auto", "dev-auto", "hermes-auto"]]
        settings += [LunaSettings(), LunaSettings(api_key="synthetic", base_url=self.settings.base_url, timeout_seconds=float("nan")),
                     LunaSettings(api_key="synthetic", base_url=self.settings.base_url, timeout_seconds=True),
                     LunaSettings(api_key="synthetic", base_url=self.settings.base_url, model="custom-policy", prohibited_models=("auto", "custom-policy"))]
        for candidate in settings:
            with self.subTest(candidate=candidate), self.assertRaises(LunaError):
                await LunaClassifier(candidate).classify(self.request, transport=httpx.MockTransport(
                    lambda _: self.fail("invalid configuration must not send a request")))

    async def test_runtime_model_aliases_and_origins_are_rejected_without_mutating_settings(self):
        for options in [{"prohibited_models": ("LUNA",)},
                        {"prohibited_origins": ("https://LANGUAGE.example.test.:443",)},
                        {"prohibited_origins": ("https://user:secret@elsewhere.test",)},
                        {"prohibited_origins": ("https://elsewhere.test/path",)}]:
            with self.subTest(options=options), self.assertRaises(LunaError) as raised:
                await self.classifier.classify(self.request, **options, transport=httpx.MockTransport(
                    lambda _: self.fail("runtime recursive configuration must not receive a key")))
            self.assertEqual(raised.exception.code, "invalid_configuration")
            self.assertEqual(self.settings.prohibited_origins, ())
            self.assertEqual(self.settings.prohibited_models, ("auto", "dev-auto", "hermes-auto"))
        result = await self.classifier.classify(self.request, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=completion())))
        self.assertEqual(result.tier, "REASONING")

    async def test_static_service_origins_compare_default_ports_case_and_root_dots(self):
        for base, prohibited in [
            ("https://AUTO.example.test/v1", "https://auto.EXAMPLE.test.:443"),
            ("https://auto.example.test.:443/v1", "https://auto.example.test"),
            ("https://[::1]/v1", "https://[::1]:443"),
            ("https://münich.example.test/v1", "https://xn--mnich-kva.example.test:443"),
            ("https://auto.example.test。/v1", "https://auto.example.test"),
            ("https://faß.example.test/v1", "https://xn--fa-hia.example.test"),
        ]:
            settings = LunaSettings(api_key="synthetic", base_url=base, prohibited_origins=(prohibited,))
            self.assertFalse(settings.configured)
            self.assertEqual(settings.public_status()["error_code"], "invalid_configuration")
            with self.subTest(base=base), self.assertRaises(LunaError):
                await LunaClassifier(settings).classify(self.request, transport=httpx.MockTransport(
                    lambda _: self.fail("self origin must not receive a key")))
        settings = LunaSettings(api_key="synthetic", base_url="https://auto.example.test/v1",
                                prohibited_origins=("http://auto.example.test:80", "https://auto.example.test:8443"))
        settings.validate()

    async def test_environment_invalid_values_remain_explicit_safe_configuration_failures(self):
        base = {"AUTO_LLM_LUNA_API_KEY": "synthetic", "AUTO_LLM_LUNA_BASE_URL": self.settings.base_url}
        for name, value in [*(('AUTO_LLM_LUNA_TIMEOUT_SECONDS', value) for value in ["-1", "0", "121", "nan", "inf", "private-invalid-timeout"]),
                            ("AUTO_LLM_LUNA_JSON_MODE", "private-invalid-json-mode"),
                            ("AUTO_LLM_SERVICE_ORIGINS", "https://somewhere.test/path"),
                            ("AUTO_LLM_SERVICE_ORIGINS", "https://one.test,,https://two.test")]:
            with patch.dict("os.environ", {**base, name: value}, clear=True):
                settings = load_settings()
            with self.subTest(name=name, value=value), self.assertRaises(LunaError) as raised:
                await LunaClassifier(settings).classify(self.request, transport=httpx.MockTransport(
                    lambda _: self.fail("invalid environment must not send a request")))
            self.assertEqual(raised.exception.code, "invalid_configuration")
            status = settings.public_status()
            self.assertFalse(status["configured"])
            self.assertEqual(status["error_code"], "invalid_configuration")
            self.assertEqual(status["base_url"], "")
            self.assertNotIn("private-invalid", json.dumps(status))


class LunaSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = LunaSettings(api_key="synthetic-luna-key", base_url="https://language.example.test/v1")
        self.request = ClassificationInput(task="synthetic-task")

    def test_process_environment_only_and_defaults(self):
        with patch.dict("os.environ", {}, clear=True), patch("builtins.open", side_effect=AssertionError("must not open credential files")):
            settings = load_settings()
        self.assertEqual(settings.model, "luna")
        self.assertEqual(settings.timeout_seconds, 20)
        self.assertTrue(settings.json_mode)
        self.assertFalse(settings.enabled)
        self.assertFalse(settings.configured)
        self.assertEqual(settings.public_status()["error_code"], "not_configured")

    def test_process_environment_settings_and_status_never_return_key(self):
        environment = {"AUTO_LLM_LUNA_API_KEY": "synthetic-server-key", "AUTO_LLM_LUNA_BASE_URL": "https://language.example.test/v1",
                       "AUTO_LLM_LUNA_MODEL": "custom-classifier", "AUTO_LLM_LUNA_TIMEOUT_SECONDS": "18.5",
                       "AUTO_LLM_LUNA_JSON_MODE": "false", "AUTO_LLM_SERVICE_ORIGINS": " https://console.test,http://127.0.0.1:8000 "}
        with patch.dict("os.environ", environment, clear=True):
            settings = load_settings()
        self.assertEqual(settings.model, "custom-classifier")
        self.assertEqual(settings.timeout_seconds, 18.5)
        self.assertFalse(settings.json_mode)
        self.assertEqual(settings.prohibited_origins, ("https://console.test", "http://127.0.0.1:8000"))
        status = settings.public_status()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["configured"])
        self.assertTrue(status["api_key_configured"])
        self.assertEqual(status["base_url"], "https://language.example.test/v1/chat/completions")
        self.assertEqual(status["source"], "server_environment")
        self.assertIsNone(status["error_code"])
        self.assertNotIn(settings.api_key, json.dumps(status))
        self.assertNotIn(settings.api_key, repr(settings))

    def test_public_status_hides_invalid_target_addresses(self):
        for url in ["https://user:private-secret@example.test/v1", "https://example.test/v1?key=private-secret",
                    "not-a-url-private-secret"]:
            settings = LunaSettings(api_key="synthetic-key", base_url=url)
            status = settings.public_status()
            self.assertFalse(status["configured"])
            self.assertEqual(status["error_code"], "invalid_configuration")
            self.assertEqual(status["base_url"], "")
            self.assertNotIn("private-secret", json.dumps(status))
            self.assertNotIn("private-secret", repr(settings))

    async def test_cancellation_closes_connection_and_releases_slot(self):
        started = asyncio.Event()
        class BlockingTransport(httpx.AsyncBaseTransport):
            closed = False
            cancelled = False
            async def handle_async_request(inner, request):
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    inner.cancelled = True
                    raise
            async def aclose(inner):
                inner.closed = True
        transport = BlockingTransport()
        classifier = LunaClassifier(self.settings, max_concurrent=1, queue_timeout=0)
        pending = asyncio.create_task(classifier.classify(self.request, transport=transport))
        await asyncio.wait_for(started.wait(), timeout=1)
        with self.assertRaises(LunaError) as raised:
            await classifier.classify(self.request, transport=httpx.MockTransport(lambda _: self.fail("busy must not call upstream")))
        self.assertEqual(raised.exception.code, "busy")
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(transport.cancelled)
        self.assertTrue(transport.closed)
        result = await classifier.classify(self.request, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=completion())))
        self.assertEqual(result.tier, "REASONING")

    async def test_absolute_deadline_closes_connection_and_releases_slot(self):
        class SlowTransport(httpx.AsyncBaseTransport):
            closed = False
            async def handle_async_request(inner, request):
                await asyncio.Event().wait()
            async def aclose(inner):
                inner.closed = True
        transport = SlowTransport()
        classifier = LunaClassifier(LunaSettings(api_key="synthetic", base_url=self.settings.base_url, timeout_seconds=0.02), max_concurrent=1, queue_timeout=0)
        with self.assertRaises(LunaError) as raised:
            await classifier.classify(self.request, transport=transport)
        self.assertEqual(raised.exception.code, "timeout")
        self.assertTrue(transport.closed)
        result = await classifier.classify(self.request, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=completion())))
        self.assertEqual(result.source, "luna")


if __name__ == "__main__":
    unittest.main()
