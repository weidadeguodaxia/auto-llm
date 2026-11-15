"""S6 managed diagnostics acceptance; synthetic credentials and mock upstreams only."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from starlette.requests import Request

from backend.classification import ClassificationError, ClassificationResult
from backend.config_store import ConfigStore
from backend.access_store import AccessStore
from backend.jev import JevSettings
from backend.luna import LunaClassifier, LunaSettings
from backend.observability import ObservationStore
from backend.proxy import BusinessProxy, ProxySettings
from backend.security import Security, SecuritySettings, make_password_hash

with patch("backend.jev.dotenv_values", return_value={}), patch.dict(os.environ, {}, clear=True):
    from backend import main

from backend.test_streaming_api import AsgiExchange, SyntheticStream, response_event


class S6ApiTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "synthetic-s6-admin-password"
        cls.password_hash = make_password_hash(cls.password)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.config = main.CONFIG.model_copy(deep=True)
        self.access = AccessStore(Path(directory) / "access.json")
        for provider_id, base_url in (("dev", "https://business.example.test/v1"), ("hermes", "https://hermes.example.test/v1")):
            self.access.create_provider({"id": provider_id, "name": provider_id, "type": "openai",
                "base_url": base_url, "api_key": f"synthetic-provider-{provider_id}-key",
                "model_whitelist": [], "enabled": True}, self.access.revision)
        original_models = {model.id: model for model in self.config.models}
        dev_policy = next(policy for policy in self.config.policies if policy.id == "dev-auto")
        for model in self.config.models:
            if model.id != "auto":
                model.provider_type = "openai"
                model.name = model.id
                model.upstream = dev_policy.upstream_overrides.get(model.id, model.upstream)
        hermes_policy = next(policy for policy in self.config.policies if policy.id == "hermes-auto")
        hermes_ids = {model_id: f"hermes-{model_id}" for model_id in hermes_policy.allowed_models}
        for original_id, mapped_id in hermes_ids.items():
            self.config.models.append(main.DemoModel(id=mapped_id, name=mapped_id, provider_type="openai",
                upstream=hermes_policy.upstream_overrides[original_id], description=original_models[original_id].description))
        hermes_policy.allowed_models = [hermes_ids[name] for name in hermes_policy.allowed_models]
        hermes_policy.tier_models = {tier: hermes_ids[name] for tier, name in hermes_policy.tier_models.items()}
        hermes_policy.final_default = hermes_ids[hermes_policy.final_default]
        for policy in self.config.policies:
            policy.upstream_overrides = {}
        self.config = main.DemoConfig.model_validate(self.config.model_dump())
        self.token_record, self.token = self.access.create_key({"name": "S6 dev", "provider_ids": ["dev"],
            "model_ids": [], "auto_enabled": True, "policy_id": "dev-auto", "enabled": True}, self.access.revision)
        self.hermes_record, self.hermes_token = self.access.create_key({"name": "S6 hermes", "provider_ids": ["hermes"],
            "model_ids": [], "auto_enabled": True, "policy_id": "hermes-auto", "enabled": True}, self.access.revision)
        self.store = ConfigStore(Path(directory) / "config.sqlite3")
        self.stack.callback(self.store.close)
        self.store.save(self.config.model_dump(), expected_revision=0)
        self.observations = ObservationStore()
        self.luna = LunaClassifier(LunaSettings(api_key="synthetic-luna-key", base_url="https://luna.example.test"))
        for name, value in (
            ("SECURITY", Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))),
            ("CONFIG", self.config), ("CONFIG_STORE", self.store), ("_CONFIG_REVISION", 1),
            ("ACCESS_STORE", self.access), ("CLASSIFIER_STORE", None),
            ("_rubric_versions", {self.config.rubric.version: dict(self.config.rubric.tiers)}),
            ("OBSERVATIONS", self.observations),
            ("JEV_SETTINGS", JevSettings(api_key="synthetic-jev-key", base_url="https://jev.example.test")),
            ("LUNA_CLASSIFIER", self.luna),
        ):
            self.stack.enter_context(patch.object(main, name, value))
        self.jev = self.stack.enter_context(patch.object(main, "classify", new_callable=AsyncMock))
        self.jev.return_value = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")
        self.luna_call = self.stack.enter_context(patch.object(self.luna, "classify", new_callable=AsyncMock))
        self.luna_call.return_value = ClassificationResult(tier="REASONING", source="luna", rubric_version="v1")
        self.calls = []
        self.install_proxy(self.default_upstream)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="https://console.example.test")
        self.addAsyncCleanup(self.client.aclose)
        self.csrf = None

    def install_proxy(self, handler):
        self.stack.enter_context(patch.object(main, "PROXY", BusinessProxy(
            ProxySettings(base_url="https://business.example.test/v1"), transport=httpx.MockTransport(handler))))

    def default_upstream(self, request):
        self.calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": name} for name in ("gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna",
                                          "hermes-sol", "hermes-terra", "hermes-luna")
            ]})
        return httpx.Response(200, json={"id": "resp_synthetic", "object": "response",
            "status": "completed", "model": json.loads(request.content)["model"], "output": []})

    async def login(self):
        result = await self.client.post("/api/auth/login", json={"password": self.password})
        self.assertEqual(result.status_code, 200, result.text)
        self.csrf = result.json()["csrf_token"]

    async def post(self, body, key=None):
        return await self.client.post("/v1/responses", json=body, headers={"Authorization": f"Bearer {key or self.token}"})

    async def probe(self, body, *, csrf=True):
        return await self.client.post("/api/classifiers/test", json=body,
            headers={"X-CSRF-Token": self.csrf} if csrf and self.csrf else {})

    async def records(self):
        result = await self.client.get("/api/observability")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers.get("cache-control"), "no-store")
        return result.json()

    async def test_management_requires_independent_login_and_probe_csrf(self):
        for path in ("/api/observability", "/api/evaluation-suite"):
            denied = await self.client.get(path, headers={"Authorization": "Bearer synthetic-business-only-key"})
            self.assertEqual(denied.status_code, 401)
        self.assertEqual((await self.probe({"source": "jev", "mode": "configuration"})).status_code, 401)
        await self.login()
        self.assertEqual((await self.probe({"source": "jev", "mode": "configuration"}, csrf=False)).status_code, 403)
        self.assertEqual((await self.probe({"source": "jev", "mode": "configuration"})).status_code, 200)
        self.jev.assert_not_awaited()
        self.luna_call.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_demo_cannot_expose_records_or_run_connection_tests(self):
        with patch.object(main, "SECURITY", Security(SecuritySettings(mode="demo"))):
            self.assertEqual((await self.client.get("/api/observability")).status_code, 409)
            self.assertEqual((await self.probe({"source": "jev", "mode": "configuration"})).status_code, 409)
        self.jev.assert_not_awaited()

    async def test_observability_validates_pagination_and_reports_configuration_only_health(self):
        await self.login()
        result = await self.records()
        self.assertEqual(result["health"]["basis"], "configuration_only")
        self.assertEqual(result["records"], [])
        self.assertIsNone(result["stats"]["avg_latency_ms"])
        for query in ("?limit=0", "?limit=201", "?before=private-invalid-cursor"):
            rejected = await self.client.get("/api/observability" + query)
            self.assertEqual(rejected.status_code, 422)
            self.assertNotIn("private-invalid-cursor", rejected.text)

    async def test_fallback_business_record_is_reproducible_without_prompt_or_keys(self):
        self.jev.side_effect = ClassificationError("authentication", "jev")
        private = "synthetic-private-current-task"
        result = await self.post({"model": "自动优选", "input": private}, key=self.hermes_token)
        self.assertEqual(result.status_code, 200, result.text)
        await self.login()
        snapshot = await self.records()
        record = snapshot["records"][0]
        self.assertEqual((record["policy"], record["requested_model"], record["selected_model"]),
                         ("hermes-auto", "自动优选", "hermes-sol"))
        self.assertEqual((record["decision_tier"], record["source"], record["failure_code"]),
                         ("REASONING", "fallback", "authentication"))
        self.assertEqual(record["config_revision"], 1)
        self.assertEqual(record["upstream_model"], "hermes-sol")
        self.assertEqual(record["outcome"], "completed")
        self.assertEqual([(row["source"], row["status"]) for row in record["classification_attempts"]],
                         [("jev", "failed"), ("luna", "success")])
        text = json.dumps(snapshot)
        for value in (private, self.hermes_token, "synthetic-provider-hermes-key", "synthetic-jev-key", "synthetic-luna-key"):
            self.assertNotIn(value, text)

    async def test_unknown_client_identifiers_never_enter_records(self):
        # Direct upstream names are allowed by an empty provider whitelist.
        # Exercise an explicit rejection while preserving S6's metadata boundary.
        self.access.update_provider("dev", {"model_whitelist": [
            model.upstream for model in self.config.models if model.id != "auto"
        ]}, self.access.revision)
        secret = "synthetic-secret-model-label"
        result = await self.post({"model": secret, "input": "private task", "policy": "dev-auto"})
        self.assertEqual(result.status_code, 403)
        await self.login()
        snapshot = await self.records()
        self.assertNotIn(secret, json.dumps(snapshot))
        self.assertIsNone(snapshot["records"][0]["requested_model"])
        self.assertEqual(snapshot["records"][0]["error_code"], "permission")
        self.assertEqual(self.calls, [])

    async def test_unauthorized_classification_retains_alias_tier_and_attempt(self):
        self.jev.return_value = ClassificationResult(tier="REASONING", source="jev", rubric_version="v1")
        result = await self.post({"model": "自动优选", "input": "synthetic-private-task", "allowed_models": ["dev--sol"]})
        self.assertEqual(result.status_code, 403)
        await self.login()
        record = (await self.records())["records"][0]
        self.assertEqual(record["requested_model"], "自动优选")
        self.assertEqual(record["decision_tier"], "REASONING")
        self.assertEqual(record["selected_model"], "astra")
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["error_code"], "permission")
        self.assertEqual(len(record["classification_attempts"]), 1)
        self.assertEqual(self.calls, [])

    async def test_direct_upstream_error_is_safe_and_recorded_without_classification(self):
        def upstream(request):
            if request.method == "GET":
                return self.default_upstream(request)
            self.calls.append(request)
            return httpx.Response(429, json={"error": {"message": "synthetic-upstream-private-body"}})
        self.install_proxy(upstream)
        result = await self.post({"model": "dev--sol", "input": "synthetic-private-task"})
        self.assertEqual(result.status_code, 429)
        await self.login()
        snapshot = await self.records()
        record = snapshot["records"][0]
        self.assertEqual((record["source"], record["outcome"], record["http_status"]), ("direct", "failed", 429))
        self.assertEqual(record["error_code"], "rate_limit")
        self.assertNotIn("synthetic-upstream-private-body", json.dumps(snapshot))
        self.jev.assert_not_awaited()

    async def test_simulated_preview_does_not_increment_real_classifier_statistics(self):
        await self.login()
        result = await self.client.post("/api/route-preview", json={"input": "synthetic-private-task", "decision_mode": "simulation"},
                                        headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(result.status_code, 200, result.text)
        snapshot = await self.records()
        self.assertEqual(snapshot["stats"]["classifiers"]["jev"]["real"]["attempts"], 0)
        self.assertEqual(snapshot["stats"]["classifiers"]["jev"]["simulated"]["success"], 1)
        self.assertTrue(snapshot["records"][0]["classification_simulated"])
        self.assertNotIn("synthetic-private-task", json.dumps(snapshot))
        self.jev.assert_not_awaited()

    async def test_rejected_simulated_tier_keeps_simulation_source_and_tier(self):
        await self.login()
        result = await self.client.post("/api/route-preview",
            json={"input": "修正 README 拼写", "decision_mode": "simulation", "allowed_models": ["sol"]},
            headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(result.status_code, 403, result.text)
        snapshot = await self.records()
        record = snapshot["records"][0]
        self.assertEqual((record["source"], record["decision_tier"], record["selected_model"]),
                         ("jev", "SIMPLE", "luna"))
        self.assertTrue(record["classification_simulated"])
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(snapshot["stats"]["classifiers"]["jev"]["real"]["attempts"], 0)
        self.jev.assert_not_awaited()

    async def test_recording_failure_cannot_change_successful_business_result(self):
        with patch.object(self.observations, "record", side_effect=RuntimeError("synthetic-private-recording-error")):
            result = await self.post({"model": "dev--sol", "input": "synthetic-private-task"})
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("synthetic-private-recording-error", result.text)

    async def test_configuration_probe_has_no_external_calls_or_real_health_samples(self):
        await self.login()
        for source in ("jev", "luna"):
            result = await self.probe({"source": source, "mode": "configuration"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertTrue(result.json()["configured"])
            self.assertFalse(result.json()["external_called"])
            self.assertIsNone(result.json()["tier"])
        snapshot = await self.records()
        self.assertEqual(snapshot["stats"]["by_kind"]["connection_test"], 2)
        for source in ("jev", "luna"):
            self.assertEqual(snapshot["stats"]["classifiers"][source]["real"]["attempts"], 0)
        self.jev.assert_not_awaited()
        self.luna_call.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_live_probe_requires_explicit_paid_flag_and_forbids_target_or_prompt_override(self):
        await self.login()
        for source in ("jev", "luna"):
            result = await self.probe({"source": source, "mode": "live"})
            self.assertEqual(result.status_code, 422)
        for field in ("base_url", "api_key", "model", "prompt", "input"):
            result = await self.probe({"source": "jev", "mode": "live", "allow_paid_requests": True,
                                       field: "synthetic-private-override"})
            self.assertEqual(result.status_code, 422)
            self.assertNotIn("synthetic-private-override", result.text)
        self.jev.assert_not_awaited()
        self.luna_call.assert_not_awaited()

    async def test_live_probes_use_fixed_sample_and_only_requested_classifier(self):
        await self.login()
        result = await self.probe({"source": "luna", "mode": "live", "allow_paid_requests": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((result.json()["status"], result.json()["tier"]), ("success", "REASONING"))
        self.jev.assert_not_awaited()
        self.luna_call.assert_awaited_once()
        data = self.luna_call.call_args.args[0]
        self.assertEqual(data.task, "仅将给定文本 hello 转为大写，不修改其他内容。")
        self.assertIn("https://console.example.test", self.luna_call.call_args.kwargs["prohibited_origins"])
        self.jev.side_effect = ClassificationError("authentication", "jev")
        result = await self.probe({"source": "jev", "mode": "live", "allow_paid_requests": True})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["status"], "failed")
        self.assertEqual(result.json()["error_code"], "authentication")
        self.assertEqual(self.luna_call.await_count, 1)  # A connection test never falls back.
        snapshot = await self.records()
        self.assertEqual(snapshot["stats"]["classifiers"]["jev"]["real"]["failed"], 1)
        self.assertEqual(snapshot["stats"]["classifiers"]["luna"]["real"]["success"], 1)

    async def test_unexpected_probe_exception_is_safe_and_does_not_fall_back(self):
        await self.login()
        self.jev.side_effect = RuntimeError("synthetic-private-upstream-exception")
        result = await self.probe({"source": "jev", "mode": "live", "allow_paid_requests": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "failed")
        self.assertEqual(result.json()["error_code"], "invalid_response")
        self.assertNotIn("synthetic-private-upstream-exception", result.text)
        snapshot = await self.records()
        self.assertNotIn("synthetic-private-upstream-exception", json.dumps(snapshot))
        self.assertEqual(snapshot["records"][0]["outcome"], "failed")
        self.luna_call.assert_not_awaited()

    async def test_evaluation_suite_is_explicitly_draft_and_not_a_live_quality_claim(self):
        await self.login()
        response = await self.client.get("/api/evaluation-suite")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertGreater(result["case_count"], 0)
        self.assertFalse(result["live_runs_available"])
        self.assertNotIn("accuracy", result)
        self.assertIn("draft", json.dumps(result))
        self.jev.assert_not_awaited()

    async def test_stream_terminal_failure_and_eof_do_not_count_as_http_200_success(self):
        await self.login()
        for terminal in ("response.failed", "response.incomplete", "response.completed", None):
            with self.subTest(terminal=terminal):
                async def producer():
                    yield response_event("response.created")
                    if terminal:
                        yield response_event(terminal, **({"error": {"message": "synthetic-private-upstream-error"}}
                                                         if terminal == "response.failed" else {}))
                stream = SyntheticStream(producer)
                def upstream(request):
                    if request.method == "GET":
                        return self.default_upstream(request)
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
                self.install_proxy(upstream)
                response = await self.post({"model": "dev--sol", "input": "synthetic-private-task", "stream": True})
                self.assertEqual(response.status_code, 200)
                record = (await self.records())["records"][0]
                expected = {"response.failed": "failed", "response.incomplete": "incomplete", "response.completed": "completed", None: "failed"}[terminal]
                self.assertEqual(record["outcome"], expected)
                if terminal is None:
                    self.assertEqual(record["error_code"], "stream_incomplete")
                self.assertNotIn("synthetic-private-upstream-error", json.dumps(record))
                self.assertTrue(stream.closed.is_set())

    async def test_stream_disconnect_is_recorded_as_cancelled_and_releases_upstream(self):
        async def producer():
            yield response_event("response.created")
            await asyncio.Future()
        stream = SyntheticStream(producer)
        def upstream(request):
            if request.method == "GET":
                return self.default_upstream(request)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
        self.install_proxy(upstream)
        exchange = AsgiExchange(main.app, {"model": "dev--sol", "input": "synthetic-private-task", "stream": True}, key=self.token, spec_version="2.4")
        try:
            await exchange.wait_for(lambda: b"response.created" in exchange.content)
            exchange.disconnected.set()
            await asyncio.wait_for(exchange.task, 1)
        finally:
            if not exchange.task.done():
                exchange.task.cancel()
            await asyncio.gather(exchange.task, return_exceptions=True)
        record = self.observations.snapshot()["records"][0]
        self.assertEqual((record["outcome"], record["error_code"]), ("cancelled", "cancelled"))
        self.assertTrue(stream.closed.is_set())

    async def test_connection_test_disconnect_cancels_call_and_records_safe_attempt(self):
        entered, released, disconnect = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def slow_jev(settings, data):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                released.set()
        self.jev.side_effect = slow_jev
        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}
        request = Request({"type": "http", "method": "POST", "scheme": "https",
            "server": ("console.example.test", 443), "path": "/api/classifiers/test", "query_string": b"",
            "headers": [(b"host", b"console.example.test")]}, receive=receive)
        pending = asyncio.create_task(main.test_classifier(
            main.ClassifierTestRequest(source="jev", mode="live", allow_paid_requests=True), request))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            disconnect.set()
            with self.assertRaises(HTTPException) as raised:
                await asyncio.wait_for(pending, 1)
            self.assertEqual(raised.exception.status_code, 499)
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        self.assertTrue(released.is_set())
        record = self.observations.snapshot()["records"][0]
        self.assertEqual(record["outcome"], "cancelled")
        self.assertEqual(record["classification_attempts"][0]["error_code"], "cancelled")


if __name__ == "__main__":
    unittest.main()
