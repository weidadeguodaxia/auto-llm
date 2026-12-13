"""End-to-end tests for Responses background mode and GPT-6.3 Astra persistent reasoning."""
from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

import httpx

from backend import quota_pricing
from backend.classification import ClassificationResult
from backend.model_catalog import ModelCatalog
from backend.proxy import BusinessProxy, ProxySettings
from backend.route_continuations import PersistentContinuationRoutes
from backend.test_access_api import AccessApiFixture, main
from backend.test_streaming_api import AsgiExchange, SyntheticStream, data_events, response_event, sse


class BackgroundResponsesTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        self.continuations_db = self.directory / "continuations.sqlite3"
        self.routes = PersistentContinuationRoutes(self.continuations_db)
        self.addCleanup(self.routes.close)
        self.stack.enter_context(patch.object(main, "CONTINUATIONS", self.routes))
        self.catalog = ModelCatalog(self.directory / "catalog.json")
        self.stack.enter_context(patch.object(main, "_model_catalog", return_value=self.catalog))

    def install_proxy(self, handler, *, max_concurrent=16):
        proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(handler), max_concurrent=max_concurrent)
        self.stack.enter_context(patch.object(main, "PROXY", proxy))

    def _enable_quota(self, model_name: str, *, input_price="8", cached_price="0.4", output_price="40"):
        usage = main._usage_store()
        quota_pricing.set_rate(usage, model_name, {
            "input": input_price, "cached_input": cached_price,
            "cache_write": None, "output": output_price,
        })
        usage.writer.run(lambda db: db.execute(
            "INSERT INTO quota_settings(id,enabled) VALUES(1,1) ON CONFLICT(id) DO UPDATE SET enabled=1"
        ))

    def _auth_headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    async def test_background_non_stream_poll_settlement_usage_backfill_and_idempotency(self):
        self._enable_quota("up-a-sol", input_price="10", cached_price="1", output_price="20")
        created = await self.make_key(models=["sol-a"])
        key = created["api_key"]
        key_id = created["virtual_key"]["id"]
        poll_count = 0

        def upstream(request: httpx.Request):
            nonlocal poll_count
            self.calls.append(request)
            if request.method == "POST" and request.url.path == "/v1/responses":
                sent = json.loads(request.content)
                self.assertTrue(sent["background"])
                self.assertEqual(sent["model"], "up-a-sol")
                return httpx.Response(200, json={
                    "id": "resp_bg_001", "object": "response", "status": "queued",
                    "model": "up-a-sol", "background": True, "output": [],
                })
            if request.method == "GET" and request.url.path == "/v1/responses/resp_bg_001":
                poll_count += 1
                if poll_count == 1:
                    return httpx.Response(200, json={
                        "id": "resp_bg_001", "object": "response", "status": "in_progress",
                        "model": "up-a-sol", "background": True, "output": [],
                    })
                return httpx.Response(200, json={
                    "id": "resp_bg_001", "object": "response", "status": "completed",
                    "model": "up-a-sol", "background": True,
                    "output": [{"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                                "content": [{"type": "output_text", "text": "done", "annotations": []}]}],
                    "usage": {"input_tokens": 1000, "output_tokens": 500,
                              "input_tokens_details": {"cached_tokens": 200},
                              "output_tokens_details": {"reasoning_tokens": 100}},
                })
            raise AssertionError(f"unexpected {request.method} {request.url}")

        self.install_proxy(upstream)
        # 1. Create background response -> queued
        create_res = await self.post(key, {"model": "auto-sol", "input": "long task", "background": True})
        self.assertEqual(create_res.status_code, 200, create_res.text)
        body = create_res.json()
        self.assertEqual(body["id"], "resp_bg_001")
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["model"], "auto-sol")

        # Quota is pending (not yet settled); usage row recorded as queued (not 499!)
        quota_store = main._quota_store()
        status_before = quota_store.status(key_id)
        self.assertEqual(status_before["pending_count"], 1)
        self.assertEqual(status_before["windows"]["5h"]["used_usd"], "0")
        usage_before = main._usage_store().query(start=0, end=10**12)
        self.assertEqual(usage_before["stats"]["total"], 1)
        self.assertEqual(usage_before["records"][0]["outcome"], "queued")
        self.assertEqual(usage_before["records"][0]["request_type"], "background")

        # 2. Poll #1 -> in_progress (still pending)
        poll1 = await self.client.get("/v1/responses/resp_bg_001", headers=self._auth_headers(key))
        self.assertEqual(poll1.status_code, 200, poll1.text)
        self.assertEqual(poll1.json()["status"], "in_progress")
        self.assertEqual(poll1.json()["model"], "auto-sol")
        self.assertEqual(quota_store.status(key_id)["pending_count"], 1)

        # 3. Poll #2 -> completed (auto-settles quota & backfills usage)
        poll2 = await self.client.get("/v1/responses/resp_bg_001?include[]=reasoning.encrypted_content",
                                      headers=self._auth_headers(key))
        self.assertEqual(poll2.status_code, 200, poll2.text)
        self.assertEqual(poll2.json()["status"], "completed")
        self.assertEqual(poll2.json()["model"], "auto-sol")
        self.assertIn("include%5B%5D=reasoning.encrypted_content", str(self.calls[-1].url))

        # Expected cost: (800*10 + 200*1 + 500*20) / 1e6 = 0.0182
        status_after = quota_store.status(key_id)
        self.assertEqual(status_after["pending_count"], 0)
        self.assertEqual(status_after["windows"]["5h"]["used_usd"], "0.0182")

        # 4. Poll #3 -> idempotent, NEVER double-charges or adds duplicate usage rows
        poll3 = await self.client.get("/v1/responses/resp_bg_001", headers=self._auth_headers(key))
        self.assertEqual(poll3.status_code, 200, poll3.text)
        self.assertEqual(quota_store.status(key_id)["windows"]["5h"]["used_usd"], "0.0182")

        usage_after = main._usage_store().query(start=0, end=10**12)
        self.assertEqual(usage_after["stats"]["total"], 1)
        self.assertEqual(usage_after["stats"]["errors"], 0)
        row = usage_after["records"][0]
        self.assertEqual(row["outcome"], "completed")
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["cached_tokens"], row["reasoning_tokens"]),
                         (1000, 500, 200, 100))

    async def test_background_stream_disconnect_and_resume_with_starting_after_and_keepalive(self):
        self._enable_quota("up-a-sol", input_price="10", cached_price="0", output_price="20")
        created = await self.make_key(models=["sol-a"])
        key = created["api_key"]
        key_id = created["virtual_key"]["id"]
        stream_gate = asyncio.Event()

        def upstream(request: httpx.Request):
            self.calls.append(request)
            if request.method == "POST" and request.url.path == "/v1/responses":
                async def initial_chunks():
                    yield response_event("response.created", model="up-a-sol", response_id="resp_stream_bg")
                    yield sse("keepalive", sequence_number=999)
                    yield sse("response.output_text.delta", sequence_number=1, delta="part1")
                    await stream_gate.wait()
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=SyntheticStream(initial_chunks))
            if request.method == "GET" and request.url.path == "/v1/responses/resp_stream_bg":
                self.assertEqual(request.url.params.get("stream"), "true")
                self.assertEqual(request.url.params.get("starting_after"), "1")
                async def resumed_chunks():
                    yield sse("keepalive", sequence_number=1000)
                    yield sse("response.output_text.delta", sequence_number=2, delta="part2")
                    yield response_event(
                        "response.completed", model="up-a-sol", response_id="resp_stream_bg",
                        usage={"input_tokens": 500, "output_tokens": 250,
                               "input_tokens_details": {"cached_tokens": 0}},
                    )
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=SyntheticStream(resumed_chunks))
            raise AssertionError(f"unexpected {request.method} {request.url}")

        self.install_proxy(upstream)
        # 1. Start streaming background request and disconnect after delta #1
        exchange = AsgiExchange(main.app, {"model": "auto-sol", "input": "stream bg", "background": True, "stream": True},
                                key=key)
        await exchange.wait_for(lambda: b"part1" in exchange.content)
        events1 = data_events(exchange.content)
        self.assertEqual(events1[0]["type"], "response.created")
        self.assertEqual(events1[0]["response"]["model"], "auto-sol")
        self.assertEqual(events1[1]["type"], "keepalive")
        await exchange.close()

        # Ownership was committed before client saw response.created; usage is in_progress (not 499)
        usage_mid = main._usage_store().query(start=0, end=10**12)
        self.assertEqual(usage_mid["records"][0]["status"], 200)
        self.assertEqual(usage_mid["records"][0]["outcome"], "in_progress")
        self.assertEqual(usage_mid["records"][0]["request_type"], "background_stream")
        self.assertEqual(main._quota_store().status(key_id)["pending_count"], 1)

        # 2. Resume stream with GET ?stream=true&starting_after=1
        resumed = await self.client.get(
            "/v1/responses/resp_stream_bg?stream=true&starting_after=1",
            headers=self._auth_headers(key),
        )
        self.assertEqual(resumed.status_code, 200, resumed.text)
        events2 = data_events(resumed.content)
        self.assertEqual([e["type"] for e in events2], ["keepalive", "response.output_text.delta", "response.completed"])
        self.assertEqual(events2[-1]["response"]["model"], "auto-sol")

        # Quota settled once: (500*10 + 250*20) / 1e6 = 0.01
        q_status = main._quota_store().status(key_id)
        self.assertEqual(q_status["pending_count"], 0)
        self.assertEqual(q_status["windows"]["5h"]["used_usd"], "0.01")
        usage_done = main._usage_store().query(start=0, end=10**12)
        self.assertEqual(usage_done["stats"]["total"], 1)
        self.assertEqual(usage_done["records"][0]["outcome"], "completed")
        self.assertEqual(usage_done["records"][0]["output_tokens"], 250)

    async def test_cancel_delete_input_items_and_isolation_boundaries(self):
        self._enable_quota("up-a-sol")
        key_a = await self.make_key(name="key-a", models=["sol-a"])
        key_b = await self.make_key(name="key-b", models=["sol-a"])

        def upstream(request: httpx.Request):
            self.calls.append(request)
            if request.method == "POST" and request.url.path == "/v1/responses":
                return httpx.Response(200, json={
                    "id": "resp_iso_1", "object": "response", "status": "queued",
                    "model": "up-a-sol", "output": [],
                })
            if request.method == "GET" and request.url.path == "/v1/responses/resp_iso_1/input_items":
                self.assertEqual(request.url.params.get("limit"), "10")
                self.assertEqual(request.url.params.get("order"), "asc")
                return httpx.Response(200, json={"object": "list", "data": [{"id": "item_1", "type": "message"}]})
            if request.method == "POST" and request.url.path == "/v1/responses/resp_iso_1/cancel":
                return httpx.Response(200, json={
                    "id": "resp_iso_1", "object": "response", "status": "cancelled",
                    "model": "up-a-sol", "output": [],
                })
            if request.method == "DELETE" and request.url.path == "/v1/responses/resp_iso_1":
                return httpx.Response(200, json={"id": "resp_iso_1", "object": "response.deleted", "deleted": True})
            raise AssertionError(f"unexpected {request.method} {request.url}")

        self.install_proxy(upstream)
        res = await self.post(key_a["api_key"], {"model": "auto-sol", "input": "hello", "background": True})
        self.assertEqual(res.status_code, 200)

        # Cross-key isolation: Key B cannot GET, cancel, delete, or list input_items (returns 404 without upstream call)
        before_calls = len(self.calls)
        for method, path in (
            ("GET", "/v1/responses/resp_iso_1"),
            ("POST", "/v1/responses/resp_iso_1/cancel"),
            ("DELETE", "/v1/responses/resp_iso_1"),
            ("GET", "/v1/responses/resp_iso_1/input_items"),
            ("GET", "/v1/responses/resp_bad..id"),
        ):
            r = await self.client.request(method, path, headers=self._auth_headers(key_b["api_key"]))
            self.assertEqual(r.status_code, 404, (method, path, r.text))
        self.assertEqual(len(self.calls), before_calls)

        # input_items succeeds for owner Key A
        items_res = await self.client.get("/v1/responses/resp_iso_1/input_items?limit=10&order=asc",
                                          headers=self._auth_headers(key_a["api_key"]))
        self.assertEqual(items_res.status_code, 200)
        self.assertEqual(items_res.json()["data"][0]["id"], "item_1")

        # Cancel succeeds and waives quota to $0, without creating a duplicate usage row
        cancel_res = await self.client.post("/v1/responses/resp_iso_1/cancel",
                                            headers=self._auth_headers(key_a["api_key"]))
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(cancel_res.json()["status"], "cancelled")
        self.assertEqual(cancel_res.json()["model"], "auto-sol")
        q_status = main._quota_store().status(key_a["virtual_key"]["id"])
        self.assertEqual(q_status["pending_count"], 0)
        self.assertEqual(q_status["windows"]["5h"]["used_usd"], "0")
        usage = main._usage_store().query(start=0, end=10**12)
        self.assertEqual(usage["stats"]["total"], 1)
        self.assertEqual(usage["records"][0]["outcome"], "cancelled")

        # Delete succeeds and blocks further GET with 404
        del_res = await self.client.delete("/v1/responses/resp_iso_1",
                                           headers=self._auth_headers(key_a["api_key"]))
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.json()["deleted"])
        after_del = await self.client.get("/v1/responses/resp_iso_1",
                                          headers=self._auth_headers(key_a["api_key"]))
        self.assertEqual(after_del.status_code, 404)

    async def test_provider_revocation_connection_change_and_restart_persistence(self):
        created = await self.make_key(models=["sol-a"])
        key = created["api_key"]
        key_id = created["virtual_key"]["id"]

        def upstream(request: httpx.Request):
            self.calls.append(request)
            if request.method == "POST":
                return httpx.Response(200, json={
                    "id": "resp_persist_1", "object": "response", "status": "queued",
                    "model": "up-a-sol", "output": [],
                })
            return httpx.Response(200, json={
                "id": "resp_persist_1", "object": "response", "status": "in_progress",
                "model": "up-a-sol", "output": [],
            })

        self.install_proxy(upstream)
        self.assertEqual((await self.post(key, {"model": "auto-sol", "input": "x", "background": True})).status_code, 200)

        # Simulate process restart by closing and reopening SQLite store
        self.routes.close()
        reopened = PersistentContinuationRoutes(self.continuations_db)
        self.addCleanup(reopened.close)
        with patch.object(main, "CONTINUATIONS", reopened):
            r1 = await self.client.get("/v1/responses/resp_persist_1", headers=self._auth_headers(key))
            self.assertEqual(r1.status_code, 200, r1.text)
            self.assertEqual(r1.json()["status"], "in_progress")

            # Change provider connection -> 409
            self.access.update_provider("alpha", {"api_key": "synthetic-rotated-provider-key"}, self.access.revision)
            r2 = await self.client.get("/v1/responses/resp_persist_1", headers=self._auth_headers(key))
            self.assertEqual(r2.status_code, 409, r2.text)

            # Revoke provider from virtual key -> 403
            self.access.update_key(key_id, {"provider_ids": ["beta"]}, self.access.revision)
            r3 = await self.client.get("/v1/responses/resp_persist_1", headers=self._auth_headers(key))
            self.assertEqual(r3.status_code, 403, r3.text)

    async def test_automatic_routing_background_tool_continuation_and_persistent_reasoning(self):
        # Add gpt-6.3-astra mapping to alpha
        alpha = self.access.snapshot()["providers"][0]
        self.access.update_provider("alpha", {"model_whitelist": [*alpha["model_whitelist"], "gpt-6.3-astra"]},
                                    self.access.revision)
        await self.login()
        initial = await self.client.get("/api/config")
        config = initial.json()
        config["models"].append({
            "id": "astra-63", "name": "gpt-6.3-astra", "upstream": "gpt-6.3-astra",
            "description": "GPT-6.3 Astra", "enabled": True,
        })
        config["policies"][0]["allowed_models"].append("astra-63")
        saved = await self.client.put("/api/config", json=config,
                                      headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(saved.status_code, 200, saved.text)

        created = await self.make_key(auto=True, policy="policy-alpha", models=["astra-63", "sol-a"])
        key = created["api_key"]

        # Verify /v1/models advertises persistent ONLY on gpt-6.3-astra, NOT on 自动优选 or sol-a
        catalog = (await self.models(key)).json()
        by_slug = {m["slug"]: m for m in catalog["models"]}
        self.assertIn("gpt-6.3-astra", by_slug, f"catalog slugs={list(by_slug)}")
        astra_efforts = [item["effort"] for item in by_slug["gpt-6.3-astra"]["supported_reasoning_levels"]]
        self.assertIn("persistent", astra_efforts)
        auto_efforts = [item["effort"] for item in by_slug["自动优选"]["supported_reasoning_levels"]]
        self.assertNotIn("persistent", auto_efforts)

        def upstream(request: httpx.Request):
            self.calls.append(request)
            if request.method == "POST" and request.url.path == "/v1/responses":
                sent = json.loads(request.content)
                if sent["model"] == "gpt-6.3-astra":
                    if sent.get("background"):
                        return httpx.Response(200, json={
                            "id": "resp_astra_p1", "object": "response", "status": "queued",
                            "model": "gpt-6.3-astra", "background": True, "output": [],
                        })
                    return httpx.Response(200, json={
                        "id": "resp_astra_sync", "object": "response", "status": "completed",
                        "model": "gpt-6.3-astra", "output": [],
                    })
                if sent.get("background"):
                    return httpx.Response(200, json={
                        "id": "resp_auto_bg", "object": "response", "status": "queued",
                        "model": "up-a-sol", "background": True, "output": [],
                    })
                return httpx.Response(200, json={
                    "id": "resp_auto_followup", "object": "response", "status": "completed",
                    "model": "up-a-sol", "output": [],
                })
            if request.method == "GET" and request.url.path == "/v1/responses/resp_astra_p1":
                return httpx.Response(200, json={
                    "id": "resp_astra_p1", "object": "response", "status": "incomplete",
                    "incomplete_details": {"reason": "reasoning_deadline_exceeded"},
                    "model": "gpt-6.3-astra",
                    "output": [
                        {"type": "reasoning_deadline", "id": "rd_1", "deadline": "2026-12-14T00:00:00Z", "reason": "activated"},
                        {"type": "clock_call", "id": "cc_1", "call_id": "clk_1"},
                        {"type": "clock_call_output", "id": "cco_1", "call_id": "clk_1", "output": "2026-12-13T12:00:00Z"},
                    ],
                })
            if request.method == "GET" and request.url.path == "/v1/responses/resp_auto_bg":
                return httpx.Response(200, json={
                    "id": "resp_auto_bg", "object": "response", "status": "completed",
                    "model": "up-a-sol",
                    "output": [{"type": "function_call", "id": "fc_1", "call_id": "bg_call_1",
                                "name": "lookup", "arguments": "{}"}],
                })
            raise AssertionError(f"unexpected {request.method} {request.url}")

        self.install_proxy(upstream)
        self.classify.return_value = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")

        # 1. Responses API persistent reasoning request on gpt-6.3-astra
        r_api = await self.post(key, {
            "model": "gpt-6.3-astra",
            "background": True,
            "tools": [{"type": "clock"}],
            "reasoning": {"experimental": {"persistent": {"deadline": "24h"}}},
            "input": [{"role": "user", "content": "schedule a league"},
                      {"type": "configuration_update", "reasoning": {"experimental": {"persistent": {"deadline": "24h"}}}}],
        })
        self.assertEqual(r_api.status_code, 200, r_api.text)
        sent_api = json.loads(self.calls[-1].content)
        self.assertEqual(sent_api["reasoning"], {"experimental": {"persistent": {"deadline": "24h"}}})
        self.assertEqual(sent_api["tools"], [{"type": "clock"}])

        # Retrieve preserves reasoning_deadline_exceeded and timing items
        r_poll = await self.client.get("/v1/responses/resp_astra_p1", headers=self._auth_headers(key))
        self.assertEqual(r_poll.status_code, 200, r_poll.text)
        self.assertEqual(r_poll.json()["incomplete_details"], {"reason": "reasoning_deadline_exceeded"})
        self.assertEqual([item["type"] for item in r_poll.json()["output"]],
                         ["reasoning_deadline", "clock_call", "clock_call_output"])

        # 2. Codex persistent wire format (reasoning.effort="disabled") accepted on gpt-6.3-astra
        r_codex = await self.post(key, {
            "model": "gpt-6.3-astra",
            "reasoning": {"effort": "disabled"},
            "input": "work continuously",
        })
        self.assertEqual(r_codex.status_code, 200, r_codex.text)
        self.assertEqual(json.loads(self.calls[-1].content)["reasoning"], {"effort": "disabled"})

        # Combining fixed effort + experimental.persistent is rejected with 400
        r_both = await self.post(key, {
            "model": "gpt-6.3-astra",
            "reasoning": {"effort": "high", "experimental": {"persistent": {"deadline": "24h"}}},
            "input": "conflict",
        })
        self.assertEqual(r_both.status_code, 400, r_both.text)

        # 3. Automatic routing background task commits tool continuation on retrieve
        base_input = [{"role": "user", "content": "analyze codebase"}]
        r_auto = await self.post(key, {"model": "自动优选", "input": base_input, "background": True})
        self.assertEqual(r_auto.status_code, 200, r_auto.text)
        self.assertEqual(self.classify.await_count, 1)
        r_auto_done = await self.client.get("/v1/responses/resp_auto_bg", headers=self._auth_headers(key))
        self.assertEqual(r_auto_done.status_code, 200)
        self.assertEqual(r_auto_done.json()["model"], "自动优选")

        # Follow-up tool output reuses the pinned route without re-classifying!
        r_followup = await self.post(key, {
            "model": "自动优选",
            "input": base_input + [
                {"type": "function_call", "call_id": "bg_call_1", "name": "lookup", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "bg_call_1", "output": "ok"},
                {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
            ],
        })
        self.assertEqual(r_followup.status_code, 200, r_followup.text)
        self.assertEqual(self.classify.await_count, 1)

    async def test_validation_errors_for_background_options_and_starting_after(self):
        created = await self.make_key(models=["sol-a"])
        key = created["api_key"]
        for payload in (
            {"model": "auto-sol", "input": "x", "background": "yes"},
            {"model": "auto-sol", "input": "x", "background": True, "background_options": "bad"},
            {"model": "auto-sol", "input": "x", "background": True, "background_options": {"completion_window": "24h"}},
            {"model": "auto-sol", "input": "x", "background": False, "background_options": {"completion_window": "2h"}},
            {"model": "auto-sol", "input": "x", "background": True, "stream": True,
             "background_options": {"completion_window": "8h"}},
        ):
            with self.subTest(payload=payload):
                r = await self.post(key, payload)
                self.assertEqual(r.status_code, 422, r.text)
        r_sa = await self.client.get("/v1/responses/resp_any?starting_after=5", headers=self._auth_headers(key))
        self.assertEqual(r_sa.status_code, 422, r_sa.text)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
