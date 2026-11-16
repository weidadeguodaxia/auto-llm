"""Managed business API boundaries with virtual keys and mocked upstreams only."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from backend.classification import ClassificationResult
from backend.proxy import BusinessProxy, ProxySettings
from backend.test_access_api import AccessApiFixture, main


class BusinessApiTests(AccessApiFixture):
    def install_proxy(self, handler, *, max_concurrent=16):
        proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(handler), max_concurrent=max_concurrent)
        self.stack.enter_context(patch.object(main, "PROXY", proxy))

    @staticmethod
    def answer(model, **extra):
        return httpx.Response(200, json={
            "id": "resp_synthetic", "object": "response", "status": "completed", "model": model,
            "output": [], "usage": {"input_tokens": 9, "output_tokens": 2}, **extra,
        })

    async def test_direct_model_accepts_image_only_input_without_classification(self):
        created = await self.make_key()
        result = await self.post(created["api_key"], {"model": "alpha--sol-a", "input": [{"role": "user", "content": [
            {"type": "input_image", "image_url": "https://images.example.test/synthetic.png"}]}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.classify.assert_not_awaited()
        self.assertEqual(len(self.calls), 1)

    async def test_stored_legacy_rules_cannot_bypass_business_classification(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        legacy = self.config.model_dump()
        legacy["policies"][0]["rules"] = [{"id": "old-rule", "label": "历史规则",
            "keywords": ["安全", "架构"], "target": "sol-a", "priority": 1}]
        self.config_store.save(legacy, expected_revision=1)
        self.classify.return_value = ClassificationResult(tier="SIMPLE", source="jev", rubric_version="v1")
        result = await self.post(created["api_key"], {"model": "自动优选", "input": "安全架构",
                                                     "allowed_models": ["alpha--luna-a"]})
        self.assertEqual(result.status_code, 200, result.text)
        self.classify.assert_awaited_once()
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-luna")
        self.assertNotIn("rules", main._config_snapshot()[0].model_dump()["policies"][0])

    async def test_unauthorized_classifier_tier_is_rejected_without_downgrade(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        self.classify.return_value = ClassificationResult(tier="REASONING", source="jev", rubric_version="v1")
        result = await self.post(created["api_key"], {"model": "自动优选", "input": "inspect the requested scope",
                                                     "allowed_models": ["alpha--luna-a"]})
        self.assertEqual(result.status_code, 403, result.text)
        self.classify.assert_awaited_once()
        self.assertEqual(self.calls, [])

    async def test_business_failure_does_not_retry_classification_or_business(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        def upstream(request):
            self.calls.append(request)
            return httpx.Response(429, json={"error": {"message": "private upstream prompt synthetic-provider-alpha-secret"}},
                                  headers={"Retry-After": "3"})
        self.install_proxy(upstream)
        result = await self.post(created["api_key"], {"model": "自动优选", "input": "inspect the requested scope"})
        self.assertEqual(result.status_code, 429, result.text)
        self.assertEqual(result.headers.get("retry-after"), "3")
        self.classify.assert_awaited_once()
        self.assertEqual([r.method for r in self.calls], ["POST"])
        for secret in ("private upstream", "synthetic-provider-alpha-secret", created["api_key"]):
            self.assertNotIn(secret, result.text)

    async def test_unsupported_stateful_shapes_fail_before_network(self):
        created = await self.make_key()
        for extra in ({"previous_response_id": "resp_previous"}, {"conversation": "conv_synthetic"}, {"background": True}):
            with self.subTest(extra=extra):
                result = await self.post(created["api_key"], {"model": "alpha--sol-a", "input": "example", **extra})
                self.assertEqual(result.status_code, 501, result.text)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_demo_control_fields_cannot_enter_managed_business_requests(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        for extra in ({"decision_mode": "simulation"}, {"skip_rules": True}, {"jev_failed": True},
                      {"fallback_failed": True}, {"fallback_invalid": True}, {"previous_task": "private"}):
            with self.subTest(extra=extra):
                result = await self.post(created["api_key"], {"model": "自动优选", "input": "example", **extra})
                self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_configuration_update_during_classification_does_not_mix_snapshots(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        changed = self.config.model_copy(deep=True)
        next(model for model in changed.models if model.id == "sol-a").upstream = "new-sol-upstream"
        async def classify(*args, **kwargs):
            self.config_store.save(changed.model_dump(), expected_revision=1)
            return ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")
        self.classify.side_effect = classify
        result = await self.post(created["api_key"], {"model": "自动优选", "input": "inspect the requested scope"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.config_store.revision, 2)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")

    async def test_provider_update_during_classification_keeps_original_connection_snapshot(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        async def classify(*args, **kwargs):
            self.access.update_provider("alpha", {"base_url": "https://new-alpha.example.test/v1",
                                                   "api_key": "synthetic-new-alpha-secret"}, self.access.revision)
            return ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")
        self.classify.side_effect = classify
        result = await self.post(created["api_key"], {"model": "自动优选", "input": "inspect the requested scope"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.calls[-1].url.host, "alpha.example.test")
        self.assertEqual(self.calls[-1].headers["authorization"], "Bearer synthetic-provider-alpha-secret")
        self.assertEqual(self.access.snapshot()["providers"][0]["base_url"], "https://new-alpha.example.test/v1")

    async def test_parallel_business_requests_keep_provider_keys_and_inputs_isolated(self):
        first_key = await self.make_key(name="甲调用", models=["sol-a"])
        second_key = await self.make_key(name="乙调用", providers=["beta"], models=["sol-b"])
        async def upstream(request):
            await asyncio.sleep(0)
            self.calls.append(request)
            sent = json.loads(request.content)
            expected = "alpha" if sent["input"] == "a" else "beta"
            self.assertEqual(request.headers["authorization"], f"Bearer synthetic-provider-{expected}-secret")
            return self.answer(sent["model"], metadata={"request": sent["input"]})
        self.install_proxy(upstream)
        first, second = await asyncio.gather(
            self.post(first_key["api_key"], {"model": "alpha--sol-a", "input": "a"}),
            self.post(second_key["api_key"], {"model": "beta--sol-b", "input": "b"}))
        for response, expected in ((first, "a"), (second, "b")):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["metadata"], {"request": expected})
            self.assertNotIn("synthetic-provider", response.text)
        self.assertEqual(len(self.calls), 2)
        self.classify.assert_not_awaited()

    async def test_unknown_automatic_continuations_fail_instead_of_reclassifying_tool_output(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        cases = ["继续", "continue!", [{"role": "user", "content": "original task"},
                 {"type": "function_call_output", "call_id": "call_synthetic", "output": "安全架构"}],
                 [{"role": "user", "content": "original task"}, {"role": "tool", "content": "安全架构"}]]
        for task in cases:
            with self.subTest(task=task):
                result = await self.post(created["api_key"], {"model": "自动优选", "input": task})
                self.assertEqual(result.status_code, 409, result.text)
                if isinstance(task, str):
                    self.assertEqual(result.json()["error"]["code"], "missing_context")
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_latest_user_task_is_classified_with_safe_history_without_system_or_tool_text(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        result = await self.post(created["api_key"], {"model": "自动优选", "input": [
            {"role": "system", "content": "安全架构"}, {"role": "user", "content": "old task"},
            {"type": "function_call_output", "call_id": "call_synthetic", "output": "安全架构"},
            {"role": "user", "content": [{"type": "input_text", "text": "检视此项工作的范围"}]},
        ]})
        self.assertEqual(result.status_code, 200, result.text)
        self.classify.assert_awaited_once()
        task = json.loads(self.classify.call_args.args[1].task)
        self.assertEqual(task["current_user_message"], "检视此项工作的范围")
        self.assertEqual(task["history"], [{"role": "user", "content": "old task"}])
        self.assertFalse(task["older_history_omitted"])
        self.assertNotIn("安全架构", self.classify.call_args.args[1].task)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")

    async def test_policy_alias_cannot_collide_with_a_concrete_model(self):
        config = self.config.model_dump()
        config["policies"][0]["id"] = "sol-a"
        config["default_policy"] = "sol-a"
        with self.assertRaises(ValidationError):
            main.DemoConfig.model_validate(config)

    async def test_invalid_unicode_and_non_scalar_content_types_are_safe(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        response = await self.client.post("/v1/responses",
            content=b'{"model":"auto","input":"\\ud800","vendor_extension":{"text":"private"}}',
            headers={"Authorization": f'Bearer {created["api_key"]}', "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("private", response.text)
        malformed = [[{"role": "user", "content": [{"type": [], "text": "private"}]}],
                     [{"role": {"untrusted": True}, "type": [], "content": "private"}]]
        for items in malformed:
            response = await self.post(created["api_key"], {"model": "自动优选", "input": items})
            self.assertIn(response.status_code, {422, 501})
            self.assertNotIn("private", response.text)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_nonfinite_numbers_in_unknown_nested_fields_return_safe_422(self):
        created = await self.make_key()
        for value in ("NaN", "Infinity", "-Infinity", "1e999"):
            with self.subTest(number=value):
                raw = ('{"model":"alpha--sol-a","input":"synthetic-private-task",'
                       '"vendor_extra":{"nested":[{"value":' + value + '}]}}')
                response = await self.client.post("/v1/responses", content=raw,
                    headers={"Authorization": f'Bearer {created["api_key"]}', "Content-Type": "application/json"})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("synthetic-private-task", response.text)
                self.assertNotIn(created["api_key"], response.text)
                self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_disconnect_cancels_classification_and_business_without_slot_leak(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        for phase in ("classification", "business"):
            with self.subTest(phase=phase):
                entered, cancelled, disconnect = asyncio.Event(), asyncio.Event(), asyncio.Event()
                async def blocked(*args, **kwargs):
                    entered.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
                async def receive():
                    await disconnect.wait()
                    return {"type": "http.disconnect"}
                self.classify.side_effect = blocked if phase == "classification" else None
                self.install_proxy(blocked if phase == "business" else self.upstream, max_concurrent=1)
                request = Request({"type": "http", "method": "POST", "path": "/v1/responses", "scheme": "https",
                    "server": ("console.example.test", 443), "query_string": b"",
                    "headers": [(b"authorization", f'Bearer {created["api_key"]}'.encode())]}, receive=receive)
                model = "自动优选" if phase == "classification" else "alpha--sol-a"
                pending = asyncio.create_task(main.create_response(main.ResponsesRequest(model=model, input="inspect task"), request))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    disconnect.set()
                    with self.assertRaises(HTTPException) as caught:
                        await asyncio.wait_for(pending, 1)
                    self.assertEqual(caught.exception.status_code, 499)
                    self.assertTrue(cancelled.is_set())
                    self.assertFalse(main.PROXY._slots.locked())
                finally:
                    if not pending.done():
                        pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
