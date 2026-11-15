"""Bounded Jev-to-Luna classification; policy mapping and authorization stay outside."""
from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from backend.classification import ClassificationError, ClassificationInput, ClassificationResult


ClassifierCall = Callable[[ClassificationInput], Awaitable[ClassificationResult]]
_PRE_REQUEST_FAILURES = {"not_configured", "invalid_configuration", "busy"}


@dataclass(frozen=True)
class DecisionChainResult:
    result: ClassificationResult | None
    attempts: list[dict[str, Any]]
    failure_code: str | None = None
    failure_reason: str | None = None


async def run_decision_chain(
    classification: ClassificationInput,
    jev_call: ClassifierCall,
    luna_call: ClassifierCall | None,
    *,
    total_timeout_seconds: float = 25,
) -> DecisionChainResult:
    if (type(total_timeout_seconds) not in {int, float} or not math.isfinite(total_timeout_seconds)
            or total_timeout_seconds <= 0):
        raise ValueError("分类总预算必须是正的有限秒数")

    attempts: list[dict[str, Any]] = []
    failures: list[str] = []
    failure_code: str | None = None
    active_source: Literal["jev", "luna"] = "jev"
    active_started = time.perf_counter()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + total_timeout_seconds
    budget = asyncio.timeout(total_timeout_seconds)

    def record_failure(code: str, *, attempted: bool = True) -> None:
        nonlocal failure_code
        # Never reuse arbitrary exception text or the callback's claimed source.
        error = ClassificationError(code, active_source)
        failure_code = error.code
        failures.append(str(error))
        if attempted:
            attempts.append({"source": active_source, "simulated": False, "status": "failed",
                             "latency_ms": round((time.perf_counter() - active_started) * 1000, 2),
                             "error_code": error.code})

    def outcome(result: ClassificationResult | None = None) -> DecisionChainResult:
        return DecisionChainResult(result=result, attempts=attempts, failure_code=failure_code,
                                   failure_reason="；".join(failures) if failures else None)

    try:
        async with budget:
            for source, call in (("jev", jev_call), ("luna", luna_call)):
                active_source = source
                active_started = time.perf_counter()
                if call is None:
                    prior_failure_code = failure_code
                    record_failure("not_configured", attempted=False)
                    if prior_failure_code is not None:
                        failure_code = prior_failure_code
                    return outcome()
                if loop.time() >= deadline:
                    # Budget expired before this callback was entered: do not invent an attempt.
                    record_failure("timeout", attempted=False)
                    return outcome()
                try:
                    raw_result = await call(classification)
                    if budget.expired() or loop.time() >= deadline:
                        record_failure("timeout")
                        return outcome()
                    try:
                        # Revalidate even a model constructed without Pydantic validation.
                        data = raw_result.model_dump() if isinstance(raw_result, ClassificationResult) else raw_result
                        result = ClassificationResult.model_validate(data)
                        if result.source != source or result.rubric_version != classification.rubric.version:
                            raise ValueError("unexpected classification source or rubric")
                    except (ValidationError, ValueError, TypeError):
                        raise ClassificationError("invalid_response", source) from None
                    if budget.expired() or loop.time() >= deadline:
                        record_failure("timeout")
                        return outcome()
                except ClassificationError as error:
                    if error.code == "busy":
                        raise  # Local admission overload must not change the chosen model.
                    if budget.expired() or loop.time() >= deadline:
                        record_failure("timeout", attempted=error.code not in _PRE_REQUEST_FAILURES)
                        return outcome()
                    record_failure(error.code, attempted=error.code not in _PRE_REQUEST_FAILURES)
                    continue
                attempts.append({"source": source, "simulated": False, "status": "success",
                                 "latency_ms": round((time.perf_counter() - active_started) * 1000, 2),
                                 "error_code": None})
                return outcome(result)
    except TimeoutError:
        if not budget.expired():
            # Adapters are responsible for translating their own transport timeouts.
            raise
        record_failure("timeout")
    return outcome()
