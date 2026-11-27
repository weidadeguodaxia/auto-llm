import json
import os
import unittest
from unittest.mock import patch

from backend.classifier_context import context_budget, fit_context, question_tokens


class ContextBudgetTests(unittest.TestCase):
    def test_budget_settings(self):
        name = "AUTO_LLM_CLASSIFIER_CONTEXT_TOKENS"
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(context_budget(), 16_384)
        for value in ("1", "18000", "32000"):
            with patch.dict(os.environ, {name: value}):
                self.assertEqual(context_budget(), int(value))
        for value in ("0", "32001", "not-an-integer"):
            with patch.dict(os.environ, {name: value}), self.assertRaises(RuntimeError):
                context_budget()

    def test_exact_budget_includes_final_marker_escaping_and_question(self):
        history = [{"role": "user", "content": "最早内容" * 40},
                   {"role": "assistant", "content": '"\\详细方案\n' * 70}]
        question = {"instructions": "synthetic rules", "criteria": {"COMPLEX": "复杂任务"}}
        def task(keep):
            return json.dumps({"history": history[-keep:], "older_history_omitted": keep < len(history),
                               "current_user_message": "继续"}, ensure_ascii=False, separators=(",", ":"))
        for keep in (1, 2):
            limit = question_tokens(task(keep), question)
            self.assertEqual(fit_context("继续", history, question, limit), task(keep))
            expected = task(1) if keep == 2 else None
            self.assertEqual(fit_context("继续", history, question, limit - 1), expected)
        self.assertIsNone(fit_context("继续", history, {"instructions": "更多规则" * 500}, limit))

    def test_many_messages_keep_a_complete_contiguous_suffix(self):
        history = [{"role": "user", "content": f"第{i}条 " + "任务说明" * 10} for i in range(800)]
        question = {"instructions": "route"}
        result = fit_context("新要求", history, question, 4000)
        parsed = json.loads(result)
        self.assertTrue(parsed["older_history_omitted"])
        self.assertGreater(len(parsed["history"]), 1)
        self.assertEqual(parsed["history"], history[-len(parsed["history"]):])
        self.assertLessEqual(question_tokens(result, question), 4000)
