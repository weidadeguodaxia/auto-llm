import unittest

from pydantic import ValidationError

from backend.classification import ClassificationError, ClassificationInput, ClassificationResult, Rubric, TIERS


class ClassificationTests(unittest.TestCase):
    def result(self, **updates):
        return ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1", **updates)

    def test_rubric_has_complete_independent_defaults(self):
        first, second = Rubric(), Rubric()
        first.tiers["SIMPLE"] = "一个测试职责"
        self.assertEqual(second.tiers, TIERS)
        self.assertEqual(second.version, "v1")

    def test_rubric_rejects_missing_unknown_blank_or_excessive_descriptions(self):
        for tiers in [{"SIMPLE": "简单"}, {**TIERS, "UNKNOWN": "未知"},
                      {**TIERS, "SIMPLE": "  "}, {**TIERS, "SIMPLE": "x" * 2001}]:
            with self.subTest(tiers=tiers), self.assertRaises(ValidationError):
                Rubric(tiers=tiers)
        for version in ["", "  "]:
            with self.assertRaises(ValidationError):
                Rubric(version=version)

    def test_input_does_not_include_task_in_repr(self):
        data = ClassificationInput(task="private-example-task")
        self.assertNotIn("private-example-task", repr(data))
        with self.assertRaises(ValidationError):
            ClassificationInput(task="  ")

    def test_unprovided_confidence_remains_null(self):
        result = self.result()
        self.assertIsNone(result.confidence)
        self.assertIsNone(result.probabilities)

    def test_valid_complete_distribution(self):
        result = self.result(confidence=0.8, probabilities={
            "SIMPLE": 0.05, "MEDIUM": 0.1, "COMPLEX": 0.8, "REASONING": 0.05})
        self.assertEqual(result.tier, "COMPLEX")
        self.assertEqual(result.probabilities["COMPLEX"], 0.8)

    def test_probability_values_are_strict_and_finite(self):
        for value in [True, False, "0.8", float("nan"), float("inf"), float("-inf"), -0.1, 1.1, 10**1000]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.result(confidence=value)
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.result(probabilities={"SIMPLE": 0.05, "MEDIUM": 0.1,
                                           "COMPLEX": value, "REASONING": 0.05})

    def test_distribution_rejects_missing_extra_sum_and_choice_mismatches(self):
        for probabilities in [{"COMPLEX": 1}, {**dict.fromkeys(TIERS, 0.25), "UNKNOWN": 0},
                              dict.fromkeys(TIERS, 0.1),
                              {"SIMPLE": 0.8, "MEDIUM": 0.1, "COMPLEX": 0.05, "REASONING": 0.05}]:
            with self.subTest(probabilities=probabilities), self.assertRaises(ValidationError):
                self.result(probabilities=probabilities)

    def test_confidence_does_not_assume_selected_choice_probability(self):
        result = self.result(confidence=0.9, probabilities=dict.fromkeys(TIERS, 0.25))
        self.assertEqual(result.confidence, 0.9)

    def test_result_rejects_model_names_unknown_fields_sources_and_blank_versions(self):
        base = {"tier": "COMPLEX", "source": "jev", "rubric_version": "v1"}
        for update in [{"tier": "sol"}, {"tier": "UNKNOWN"}, {"source": "fallback"},
                       {"rubric_version": " "}, {"instruction": "pick astra"}]:
            with self.subTest(update=update), self.assertRaises(ValidationError):
                ClassificationResult(**{**base, **update})

    def test_error_retains_only_safe_source_and_code(self):
        error = ClassificationError("timeout", "luna")
        self.assertEqual(error.code, "timeout")
        self.assertEqual(error.source, "luna")
        self.assertIn("Luna", str(error))
        unsafe = ClassificationError("upstream-body-and-secret", "jev")
        self.assertEqual(unsafe.code, "invalid_response")
        self.assertNotIn("secret", str(unsafe))


if __name__ == "__main__":
    unittest.main()
