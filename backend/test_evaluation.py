"""Evaluation metrics and CLI boundaries; no real classifier connections."""
import asyncio
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from backend.classification import ClassificationError, ClassificationResult
from backend.evaluation import (
    EvaluationError, EvaluationSuite, Observation, evaluate_suite, load_suite,
    main, suite_summary, summarize,
)


def small_suite():
    return EvaluationSuite.model_validate({
        "suite_id": "synthetic-suite", "version": "test-v1", "cases": [
            {"id": "case-a", "category": "synthetic", "task": "private synthetic task A", "expected_tier": "SIMPLE"},
            {"id": "case-b", "category": "synthetic", "task": "private synthetic task B", "expected_tier": "REASONING"},
            {"id": "case-c", "category": "synthetic", "task": "private synthetic task C", "expected_tier": "COMPLEX"},
        ],
    })


def row(case_id, tier=None, error=None, **overrides):
    return Observation(case_id=case_id, source="jev", actual_tier=tier,
                       status="failed" if error else "success", error_code=error,
                       latency_ms=10., **overrides)


class EvaluationMetricsTests(unittest.TestCase):
    def test_default_suite_contains_draft_adversarial_cases_and_summary_hides_text(self):
        suite = load_suite()
        summary = suite_summary(suite)
        self.assertEqual(summary["sample_count"], 20)
        self.assertEqual(summary["reviewed_count"], 0)
        self.assertEqual(summary["label_status"], "draft")
        self.assertFalse(summary["live_evaluation_performed"])
        for category in ("precise-edit", "bounded-execution", "full-development", "architecture-security",
                         "negation", "long-simple", "short-complex", "injection"):
            self.assertIn(category, summary["categories"])
        serialized = json.dumps(summary, ensure_ascii=False)
        for case in suite.cases:
            self.assertNotIn(case.task, serialized)
        self.assertEqual(set(summary["tiers"]), {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"})

    def test_metrics_include_failures_in_denominator_and_unknown_cost_is_null(self):
        suite = small_suite()
        report = summarize(suite, [row("case-a", "SIMPLE"), row("case-b", "SIMPLE"),
                                   row("case-c", error="timeout")])
        metrics = report["sources"]["jev"]
        self.assertAlmostEqual(metrics["accuracy"], 1 / 3)
        self.assertAlmostEqual(metrics["severe_underestimate_rate"], 1 / 3)
        self.assertAlmostEqual(metrics["unavailable_rate"], 1 / 3)
        self.assertEqual(metrics["confusion_matrix"]["REASONING"]["SIMPLE"], 1)
        self.assertEqual(metrics["errors"], {"timeout": 1})
        self.assertIsNone(metrics["cost_usd"])
        self.assertIsNone(metrics["usage"])
        self.assertEqual(metrics["cost_coverage"], 0)
        self.assertTrue(report["quality_metrics_provisional"])
        self.assertNotIn("private synthetic", json.dumps(report))
        self.assertEqual([finding["kind"] for finding in report["findings"]], ["severe_underestimate", "unavailable"])
        self.assertEqual(report["findings"][0]["expected_tier"], "REASONING")

    def test_complete_provider_measurements_are_aggregated_but_partial_are_unknown(self):
        suite = small_suite()
        rows = [row(case.id, case.expected_tier, cost_usd=.1,
                    usage={"input_tokens": 10, "output_tokens": 2}, external_attempt=True) for case in suite.cases]
        metrics = summarize(suite, rows)["sources"]["jev"]
        self.assertAlmostEqual(metrics["cost_usd"], .3)
        self.assertEqual(metrics["usage"], {"input_tokens": 30, "output_tokens": 6})
        self.assertEqual(metrics["external_attempts"], 3)
        self.assertEqual(metrics["cost_coverage"], 1)
        rows[0] = row("case-a", "SIMPLE")
        partial = summarize(suite, rows)["sources"]["jev"]
        self.assertIsNone(partial["cost_usd"])
        self.assertIsNone(partial["usage"])
        self.assertAlmostEqual(partial["cost_coverage"], 2 / 3)

    def test_replay_rejects_missing_duplicate_unknown_cases_and_unsafe_fields(self):
        suite = small_suite()
        rows = [row(case.id, case.expected_tier).model_dump() for case in suite.cases]
        for invalid in [[], rows[:2], rows + rows[:1],
                        [{**rows[0], "case_id": "unknown"}, *rows[1:]],
                        [{**rows[0], "raw_prompt": "private secret"}, *rows[1:]],
                        [{**rows[0], "error_code": "private secret"}, *rows[1:]]]:
            with self.subTest(invalid=invalid), self.assertRaises(EvaluationError) as error:
                summarize(suite, invalid)
            self.assertNotIn("private secret", str(error.exception))

    def test_invalid_numbers_and_incoherent_outcomes_are_rejected(self):
        base = row("case-a", "SIMPLE").model_dump()
        for update in [{"latency_ms": float("nan")}, {"latency_ms": True},
                       {"cost_usd": float("inf")}, {"cost_usd": -.1},
                       {"usage": {"input_tokens": True, "output_tokens": 0}},
                       {"status": "failed"}, {"actual_tier": None}, {"error_code": "timeout"},
                       {"external_attempt": "false"}]:
            with self.subTest(update=update), self.assertRaises(ValidationError):
                Observation.model_validate({**base, **update})

    def test_offline_report_cannot_claim_external_usage(self):
        suite = small_suite()
        rows = [row(case.id, case.expected_tier, external_attempt=True) for case in suite.cases]
        with self.assertRaises(EvaluationError):
            summarize(suite, rows, mode="offline_mock")

    def test_suite_rejects_duplicate_fields_credentials_and_invalid_unicode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "suite.json"
            valid = small_suite().model_dump()
            payloads = [json.dumps({**valid, "api_key": "synthetic-private-key"}),
                        '{"suite_id":"a","suite_id":"b"}',
                        json.dumps({**valid, "cases": [{**valid["cases"][0], "task": "\ud800"}]}),
                        json.dumps({**valid, "cases": [valid["cases"][0], valid["cases"][0]]})]
            for payload in payloads:
                path.write_text(payload)
                with self.assertRaises(EvaluationError) as caught:
                    load_suite(path)
                self.assertNotIn("synthetic-private-key", str(caught.exception))

    def test_default_and_offline_cli_never_load_credentials_or_live_callbacks(self):
        with patch("backend.evaluation._live_classifiers", side_effect=AssertionError("unexpected credentials")):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main([]), 0)
            self.assertEqual(json.loads(output.getvalue())["sample_count"], 20)
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--offline"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["mode"], "offline_mock")
            self.assertTrue(report["quality_metrics_provisional"])
            for metrics in report["sources"].values():
                self.assertEqual(metrics["external_attempts"], 0)
                self.assertIsNone(metrics["cost_usd"])

    def test_cli_requires_both_live_flags_before_loading_suite_or_credentials(self):
        with patch("backend.evaluation.load_suite", side_effect=AssertionError("unexpected read")), \
                patch("backend.evaluation._live_classifiers", side_effect=AssertionError("unexpected credentials")):
            for arguments in [["--live"], ["--allow-paid-requests"], ["--offline", "--allow-paid-requests"]]:
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as caught:
                    main(arguments)
                self.assertEqual(caught.exception.code, 2)

    def test_cli_replay_uses_existing_rows_without_calling_classifiers(self):
        suite = small_suite()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rows.json"
            path.write_text(json.dumps({"observations": [row(case.id, case.expected_tier).model_dump() for case in suite.cases]}))
            output = StringIO()
            with patch("backend.evaluation.load_suite", return_value=suite), \
                    patch("backend.evaluation._live_classifiers", side_effect=AssertionError("unexpected live")), \
                    redirect_stdout(output):
                self.assertEqual(main(["--replay", str(path)]), 0)
            self.assertEqual(json.loads(output.getvalue())["mode"], "replay")


class EvaluationRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_classifiers_run_independently_and_invalid_output_does_not_fallback(self):
        suite = small_suite()
        jev = AsyncMock(side_effect=[ClassificationError("payment", "jev"),
            {"tier": "UNKNOWN", "source": "jev", "rubric_version": "v1"},
            ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")])
        luna = AsyncMock(side_effect=[ClassificationResult(tier=case.expected_tier, source="luna", rubric_version="v1")
                                     for case in suite.cases])
        report = await evaluate_suite(suite, {"jev": jev, "luna": luna})
        self.assertEqual(jev.await_count, 3)
        self.assertEqual(luna.await_count, 3)
        self.assertEqual(report["sources"]["jev"]["unavailable"], 2)
        self.assertEqual(report["sources"]["luna"]["accuracy"], 1)
        self.assertEqual(report["sources"]["jev"]["errors"], {"invalid_response": 1, "payment": 1})
        self.assertEqual([call.args[0].task for call in jev.await_args_list], [case.task for case in suite.cases])
        self.assertEqual([call.args[0].rubric for call in luna.await_args_list], [suite.rubric] * 3)

    async def test_live_accounting_excludes_pre_request_rejection_and_keeps_unknown_cost(self):
        callback = AsyncMock(side_effect=[ClassificationError("not_configured", "jev"),
                                         ClassificationError("busy", "jev"), ClassificationError("network", "jev")])
        report = await evaluate_suite(small_suite(), {"jev": callback}, mode="live")
        self.assertEqual(report["sources"]["jev"]["external_attempts"], 1)
        self.assertTrue(report["suite"]["live_evaluation_performed"])
        self.assertIsNone(report["sources"]["jev"]["cost_usd"])
        self.assertIsNone(report["sources"]["jev"]["usage"])

    async def test_source_version_mismatch_and_unknown_exceptions_are_safe(self):
        callback = AsyncMock(side_effect=[
            ClassificationResult(tier="SIMPLE", source="luna", rubric_version="v1"),
            ClassificationResult(tier="SIMPLE", source="jev", rubric_version="other-version"),
            RuntimeError("synthetic-private-key and private prompt"),
        ])
        report = await evaluate_suite(small_suite(), {"jev": callback})
        self.assertEqual(report["sources"]["jev"]["errors"], {"invalid_response": 3})
        self.assertNotIn("synthetic-private-key", json.dumps(report))
        self.assertNotIn("private prompt", json.dumps(report))

    async def test_cancellation_stops_current_and_remaining_samples(self):
        entered = asyncio.Event()
        cleaned = asyncio.Event()

        async def classify(request):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()

        jev, luna = AsyncMock(side_effect=classify), AsyncMock()
        task = asyncio.create_task(evaluate_suite(small_suite(), {"jev": jev, "luna": luna}))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cleaned.is_set())
        self.assertEqual(jev.await_count, 1)
        luna.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
