"""Application integration against local mock HTTP transports, never real services."""
import asyncio
import json
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from starlette.requests import Request

from backend import jev as jev_adapter, main
from backend.classification import TIERS
from backend.jev import JevSettings, async_classify
from backend.luna import LunaClassifier, LunaSettings
from backend.security import Security, SecuritySettings


def jev_answer(tier="COMPLEX"):
    probabilities = {name: 0.05 for name in TIERS}
    probabilities[tier] = 0.85
    return {"answers": {"route": {"type": "choice", "choice": tier,
                                   "confidence": 0.85, "probabilities": probabilities}}}


def luna_answer(tier="COMPLEX", *, content=None, refusal=None):
    message = {"role": "assistant", "content": content if content is not None else json.dumps({"tier": tier})}
    if refusal is not None:
        message["refusal"] = refusal
    return {"choices": [{"finish_reason": "stop", "message": message}]}


class LiveChainIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(main, "SECURITY", Security(SecuritySettings(mode="demo"))))
        self.stack.enter_context(patch.object(main, "CONFIG", main.CONFIG.model_copy(deep=True)))
        self.settings = JevSettings(api_key="synthetic-server-jev-key", base_url="https://jev.example.test")
        self.stack.enter_context(patch.object(main, "JEV_SETTINGS", self.settings))
        self.stack.enter_context(patch.object(main, "CLASSIFICATION_TIMEOUT_SECONDS", 26.0, create=True))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="https://console.example.test")
        self.addAsyncCleanup(self.client.aclose)

    async def preview(self, **options):
        return await self.client.post("/api/route-preview", json={
            "input": "检视这项请求的实际工作量", "decision_mode": "configured", **options})

    async def choose(self, *, config=None, classifier_snapshot=None, **options):
        config = config or main.CONFIG
        payload = main.PreviewRequest(**{"input": "检视这项请求的实际工作量", "decision_mode": "configured", **options})
        return await main.choose_route(payload, "https://console.example.test",
            config_snapshot=config, classifier_snapshot=classifier_snapshot)

    @contextmanager
    def upstreams(self, jev_handle, luna_handle, *, luna_settings=None, max_concurrent=4):
        classifier = LunaClassifier(luna_settings or LunaSettings(
            api_key="synthetic-server-luna-key", base_url="https://luna.example.test"),
            max_concurrent=max_concurrent)
        original_luna = classifier.classify

        async def call_jev(settings, classification):
            return await async_classify(settings, classification, transport=httpx.MockTransport(jev_handle))

        async def call_luna(classification, **restrictions):
            return await original_luna(classification, transport=httpx.MockTransport(luna_handle), **restrictions)

        with ExitStack() as stack:
            stack.enter_context(patch.object(main, "classify", call_jev))
            stack.enter_context(patch.object(classifier, "classify", call_luna))
            stack.enter_context(patch.object(main, "LUNA_CLASSIFIER", classifier, create=True))
            yield classifier

    async def test_former_keywords_always_reach_jev_and_follow_its_decision(self):
        calls = []

        def jev_handle(request):
            calls.append("jev")
            return httpx.Response(200, json=jev_answer("SIMPLE"))

        legacy = main.CONFIG.model_dump()
        legacy["policies"][0]["rules"] = [{"id": "architecture", "label": "历史规则",
            "keywords": ["安全", "架构"], "target": "astra", "priority": 1}]
        config = main.DemoConfig.model_validate(legacy)
        with self.upstreams(jev_handle, lambda _: self.fail("Luna should not be called")):
            for task in ("分析安全架构", "开发与重构", "运行测试与文案", "格式化与拼写"):
                route = await self.choose(input=task, config=config)
                self.assertEqual((route["source"], route["selected_model"]), ("jev", "luna"))
                self.assertTrue(route["external_classifier_called"])
                self.assertFalse(route["classification_simulated"])
                self.assertNotIn("matched_rule_id", route)
        self.assertEqual(calls, ["jev"] * 4)

    async def test_former_keywords_keep_fallback_and_model_authorization(self):
        with self.upstreams(lambda _: httpx.Response(402),
                            lambda _: httpx.Response(200, json=luna_answer("REASONING"))):
            response = await self.choose(input="修正拼写")
            with self.assertRaises(HTTPException) as denied:
                await self.choose(input="修正拼写", allowed_models=["luna"])
        route = response
        self.assertEqual((route["source"], route["selected_model"]), ("fallback", "astra"))
        self.assertEqual(route["failure_code"], "payment")
        self.assertEqual(denied.exception.status_code, 403)

    async def test_simulation_and_direct_requests_do_not_call_classifiers(self):
        with self.upstreams(lambda _: self.fail("Jev should not be called"),
                            lambda _: self.fail("Luna should not be called")):
            simulated = await self.choose(input="修正拼写", decision_mode="simulation")
            direct = await self.choose(input="修正拼写", model="sol")
        self.assertTrue(simulated["classification_simulated"])
        self.assertFalse(simulated["external_classifier_called"])
        self.assertEqual(direct["source"], "direct")
        self.assertFalse(direct["external_classifier_called"])

    async def test_jev_failures_use_luna_tiers_and_policy_mapping_with_actual_adapters(self):
        errors = [(401, "authentication"), (402, "payment"), (429, "rate_limit"),
                  ("timeout", "timeout"), ("invalid", "invalid_response")]
        expected = {"dev-auto": {"SIMPLE": "luna", "MEDIUM": "terra", "COMPLEX": "sol", "REASONING": "astra"},
                    "hermes-auto": {"SIMPLE": "luna", "MEDIUM": "terra", "COMPLEX": "sol", "REASONING": "sol"}}
        for failure, code in errors:
            for tier in TIERS:
                for policy, models in expected.items():
                    with self.subTest(failure=failure, tier=tier, policy=policy):
                        calls = []

                        def jev_handle(request):
                            calls.append("jev")
                            if failure == "timeout":
                                raise httpx.ReadTimeout("private-upstream-error")
                            if failure == "invalid":
                                return httpx.Response(200, json={"private": "upstream-body"})
                            return httpx.Response(failure, text="private-upstream-body")

                        def luna_handle(request):
                            calls.append("luna")
                            return httpx.Response(200, json=luna_answer(tier))

                        with self.upstreams(jev_handle, luna_handle):
                            response = await self.preview(policy=policy)
                        self.assertEqual(response.status_code, 200, response.text)
                        result = response.json()
                        self.assertEqual((result["source"], result["source_label"]), ("fallback", "Luna 真实决策"))
                        self.assertEqual((result["decision_tier"], result["selected_model"]), (tier, models[tier]))
                        self.assertEqual(result["failure_code"], code)
                        self.assertFalse(result["classification_simulated"])
                        self.assertTrue(result["external_classifier_called"])
                        self.assertIsNone(result["confidence"])
                        self.assertIsNone(result["probabilities"])
                        self.assertEqual(calls, ["jev", "luna"])
                        self.assertEqual([attempt["source"] for attempt in result["classification_attempts"]], calls)
                        self.assertNotIn("private-upstream", response.text)

    async def test_jev_recovers_on_next_request_and_success_never_calls_luna(self):
        calls = []

        def jev_handle(request):
            calls.append("jev")
            if calls.count("jev") == 1:
                return httpx.Response(402)
            return httpx.Response(200, json=jev_answer("REASONING"))

        def luna_handle(request):
            calls.append("luna")
            return httpx.Response(200, json=luna_answer("MEDIUM"))

        with self.upstreams(jev_handle, luna_handle):
            first = await self.preview()
            second = await self.preview()
        self.assertEqual(first.json()["selected_model"], "terra")
        self.assertEqual((second.json()["source"], second.json()["selected_model"]), ("jev", "astra"))
        self.assertEqual(calls, ["jev", "luna", "jev"])
        self.assertEqual(len(second.json()["classification_attempts"]), 1)

    async def test_luna_invalid_refusal_timeout_and_http_failure_use_checked_final_default(self):
        for failure in ["invalid", "refusal", "timeout", "unavailable"]:
            with self.subTest(failure=failure):
                calls = []

                def luna_handle(request):
                    calls.append("luna")
                    if failure == "timeout":
                        raise httpx.ReadTimeout("private-luna-timeout")
                    if failure == "unavailable":
                        return httpx.Response(503, text="private-luna-body")
                    return httpx.Response(200, json=luna_answer(
                        content="not json" if failure == "invalid" else None,
                        refusal="private-refusal" if failure == "refusal" else None))

                with self.upstreams(lambda _: httpx.Response(401), luna_handle):
                    response = await self.preview()
                    forbidden = await self.preview(allowed_models=["luna"])
                result = response.json()
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual((result["source"], result["selected_model"]), ("final_default", "sol"))
                self.assertIsNone(result["decision_tier"])
                self.assertEqual(forbidden.status_code, 403)
                self.assertEqual(calls, ["luna", "luna"])
                self.assertNotIn("private-", response.text)

    async def test_authorization_failures_do_not_trigger_luna_or_final_model_substitution(self):
        calls = []

        def jev_handle(request):
            calls.append("jev")
            return httpx.Response(200, json=jev_answer("REASONING"))

        def luna_handle(request):
            calls.append("luna")
            return httpx.Response(200, json=luna_answer("SIMPLE"))

        with self.upstreams(jev_handle, luna_handle):
            forbidden = await self.preview(allowed_models=["sol"])
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(calls, ["jev"])

    async def test_luna_result_outside_allowed_scope_is_rejected_without_retry(self):
        calls = []

        def jev_handle(request):
            calls.append("jev")
            return httpx.Response(401)

        def luna_handle(request):
            calls.append("luna")
            return httpx.Response(200, json=luna_answer("REASONING"))

        with self.upstreams(jev_handle, luna_handle):
            response = await self.preview(allowed_models=["sol"])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(calls, ["jev", "luna"])

    async def test_different_client_keys_never_replace_independent_classifier_keys(self):
        seen = {"jev": [], "luna": []}

        def jev_handle(request):
            seen["jev"].append(request.headers["authorization"])
            self.assertNotIn("synthetic-business", request.content.decode())
            return httpx.Response(401)

        def luna_handle(request):
            seen["luna"].append(request.headers["authorization"])
            self.assertNotIn("synthetic-business", request.content.decode())
            return httpx.Response(200, json=luna_answer("COMPLEX"))

        with self.upstreams(jev_handle, luna_handle):
            responses = await asyncio.gather(*[
                self.client.post("/v1/responses", headers={"Authorization": f"Bearer synthetic-business-{user}"},
                                 json={"model": "auto", "input": "检视这项请求的实际工作量"})
                for user in ("a", "b")
            ])
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(seen["jev"], ["Bearer synthetic-server-jev-key"] * 2)
        self.assertEqual(seen["luna"], ["Bearer synthetic-server-luna-key"] * 2)
        for response in responses:
            self.assertNotIn("synthetic-", response.text)

    async def test_policy_and_upstream_mapping_are_frozen_for_inflight_chain(self):
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def jev_handle(request):
            entered.set()
            await resume.wait()
            return httpx.Response(401)

        with self.upstreams(jev_handle, lambda _: httpx.Response(200, json=luna_answer("COMPLEX"))):
            task = asyncio.create_task(self.preview())
            await entered.wait()
            updated = main.CONFIG.model_copy(deep=True)
            updated.policies[0].tier_models["COMPLEX"] = "terra"
            updated.policies[0].upstream_overrides["sol"] = "must-not-leak-into-inflight"
            main.CONFIG = updated
            resume.set()
            response = await task
        result = response.json()
        self.assertEqual(result["selected_model"], "sol")
        self.assertEqual(result["upstream_model"], "gpt-6.1-sol")

    async def test_dynamic_policy_alias_is_not_a_valid_luna_classifier_model(self):
        custom = main.CONFIG.policies[0].model_copy(deep=True)
        custom.id = "custom-auto"
        main.CONFIG.policies.append(custom)
        calls = []

        def luna_handle(request):
            calls.append("luna")
            return httpx.Response(200, json=luna_answer())

        settings = LunaSettings(api_key="synthetic-server-luna-key", base_url="https://luna.example.test", model="custom-auto")
        with self.upstreams(lambda _: httpx.Response(401), luna_handle, luna_settings=settings):
            response = await self.preview()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["source"], "final_default")
        self.assertEqual(response.json()["failure_code"], "invalid_configuration")
        self.assertEqual(calls, [])

    async def test_luna_same_request_origin_never_receives_server_key(self):
        calls = []

        def luna_handle(request):
            calls.append("luna")
            return httpx.Response(200, json=luna_answer())

        settings = LunaSettings(api_key="synthetic-server-luna-key", base_url="https://console.example.test/v1")
        with self.upstreams(lambda _: httpx.Response(401), luna_handle, luna_settings=settings):
            response = await self.preview()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["source"], "final_default")
        self.assertEqual(response.json()["failure_code"], "invalid_configuration")
        self.assertEqual(calls, [])

    async def test_total_budget_cancels_luna_and_releases_slot_for_next_request(self):
        cleanup = asyncio.Event()
        hanging = True

        async def luna_handle(request):
            if hanging:
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup.set()
            return httpx.Response(200, json=luna_answer())

        # This 30 ms budget exercises cancellation of the hanging HTTP handler,
        # independently of filesystem time spent loading the OS CA bundle.
        context = jev_adapter.system_ssl_context()
        with self.upstreams(lambda _: httpx.Response(401), luna_handle, max_concurrent=1), \
                patch("backend.jev.system_ssl_context", return_value=context), \
                patch("backend.luna.system_ssl_context", return_value=context):
            with patch.object(main, "CLASSIFICATION_TIMEOUT_SECONDS", 0.03):
                timed_out = await self.preview()
            hanging = False
            recovered = await self.preview()
        self.assertTrue(cleanup.is_set())
        self.assertEqual(timed_out.json()["source"], "final_default")
        self.assertEqual(timed_out.json()["classification_attempts"][-1]["source"], "luna")
        self.assertEqual(timed_out.json()["failure_code"], "timeout")
        self.assertEqual(recovered.json()["source"], "fallback")

    async def check_request_disconnect(self, stage, *, external_cancel):
        started = asyncio.Event()
        cleaned = asyncio.Event()
        receive_started = asyncio.Event()
        receive_cleaned = asyncio.Event()
        closed = {"jev": asyncio.Event(), "luna": asyncio.Event()}
        messages = asyncio.Queue()
        calls = []
        hanging = True

        class TrackingTransport(httpx.MockTransport):
            def __init__(self, handler, source):
                super().__init__(handler)
                self.source = source

            async def aclose(self):
                closed[self.source].set()
                await super().aclose()

        async def jev_handle(request):
            calls.append("jev")
            if stage == "jev" and hanging:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()
            return httpx.Response(200, json=jev_answer()) if stage == "jev" else httpx.Response(401)

        async def luna_handle(request):
            calls.append("luna")
            if stage == "luna" and hanging:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()
            return httpx.Response(200, json=luna_answer())

        async def receive():
            receive_started.set()
            try:
                return await messages.get()
            finally:
                receive_cleaned.set()

        request = Request({"type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
                           "server": ("console.example.test", 443), "client": ("127.0.0.1", 12345),
                           "path": "/api/route-preview", "query_string": b"",
                           "headers": [(b"host", b"console.example.test")]}, receive=receive)
        payload = main.PreviewRequest(input="检视这项请求的实际工作量", decision_mode="configured")
        classifier = LunaClassifier(LunaSettings(api_key="synthetic-server-luna-key",
                                                  base_url="https://luna.example.test"), max_concurrent=1)
        original_luna = classifier.classify

        async def call_jev(settings, classification):
            return await async_classify(settings, classification, transport=TrackingTransport(jev_handle, "jev"))

        async def call_luna(classification, **restrictions):
            return await original_luna(classification, transport=TrackingTransport(luna_handle, "luna"), **restrictions)

        with ExitStack() as stack:
            stack.enter_context(patch.object(main, "classify", call_jev))
            stack.enter_context(patch.object(classifier, "classify", call_luna))
            stack.enter_context(patch.object(main, "LUNA_CLASSIFIER", classifier, create=True))
            task = asyncio.create_task(main._route_for_request(payload, request))
            try:
                await asyncio.wait_for(asyncio.gather(started.wait(), receive_started.wait()), timeout=2)
                if external_cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    await messages.put({"type": "http.disconnect"})
                    with self.assertRaises(HTTPException) as raised:
                        await task
                    self.assertEqual(raised.exception.status_code, 499)
                self.assertTrue(cleaned.is_set())
                self.assertTrue(receive_cleaned.is_set())
                self.assertTrue(closed[stage].is_set())
                self.assertEqual(calls, ["jev"] if stage == "jev" else ["jev", "luna"])
                self.assertFalse(any(
                    not other.done() and getattr(other.get_coro(), "__qualname__", "")
                    in {"choose_route", "_route_for_request.<locals>.disconnected"}
                    for other in asyncio.all_tasks() if other is not asyncio.current_task()))

                # Prove all four Jev slots were released, including after the Jev path is cancelled.
                acquired = 0
                try:
                    for _ in range(4):
                        self.assertTrue(jev_adapter._slots.acquire(blocking=False))
                        acquired += 1
                finally:
                    for _ in range(acquired):
                        jev_adapter._slots.release()

                hanging = False
                # The same Luna instance has one slot; a successful next route proves it was released.
                recovered = await main.choose_route(payload, "https://console.example.test")
                self.assertEqual(recovered["source"], "jev" if stage == "jev" else "fallback")
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_actual_http_disconnect_cancels_jev_without_fallback(self):
        await self.check_request_disconnect("jev", external_cancel=False)

    async def test_actual_http_disconnect_cancels_luna_and_releases_slot(self):
        await self.check_request_disconnect("luna", external_cancel=False)

    async def test_external_cancellation_reaps_request_monitor_and_jev(self):
        await self.check_request_disconnect("jev", external_cancel=True)

    async def test_external_cancellation_reaps_request_monitor_and_luna(self):
        await self.check_request_disconnect("luna", external_cancel=True)


if __name__ == "__main__":
    unittest.main()
