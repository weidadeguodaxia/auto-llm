"""Public model identity must not expose internal connections or weaken grants."""
import json

from backend.test_access_api import AccessApiFixture, main


class PublicModelTests(AccessApiFixture):
    async def test_key_bound_pairs_survive_reload_and_do_not_enlarge_auto_policy(self):
        await self.login()
        payload = self.key_payload(auto=True, policy="policy-alpha", providers=["alpha", "beta"])
        bindings = {"sol-a": ["beta"], "sol-b": ["beta"]}
        response = await self.client.post("/api/virtual-keys", json={**payload, "model_bindings": bindings}, headers=self.write_headers)
        self.assertEqual(response.status_code, 200, response.text)
        key = response.json()["api_key"]
        self.assertEqual(self.access.authenticate(key)["model_bindings"], bindings)
        catalog = (await self.models(key)).json()
        self.assertEqual({m["id"] for m in catalog["data"]}, {"自动优选", "auto-sol", "auto-sol-b", "auto-luna"})
        self.assertNotIn("beta", json.dumps(catalog))
        for model in ("auto-sol", "up-a-sol", "auto-sol-b", "自动优选"):
            self.assertEqual((await self.post(key, {"model": model, "input": "synthetic"})).status_code, 200)
            self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        n = len(self.calls)
        for model in ("alpha--sol-a", "自动优选"):
            self.assertEqual((await self.post(key, {"model": model, "input": "synthetic", "allowed_models": ["auto-sol-b"]})).status_code, 403)
        self.access.update_provider("beta", {"enabled": False}, self.access.revision)
        self.assertEqual((await self.post(key, {"model": "auto-sol", "input": "synthetic"})).status_code, 403)
        self.assertEqual(len(self.calls), n)

    async def test_gemini_directory_and_wire_efforts_only_use_bound_provider(self):
        self.config.models.append(main.DemoModel(id="neon", name="gemini-4-neon", upstream="gemini-4-neon",
                                  upstream_efforts=["low", "medium"], description="synthetic"))
        self.config_store.save(self.config.model_dump(), expected_revision=self.config_store.revision)
        self.access.update_provider("alpha", {"model_whitelist": []}, self.access.revision)
        self.access.update_provider("beta", {"model_whitelist": ["gemini-4-neon-low"]}, self.access.revision)
        await self.login()
        r = await self.client.post("/api/virtual-keys", headers=self.write_headers, json={
            **self.key_payload(auto=True, policy="policy-alpha", providers=["alpha", "beta"]),
            "model_bindings": {"neon": ["beta"]}})
        token = r.json()["api_key"]
        catalog = (await self.models(token)).json()["data"]
        neon = next(m for m in catalog if m["id"] == "gemini-4-neon")
        self.assertEqual(neon["api_supported_reasoning_efforts"], ["low"])
        for name in ("gemini-4-neon", "gemini-4-neon-low"):
            result = await self.post(token, {"model": name, "input": "synthetic"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.calls[-1].url.host, "beta.example.test")
            sent = json.loads(self.calls[-1].content)
            self.assertEqual(sent["model"], "gemini-4-neon-low")
            self.assertEqual(sent["max_output_tokens"], 32768)
        self.assertEqual((await self.post(token, {"model": "gemini-4-neon-medium", "input": "synthetic"})).status_code, 403)

    async def test_gemini_4_responses_default_applies_to_final_upstream_model(self):
        self.config.models.append(main.DemoModel(id="argon", name="synthetic-alias", upstream="gemini-4-argon-medium",
                                                description="synthetic"))
        self.config.models.append(main.DemoModel(id="non-gemini", name="gemini-4-synthetic-alias", upstream="other-model",
                                                description="synthetic"))
        self.config.policies.append(main.Policy(id="gemini", name="synthetic", allowed_models=["argon"],
                                                tier_models=dict.fromkeys(main.TIERS, "argon"), final_default="argon"))
        self.config_store.save(self.config.model_dump(), expected_revision=self.config_store.revision)
        token = (await self.make_key(providers=["beta"], auto=True, policy="gemini"))["api_key"]
        for model, upstream, stream, limit in (
            ("synthetic-alias", "gemini-4-argon-medium", True, {}),
            ("自动优选", "gemini-4-argon-medium", False, {}),
            ("gemini-4", "gemini-4", False, {}),
            ("gemini-4-hydrogen-tiered-xhigh", "gemini-4-hydrogen-tiered-xhigh", False, {}),
            ("gemini-4-carbon-high", "gemini-4-carbon-high", True, {"max_output_tokens": 1024}),
            ("gemini-4-neon", "gemini-4-neon", False, {"max_output_tokens": None}),
            ("gemini-4-synthetic-alias", "other-model", False, {}),
            ("gemini-3-flash", "gemini-3-flash", False, {}),
            ("gemini-40-flash", "gemini-40-flash", False, {}),
        ):
            with self.subTest(model=model, stream=stream, limit=limit):
                response = await self.post(token, {"model": model, "input": "synthetic", "stream": stream, **limit})
                self.assertEqual(response.status_code, 200, response.text)
                sent = json.loads(self.calls[-1].content)
                self.assertEqual(sent["model"], upstream)
                if not limit and model in ("gemini-4-synthetic-alias", "gemini-3-flash", "gemini-40-flash"):
                    self.assertNotIn("max_output_tokens", sent)
                else:
                    self.assertEqual(sent["max_output_tokens"], limit.get("max_output_tokens", 32768))

    async def test_invalid_pairs_rejected_and_other_keys_keep_their_route(self):
        original = await self.make_key()
        for bindings in ({"sol-a": ["beta"]}, {"unknown": ["alpha"]}, {"sol-b": ["alpha"]}, {"sol-a": []}):
            r = await self.client.post("/api/virtual-keys", json={**self.key_payload(), "model_bindings": bindings}, headers=self.write_headers)
            self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual((await self.post(original["api_key"], {"model": "auto-sol", "input": "synthetic"})).status_code, 200)
        self.assertEqual(self.calls[-1].url.host, "alpha.example.test")

    async def test_catalog_identity_and_capabilities_are_independent_of_provider_names_and_count(self):
        key = await self.make_key(providers=["alpha", "beta"], models=["sol-a", "luna-a"])
        baseline = (await self.models(key["api_key"], client_version="0.164.0")).json()
        self.assertEqual([m["id"] for m in baseline["data"]], ["auto-sol", "auto-luna"])
        self.assertEqual([m["slug"] for m in baseline["models"]], ["auto-sol", "auto-luna"])
        self.access.update_provider("alpha", {"name": "PRIVATE-RENAMED-PROVIDER", "enabled": False}, self.access.revision)
        after = (await self.models(key["api_key"])).json()
        self.assertEqual(baseline, after)
        for hidden in ("provider_id", "provider_name", "PRIVATE-RENAMED-PROVIDER", "服务商甲", "服务商乙",
                       "alpha--", "beta--", "alpha.example.test", "beta.example.test", "synthetic-provider-"):
            self.assertNotIn(hidden, json.dumps(after, ensure_ascii=False))
        self.assertTrue(all(m["owned_by"] == "auto-llm" for m in after["data"]))
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_canonical_model_is_resolved_on_server_using_key_order(self):
        for order in (["alpha", "beta"], ["beta", "alpha"]):
            key = await self.make_key(providers=order, models=["sol-a"])
            result = await self.post(key["api_key"], {"model": "sol-a", "input": "synthetic task"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["model"], "sol-a")
            self.assertEqual(self.calls[-1].url.host, f"{order[0]}.example.test")
            self.assertEqual(self.calls[-1].headers["authorization"], f"Bearer synthetic-provider-{order[0]}-secret")
            self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")
        self.classify.assert_not_awaited()

    async def test_public_name_and_legacy_id_route_to_same_upstream(self):
        key = await self.make_key(models=["sol-a"])
        for identity in ("auto-sol", "sol-a"):
            response = await self.post(key["api_key"], {"model": identity, "input": "synthetic"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["model"], identity)
            self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")
        streamed = await self.post(key["api_key"], {"model": "auto-sol", "input": "synthetic", "stream": True})
        self.assertEqual(streamed.status_code, 200, streamed.text)
        self.assertIn('"model":"auto-sol"', streamed.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")

    async def test_public_name_obeys_whitelist_and_automatic_candidate_scope(self):
        denied_key = await self.make_key(providers=["alpha"], models=[])
        denied = await self.post(denied_key["api_key"], {"model": "auto-sol-b", "input": "synthetic"})
        self.assertEqual(denied.status_code, 403, denied.text)
        key = await self.make_key(auto=True, policy="policy-alpha")
        allowed = await self.post(key["api_key"], {"model": "自动优选", "input": "synthetic",
                                                  "allowed_models": ["auto-sol"]})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        denied = await self.post(key["api_key"], {"model": "自动优选", "input": "synthetic",
                                                 "allowed_models": ["auto-sol-b"]})
        self.assertEqual(denied.status_code, 403, denied.text)

    async def test_canonical_model_skips_unavailable_connections_before_sending(self):
        key = await self.make_key(providers=["alpha", "beta"], models=["sol-a"])
        for change in ({"model_whitelist": ["up-a-luna"]}, {"enabled": False}, {"clear_api_key": True}):
            self.access.update_provider("alpha", change, self.access.revision)
            result = await self.post(key["api_key"], {"model": "sol-a", "input": "synthetic"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        self.assertEqual(len(self.calls), 3)
        self.classify.assert_not_awaited()

    async def test_hidden_mapping_can_be_requested_but_whitelist_still_enforced(self):
        key = await self.make_key(models=[])
        self.assertEqual((await self.models(key["api_key"])).json()["data"], [])
        allowed = await self.post(key["api_key"], {"model": "luna-a", "input": "synthetic"})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        blocked = await self.post(key["api_key"], {"model": "sol-b", "input": "synthetic"})
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(len(self.calls), 1)

    async def test_known_disabled_mapping_never_falls_back_to_raw_name(self):
        key = await self.make_key(providers=["beta"], models=[])
        next(m for m in self.config.models if m.id == "legacy").enabled = False
        # Persist through the same store the API refreshes on requests.
        self.config_store.save(self.config.model_dump(), expected_revision=self.config_store.revision)
        response = await self.post(key["api_key"], {"model": "legacy", "input": "synthetic"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.calls, [])

    async def test_automatic_allowed_models_uses_public_ids_and_keeps_policy_scope(self):
        key = await self.make_key(auto=True, policy="policy-alpha", providers=["beta", "alpha"])
        allowed = await self.post(key["api_key"], {"model": "自动优选", "input": "synthetic task",
                                                   "allowed_models": ["sol-a"]})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(self.calls[-1].url.host, "beta.example.test")
        denied = await self.post(key["api_key"], {"model": "自动优选", "input": "synthetic task",
                                                  "allowed_models": ["sol-b"]})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self.calls), 1)

    async def test_public_stream_model_is_restored_without_provider_metadata(self):
        key = await self.make_key(models=["sol-a"])
        response = await self.post(key["api_key"], {"model": "sol-a", "input": "synthetic", "stream": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"model":"sol-a"', response.text)
        for internal in ("alpha--", "provider_id", "provider_name", "up-a-sol", "synthetic-provider-"):
            self.assertNotIn(internal, response.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "up-a-sol")
