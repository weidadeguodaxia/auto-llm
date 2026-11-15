"""Type-wide mappings: synthetic stores, credentials and upstream transport only."""
from copy import deepcopy
import json

from backend.access_runtime import provider_allows
from backend.test_access_api import AccessApiFixture, main


class GlobalMappingTests(AccessApiFixture):
    async def test_mapping_can_be_saved_before_any_provider_exists(self):
        await self.login()
        self.access.delete_provider("alpha", self.access.revision)
        self.access.delete_provider("beta", self.access.revision)
        initial = await self.client.get("/api/config")
        candidate = initial.json()
        candidate["models"].append({"id": "shared", "name": "Shared", "provider_type": "openai",
                                    "upstream": "shared-upstream", "description": "synthetic"})
        response = await self.client.put("/api/config", json=candidate,
            headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(response.status_code, 200, response.text)
        saved = next(model for model in response.json()["models"] if model["id"] == "shared")
        self.assertEqual(saved["provider_type"], "openai")
        self.assertNotIn("provider_id", saved)
        self.assertEqual(self.access.snapshot()["providers"], [])
        self.assertEqual(self.calls, [])

    async def test_one_mapping_uses_each_authorized_provider_and_its_own_key(self):
        first = await self.make_key(models=["sol-a"])
        second = await self.make_key(name="same mapping on beta", providers=["beta"], models=["sol-a"])
        both = await self.make_key(name="both providers", providers=["alpha", "beta"], models=["sol-a"])
        for key, expected in ((first, {"alpha--sol-a"}), (second, {"beta--sol-a"}),
                              (both, {"alpha--sol-a", "beta--sol-a"})):
            response = await self.models(key["api_key"])
            self.assertEqual({item["id"] for item in response.json()["data"]}, expected)
        self.assertEqual(self.calls, [])
        for provider in ("alpha", "beta"):
            response = await self.post(both["api_key"], {"model": f"{provider}--sol-a", "input": "synthetic"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["model"], f"{provider}--sol-a")
            self.assertEqual(self.calls[-1].url.host, f"{provider}.example.test")
            self.assertEqual(self.calls[-1].headers["authorization"], f"Bearer synthetic-provider-{provider}-secret")
            self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")
        for key, denied_provider in ((first, "beta"), (second, "alpha")):
            denied = await self.post(key["api_key"], {"model": f"{denied_provider}--sol-a", "input": "synthetic"})
            self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self.calls), 2)
        self.classify.assert_not_awaited()

    async def test_automatic_connection_respects_key_order_and_exact_client_scope(self):
        key = await self.make_key(auto=True, policy="policy-alpha", providers=["beta", "alpha"])
        response = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect this task"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        response = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect this task",
                                                   "allowed_models": ["alpha--sol-a"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.calls[-1].url.host, "alpha.example.test")
        denied = await self.post(key["api_key"], {"model": "beta--sol-a", "input": "synthetic",
                                                 "allowed_models": ["alpha--sol-a"]})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self.calls), 2)

    async def test_same_policy_can_use_another_provider_without_duplicating_mappings(self):
        key = await self.make_key(auto=True, policy="policy-alpha", providers=["beta"])
        catalog = await self.models(key["api_key"])
        self.assertEqual({item["id"] for item in catalog.json()["data"]},
                         {"自动优选", "beta--sol-a", "beta--luna-a"})
        response = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect this task"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")

    async def test_disabled_provider_can_be_replaced_before_request_without_losing_candidates(self):
        key = await self.make_key(auto=True, policy="policy-alpha", providers=["alpha", "beta"])
        self.access.update_provider("alpha", {"enabled": False}, self.access.revision)
        catalog = await self.models(key["api_key"])
        self.assertEqual({item["id"] for item in catalog.json()["data"]},
                         {"自动优选", "beta--sol-a", "beta--luna-a"})
        response = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect this task"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        self.assertEqual(len(self.calls), 1)

    async def test_shared_mapping_edit_updates_every_connection_and_survives_reload(self):
        key = await self.make_key(providers=["alpha", "beta"], models=["sol-a"])
        initial = await self.client.get("/api/config")
        candidate = initial.json()
        next(model for model in candidate["models"] if model["id"] == "sol-a")["upstream"] = "up-a-luna"
        response = await self.client.put("/api/config", json=candidate,
            headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(response.status_code, 200, response.text)
        reloaded = main.DemoConfig.model_validate(self.config_store.load())
        self.assertEqual(next(model for model in reloaded.models if model.id == "sol-a").provider_type, "openai")
        for provider in ("alpha", "beta"):
            response = await self.post(key["api_key"], {"model": f"{provider}--sol-a", "input": "synthetic"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-luna")

    async def test_duplicate_names_within_type_are_rejected_atomically(self):
        await self.login()
        initial = await self.client.get("/api/config")
        candidate = initial.json()
        candidate["models"].append({"id": "duplicate", "provider_type": "openai", "name": "auto-sol",
                                    "upstream": "other-upstream", "description": "synthetic"})
        response = await self.client.put("/api/config", json=candidate,
            headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual((await self.client.get("/api/config")).json(), initial.json())
        self.assertEqual(self.calls, [])

    async def test_legacy_provider_binding_is_not_retained_and_type_must_match(self):
        model = main.DemoModel.model_validate({"id": "legacy", "provider_id": "alpha",
                                              "upstream": "up-a-sol", "description": "synthetic"})
        self.assertEqual(model.provider_type, "openai")
        self.assertNotIn("provider_id", model.model_dump())
        beta = self.access.snapshot()["providers"][1]
        self.assertTrue(provider_allows(model, beta))
        self.assertFalse(provider_allows(model, {**beta, "type": "unsupported"}))

    async def test_historical_policy_overrides_cannot_change_managed_upstream(self):
        config = deepcopy(self.config.model_dump())
        config["policies"][0]["upstream_overrides"] = {"sol-a": "not-the-global-target"}
        self.config_store.save(config, expected_revision=1)
        key = await self.make_key(auto=True, policy="policy-alpha", providers=["beta"])
        response = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect this task"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")
