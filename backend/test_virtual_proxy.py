"""Virtual-key routing acceptance with isolated model scopes and mock HTTP."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from backend.classification import ClassificationError, ClassificationResult
from backend.luna import LunaClassifier, LunaSettings
from backend.observability import ObservationStore
from backend.test_access_api import AccessApiFixture, main


class VirtualProxyTests(AccessApiFixture):
    def direct_key(self, *, providers, models=()):
        _, token = self.access.create_key({
            "name": "synthetic direct key", "provider_ids": list(providers), "model_ids": list(models),
            "auto_enabled": False, "policy_id": None, "enabled": True,
        }, self.access.revision)
        return token

    async def test_invalid_key_is_rejected_before_catalog_business_or_classification(self):
        await self.login()  # An administrator cookie is not a business credential.
        for token in ("synthetic-provider-alpha-secret", "sk-auto-invalid", "unrecognized-client-key"):
            catalog = await self.models(token)
            self.assertEqual(catalog.status_code, 401, catalog.text)
            response = await self.post(token, {"model": "alpha--sol-a", "input": "synthetic task"})
            self.assertEqual(response.status_code, 401, response.text)
            self.assertNotIn(token, catalog.text + response.text)
        missing = await self.client.get("/v1/models")
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_catalog_is_local_and_isolated_per_virtual_key(self):
        first = await self.make_key(name="甲调用", models=["sol-a"])
        second = await self.make_key(name="乙调用", providers=["beta"], models=["sol-b"])
        first_catalog = await self.models(first["api_key"])
        second_catalog = await self.models(second["api_key"])
        self.assertEqual(first_catalog.status_code, 200, first_catalog.text)
        self.assertEqual(second_catalog.status_code, 200, second_catalog.text)
        self.assertEqual({row["id"] for row in first_catalog.json()["data"]}, {"auto-sol"})
        self.assertEqual({row["id"] for row in second_catalog.json()["data"]}, {"auto-sol-b"})
        self.assertEqual(first_catalog.headers["cache-control"], "no-store")
        self.assertEqual(second_catalog.headers["cache-control"], "no-store")
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()
        for token in (first["api_key"], second["api_key"]):
            self.assertNotIn(token, first_catalog.text + second_catalog.text)

    async def test_shared_mapping_is_deduplicated_without_provider_disclosure(self):
        key = await self.make_key(providers=["alpha", "beta"], models=["sol-a", "sol-b"])
        catalog = await self.models(key["api_key"])
        self.assertEqual(catalog.status_code, 200, catalog.text)
        rows = {row["id"]: row for row in catalog.json()["data"]}
        self.assertEqual(set(rows), {"auto-sol", "auto-sol-b"})
        self.assertEqual(rows["auto-sol"]["display_name"], "auto-sol")
        for model in catalog.json()["data"]:
            self.assertEqual(model["owned_by"], "auto-llm")
            self.assertNotIn("provider_id", model)
            self.assertNotIn("provider_name", model)
        for private in ("服务商甲", "服务商乙", "alpha--", "beta--", "alpha.example.test", "beta.example.test"):
            self.assertNotIn(private, catalog.text)
        self.assertEqual(self.calls, [])

    async def test_direct_request_uses_selected_provider_key_and_preserves_payload(self):
        key = await self.make_key(providers=["alpha", "beta"], models=["sol-a", "sol-b"])
        body = {
            "model": "sol-b", "input": [{"role": "user", "content": [
                {"type": "input_text", "text": "synthetic request"},
                {"type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj"},
            ]}], "reasoning": {"effort": "xhigh", "summary": "auto"},
            "tools": [{"type": "function", "name": "synthetic_tool", "parameters": {"type": "object"}},
                      {"type": "image_generation", "size": "1024x1024"}],
            "instructions": "synthetic instruction", "parallel_tool_calls": True,
            "tool_choice": "auto", "metadata": {"synthetic": "value"},
            "vendor_extension": {"retained": True}, "store": False,
        }
        response = await self.post(key["api_key"], body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "sol-b")
        self.assertEqual(len(self.calls), 1)
        sent = self.calls[0]
        self.assertEqual(sent.method, "POST")
        self.assertEqual(sent.url.host, "beta.example.test")
        self.assertEqual(sent.url.path, "/v1/responses")
        self.assertEqual(sent.headers["authorization"], "Bearer synthetic-provider-beta-secret")
        self.assertNotIn(key["api_key"], str(sent.headers) + sent.content.decode())
        self.assertEqual(json.loads(sent.content), {**body, "model": "up-b-sol"})
        self.classify.assert_not_awaited()

    async def test_direct_request_cannot_use_other_key_scope_or_legacy_alias(self):
        key = await self.make_key(models=["sol-a"])
        for model in ("beta--sol-b", "legacy", "auto", "policy-alpha", "自动优选"):
            response = await self.post(key["api_key"], {"model": model, "input": "synthetic task"})
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_catalog_selection_does_not_block_direct_upstream_model_names(self):
        token = self.direct_key(providers=["alpha"])
        catalog = await self.models(token)
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertEqual(catalog.json()["data"], [])
        result = await self.post(token, {"model": "up-a-luna", "input": "synthetic task"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.calls[-1].url.host, "alpha.example.test")
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-luna")
        mapped = await self.post(token, {"model": "alpha--luna-a", "input": "synthetic task"})
        self.assertEqual(mapped.status_code, 200, mapped.text)
        self.assertEqual(mapped.json()["model"], "alpha--luna-a")
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-luna")
        blocked = await self.post(token, {"model": "gpt-codex-latest", "input": "synthetic task"})
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(len(self.calls), 2)

    async def test_empty_provider_whitelist_allows_unlisted_upstream_model(self):
        token = self.direct_key(providers=["beta"])
        result = await self.post(token, {"model": "gpt-codex-latest", "input": "synthetic task"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        self.assertEqual(self.calls[-1].headers["authorization"], "Bearer synthetic-provider-beta-secret")
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "gpt-codex-latest")
        denied = await self.post(token, {"model": "alpha--luna-a", "input": "synthetic task"})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self.calls), 1)
        for name in ("auto", "policy-alpha"):
            direct = await self.post(token, {"model": name, "input": "synthetic task"})
            self.assertEqual(direct.status_code, 200, direct.text)
            self.assertEqual(json.loads(self.calls[-1].content)["model"], name)
        self.classify.assert_not_awaited()

    async def test_listed_mapping_can_be_blocked_by_provider_whitelist(self):
        token = self.direct_key(providers=["alpha"], models=["sol-b"])
        catalog = await self.models(token)
        self.assertEqual({row["id"] for row in catalog.json()["data"]}, {"auto-sol-b"})
        blocked = await self.post(token, {"model": "alpha--sol-b", "input": "synthetic task"})
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(self.calls, [])

    async def test_raw_model_selects_first_provider_whose_whitelist_allows_it(self):
        token = self.direct_key(providers=["alpha", "beta"])
        for name, host in (("up-a-luna", "alpha.example.test"), ("gpt-codex-latest", "beta.example.test")):
            result = await self.post(token, {"model": name, "input": "synthetic task"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.calls[-1].url.host, host)

    async def test_passthrough_model_name_is_not_saved_as_observability_metadata(self):
        token = self.direct_key(providers=["beta"])
        observations = ObservationStore()
        marker = "synthetic-sensitive-model-name"
        with patch.object(main, "OBSERVATIONS", observations):
            result = await self.post(token, {"model": marker, "input": "synthetic task"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(marker, json.dumps(observations.snapshot()))
        self.assertEqual(observations.snapshot()["records"][0]["source"], "direct")

    async def test_disabled_and_revoked_keys_lose_access_without_network(self):
        created = await self.make_key()
        identifier = created["virtual_key"]["id"]
        disabled = await self.client.put(f"/api/virtual-keys/{identifier}", json={
            "enabled": False, "expected_revision": self.access.revision,
        }, headers=self.write_headers)
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertNotIn(created["api_key"], disabled.text)
        self.assertEqual((await self.models(created["api_key"])).status_code, 401)
        self.assertEqual((await self.post(created["api_key"], {"model": "alpha--sol-a", "input": "x"})).status_code, 401)
        deleted = await self.client.request("DELETE", f"/api/virtual-keys/{identifier}", json={
            "expected_revision": self.access.revision,
        }, headers=self.write_headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual((await self.models(created["api_key"])).status_code, 401)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_auto_catalog_and_request_use_only_bound_strategy(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        catalog = await self.models(key["api_key"])
        self.assertEqual(catalog.status_code, 200, catalog.text)
        rows = {row["id"]: row for row in catalog.json()["data"]}
        self.assertEqual(set(rows), {"自动优选", "auto-sol", "auto-luna"})
        self.assertEqual(rows["自动优选"]["display_name"], "自动优选")
        result = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect the requested task"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["model"], "自动优选")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(self.calls[0].content)["model"], "up-a-sol")
        self.assertEqual(self.calls[0].headers["authorization"], "Bearer synthetic-provider-alpha-secret")
        self.classify.assert_awaited_once()
        self.assertNotIn("policy", json.loads(self.calls[0].content))

    async def test_client_cannot_override_bound_strategy(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        result = await self.post(key["api_key"], {"model": "自动优选", "policy": "policy-beta", "input": "synthetic task"})
        self.assertEqual(result.status_code, 403, result.text)
        catalog = await self.models(key["api_key"], policy="policy-beta")
        self.assertEqual(catalog.status_code, 403, catalog.text)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_auto_candidates_follow_strategy_edits_without_key_recreation(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        initial = await self.client.get("/api/config")
        changed = initial.json()
        policy = next(item for item in changed["policies"] if item["id"] == "policy-alpha")
        policy["allowed_models"] = ["sol-a"]
        policy["tier_models"] = {tier: "sol-a" for tier in policy["tier_models"]}
        result = await self.client.put("/api/config", json=changed,
                                       headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(result.status_code, 200, result.text)
        catalog = await self.models(created["api_key"])
        self.assertEqual({row["id"] for row in catalog.json()["data"]}, {"自动优选", "auto-sol"})
        direct = await self.post(created["api_key"], {"model": "alpha--luna-a", "input": "synthetic task"})
        self.assertEqual(direct.status_code, 200, direct.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-luna")

    async def test_client_allowed_models_only_narrows_auto_or_direct_scope(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        for model, allowed in (("alpha--sol-a", ["beta--sol-b"]), ("alpha--sol-a", []),
                               ("自动优选", ["beta--sol-b"]), ("自动优选", ["alpha--luna-a"])):
            result = await self.post(key["api_key"], {"model": model, "input": "inspect this requested task",
                                                       "allowed_models": allowed})
            self.assertEqual(result.status_code, 403, result.text)
        self.assertEqual(self.calls, [])

    async def test_jev_failure_falls_back_to_classifier_then_allowed_model(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        self.classify.side_effect = ClassificationError("payment", "jev")
        fallback = LunaClassifier(LunaSettings(api_key="synthetic-luna-key", base_url="https://luna.example.test/v1", model="luna"))
        with patch.object(main, "LUNA_CLASSIFIER", fallback), patch.object(fallback, "classify", new_callable=AsyncMock) as classify:
            classify.return_value = ClassificationResult(tier="SIMPLE", source="luna", rubric_version="v1")
            result = await self.post(key["api_key"], {"model": "自动优选", "input": "inspect the requested task"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-luna")
        self.assertEqual(self.calls[-1].headers["authorization"], "Bearer synthetic-provider-alpha-secret")
        self.classify.assert_awaited_once()
        classify.assert_awaited_once()

    async def test_stream_uses_provider_credentials_and_restores_public_model(self):
        key = await self.make_key(models=["sol-a"])
        result = await self.post(key["api_key"], {"model": "alpha--sol-a", "input": "synthetic task", "stream": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.headers["content-type"].startswith("text/event-stream"))
        events = [json.loads(line[5:].lstrip()) for line in result.text.splitlines() if line.startswith("data:")]
        completed = next(event for event in events if event.get("type") == "response.completed")
        self.assertEqual(completed["response"]["model"], "alpha--sol-a")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].headers["authorization"], "Bearer synthetic-provider-alpha-secret")
        self.assertNotIn(key["api_key"], result.text)
        self.classify.assert_not_awaited()

    async def test_automatic_selector_does_not_require_legacy_auto_sentinel(self):
        created = await self.make_key(auto=True, policy="policy-alpha")
        initial = await self.client.get("/api/config")
        changed = initial.json()
        changed["models"] = [model for model in changed["models"] if model["id"] != "auto"]
        saved = await self.client.put("/api/config", json=changed,
            headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        catalog = await self.models(created["api_key"])
        self.assertEqual({row["id"] for row in catalog.json()["data"]}, {"自动优选", "auto-sol", "auto-luna"})
        result = await self.post(created["api_key"], {"model": "自动优选", "input": "inspect requested task"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["model"], "自动优选")
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")
        self.classify.assert_awaited_once()

    async def test_provider_disable_fails_closed_then_restore_recovers_same_keys(self):
        self.access.update_provider("beta", {"model_whitelist": ["up-b-sol"]}, self.access.revision)
        single = await self.make_key(auto=True, policy="policy-alpha")
        mixed = await self.make_key(name="跨服务商调用", providers=["alpha", "beta"], auto=True, policy="policy-mixed")
        disabled = await self.client.put("/api/providers/alpha", json={"enabled": False, "expected_revision": self.access.revision},
            headers=self.write_headers)
        self.assertEqual(disabled.status_code, 200, disabled.text)
        catalog = await self.models(single["api_key"])
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertEqual(catalog.json()["data"], [])
        remaining = await self.models(mixed["api_key"])
        self.assertEqual({row["id"] for row in remaining.json()["data"]}, {"auto-sol-b"})
        for token, model in ((single["api_key"], "自动优选"), (single["api_key"], "alpha--sol-a"),
                             (mixed["api_key"], "自动优选")):
            denied = await self.post(token, {"model": model, "input": "inspect requested task"})
            self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()
        restored = await self.client.put("/api/providers/alpha", json={"enabled": True, "expected_revision": self.access.revision},
            headers=self.write_headers)
        self.assertEqual(restored.status_code, 200, restored.text)
        catalog = await self.models(single["api_key"])
        self.assertEqual({row["id"] for row in catalog.json()["data"]}, {"自动优选", "auto-sol", "auto-luna"})
        mixed_catalog = await self.models(mixed["api_key"])
        self.assertIn("自动优选", {row["id"] for row in mixed_catalog.json()["data"]})
        response = await self.post(single["api_key"], {"model": "自动优选", "input": "inspect requested task"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.calls[-1].headers["authorization"], "Bearer synthetic-provider-alpha-secret")
        self.classify.assert_awaited_once()
