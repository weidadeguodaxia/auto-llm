"""Independent classifier evaluation; imports and default CLI never load credentials."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
import json
import math
from pathlib import Path
import sys
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from backend.classification import ClassificationError, ClassificationInput, ClassificationResult, Rubric, TIERS

Source = Literal["jev", "luna"]
Tier = Literal["SIMPLE", "MEDIUM", "COMPLEX", "REASONING"]
DEFAULT_SUITE = Path(__file__).resolve().parent.parent / "evals" / "classification-cases.json"
_PRE_REQUEST_FAILURES = {"not_configured", "invalid_configuration", "busy"}
_ORDER = {tier: index for index, tier in enumerate(TIERS)}


class EvaluationError(ValueError):
    """Static errors only: never expose file contents, prompts or exception messages."""


class EvaluationCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")
    category: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")
    task: str = Field(min_length=1, max_length=20000, repr=False)
    expected_tier: Tier
    label_status: Literal["draft", "reviewed"] = "draft"

    @field_validator("task")
    @classmethod
    def valid_task(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("任务不能为空")
        value.encode("utf-8")
        return value


class EvaluationSuite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    suite_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")
    version: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    rubric: Rubric = Field(default_factory=Rubric)
    cases: list[EvaluationCase] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_cases(self):
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("样本 ID 必须唯一")
        return self


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    input_tokens: int = Field(ge=0, strict=True)
    output_tokens: int = Field(ge=0, strict=True)


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    case_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")
    source: Source
    actual_tier: Tier | None = None
    status: Literal["success", "failed"]
    latency_ms: float = Field(ge=0, allow_inf_nan=False, strict=True)
    error_code: str | None = None
    external_attempt: bool = Field(default=False, strict=True)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    usage: Usage | None = None

    @model_validator(mode="after")
    def coherent(self):
        if self.error_code is not None and self.error_code not in ClassificationError.REASONS:
            raise ValueError("未知错误码")
        if self.status == "success" and (self.actual_tier is None or self.error_code is not None):
            raise ValueError("成功结果必须提供有效等级且没有错误")
        if self.status == "failed" and (self.actual_tier is not None or self.error_code is None):
            raise ValueError("失败结果必须提供安全错误码且没有等级")
        return self


def _read_json(path: Path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate property")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("invalid number")

    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique,
                          parse_constant=invalid_constant)
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return data
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        raise EvaluationError("无法读取有效的评估 JSON 文件") from None


def load_suite(path: Path | str | None = None) -> EvaluationSuite:
    try:
        return EvaluationSuite.model_validate(_read_json(Path(path) if path is not None else DEFAULT_SUITE))
    except (ValidationError, ValueError, TypeError, RecursionError):
        raise EvaluationError("评估样本结构无效") from None


def suite_summary(suite: EvaluationSuite | None = None) -> dict:
    suite = suite or load_suite()
    reviewed = sum(case.label_status == "reviewed" for case in suite.cases)
    return {
        "suite_id": suite.suite_id, "version": suite.version,
        "label_status": "reviewed" if reviewed == len(suite.cases) else "draft",
        "sample_count": len(suite.cases), "reviewed_count": reviewed,
        "categories": dict(sorted(Counter(case.category for case in suite.cases).items())),
        "tiers": {tier: sum(case.expected_tier == tier for case in suite.cases) for tier in TIERS},
        "rubric_version": suite.rubric.version,
        "live_evaluation_performed": False,
    }


def summarize(suite: EvaluationSuite, observations: list[Observation | dict], *, mode: str = "replay") -> dict:
    if mode not in {"offline_mock", "live", "replay"}:
        raise EvaluationError("评估模式无效")
    try:
        rows = [Observation.model_validate(row.model_dump() if isinstance(row, Observation) else row)
                for row in observations]
    except (ValidationError, ValueError, TypeError):
        raise EvaluationError("评估结果结构无效") from None
    cases = {case.id: case for case in suite.cases}
    seen = set()
    for row in rows:
        key = row.source, row.case_id
        if row.case_id not in cases or key in seen:
            raise EvaluationError("评估结果含未知或重复样本")
        if mode == "offline_mock" and (row.external_attempt or row.cost_usd is not None or row.usage is not None):
            raise EvaluationError("离线模拟不能声明外部调用、用量或费用")
        seen.add(key)
    if not rows:
        raise EvaluationError("评估结果不能为空")
    metrics = {}
    for source in ("jev", "luna"):
        selected = [row for row in rows if row.source == source]
        if not selected:
            continue
        if len(selected) != len(cases):
            raise EvaluationError("每个已评估分类器必须覆盖全部样本，不能省略失败结果")
        total = len(selected)
        success = [row for row in selected if row.status == "success"]
        correct = sum(row.actual_tier == cases[row.case_id].expected_tier for row in success)
        severe = sum(_ORDER[cases[row.case_id].expected_tier] - _ORDER[row.actual_tier] >= 2 for row in success)
        latencies = sorted(row.latency_ms for row in selected)
        known_costs = [row.cost_usd for row in selected if row.cost_usd is not None]
        known_usage = [row.usage for row in selected if row.usage is not None]
        confusion = {tier: {target: 0 for target in TIERS} for tier in TIERS}
        for row in success:
            confusion[cases[row.case_id].expected_tier][row.actual_tier] += 1
        metrics[source] = {
            "sample_count": total, "successful": len(success), "correct": correct,
            "accuracy": correct / total,
            "severe_underestimates": severe, "severe_underestimate_rate": severe / total,
            "unavailable": total - len(success), "unavailable_rate": (total - len(success)) / total,
            "latency_ms": {"mean": round(sum(latencies) / total, 3),
                           "p95": round(latencies[math.ceil(total * .95) - 1], 3)},
            "external_attempts": sum(row.external_attempt for row in selected),
            "cost_usd": sum(known_costs) if len(known_costs) == total else None,
            "cost_coverage": len(known_costs) / total,
            "usage": {"input_tokens": sum(item.input_tokens for item in known_usage),
                      "output_tokens": sum(item.output_tokens for item in known_usage)} if len(known_usage) == total else None,
            "usage_coverage": len(known_usage) / total,
            "errors": dict(sorted(Counter(row.error_code for row in selected if row.error_code).items())),
            "confusion_matrix": confusion,
        }
    findings = []
    for row in rows:
        case = cases[row.case_id]
        if row.status == "success" and row.actual_tier == case.expected_tier:
            continue
        failed = row.status == "failed"
        severe = not failed and _ORDER[case.expected_tier] - _ORDER[row.actual_tier] >= 2
        findings.append({
            "case_id": case.id, "source": row.source, "category": case.category,
            "expected_tier": case.expected_tier, "actual_tier": row.actual_tier,
            "error_code": row.error_code,
            "kind": "unavailable" if failed else "severe_underestimate" if severe else "tier_mismatch",
            "next_step": ("核查分类连接与安全错误码，恢复后单独复测该分类器" if failed else
                          "优先人工复核预期等级及职责边界，再调整分类说明并复测" if severe else
                          "人工复核样本标签与等级职责，确认差异后再调整"),
        })
    summary = suite_summary(suite)
    summary["live_evaluation_performed"] = mode == "live" and any(row.external_attempt for row in rows)
    return {
        "suite": summary, "mode": mode,
        "quality_metrics_provisional": any(case.label_status != "reviewed" for case in suite.cases),
        "denominator": "all_suite_cases_including_failed",
        "cost_basis": "provider_measurements_only_unknown_is_null",
        "sources": metrics, "findings": findings,
        "observations": [row.model_dump() for row in rows],
    }


Classifier = Callable[[ClassificationInput], Awaitable[ClassificationResult]]


async def evaluate_suite(suite: EvaluationSuite, classifiers: Mapping[str, Classifier], *,
                         mode: Literal["offline_mock", "live"] = "offline_mock") -> dict:
    if not classifiers or not set(classifiers) <= {"jev", "luna"} or mode not in {"offline_mock", "live"}:
        raise EvaluationError("分类器或运行模式无效")
    observations = []
    # Deliberately independent, sequential calls: no fallback, repair or retries.
    for source, classify in classifiers.items():
        for case in suite.cases:
            started = time.perf_counter()
            error_code = None
            tier = None
            try:
                request = ClassificationInput(task=case.task, rubric=suite.rubric)
                raw = await classify(request)
                result = ClassificationResult.model_validate(raw.model_dump() if isinstance(raw, ClassificationResult) else raw)
                if result.source != source or result.rubric_version != suite.rubric.version:
                    raise ValueError("inconsistent classification")
                tier = result.tier
            except ClassificationError as error:
                error_code = error.code if error.code in ClassificationError.REASONS else "invalid_response"
            except TimeoutError:
                error_code = "timeout"
            except Exception:
                # Cancellation is a BaseException and must propagate immediately.
                error_code = "invalid_response"
            observations.append(Observation(
                case_id=case.id, source=source, actual_tier=tier,
                status="failed" if error_code else "success", error_code=error_code,
                latency_ms=(time.perf_counter() - started) * 1000,
                external_attempt=mode == "live" and error_code not in _PRE_REQUEST_FAILURES,
            ))
    return summarize(suite, observations, mode=mode)


def _live_classifiers(sources: list[str]) -> dict[str, Classifier]:
    # These imports do not occur for default, mock or replay invocations.
    from backend.jev import async_classify, load_settings as load_jev_settings
    from backend.luna import LunaClassifier, load_settings as load_luna_settings

    result = {}
    if "jev" in sources:
        settings = load_jev_settings()

        async def jev(request):
            return await async_classify(settings, request)

        result["jev"] = jev
    if "luna" in sources:
        luna = LunaClassifier(load_luna_settings())
        result["luna"] = luna.classify
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Auto LLM 分类评估；默认只读样本摘要，不调用网络")
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--offline", action="store_true", help="使用固定模拟输出检查评估流程，非真实质量结果")
    modes.add_argument("--replay", type=Path, help="读取含 observations 数组的既有安全结果，重新计算指标")
    modes.add_argument("--live", action="store_true", help="独立调用所选分类器，可能计费")
    parser.add_argument("--allow-paid-requests", action="store_true", help="明确授权本次 CLI 发起分类请求")
    parser.add_argument("--source", choices=("both", "jev", "luna"), default="both")
    args = parser.parse_args(argv)
    if args.live != args.allow_paid_requests:
        parser.error("真实评估必须同时提供 --live 和 --allow-paid-requests；其他模式不接受付费授权开关")
    try:
        suite = load_suite(args.suite)
        sources = ["jev", "luna"] if args.source == "both" else [args.source]
        if args.replay:
            replay = _read_json(args.replay)
            if not isinstance(replay, dict) or "observations" not in replay or not isinstance(replay["observations"], list):
                raise EvaluationError("回放文件需要 observations 数组")
            report = summarize(suite, replay["observations"], mode="replay")
        elif args.live:
            report = asyncio.run(evaluate_suite(suite, _live_classifiers(sources), mode="live"))
        elif args.offline:
            def mock_classifier(source):
                async def classify(request):
                    # A fixed fixture, not a model or heuristic trained on expected labels.
                    return ClassificationResult(tier="COMPLEX", source=source, rubric_version=request.rubric.version)
                return classify
            report = asyncio.run(evaluate_suite(suite, {source: mock_classifier(source) for source in sources}))
        else:
            report = suite_summary(suite)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
        return 0
    except (EvaluationError, ValueError, TypeError, OSError):
        print("评估失败：请检查样本、结果文件或服务端连接配置；未输出敏感错误详情。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
