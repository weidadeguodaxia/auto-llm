"""Managed access API acceptance; temporary stores and synthetic credentials only."""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend.classification import ClassificationResult
from backend.config_store import ConfigStore
from backend.jev import JevSettings
from backend.luna import LunaClassifier, LunaSettings
from backend.proxy import BusinessProxy, ProxySettings
from backend.security import Security, SecuritySettings, make_password_hash

with patch("backend.jev.dotenv_values", return_value={}), patch.dict(os.environ, {}, clear=True):
    from backend import main

from backend.access_store import AccessStore


class AccessApiFixture(unittest.IsolatedAsyncioTestCase):
    """Reusable fixture that never opens deployed stores or contacts real services."""

    @classmethod
    def setUpClass(cls):
        cls.password = "synthetic-local-admin-password"
        cls.password_hash = make_password_hash(cls.password)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.access = AccessStore(self.directory / "access.json")
        self.access.create_provider({
            "id": "alpha", "name": "服务商甲", "type": "openai",
            "base_url": "https://alpha.example.test/v1", "api_key": "synthetic-provider-alpha-secret",
            "model_whitelist": ["up-a-sol", "up-a-luna"], "enabled": True,
        }, self.access.revision)
        self.access.create_provider({
            "id": "beta", "name": "服务商乙", "type": "openai",
            "base_url": "https://beta.example.test/v1", "api_key": "synthetic-provider-beta-secret",
            "model_whitelist": [], "enabled": True,
        }, self.access.revision)
        tiers = {"SIMPLE": "luna-a", "MEDIUM": "sol-a", "COMPLEX": "sol-a", "REASONING": "sol-a"}
        self.config = main.DemoConfig.model_validate({
            "models": [
                {"id": "auto", "description": "legacy internal automatic selector"},
                {"id": "sol-a", "name": "auto-sol", "provider_type": "openai", "upstream": "up-a-sol", "description": "甲 Sol"},
                {"id": "luna-a", "name": "auto-luna", "provider_type": "openai", "upstream": "up-a-luna", "description": "甲 Luna"},
                {"id": "sol-b", "name": "auto-sol-b", "provider_type": "openai", "upstream": "up-b-sol", "description": "乙 Sol"},
                {"id": "legacy", "upstream": "legacy-upstream", "description": "unbound legacy model"},
            ],
            "default_policy": "policy-alpha",
            "policies": [
                {"id": "policy-alpha", "name": "甲策略", "allowed_models": ["sol-a", "luna-a"], "tier_models": tiers,
                 "final_default": "sol-a", "upstream_overrides": {}, "rules": []},
                {"id": "policy-beta", "name": "乙策略", "allowed_models": ["sol-b"],
                 "tier_models": {key: "sol-b" for key in tiers}, "final_default": "sol-b", "rules": []},
                {"id": "policy-mixed", "name": "跨服务商策略", "allowed_models": ["sol-a", "sol-b"],
                 "tier_models": {key: "sol-b" if key == "REASONING" else "sol-a" for key in tiers},
                 "final_default": "sol-a", "rules": []},
            ], "fallback": {"classifier": "luna"},
        })
        self.config_store = ConfigStore(self.directory / "config.sqlite3")
        self.stack.callback(self.config_store.close)
        self.config_store.save(self.config.model_dump(), expected_revision=0)
        security = Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))
        self.calls = []
        self.proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(self.upstream))
        for name, value in (
            ("SECURITY", security), ("ACCESS_STORE", self.access),
            ("CONFIG", self.config), ("CONFIG_STORE", self.config_store), ("_CONFIG_REVISION", 1),
            ("_rubric_versions", {self.config.rubric.version: dict(self.config.rubric.tiers)}),
            ("PROXY", self.proxy), ("CLASSIFIER_STORE", None),
            ("CONTINUATIONS", main.ContinuationRoutes()),
            ("JEV_SETTINGS", JevSettings(api_key="synthetic-jev-key", base_url="https://jev.example.test/v1")),
            ("LUNA_CLASSIFIER", LunaClassifier(LunaSettings())),
        ):
            self.stack.enter_context(patch.object(main, name, value))
        self.classify = self.stack.enter_context(patch.object(main, "classify", new_callable=AsyncMock))
        self.classify.return_value = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="https://console.example.test")
        self.addAsyncCleanup(self.client.aclose)
        self.csrf = None

    def upstream(self, request):
        self.calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": name, "object": "model"} for name in ("up-a-sol", "up-a-luna", "up-b-sol")
            ]})
        body = json.loads(request.content)
        if body.get("stream"):
            encoded = "event: response.completed\ndata: " + json.dumps({
                "type": "response.completed", "sequence_number": 0,
                "response": {"id": "resp_synthetic", "object": "response", "status": "completed",
                             "model": body["model"], "output": []},
            }) + "\n\n"
            return httpx.Response(200, content=encoded.encode(), headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json={
            "id": "resp_synthetic", "object": "response", "status": "completed",
            "model": body["model"], "output": [], "usage": {"input_tokens": 5, "output_tokens": 2},
        })

    async def login(self):
        response = await self.client.post("/api/auth/login", json={"password": self.password})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]
        return self.csrf

    @property
    def write_headers(self):
        return {"X-CSRF-Token": self.csrf} if self.csrf else {}

    def key_payload(self, *, name="临时调用", providers=None, models=None, auto=False, policy=None):
        return {"name": name, "provider_ids": providers if providers is not None else ["alpha"],
                "model_ids": models if models is not None else ([] if auto else ["sol-a"]),
                "auto_enabled": auto, "policy_id": policy, "enabled": True,
                "expected_revision": self.access.revision}

    async def make_key(self, **options):
        if self.csrf is None:
            await self.login()
        response = await self.client.post("/api/virtual-keys", json=self.key_payload(**options), headers=self.write_headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def models(self, token, **params):
        return await self.client.get("/v1/models", params=params, headers={"Authorization": f"Bearer {token}"})

    async def post(self, token, body):
        return await self.client.post("/v1/responses", json=body, headers={"Authorization": f"Bearer {token}"})


class AccessApiTests(AccessApiFixture):
    async def test_access_management_requires_admin_and_write_csrf(self):
        self.assertEqual((await self.client.get("/api/access")).status_code, 401)
        await self.login()
        response = await self.client.get("/api/access")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        denied = await self.client.post("/api/virtual-keys", json=self.key_payload())
        self.assertEqual(denied.status_code, 403, denied.text)
        denied = await self.client.post("/api/providers/alpha/models", json={})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(self.calls, [])

    async def test_provider_and_virtual_key_reads_never_disclose_credentials(self):
        created = await self.make_key()
        token = created["api_key"]
        self.assertTrue(token.startswith("sk-auto-"))
        response = await self.client.get("/api/access")
        self.assertEqual(response.status_code, 200, response.text)
        for secret in (token, "synthetic-provider-alpha-secret", "synthetic-provider-beta-secret", "key_digest"):
            self.assertNotIn(secret, response.text)
        self.assertTrue(response.json()["providers"][0]["api_key_configured"])
        self.assertEqual(len(response.json()["virtual_keys"]), 1)
        repeated = await self.client.get("/api/access")
        self.assertNotIn(token, repeated.text)
        self.assertTrue(response.json()["virtual_keys"][0]["key_revealable"])
        self.assertEqual(response.json()["virtual_keys"][0]["key_suffix"], token[-4:])
        self.assertNotIn("key_secret", response.text)

    async def test_reveal_requires_admin_csrf_and_same_origin_without_changing_store(self):
        created = await self.make_key()
        identity, token = created["virtual_key"]["id"], created["api_key"]
        path = f"/api/virtual-keys/{identity}/reveal"
        before = self.access.path.read_bytes()
        self.assertEqual((await self.client.post(path, json={})).status_code, 403)
        denied = await self.client.post(path, json={}, headers={**self.write_headers,
                                          "Origin": "https://untrusted.example.test"})
        self.assertEqual(denied.status_code, 403)
        for _ in range(2):
            response = await self.client.post(path, json={}, headers=self.write_headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"api_key": token})
            self.assertEqual(response.headers["cache-control"], "no-store")
        read = await self.client.get(path)
        self.assertIn(read.status_code, (404, 405))
        self.assertNotIn(token, read.text)
        missing = await self.client.post("/api/virtual-keys/missing/reveal", json={}, headers=self.write_headers)
        self.assertEqual(missing.status_code, 404)
        await self.client.post("/api/auth/logout", json={}, headers=self.write_headers)
        denied = await self.client.post(path, json={}, headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(denied.status_code, 401)
        self.assertNotIn(token, denied.text)
        self.assertEqual(self.access.path.read_bytes(), before)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_called()

    async def test_legacy_key_reveal_returns_safe_unavailable_error_and_auth_still_works(self):
        created = await self.make_key()
        identity, token = created["virtual_key"]["id"], created["api_key"]
        document = json.loads(self.access.path.read_text())
        del document["virtual_keys"][0]["key_secret_ref"]
        self.access.path.write_text(json.dumps(document))
        before = self.access.path.read_bytes()
        response = await self.client.post(f"/api/virtual-keys/{identity}/reveal", json={}, headers=self.write_headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "key_unavailable")
        self.assertNotIn(token, response.text)
        self.assertEqual((await self.models(token)).status_code, 200)
        self.assertEqual(self.access.path.read_bytes(), before)
        self.assertEqual(self.calls, [])

    async def test_stale_revision_and_cross_origin_mutations_are_rejected_without_changes(self):
        await self.login()
        revision = self.access.revision
        payload = self.key_payload()
        payload["expected_revision"] = revision - 1
        result = await self.client.post("/api/virtual-keys", json=payload, headers=self.write_headers)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(self.access.revision, revision)
        result = await self.client.post("/api/virtual-keys", json=self.key_payload(),
                                        headers={**self.write_headers, "Origin": "https://untrusted.example.test"})
        self.assertEqual(result.status_code, 403, result.text)
        self.assertEqual(self.access.revision, revision)
        self.assertEqual(self.calls, [])

    async def test_provider_save_is_offline_and_catalog_fetch_is_explicit(self):
        await self.login()
        payload = {"name": "第三个服务商", "type": "openai", "base_url": "https://third.example.test/v1",
                   "api_key": "synthetic-third-secret", "model_whitelist": [], "enabled": True,
                   "expected_revision": self.access.revision}
        saved = await self.client.post("/api/providers", json=payload, headers=self.write_headers)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn("synthetic-third-secret", saved.text)
        self.assertEqual(self.calls, [])
        fetched = await self.client.post("/api/providers/alpha/models", json={}, headers=self.write_headers)
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual({row["id"] for row in fetched.json()["data"]}, {"up-a-sol", "up-a-luna", "up-b-sol"})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].headers["authorization"], "Bearer synthetic-provider-alpha-secret")
        self.assertEqual(self.calls[0].url.host, "alpha.example.test")

    async def test_provider_destination_cannot_redirect_existing_key(self):
        await self.login()
        initial = deepcopy(self.access.snapshot())
        denied = await self.client.put("/api/providers/alpha", json={
            "base_url": "https://new.example.test/v1", "expected_revision": self.access.revision,
        }, headers=self.write_headers)
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertEqual(self.access.snapshot(), initial)
        self.assertNotIn("synthetic-provider-alpha-secret", denied.text)
        self.assertEqual(self.calls, [])

    async def test_direct_key_catalog_selection_is_independent_of_provider_whitelist(self):
        await self.login()
        for models in (["sol-b"], ["legacy"]):
            result = await self.client.post("/api/virtual-keys", json=self.key_payload(models=models), headers=self.write_headers)
            self.assertEqual(result.status_code, 200, result.text)
        revision = self.access.revision
        result = await self.client.post("/api/virtual-keys", json=self.key_payload(models=["missing"]), headers=self.write_headers)
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(self.access.revision, revision)

    async def test_auto_key_requires_complete_strategy_provider_scope(self):
        await self.login()
        revision = self.access.revision
        result = await self.client.post("/api/virtual-keys", json=self.key_payload(auto=True, policy="policy-mixed"),
                                        headers=self.write_headers)
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(self.access.revision, revision)
        created = await self.make_key(auto=True, policy="policy-mixed", providers=["alpha", "beta"])
        self.assertTrue(created["virtual_key"]["auto_enabled"])
        self.assertEqual(created["virtual_key"]["policy_id"], "policy-mixed")

    async def test_referenced_mapping_change_is_atomic(self):
        await self.make_key(models=["luna-a"])
        initial = await self.client.get("/api/config")
        changed = initial.json()
        changed["models"] = [model for model in changed["models"] if model["id"] != "luna-a"]
        policy = next(item for item in changed["policies"] if item["id"] == "policy-alpha")
        policy["allowed_models"] = ["sol-a"]
        policy["tier_models"] = {tier: "sol-a" for tier in policy["tier_models"]}
        result = await self.client.put("/api/config", json=changed,
                                       headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(result.status_code, 422, result.text)
        after = await self.client.get("/api/config")
        self.assertEqual(after.json(), initial.json())
        self.assertEqual(after.headers["etag"], initial.headers["etag"])

    async def test_global_mapping_cannot_be_overridden_by_strategy(self):
        await self.login()
        initial = await self.client.get("/api/config")
        changed = initial.json()
        changed["policies"][0]["upstream_overrides"] = {"sol-a": "unapproved-upstream"}
        result = await self.client.put("/api/config", json=changed,
                                       headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(result.status_code, 422, result.text)
        after = await self.client.get("/api/config")
        self.assertEqual(after.json(), initial.json())
        self.assertEqual(self.calls, [])

    async def test_auto_policy_expansion_cannot_escape_bound_key_providers(self):
        await self.make_key(auto=True, policy="policy-alpha")
        initial = await self.client.get("/api/config")
        changed = initial.json()
        changed["policies"][0]["allowed_models"].append("sol-b")
        result = await self.client.put("/api/config", json=changed,
                                       headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual((await self.client.get("/api/config")).json(), initial.json())
