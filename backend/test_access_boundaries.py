"""Cross-resource ambiguity and credential disclosure regression checks."""
from __future__ import annotations

from copy import deepcopy

import httpx

from backend.test_access_api import AccessApiFixture


class AccessBoundaryTests(AccessApiFixture):
    async def test_clearing_provider_key_stops_business_and_blocks_new_enabled_grants(self):
        created = await self.make_key()
        response = await self.client.put("/api/providers/alpha", json={
            "clear_api_key": True, "expected_revision": self.access.revision,
        }, headers=self.write_headers)
        self.assertEqual(response.status_code, 200, response.text)
        catalog = await self.models(created["api_key"])
        self.assertEqual(catalog.json()["data"], [])
        denied = await self.post(created["api_key"], {"model": "alpha--sol-a", "input": "synthetic task"})
        self.assertEqual(denied.status_code, 403, denied.text)
        before = self.access.revision
        denied = await self.client.post("/api/virtual-keys", json=self.key_payload(), headers=self.write_headers)
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertEqual(self.access.revision, before)
        self.assertEqual(self.calls, [])

    async def test_public_model_id_collision_is_rejected_before_configuration_commit(self):
        await self.login()
        self.access.create_provider({"id": "alpha--sol", "name": "碰撞服务商",
                                     "base_url": "https://collision.example.test/v1"}, self.access.revision)
        candidate = deepcopy(self.config.model_dump())
        candidate["models"].extend([
            {"id": "sol--a", "provider_id": "alpha", "name": "碰撞甲",
             "upstream": "up-a-sol", "description": "synthetic"},
            {"id": "a", "provider_id": "alpha--sol", "name": "碰撞乙",
             "upstream": "upstream", "description": "synthetic"},
        ])
        before = self.config_store.load()
        response = await self.client.put("/api/config", json=candidate,
                     headers={**self.write_headers, "If-Match": '"1"'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.config_store.revision, 1)
        self.assertEqual(self.config_store.load(), before)
        self.assertEqual(self.calls, [])

    async def test_mapping_cannot_shadow_a_legacy_connection_alias(self):
        await self.login()
        candidate = deepcopy(self.config.model_dump())
        candidate["models"].append({"id": "alpha--sol-a", "name": "Ambiguous alias",
                                    "upstream": "up-a-luna", "description": "synthetic"})
        response = await self.client.put("/api/config", json=candidate,
                     headers={**self.write_headers, "If-Match": '"1"'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.config_store.revision, 1)
        self.assertEqual(self.calls, [])

    async def test_public_name_cannot_shadow_existing_ids_or_automatic_selector(self):
        await self.login()
        for name in ("luna-a", "自动优选", "alpha--sol-a"):
            candidate = deepcopy(self.config.model_dump())
            next(model for model in candidate["models"] if model["id"] == "sol-a")["name"] = name
            response = await self.client.put("/api/config", json=candidate,
                         headers={**self.write_headers, "If-Match": '"1"'})
            self.assertEqual(response.status_code, 422, (name, response.text))
            self.assertEqual(self.config_store.revision, 1)

    async def test_upstream_catalog_cannot_reveal_its_outbound_credential(self):
        await self.login()
        secret = "synthetic-provider-alpha-secret"
        def echo(request):
            self.calls.append(request)
            return httpx.Response(200, json={"object": "list", "data": [{"id": "prefix-" + secret}]})
        self.proxy.transport = httpx.MockTransport(echo)
        response = await self.client.post("/api/providers/alpha/models", json={}, headers=self.write_headers)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn(secret, response.text)
        self.assertEqual(response.json()["error"]["code"], "invalid_response")
