"""Fit the *classifier's* input, never the business request, to a soft token budget."""
from __future__ import annotations

import json

from toktok import batch_count

from backend.outbound import integer_setting


def context_budget() -> int:
    name = "AUTO_LLM_CLASSIFIER_CONTEXT_TOKENS"
    value = integer_setting(name, 16_384)
    if value > 32_000:
        raise RuntimeError(f"{name} must be <= 32000")
    return value


def question_tokens(task: str, question: dict) -> int:
    # Jev doesn't publish its tokenizer. Count the actual nested state (escapes
    # included) and choice instructions using an offline Jev estimator. Keep a
    # margin for the service's own question framing. Never cache user text.
    envelope = json.dumps({"state": {"current_task": task}, "questions": {"route": question}},
                          ensure_ascii=False, indent=1)
    estimate, = batch_count([envelope], "jev", threads=1)
    return estimate + (estimate + 9) // 10 + 300


def fit_context(current: str, history: list[dict], question: dict, budget: int) -> str | None:
    """Return a complete recent suffix, or None if even the minimum won't fit.

    If there is history, keep at least the last eligible message. Don't turn a
    context-dependent instruction into a new standalone task by discarding it.
    """
    total = len(history)

    def attempt(keep: int) -> str | None:
        task = json.dumps({"history": history[total - keep:], "older_history_omitted": keep < total,
                           "current_user_message": current}, ensure_ascii=False, separators=(",", ":"))
        return task if question_tokens(task, question) <= budget else None

    # Try the nearest message first. Grow exponentially, then narrow the first
    # over-budget range instead of serializing every prefix of a long thread.
    keep = min(1, total)
    best = attempt(keep)
    while best is not None and keep < total:
        high = min(keep * 2, total)
        trial = attempt(high)
        if trial is not None:
            keep, best = high, trial
            continue
        while high - keep > 1:
            mid = (keep + high) // 2
            trial = attempt(mid)
            if trial is None:
                high = mid
            else:
                keep, best = mid, trial
        break
    return best
