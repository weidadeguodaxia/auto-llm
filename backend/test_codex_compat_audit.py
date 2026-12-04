"""Offline unit tests for scripts/codex_compat_audit.py."""
import unittest

from scripts.codex_compat_audit import audit_official_catalog


class CodexCompatAuditTests(unittest.TestCase):
    def test_known_fields_and_tools_report_no_unknowns(self):
        official = {
            "models": [
                {
                    "slug": "gpt-6.2-sol",
                    "display_name": "GPT-6.2-Sol",
                    "supported_reasoning_levels": [{"effort": "medium"}],
                    "default_reasoning_level": "medium",
                    "tool_mode": "code_mode_only",
                    "use_responses_lite": True,
                    "experimental_supported_tools": [
                        "request_user_input_async",
                        "send_user_message_async",
                        "send_message_to_user_async",
                        "clock",
                    ],
                },
            ],
        }
        seed = {"models": {"gpt-6.2-sol": {}}}
        report = audit_official_catalog(official, seed)
        self.assertFalse(report["has_unknowns"])
        self.assertEqual(
            report["emitted_experimental_tools"],
            ["request_user_input_async", "send_user_message_async", "send_message_to_user_async"],
        )
        self.assertEqual(report["unknown_model_fields"], [])
        self.assertEqual(report["unknown_experimental_tools"], {})
        self.assertEqual(report["seed_diff"], {"missing_from_seed": [], "removed_from_official": []})

    def test_detects_new_fields_new_tools_and_seed_drift(self):
        official = {
            "models": [
                {
                    "slug": "gpt-7-new",
                    "brand_new_capability": True,
                    "experimental_supported_tools": ["request_user_input_async", "brand_new_interactive_tool"],
                },
            ],
        }
        seed = {"models": {"gpt-old": {}}}
        report = audit_official_catalog(official, seed)
        self.assertTrue(report["has_unknowns"])
        self.assertEqual(report["unknown_model_fields"], ["brand_new_capability"])
        self.assertEqual(report["unknown_experimental_tools"], {"brand_new_interactive_tool": ["gpt-7-new"]})
        self.assertEqual(report["seed_diff"], {
            "missing_from_seed": ["gpt-7-new"],
            "removed_from_official": ["gpt-old"],
        })

    def test_rejects_invalid_official_document(self):
        with self.assertRaises(ValueError):
            audit_official_catalog({"models": "not-a-list"})


if __name__ == "__main__":
    unittest.main()
