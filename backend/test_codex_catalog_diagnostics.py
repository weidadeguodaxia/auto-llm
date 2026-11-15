"""Offline diagnostic tests; synthetic captures only, with no client or network."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest

from scripts.codex_catalog_diagnostics import main, summarize


def capture():
    model = {"id": "synthetic-provider--sol", "displayName": "Synthetic Sol", "hidden": False,
             "supportedReasoningEfforts": [{"reasoningEffort": "medium", "description": "private"}],
             "defaultReasoningEffort": "medium", "isDefault": True}
    return {
        "source": "affected_window", "versions": {"desktop": "1.2.3", "app_server": "0.164.0"},
        "config_read": {"result": {"config": {
            "model_provider": "auto_llm", "model": model["id"],
            "model_providers": {"auto_llm": {"model_catalog_url": "https://private.test/v1/models"}},
        }}},
        "catalog": {"models": [{"slug": model["id"], "display_name": model["displayName"], "visibility": "list"}]},
        "model_list": {"result": {"data": [model], "nextCursor": None}},
        "picker": {"custom_catalog_recognized": False, "custom_provider_recognized": False,
                   "before": [model], "after": []},
    }


class CatalogDiagnosticsTests(unittest.TestCase):
    def test_actual_filter_loss_is_reported_without_guessing_its_cause(self):
        report = summarize(capture())
        self.assertEqual(report["missing_evidence"], [])
        self.assertEqual(report["root_cause"], "unconfirmed")
        self.assertTrue(report["comparisons"]["picker_before_to_after"]["all_removed"])
        self.assertEqual(report["comparisons"]["catalog_to_model_list"]["removed"], [])
        self.assertEqual(report["comparisons"]["model_list_to_picker_before"]["removed"], [])
        self.assertEqual(report["config"]["selected_model_ref"], report["model_list"]["models"][0]["model_ref"])

    def test_file_url_and_provider_recognition_remain_independent_observations(self):
        for file_set in (False, True):
            for recognized in (False, True, None):
                with self.subTest(file_set=file_set, recognized=recognized):
                    data = capture()
                    if file_set:
                        data["config_read"]["result"]["config"]["model_catalog_json"] = "/private/catalog.json"
                    data["picker"]["custom_provider_recognized"] = recognized
                    # Identical lists stay identical regardless of recognition flags.
                    data["picker"]["after"] = deepcopy(data["picker"]["before"])
                    report = summarize(data)
                    self.assertEqual(report["config"]["model_catalog_json_set"], file_set)
                    self.assertTrue(report["config"]["model_catalog_url_set"])
                    self.assertIs(report["recognition"]["custom_provider_recognized"], recognized)
                    self.assertEqual(report["comparisons"]["picker_before_to_after"]["removed"], [])
                    self.assertEqual(report["root_cause"], "unconfirmed")

    def test_missing_window_and_missing_flags_are_not_treated_as_false(self):
        data = capture()
        data["source"] = "isolated_probe"
        del data["picker"]
        report = summarize(data)
        self.assertIn("affected_window_capture", report["missing_evidence"])
        self.assertIn("custom_provider_recognized", report["missing_evidence"])
        self.assertIsNone(report["recognition"]["custom_catalog_recognized"])
        self.assertFalse(report["comparisons"]["picker_before_to_after"]["comparable"])

    def test_pagination_rpc_errors_and_invalid_ids_do_not_imply_an_empty_picker(self):
        for response in ({"result": {"data": [], "nextCursor": "private-cursor"}},
                         {"result": {"data": []}},
                         {"error": {"code": -32600, "message": "private-error"}},
                         {"result": {"data": [{"id": "a"}, {"id": "a"}]}},
                         {"result": {"data": [{"id": None}]}}):
            with self.subTest(response=response):
                data = capture()
                data["model_list"] = response
                report = summarize(data)
                self.assertFalse(report["comparisons"]["model_list_to_picker_before"]["comparable"])
                self.assertFalse(report["comparisons"]["catalog_to_model_list"]["comparable"])
                self.assertNotIn("private-", json.dumps(report))

    def test_secrets_paths_urls_prompts_and_unknown_fields_never_leave_the_allowlist(self):
        secret = "SYNTHETIC-PRIVATE-NEVER-EMIT"
        data = capture()
        config = data["config_read"]["result"]["config"]
        config["model_providers"]["auto_llm"].update({
            "experimental_bearer_token": secret, "http_headers": {"Authorization": secret},
            "base_url": f"https://user:{secret}@private.test/?key={secret}",
            "env_key": secret,
        })
        config["model_catalog_json"] = "/private/" + secret
        config["notify"] = [secret]
        data["source"] = secret
        data["versions"]["desktop"] = secret
        data["prompt"] = secret
        data["picker"]["custom_provider_recognized"] = secret
        model = data["picker"]["before"][0]
        model.update({"id": secret, "displayName": secret, "hidden": secret, "description": secret,
                      "defaultReasoningEffort": secret, "inputModalities": [secret], "visibility": secret})
        model["supportedReasoningEfforts"].append({"reasoningEffort": secret})
        report = summarize(data)
        text = json.dumps(report)
        self.assertNotIn(secret, text)
        self.assertNotIn("private.test", text)
        self.assertNotIn("/private/", text)
        self.assertNotIn("experimental_bearer_token", text)
        self.assertEqual(report["model_list"]["models"][0]["efforts"], ["medium"])
        self.assertNotEqual(report["model_list"]["models"][0]["model_ref"],
                            summarize(data)["model_list"]["models"][0]["model_ref"])

    def test_untyped_values_do_not_get_copied_into_reports(self):
        data = {"source": [], "config_read": {"result": {"config": {"model_provider": [], "model_catalog_json": {}}}},
                "model_list": {"result": {"data": [None, {"id": {}, "visibility": [], "supportedReasoningEfforts": [{}]}]}},
                "picker": {"custom_catalog_recognized": 1}}
        report = summarize(data)
        self.assertEqual(report["source"], "unknown")
        self.assertFalse(report["model_list"]["identities_valid"])
        self.assertIsNone(report["recognition"]["custom_catalog_recognized"])

    def test_cli_private_output_never_overwrites_input_and_errors_are_sanitized(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.json"
            output = Path(directory) / "report.json"
            path.write_text(json.dumps(capture()))
            self.assertEqual(main([str(path), "--output", str(output)]), 0)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(main([str(path), "--output", str(path)]), 1)
            self.assertEqual(json.loads(path.read_text()), capture())
            path.write_text('{"bad": SYNTHETIC-PRIVATE-NEVER-EMIT}')
            with redirect_stderr(errors), redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main([str(path)]), 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertNotIn("SYNTHETIC-PRIVATE", errors.getvalue())
            self.assertNotIn(str(path), errors.getvalue())
