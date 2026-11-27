"""Shared, versioned task-classification protocol, independent of model permissions."""
from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Tier = Literal["SIMPLE", "MEDIUM", "COMPLEX", "REASONING"]
ClassifierSource = Literal["jev", "luna"]

TIERS: dict[str, str] = {
    "SIMPLE": "精确小任务、简单独立修改",
    "MEDIUM": "短小明确、可验收的执行任务、视觉与文案",
    "COMPLEX": "完整开发流程与常规排障",
    "REASONING": "架构、安全、高不确定性与疑难分析",
}


class Rubric(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str = Field(default="v1", min_length=1, max_length=80)
    tiers: dict[Tier, str] = Field(default_factory=lambda: dict(TIERS))

    @field_validator("version")
    @classmethod
    def valid_version(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("职责版本不能为空")
        return value.strip()

    @field_validator("tiers")
    @classmethod
    def complete_tiers(cls, value: dict[Tier, str]) -> dict[Tier, str]:
        if set(value) != set(TIERS):
            raise ValueError("职责描述必须包含全部四种等级")
        if any(not description.strip() or len(description) > 2000 for description in value.values()):
            raise ValueError("等级职责不能为空，且不能超过 2000 字符")
        return {tier: description.strip() for tier, description in value.items()}


class ClassificationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    # Managed inputs have already passed the token budget; preview/evaluation
    # keep their own public character limits.
    task: str = Field(min_length=1, repr=False)
    rubric: Rubric = Field(default_factory=Rubric)

    @field_validator("task")
    @classmethod
    def nonblank_task(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("分类任务不能为空")
        return value


class ClassificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tier: Tier
    source: ClassifierSource
    rubric_version: str = Field(min_length=1, max_length=80)
    confidence: float | None = None
    probabilities: dict[Tier, float] | None = None

    @field_validator("confidence", mode="before")
    @classmethod
    def valid_confidence(cls, value: object) -> object:
        if value is not None and not _probability(value):
            raise ValueError("置信度必须是 0 到 1 的有限数值")
        return value

    @field_validator("probabilities", mode="before")
    @classmethod
    def valid_probabilities(cls, value: object) -> object:
        if value is not None and (
            not isinstance(value, dict) or set(value) != set(TIERS)
            or not all(_probability(number) for number in value.values())
        ):
            raise ValueError("概率分布必须覆盖四等级且使用 0 到 1 的有限数值")
        return value

    @model_validator(mode="after")
    def consistent_distribution(self) -> ClassificationResult:
        if not self.rubric_version.strip():
            raise ValueError("职责版本不能为空")
        if self.probabilities is not None:
            distribution = self.probabilities
            if (not math.isclose(sum(distribution.values()), 1, rel_tol=0, abs_tol=0.02)
                    or distribution[self.tier] < max(distribution.values())):
                raise ValueError("等级与概率分布不一致")
        return self


def _probability(value: object) -> bool:
    return type(value) in {int, float} and 0 <= value <= 1 and math.isfinite(value)


class ClassificationError(Exception):
    """Safe metadata only; never preserve upstream bodies, tasks, or credentials."""

    REASONS = {
        "not_configured": "配置不完整",
        "invalid_configuration": "服务端配置无效",
        "timeout": "请求超时",
        "network": "网络连接失败",
        "tls_certificate": "TLS 证书校验失败，请检查操作系统信任链",
        "authentication": "鉴权失败",
        "payment": "余额不足或付款受限",
        "rate_limit": "请求限流",
        "unavailable": "服务不可用",
        "invalid_response": "返回无效的任务等级决策",
        "request_rejected": "拒绝了决策请求",
        "busy": "并发请求繁忙",
    }

    def __init__(self, code: str, source: ClassifierSource):
        self.code = code if code in self.REASONS else "invalid_response"
        self.source = source
        label = "Jev" if source == "jev" else "Luna"
        super().__init__(f"{label} {self.REASONS[self.code]}")
