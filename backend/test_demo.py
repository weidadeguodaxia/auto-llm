import unittest
from copy import deepcopy
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import main
from backend.classification import ClassificationResult, TIERS
from backend.jev import JevError, JevSettings
from backend.luna import LunaClassifier, LunaSettings


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.settings_patch = patch.object(main, "JEV_SETTINGS", JevSettings())
        self.settings_patch.start()
        luna_patch = patch.object(main, "LUNA_CLASSIFIER", LunaClassifier(LunaSettings()))
        luna_patch.start()
        self.addCleanup(luna_patch.stop)
        self.addCleanup(self.settings_patch.stop)
        self.original = main.CONFIG.model_copy(deep=True)
        self.client = TestClient(main.app)

    def tearDown(self):
        main.CONFIG = self.original

    def preview(self, text="这个服务偶尔无响应，帮我查出原因并修好", **kwargs):
        return self.client.post("/api/route-preview", json={"input": text, "decision_mode": "simulation", **kwargs})

    def test_former_keywords_do_not_bypass_failed_classifiers(self):
        result = self.preview("开发一个安全架构", jev_failed=True, fallback_failed=True).json()
        self.assertEqual((result["source"], result["selected_model"]), ("final_default", "sol"))
        self.assertEqual(len(result["classification_attempts"]), 2)

    def test_failover_recovery_and_final_default(self):
        for options, source, model in [
            ({}, "jev", "sol"),
            ({"jev_failed": True}, "fallback", "sol"),
            ({"jev_failed": True, "fallback_failed": True}, "final_default", "sol"),
            ({"jev_failed": True, "fallback_invalid": True}, "final_default", "sol"),
            ({}, "jev", "sol"),
        ]:
            with self.subTest(options=options):
                result = self.preview(**options).json()
                self.assertEqual((result["source"], result["selected_model"]), (source, model))
                self.assertTrue(result["simulated"])
                if source in {"jev", "fallback"}:
                    self.assertIsNotNone(result["decision_tier"])

    def test_fallback_judges_task_instead_of_always_selecting_its_own_model(self):
        for text, model in [("只运行一次测试", "terra"), ("翻译为英文", "luna"), ("评估未知因素和技术权衡", "astra")]:
            result = self.preview(text, jev_failed=True).json()
            self.assertEqual((result["source"], result["selected_model"]), ("fallback", model))

    def test_direct_and_auto_respect_demo_model_scope(self):
        self.assertEqual(self.preview(model="astra", allowed_models=["luna"]).status_code, 403)
        self.assertEqual(self.preview("安全架构", allowed_models=["luna"]).status_code, 403)
        self.assertEqual(self.preview(allowed_models=[]).status_code, 403)

    def test_unauthorized_final_default_is_rejected(self):
        response = self.preview(allowed_models=["luna"], jev_failed=True, fallback_failed=True)
        self.assertEqual(response.status_code, 403)

    def test_explicit_context_and_no_cross_request_inheritance(self):
        inherited = self.preview("继续", previous_task="安全架构").json()
        self.assertEqual(inherited["selected_model"], "astra")
        self.assertTrue(inherited["context_inherited"])
        independent = self.preview("继续").json()
        self.assertEqual(independent["source"], "final_default")
        self.assertFalse(independent["context_inherited"])

    def test_config_changes_are_atomic_and_validate_references(self):
        initial = self.client.get("/api/config").json()
        invalid = deepcopy(initial)
        invalid["models"][1]["upstream"] = "should-not-be-saved"
        invalid["fallback"]["classifier"] = "auto"
        self.assertEqual(self.client.put("/api/config", json=invalid).status_code, 422)
        self.assertEqual(self.client.get("/api/config").json(), initial)
        invalid = deepcopy(initial)
        invalid["models"][1]["enabled"] = False
        self.assertEqual(self.client.put("/api/config", json=invalid).status_code, 422)

    def test_model_alias_is_configurable_and_response_name_is_preserved(self):
        config = self.client.get("/api/config").json()
        config["models"][1]["upstream"] = "new-astra-alias"
        del config["policies"][0]["upstream_overrides"]["astra"]
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        self.assertEqual(self.preview(model="astra").json()["upstream_model"], "new-astra-alias")
        response = self.client.post("/v1/responses", json={"model": "astra", "input": "hello"}).json()
        self.assertEqual(response["model"], "astra")
        self.assertIn("new-astra-alias", response["output"][0]["content"][0]["text"])

    def test_distinct_classifier_settings_do_not_require_business_model(self):
        config = self.client.get("/api/config").json()
        config["fallback"].update({"jev_base_url": "https://decision.example/v1", "llm_base_url": "https://language.example/v1", "classifier": "luna-classifier-v1"})
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        self.assertEqual(self.client.get("/api/config").json()["fallback"], config["fallback"])
        self.assertEqual(self.preview(jev_failed=True).json()["selected_model"], "sol")
        config["fallback"]["jev_base_url"] = "https://user:password@example.com"
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 422)
        config["fallback"]["jev_base_url"] = ""
        config["fallback"]["api_key"] = "not-a-real-key"
        response = self.client.put("/api/config", json=config)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("not-a-real-key", response.text)

    def test_latest_user_text_ignores_system_and_tool_output(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        answer = ClassificationResult(tier="MEDIUM", source="jev", rubric_version="v1")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value=answer) as call:
            response = self.client.post("/v1/responses", json={"model": "auto", "input": [
                {"role": "system", "content": "安全架构"},
                {"role": "user", "content": [{"type": "input_text", "text": "只运行一次测试"}]},
                {"type": "function_call_output", "output": "安全架构"},
            ]})
            self.assertEqual(call.call_args.args[1].task, "只运行一次测试")
        self.assertEqual(response.json()["metadata"]["selected_model"], "terra")

    def test_streaming_is_explicitly_unsupported(self):
        response = self.client.post("/v1/responses", json={"model": "auto", "input": "hi", "stream": True})
        self.assertEqual(response.status_code, 501)

    def test_invalid_responses_text_is_a_safe_client_error(self):
        for text in ["", " ", "x" * 20001]:
            response = self.client.post("/v1/responses", json={"model": "auto", "input": text})
            self.assertEqual(response.status_code, 422)

    def test_invalid_requests_do_not_echo_submitted_values(self):
        marker = "sensitive-test-marker"
        response = self.client.post("/api/route-preview", json={"input": "hi", "allowed_models": marker})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(marker, response.text)
        self.assertEqual(self.preview("   ").status_code, 422)

    def test_models_list(self):
        self.assertEqual([model["id"] for model in self.client.get("/v1/models").json()["data"]],
                         ["auto", "astra", "sol", "terra", "luna"])

    def test_real_jev_uses_all_tiers_and_returns_honest_status(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test/v1/systemone")
        answer = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1", confidence=0.9,
                                      probabilities={"SIMPLE": 0.05, "MEDIUM": 0.05, "COMPLEX": 0.9, "REASONING": 0})
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value=answer) as call:
            result = self.preview(allowed_models=["sol", "terra"], decision_mode="configured").json()
            self.assertEqual(result["source_label"], "Jev 真实决策")
            self.assertTrue(result["external_classifier_called"])
            self.assertFalse(result["classification_simulated"])
            self.assertEqual(set(call.call_args.args[1].rubric.tiers), set(TIERS))
            self.assertEqual(result["confidence"], 0.9)
            self.assertNotIn("test-only-key", self.client.get("/api/decision-settings").text)
            self.assertNotIn("test-only-key", self.client.get("/api/config").text)

    def test_real_failure_does_not_become_simulated_fallback_success(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", side_effect=JevError("payment")):
            result = self.preview(decision_mode="configured").json()
            self.assertEqual(result["source"], "final_default")
            self.assertIn("余额", result["failure_reason"])
            self.assertFalse(result["classification_simulated"])
            self.assertEqual(self.preview(allowed_models=["luna"], decision_mode="configured").status_code, 403)

    def test_simulation_and_direct_do_not_call_external_classifier(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify") as call:
            self.preview(decision_mode="simulation")
            self.preview(model="sol")
            self.preview("安全架构")
            self.preview(jev_failed=True, decision_mode="simulation")
            call.assert_not_called()

    def test_imported_policy_mappings_and_hermes_scope(self):
        config = self.client.get("/api/config").json()
        dev, hermes = config["policies"]
        self.assertEqual(config["default_policy"], "dev-auto")
        self.assertEqual(dev["tier_models"], {"SIMPLE": "luna", "MEDIUM": "terra", "COMPLEX": "sol", "REASONING": "astra"})
        self.assertEqual(hermes["tier_models"]["REASONING"], "sol")
        self.assertEqual(dev["final_default"], "sol")
        self.assertEqual(hermes["final_default"], "sol")
        for options in [{}, {"jev_failed": True}, {"jev_failed": True, "fallback_failed": True}]:
            result = self.preview("评估未知因素和技术权衡", policy="hermes-auto", **options).json()
            self.assertEqual((result["selected_model"], result["upstream_model"]), ("sol", "hermes-sol"))
        self.assertEqual(self.preview("安全架构", policy="hermes-auto").json()["selected_model"], "sol")
        self.assertEqual(self.preview(model="astra", policy="hermes-auto").status_code, 403)
        self.assertEqual(self.preview(policy="hermes-auto", allowed_models=["astra"]).status_code, 403)
        self.assertEqual(self.preview(policy="missing").status_code, 404)

    def test_hermes_real_jev_criteria_cover_reasoning_without_astra(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        answer = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1", confidence=0.9,
                                      probabilities={"SIMPLE": 0.05, "MEDIUM": 0.05, "COMPLEX": 0.9, "REASONING": 0})
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value=answer) as call:
            result = self.preview("评估未知因素和技术权衡", policy="hermes-auto", decision_mode="configured").json()
            self.assertEqual(result["upstream_model"], "hermes-sol")
            self.assertEqual(result["decision_tier"], "COMPLEX")
            criteria = call.call_args.args[1].rubric.tiers
            self.assertEqual(set(criteria), {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"})
            self.assertIn("疑难分析", criteria["REASONING"])
            self.assertIn("完整开发", criteria["COMPLEX"])
        # Defense in depth even if an adapter were to violate its contract.
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value={
                "tier": "UNKNOWN", "source": "jev", "rubric_version": "v1"}):
            result = self.preview(policy="hermes-auto", decision_mode="configured").json()
            self.assertEqual(result["source"], "final_default")
            self.assertIn("无效", result["failure_reason"])

    def test_policy_specific_default_and_jev_failure_respect_caller_scope(self):
        config = self.client.get("/api/config").json()
        config["policies"][1]["final_default"] = "terra"
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        options = {"jev_failed": True, "fallback_failed": True}
        self.assertEqual(self.preview(policy="hermes-auto", **options).json()["selected_model"], "terra")
        self.assertEqual(self.preview(policy="dev-auto", **options).json()["selected_model"], "sol")
        self.assertEqual(self.preview(policy="hermes-auto", allowed_models=["sol"], **options).status_code, 403)
        self.assertEqual(self.preview("继续", policy="hermes-auto").json()["selected_model"], "terra")
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", side_effect=JevError("timeout")):
            self.assertEqual(self.preview(policy="hermes-auto", decision_mode="configured").json()["selected_model"], "terra")
            self.assertEqual(self.preview(policy="hermes-auto", allowed_models=["sol"], decision_mode="configured").status_code, 403)

    def test_custom_policy_does_not_mutate_other_policies(self):
        config = self.client.get("/api/config").json()
        custom = deepcopy(config["policies"][1])
        custom.update(id="custom-auto", name="自定义", final_default="luna")
        custom["tier_models"]["REASONING"] = "terra"
        custom["upstream_overrides"]["terra"] = "custom-terra"
        config["policies"].append(custom)
        config["default_policy"] = "custom-auto"
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        result = self.preview("安全架构").json()
        self.assertEqual((result["policy"], result["selected_model"], result["upstream_model"]), ("custom-auto", "terra", "custom-terra"))
        self.assertEqual(self.preview("评估未知因素", decision_mode="simulation").json()["selected_model"], "terra")
        self.assertEqual(self.preview("安全架构", policy="dev-auto").json()["selected_model"], "astra")
        self.assertEqual(self.preview("安全架构", policy="hermes-auto").json()["selected_model"], "sol")
        config["policies"].pop()
        config["default_policy"] = "dev-auto"
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        self.assertEqual(self.preview(policy="custom-auto").status_code, 404)

    def test_invalid_policy_config_is_atomic(self):
        original = self.client.get("/api/config").json()
        for mutation in [
            lambda c: c.update(default_policy="missing"),
            lambda c: c["policies"].append(deepcopy(c["policies"][0])),
            lambda c: c["policies"][1]["allowed_models"].append("missing"),
            lambda c: c["policies"][1]["allowed_models"].append("sol"),
            lambda c: c["policies"][1]["tier_models"].update(REASONING="astra"),
            lambda c: c["policies"][1]["tier_models"].pop("SIMPLE"),
            lambda c: c["policies"][1].update(final_default="astra"),
            lambda c: c["policies"][1]["upstream_overrides"].update(astra="forbidden"),
            lambda c: c["policies"][1]["upstream_overrides"].update(sol=" "),
            lambda c: c.update(policies=[]),
        ]:
            config = deepcopy(original)
            mutation(config)
            self.assertEqual(self.client.put("/api/config", json=config).status_code, 422)
            self.assertEqual(self.client.get("/api/config").json(), original)

    def test_models_and_responses_use_selected_or_default_policy(self):
        self.assertEqual([item["id"] for item in self.client.get("/v1/models?policy=hermes-auto").json()["data"]], ["auto", "sol", "terra", "luna"])
        self.assertEqual(self.client.get("/v1/models?policy=unknown").status_code, 404)
        response = self.client.post("/v1/responses", json={"model": "auto", "policy": "hermes-auto", "input": "安全架构"})
        self.assertEqual(response.json()["metadata"]["selected_model"], "sol")
        self.assertEqual(response.json()["metadata"]["policy"], "hermes-auto")
        self.assertIn("hermes-sol", response.text)
        self.assertEqual(self.client.post("/v1/responses", json={"model": "astra", "policy": "hermes-auto", "input": "hello"}).status_code, 403)
        config = self.client.get("/api/config").json()
        config["default_policy"] = "hermes-auto"
        self.client.put("/api/config", json=config)
        self.assertNotIn("astra", [item["id"] for item in self.client.get("/v1/models").json()["data"]])
        self.assertEqual(self.preview("安全架构").json()["policy"], "hermes-auto")

    def test_simulated_tier_cannot_be_lowered_to_fit_allowed_models(self):
        for options in ({}, {"jev_failed": True}):
            with self.subTest(options=options):
                response = self.preview("评估未知因素和技术权衡", allowed_models=["luna"], **options)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.preview("翻译为英文", allowed_models=["luna"]).json()["decision_tier"], "SIMPLE")

    def test_legacy_rule_config_is_ignored_and_not_returned_or_saved(self):
        config = self.client.get("/api/config").json()
        config["policies"][0]["rules"] = [
            {"id": "old-rule", "label": "历史规则", "keywords": ["目标任务"], "target": "luna", "priority": 1},
        ]
        response = self.client.put("/api/config", json=config)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("rules", response.json()["policies"][0])
        result = self.preview("目标任务").json()
        self.assertEqual((result["source"], result["selected_model"]), ("jev", "sol"))
        self.assertNotIn("matched_rule_id", result)
        self.assertNotIn("rules", self.client.get("/api/config").json()["policies"][0])

    def test_removed_preview_control_is_rejected(self):
        for value in (True, False, "false"):
            self.assertEqual(self.preview(skip_rules=value).status_code, 422)

    def test_direct_only_candidate_is_usable_directly_and_auto_has_explained_error(self):
        config = self.client.get("/api/config").json()
        config["models"].append({"id": "direct-only", "description": "仅直接调用", "upstream": "direct-only-upstream"})
        config["policies"][0]["allowed_models"].append("direct-only")
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        with patch.object(main, "classify") as classify_call:
            result = self.preview(model="direct-only", allowed_models=["direct-only"]).json()
            self.assertEqual(result["selected_model"], "direct-only")
            self.assertIsNone(result["decision_tier"])
            response = self.preview(allowed_models=["direct-only"])
            self.assertEqual(response.status_code, 403)
            self.assertIn("没有自动路由目标", response.json()["detail"])
            classify_call.assert_not_called()

    def test_missing_real_configuration_does_not_simulate_success(self):
        result = self.preview(decision_mode="configured").json()
        self.assertEqual(result["source"], "final_default")
        self.assertEqual(result["failure_code"], "not_configured")
        self.assertFalse(result["classification_simulated"])
        self.assertFalse(result["external_classifier_called"])
        self.assertIsNone(result["decision_tier"])
        self.assertEqual(result["classification_attempts"], [])
        response = self.client.post("/api/route-preview", json={"input": "当前任务", "jev_failed": True})
        self.assertEqual(response.status_code, 422)

    def test_classifier_busy_has_no_external_call_or_real_attempt(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", side_effect=JevError("busy")):
            response = self.preview(decision_mode="configured")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"]["code"], "busy")
            self.assertEqual(response.headers["retry-after"], "1")
            self.assertNotIn("selected_model", response.json())

    def test_unmapped_final_default_remains_an_explicit_auto_target(self):
        config = self.client.get("/api/config").json()
        config["models"].append({"id": "default-only", "description": "最终默认专用", "upstream": "default-upstream"})
        config["policies"][0]["allowed_models"].append("default-only")
        config["policies"][0]["final_default"] = "default-only"
        self.assertEqual(self.client.put("/api/config", json=config).status_code, 200)
        result = self.preview(allowed_models=["default-only"], decision_mode="configured").json()
        self.assertEqual((result["source"], result["selected_model"]), ("final_default", "default-only"))

    def test_real_tier_authorization_failure_is_not_a_classifier_failure(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        answer = ClassificationResult(tier="REASONING", source="jev", rubric_version="v1")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value=answer) as call:
            response = self.preview(allowed_models=["sol"], decision_mode="configured")
            self.assertEqual(response.status_code, 403)
            self.assertIn("分类等级", response.json()["detail"])
            self.assertEqual(call.call_count, 1)

    def test_one_classification_maps_to_different_models_without_changing_input(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        answer = ClassificationResult(tier="REASONING", source="jev", rubric_version="v1")
        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value=answer) as call:
            dev = self.preview("评估未知因素", policy="dev-auto", decision_mode="configured").json()
            hermes = self.preview("评估未知因素", policy="hermes-auto", decision_mode="configured").json()
            self.assertEqual((dev["decision_tier"], dev["selected_model"]), ("REASONING", "astra"))
            self.assertEqual((hermes["decision_tier"], hermes["selected_model"]), ("REASONING", "sol"))
            self.assertEqual(call.call_args_list[0].args[1], call.call_args_list[1].args[1])
            self.assertIsNone(dev["confidence"])
            self.assertIsNone(dev["probabilities"])

    def test_rubric_changes_require_new_version_and_preserve_atomic_configuration(self):
        config = self.client.get("/api/config").json()
        modified = deepcopy(config)
        modified["rubric"]["tiers"]["REASONING"] = "新的疑难任务职责"
        self.assertEqual(self.client.put("/api/config", json=modified).status_code, 422)
        self.assertEqual(self.client.get("/api/config").json(), config)
        modified["rubric"]["version"] = "test-rubric-v2"
        self.assertEqual(self.client.put("/api/config", json=modified).status_code, 200)
        result = self.preview().json()
        self.assertEqual(result["rubric_version"], "test-rubric-v2")
        modified["rubric"]["tiers"]["REASONING"] = "又一不同职责"
        self.assertEqual(self.client.put("/api/config", json=modified).status_code, 422)

    def test_invalid_classifier_source_and_rubric_version_use_final_policy(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        for source, version in [("luna", "v1"), ("jev", "unknown-rubric")]:
            answer = ClassificationResult(tier="REASONING", source=source, rubric_version=version)
            with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", return_value=answer):
                result = self.preview(decision_mode="configured").json()
                self.assertEqual(result["source"], "final_default")
                self.assertEqual(result["failure_code"], "invalid_response")

    def test_direct_result_has_no_invented_classification(self):
        result = self.preview(model="sol").json()
        self.assertIsNone(result["decision_tier"])
        self.assertIsNone(result["confidence"])
        self.assertIsNone(result["probabilities"])
        self.assertEqual(result["classification_attempts"], [])

    def test_each_classification_attempt_has_separate_safe_metadata(self):
        result = self.preview(jev_failed=True).json()
        self.assertEqual([attempt["source"] for attempt in result["classification_attempts"]], ["jev", "luna"])
        self.assertEqual([attempt["status"] for attempt in result["classification_attempts"]], ["failed", "success"])
        self.assertEqual(result["classification_attempts"][0]["error_code"], "timeout")
        self.assertIsNone(result["classification_attempts"][1]["error_code"])
        self.assertTrue(all(attempt["simulated"] and attempt["latency_ms"] >= 0 for attempt in result["classification_attempts"]))

    def test_route_uses_single_config_snapshot_when_config_is_replaced_mid_classification(self):
        settings = JevSettings(api_key="test-only-key", base_url="https://example.test")
        answer = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")

        def classify_and_replace(*args, **kwargs):
            updated = main.CONFIG.model_copy(deep=True)
            updated.policies[0].upstream_overrides["sol"] = "changed-mid-request"
            main.CONFIG = updated
            return answer

        with patch.object(main, "JEV_SETTINGS", settings), patch.object(main, "classify", side_effect=classify_and_replace):
            result = self.preview(decision_mode="configured").json()
        self.assertEqual(result["upstream_model"], "gpt-6.1-sol")


if __name__ == "__main__":
    unittest.main()
