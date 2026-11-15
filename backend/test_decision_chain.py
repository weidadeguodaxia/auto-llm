import asyncio
import json
import unittest

import httpx

from backend.classification import ClassificationError, ClassificationInput, ClassificationResult, TIERS
from backend.decision_chain import run_decision_chain
from backend.jev import JevError, JevSettings, async_classify
from backend.luna import LunaClassifier, LunaSettings


def jev_answer(tier="COMPLEX"):
    probabilities = {name: 0.05 for name in TIERS}
    probabilities[tier] = 0.85
    return {"answers": {"route": {"type": "choice", "choice": tier,
                                   "confidence": 0.85, "probabilities": probabilities}}}


def luna_answer(content='{"tier":"COMPLEX"}', **message_updates):
    return {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": content, **message_updates}}]}


class DecisionChainTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.classification = ClassificationInput(task="分析这项工作的实际交付要求")
        self.jev_settings = JevSettings(api_key="test-jev-key", base_url="https://jev.example.test")
        self.luna = LunaClassifier(LunaSettings(api_key="test-luna-key", base_url="https://luna.example.test"))

    def callbacks(self, jev_handle, luna_handle):
        async def jev(request):
            return await async_classify(self.jev_settings, request, transport=httpx.MockTransport(jev_handle))

        async def luna(request):
            return await self.luna.classify(request, transport=httpx.MockTransport(luna_handle))

        return jev, luna

    async def test_jev_http_network_timeout_and_invalid_output_fail_over_to_all_luna_tiers(self):
        cases = [(401, "authentication"), (402, "payment"), (429, "rate_limit"), (503, "unavailable"),
                 ("network", "network"), ("timeout", "timeout"), ("invalid", "invalid_response")]
        for failure, expected_code in cases:
            for tier in TIERS:
                with self.subTest(failure=failure, tier=tier):
                    calls = []

                    def jev_handle(request):
                        calls.append("jev")
                        data = json.loads(request.content)
                        self.assertEqual(data["state"]["current_task"], self.classification.task)
                        self.assertEqual(data["questions"]["route"]["criteria"], self.classification.rubric.tiers)
                        if failure == "network":
                            raise httpx.ConnectError("sensitive-network-error")
                        if failure == "timeout":
                            raise httpx.ReadTimeout("sensitive-timeout-error")
                        if failure == "invalid":
                            return httpx.Response(200, json={"sensitive": "invalid-body"})
                        return httpx.Response(failure, text="sensitive-upstream-body")

                    def luna_handle(request):
                        calls.append("luna")
                        data = json.loads(request.content)
                        self.assertEqual(data["messages"][1]["content"], self.classification.task)
                        for description in self.classification.rubric.tiers.values():
                            self.assertIn(description, data["messages"][0]["content"])
                        self.assertNotIn("test-jev-key", request.content.decode())
                        return httpx.Response(200, json=luna_answer(json.dumps({"tier": tier})))

                    result = await run_decision_chain(self.classification, *self.callbacks(jev_handle, luna_handle))
                    self.assertEqual(result.result.tier, tier)
                    self.assertEqual(result.result.source, "luna")
                    self.assertIsNone(result.result.confidence)
                    self.assertIsNone(result.result.probabilities)
                    self.assertEqual(result.failure_code, expected_code)
                    self.assertEqual(calls, ["jev", "luna"])
                    self.assertEqual([item["source"] for item in result.attempts], ["jev", "luna"])
                    self.assertEqual([item["status"] for item in result.attempts], ["failed", "success"])
                    self.assertTrue(all(not item["simulated"] and item["latency_ms"] >= 0 for item in result.attempts))
                    self.assertNotIn("sensitive", repr(result))
                    self.assertNotIn(self.classification.task, repr(result))

    async def test_jev_success_does_not_call_luna_and_recovery_prefers_jev(self):
        calls = []

        def jev_handle(request):
            calls.append("jev")
            return httpx.Response(401) if calls.count("jev") == 1 else httpx.Response(200, json=jev_answer("REASONING"))

        def luna_handle(request):
            calls.append("luna")
            return httpx.Response(200, json=luna_answer())

        callbacks = self.callbacks(jev_handle, luna_handle)
        first = await run_decision_chain(self.classification, *callbacks)
        recovered = await run_decision_chain(self.classification, *callbacks)
        self.assertEqual(first.result.source, "luna")
        self.assertEqual((recovered.result.source, recovered.result.tier), ("jev", "REASONING"))
        self.assertEqual(calls, ["jev", "luna", "jev"])
        self.assertIsNone(recovered.failure_code)
        self.assertIsNone(recovered.failure_reason)
        self.assertEqual(len(recovered.attempts), 1)

    async def test_both_classifiers_fail_and_invalid_luna_responses_return_no_decision(self):
        cases = [(httpx.Response(503), "unavailable"),
                 (httpx.Response(200, json=luna_answer("truncated{")), "invalid_response"),
                 (httpx.Response(200, json=luna_answer('{"tier":"UNKNOWN"}')), "invalid_response"),
                 (httpx.Response(200, json=luna_answer(refusal="cannot decide")), "invalid_response")]
        for response, code in cases:
            with self.subTest(code=code, response=response):
                callbacks = self.callbacks(lambda _: httpx.Response(402), lambda _: response)
                result = await run_decision_chain(self.classification, *callbacks)
                self.assertIsNone(result.result)
                self.assertEqual(result.failure_code, code)
                self.assertEqual(len(result.attempts), 2)
                self.assertTrue(all(item["status"] == "failed" for item in result.attempts))

    async def test_missing_luna_callback_has_no_fabricated_attempt(self):
        async def jev(request):
            raise JevError("payment")

        result = await run_decision_chain(self.classification, jev, None)
        self.assertIsNone(result.result)
        self.assertEqual(result.failure_code, "payment")
        self.assertEqual([attempt["source"] for attempt in result.attempts], ["jev"])
        self.assertIn("Luna", result.failure_reason)

    async def test_pre_request_configuration_failure_is_not_an_http_attempt(self):
        async def jev(request):
            raise JevError("not_configured")

        result = await run_decision_chain(self.classification, jev, None)
        self.assertEqual(result.attempts, [])
        self.assertEqual(result.failure_code, "not_configured")

    async def test_missing_luna_preserves_first_jev_failure_code(self):
        for code in ["payment", "invalid_response"]:
            with self.subTest(code=code):
                async def jev(request):
                    raise JevError(code)

                result = await run_decision_chain(self.classification, jev, None)
                self.assertEqual(result.failure_code, code)
                self.assertIn("Luna 配置不完整", result.failure_reason)

    async def test_local_busy_rejects_without_fallback_or_default(self):
        calls = []
        async def jev(request):
            raise JevError('busy')
        async def luna(request):
            calls.append('luna')
        with self.assertRaises(ClassificationError) as raised:
            await run_decision_chain(self.classification, jev, luna)
        self.assertEqual(raised.exception.code, 'busy')
        self.assertEqual(calls, [])

    async def test_wrong_source_rubric_and_unvalidated_results_fail_over(self):
        bad_results = [None, {"tier": "COMPLEX", "source": "luna", "rubric_version": "v1"},
                       {"tier": "COMPLEX", "source": "jev", "rubric_version": "wrong"},
                       ClassificationResult.model_construct(tier="UNKNOWN", source="jev", rubric_version="v1")]
        for answer in bad_results:
            with self.subTest(answer=answer):
                calls = []

                async def jev(request):
                    calls.append("jev")
                    return answer

                async def luna(request):
                    calls.append("luna")
                    return ClassificationResult(tier="SIMPLE", source="luna", rubric_version=request.rubric.version)

                result = await run_decision_chain(self.classification, jev, luna)
                self.assertEqual(result.result.tier, "SIMPLE")
                self.assertEqual(result.failure_code, "invalid_response")
                self.assertEqual(calls, ["jev", "luna"])

    async def test_total_budget_cancels_current_jev_and_never_starts_luna(self):
        cleanup = asyncio.Event()
        calls = []

        async def jev(request):
            calls.append("jev")
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()

        async def luna(request):
            calls.append("luna")
            return ClassificationResult(tier="SIMPLE", source="luna", rubric_version="v1")

        result = await run_decision_chain(self.classification, jev, luna, total_timeout_seconds=0.02)
        self.assertTrue(cleanup.is_set())
        self.assertEqual(calls, ["jev"])
        self.assertIsNone(result.result)
        self.assertEqual(result.failure_code, "timeout")
        self.assertEqual([(item["source"], item["error_code"]) for item in result.attempts], [("jev", "timeout")])

    async def test_total_budget_timeout_is_attributed_to_running_luna(self):
        cleanup = asyncio.Event()

        async def jev(request):
            raise JevError("payment")

        async def luna(request):
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()

        result = await run_decision_chain(self.classification, jev, luna, total_timeout_seconds=0.02)
        self.assertTrue(cleanup.is_set())
        self.assertEqual(result.failure_code, "timeout")
        self.assertEqual([(item["source"], item["error_code"]) for item in result.attempts], [("jev", "payment"), ("luna", "timeout")])

    async def test_callback_swallowing_budget_cancellation_cannot_return_late_success(self):
        async def jev(request):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return ClassificationResult(tier="SIMPLE", source="jev", rubric_version=request.rubric.version)

        result = await run_decision_chain(self.classification, jev, None, total_timeout_seconds=0.02)
        self.assertIsNone(result.result)
        self.assertEqual(result.failure_code, "timeout")
        self.assertEqual([(item["source"], item["status"]) for item in result.attempts], [("jev", "failed")])

    async def test_caller_cancellation_propagates_and_releases_luna_adapter_slot(self):
        started = asyncio.Event()
        cleanup = asyncio.Event()
        self.luna = LunaClassifier(LunaSettings(api_key="test-luna-key", base_url="https://luna.example.test"), max_concurrent=1)

        async def hanging_luna(request):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()

        callbacks = self.callbacks(lambda _: httpx.Response(401), hanging_luna)
        task = asyncio.create_task(run_decision_chain(self.classification, *callbacks))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cleanup.is_set())
        recovered = await run_decision_chain(self.classification, *self.callbacks(
            lambda _: httpx.Response(401), lambda _: httpx.Response(200, json=luna_answer())))
        self.assertEqual(recovered.result.source, "luna")

    async def test_unexpected_callback_errors_are_not_misreported_as_classifier_failures(self):
        calls = []

        async def luna(request):
            calls.append("luna")

        for error in [RuntimeError("programming error"), TimeoutError("untranslated adapter timeout")]:
            async def jev(request):
                raise error

            with self.assertRaises(type(error)):
                await run_decision_chain(self.classification, jev, luna)
        self.assertEqual(calls, [])

    async def test_safe_error_reason_does_not_reuse_subclass_exception_text(self):
        async def jev(request):
            error = JevError("payment")
            error.args = ("private-task test-secret upstream-body",)
            raise error

        result = await run_decision_chain(self.classification, jev, None)
        self.assertNotIn("test-secret", result.failure_reason)
        self.assertNotIn("private-task", result.failure_reason)
        self.assertNotIn("upstream-body", result.failure_reason)

    async def test_invalid_total_budgets_are_rejected_before_calling_classifiers(self):
        async def never_called(request):
            self.fail("invalid budget must not invoke a callback")

        for budget in [0, -1, True, float("nan"), float("inf"), "25"]:
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                await run_decision_chain(self.classification, never_called, never_called, total_timeout_seconds=budget)


if __name__ == "__main__":
    unittest.main()
