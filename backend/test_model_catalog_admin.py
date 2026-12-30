"""Manual model-capability refresh uses administrator auth and synthetic metadata."""
import asyncio
from dataclasses import replace
import json
import os
from unittest.mock import AsyncMock, patch

import httpx

from backend.model_catalog import CATALOG_URL, ModelCatalog
from backend.test_access_api import AccessApiFixture, main


class CatalogAdminTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        self.catalog = ModelCatalog(self.directory / "catalog.json")
        self.stack.enter_context(patch.object(main, "_model_catalog", return_value=self.catalog))

    async def test_admin_csrf_origin_and_mode_boundaries(self):
        with patch.object(self.catalog, "sync", new_callable=AsyncMock) as sync:
            self.assertEqual((await self.client.get("/api/model-catalog")).status_code, 401)
            self.assertEqual((await self.client.post("/api/model-catalog/sync", json={})).status_code, 401)
            key = await self.make_key()
            self.client.cookies.clear()
            for method, path in (("GET", "/api/model-catalog"), ("POST", "/api/model-catalog/sync")):
                response = await self.client.request(method, path, headers={"Authorization": "Bearer " + key["api_key"]})
                self.assertEqual(response.status_code, 401)
            await self.login()
            self.assertEqual((await self.client.post("/api/model-catalog/sync", json={})).status_code, 403)
            response = await self.client.post("/api/model-catalog/sync", json={},
                headers={**self.write_headers, "Origin": "https://other.example.test"})
            self.assertEqual(response.status_code, 403)
            with patch.object(main.SECURITY, "settings", replace(main.SECURITY.settings, mode="demo")):
                self.assertEqual((await self.client.get("/api/model-catalog")).status_code, 409)
                self.assertEqual((await self.client.post("/api/model-catalog/sync", json={}, headers=self.write_headers)).status_code, 409)
            sync.assert_not_awaited()

    async def test_status_does_not_fetch_and_manual_sync_works_with_auto_disabled(self):
        await self.login()
        with patch.dict(os.environ, {"AUTO_LLM_MODEL_SYNC_ENABLED": "false"}), \
                patch.object(self.catalog, "sync", new_callable=AsyncMock) as sync:
            response = await self.client.get("/api/model-catalog")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertFalse(response.json()["auto_sync_enabled"])
            self.assertFalse(response.json()["syncing"])
            self.assertEqual(response.json()["refresh_interval_seconds"], 86400)
            self.assertEqual(response.json()["default_max_context_window"], 272_000)
            self.assertEqual(response.json()["default_fallback_context_window"], 128_000)
            self.assertEqual(response.json()["context_windows"]["gpt-6.2-sol"], 500_000)
            self.assertEqual(response.json()["context_windows"]["gpt-6.3-astra"], 272_000)
            sync.assert_not_awaited()
            response = await self.client.post("/api/model-catalog/sync", json={}, headers=self.write_headers)
            self.assertEqual(response.status_code, 200)
            sync.assert_awaited_once()

    async def test_refresh_immediately_updates_both_client_catalogs_without_config_save(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        before = (await self.models(key["api_key"])).json()
        self.assertEqual(before["models"][0]["supported_reasoning_levels"], [])
        revision = main._config_snapshot()[1]
        calls = []

        def upstream(request):
            calls.append(request)
            self.assertEqual(request.method, "GET")
            self.assertNotIn("authorization", request.headers)
            if str(request.url) == CATALOG_URL:
                return httpx.Response(200, json={"models": [
                    {"slug": name, "default_reasoning_level": "low", "context_window": 500000,
                     "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]}
                    for name in ("up-a-sol", "up-a-luna")]})
            return httpx.Response(200, text="reasoning.effort supports low (default), high.")

        original = self.catalog.sync
        async def refresh():
            return await original(transport=httpx.MockTransport(upstream))
        with patch.object(self.catalog, "sync", side_effect=refresh):
            response = await self.client.post("/api/model-catalog/sync", json={}, headers=self.write_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["model_count"], 2)
        self.assertEqual(response.json()["context_windows"], {"up-a-sol": 500000, "up-a-luna": 500000})
        after = (await self.models(key["api_key"])).json()
        for wrapper, identity in (("models", "slug"), ("data", "id")):
            for model in after[wrapper]:
                self.assertIn(model[identity], ("自动优选", "auto-sol", "auto-luna"))
                self.assertEqual([v["effort"] for v in model["supported_reasoning_levels"]], ["low", "high"])
                self.assertEqual(model["default_reasoning_level"], "low")
                if wrapper == "models":
                    self.assertEqual(model["context_window"], 272_000)
        self.assertEqual(main._config_snapshot()[1], revision)
        self.assertEqual(ModelCatalog(self.catalog.path).document, self.catalog.document)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_inflight_refresh_is_visible_and_duplicate_is_rejected(self):
        await self.login()
        started = asyncio.Event()
        async def blocked(*, transport=None):
            started.set()
            await asyncio.Event().wait()
        with patch.object(self.catalog, "_sync", side_effect=blocked):
            task = asyncio.create_task(self.catalog.sync())
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertTrue((await self.client.get("/api/model-catalog")).json()["syncing"])
                response = await self.client.post("/api/model-catalog/sync", json={}, headers=self.write_headers)
                self.assertEqual(response.status_code, 409)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertFalse((await self.client.get("/api/model-catalog")).json()["syncing"])

    async def test_failure_is_safe_and_keeps_last_successful_status(self):
        await self.login()
        before = json.dumps(self.catalog.document, sort_keys=True)
        for error in (TimeoutError("private-upstream-body"), OSError("private-upstream-body"),
                      ValueError("private-upstream-body")):
            with patch.object(self.catalog, "sync", side_effect=error), \
                    self.assertLogs("backend.model_catalog_api", level="WARNING") as logs:
                response = await self.client.post("/api/model-catalog/sync", json={}, headers=self.write_headers)
            self.assertEqual(response.status_code, 502)
            self.assertNotIn("private-upstream-body", response.text)
            self.assertIn(f"model_catalog_manual_sync_failed error_type={type(error).__name__}", "\n".join(logs.output))
            self.assertNotIn("private-upstream-body", "\n".join(logs.output))
            self.assertEqual(json.dumps(self.catalog.document, sort_keys=True), before)
