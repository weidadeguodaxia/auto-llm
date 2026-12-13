"""Bounded, process-local routing metadata. Never pass request bodies to this module.

Configured names are metadata, not secrets: callers must resolve policy/model
identifiers against a trusted configuration snapshot before supplying them.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import os
import re
from statistics import mean
from threading import RLock
import time
from typing import Callable
import uuid


KINDS = ("preview", "business", "connection_test")
OUTCOMES = ("completed", "failed", "cancelled", "incomplete", "queued", "in_progress")
SOURCES = ("continuation", "direct", "jev", "fallback", "final_default", "long_context")
TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
ERROR_CODES = frozenset({
    "not_configured", "invalid_configuration", "timeout", "network", "tls_certificate",
    "authentication", "payment", "rate_limit", "unavailable", "invalid_response",
    "request_rejected", "busy", "continuation_storage", "invalid_request", "invalid_credentials",
    "permission", "redirect", "upstream_error", "stream_incomplete",
    "event_too_large", "missing_context", "cancelled", "client_disconnected",
    "unsupported_request", "internal_error", "unknown_error", "configuration_error",
    "invalid_policy", "no_candidates", "unauthorized_model",
    "not_found", "conflict", "unsupported", "downstream_timeout",
})


@dataclass(frozen=True)
class ObservationSettings:
    retention_seconds: int = 24 * 60 * 60
    max_records: int = 1000

    def __post_init__(self):
        if (type(self.retention_seconds) is not int or self.retention_seconds < 1
                or type(self.max_records) is not int or self.max_records < 1):
            raise ValueError("观测保留时间和记录数必须是正整数")


def load_settings() -> ObservationSettings:
    try:
        return ObservationSettings(
            retention_seconds=int(os.environ.get("AUTO_LLM_OBSERVABILITY_RETENTION_SECONDS", "86400")),
            max_records=int(os.environ.get("AUTO_LLM_OBSERVABILITY_MAX_RECORDS", "1000")),
        )
    except (ValueError, TypeError, OverflowError):
        raise RuntimeError("观测保留时间和记录数必须是正整数") from None


def _identifier(value: object, maximum: int) -> str | None:
    # Values originate in validated configuration, never arbitrary client text.
    if (not isinstance(value, str) or not value or len(value) > maximum
            or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return None
    try:
        value.encode("utf-8")
    except UnicodeError:
        return None
    return value


def _enum(value: object, choices: tuple[str, ...]) -> str | None:
    return value if isinstance(value, str) and value in choices else None


def _number(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return round(float(value), 3) if math.isfinite(value) and value >= 0 else None
    except (OverflowError, ValueError):
        return None


def _error(value: object) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in ERROR_CODES else "unknown_error"


def _attempts(value: object) -> list[dict]:
    result = []
    if not isinstance(value, list):
        return result
    # The current chain makes at most one Jev and one Luna attempt. Do not let
    # accidental arbitrary lists turn metadata into an unbounded payload sink.
    seen = set()
    for entry in value[:2]:
        if not isinstance(entry, dict):
            continue
        source = _enum(entry.get("source"), ("jev", "luna"))
        status = _enum(entry.get("status"), ("success", "failed"))
        if source is None or status is None or source in seen or type(entry.get("simulated")) is not bool:
            continue
        seen.add(source)
        result.append({
            "source": source, "status": status,
            "simulated": entry.get("simulated") is True,
            "latency_ms": _number(entry.get("latency_ms")),
            "error_code": _error(entry.get("error_code")),
        })
        if len(result) == 2:
            break
    return result


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _latency(values: list[float]) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    values = sorted(values)
    return round(mean(values), 3), values[math.ceil(len(values) * 0.95) - 1]


def _statistics(records: list[dict]) -> dict:
    stats = {
        "total": len(records), "outcomes": dict.fromkeys(OUTCOMES, 0),
        "sources": dict.fromkeys((*SOURCES, "unknown"), 0),
        "by_kind": dict.fromkeys(KINDS, 0), "classifiers": {},
    }
    values = [record["latency_ms"] for record in records if record["latency_ms"] is not None]
    stats["avg_latency_ms"], stats["p95_latency_ms"] = _latency(values)
    classifier_values = {}
    for source in ("jev", "luna"):
        stats["classifiers"][source] = {}
        for mode in ("real", "simulated"):
            stats["classifiers"][source][mode] = {
                "attempts": 0, "success": 0, "failed": 0, "error_codes": {},
                "avg_latency_ms": None, "p95_latency_ms": None,
            }
            classifier_values[source, mode] = []
    for record in records:
        stats["outcomes"][record["outcome"]] += 1
        stats["sources"][record["source"] or "unknown"] += 1
        stats["by_kind"][record["kind"]] += 1
        for attempt in record["classification_attempts"]:
            source, mode = attempt["source"], "simulated" if attempt["simulated"] else "real"
            group = stats["classifiers"][source][mode]
            group["attempts"] += 1
            group[attempt["status"]] += 1
            if attempt["error_code"] is not None:
                code = attempt["error_code"]
                group["error_codes"][code] = group["error_codes"].get(code, 0) + 1
            if attempt["latency_ms"] is not None:
                classifier_values[source, mode].append(attempt["latency_ms"])
    for (source, mode), values in classifier_values.items():
        group = stats["classifiers"][source][mode]
        group["avg_latency_ms"], group["p95_latency_ms"] = _latency(values)
    return stats


class ObservationStore:
    """Single-process metadata window; restart drops records and statistics.

    ``record`` is deliberately best effort and never raises. Callers must also
    keep it out of critical response/cancellation cleanup paths if overridden.
    """

    def __init__(self, settings: ObservationSettings | None = None, *, clock: Callable[[], float] = time.time):
        self.settings = settings or ObservationSettings()
        self._clock = clock
        self._lock = RLock()
        self._records: deque[tuple[float, dict]] = deque()
        self._started = self._last_time = self._time()

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())

    def _time(self) -> float:
        value = self._clock()
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("观测时钟不可用")
        # Validate the displayable range without echoing the failing timestamp.
        _iso(value)
        return max(float(value), getattr(self, "_last_time", 0))

    def _prune(self, now: float):
        self._last_time = now
        cutoff = now - self.settings.retention_seconds
        while self._records and (self._records[0][0] <= cutoff or len(self._records) > self.settings.max_records):
            self._records.popleft()

    def record(self, value: dict) -> str | None:
        try:
            if not isinstance(value, dict):
                return None
            kind = _enum(value.get("kind"), KINDS)
            outcome = _enum(value.get("outcome"), OUTCOMES)
            mode = _enum(value.get("mode"), ("demo", "managed"))
            if kind is None or outcome is None or mode is None:
                return None
            request_id = value.get("request_id")
            if not isinstance(request_id, str) or not re.fullmatch(
                    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", request_id):
                request_id = self.new_id()
            else:
                request_id = request_id.lower()
            revision, status = value.get("config_revision"), value.get("http_status")
            record = {
                "request_id": request_id, "kind": kind, "mode": mode, "outcome": outcome,
                "stream": value.get("stream") is True,
                "classification_simulated": value.get("classification_simulated") is True,
                "external_classifier_called": value.get("external_classifier_called") is True,
                "source": _enum(value.get("source"), SOURCES),
                "decision_tier": _enum(value.get("decision_tier"), TIERS),
                "config_revision": revision if type(revision) is int and revision >= 0 else None,
                "http_status": status if type(status) is int and 100 <= status <= 599 else None,
                "latency_ms": _number(value.get("latency_ms")),
                "error_code": _error(value.get("error_code")),
                "failure_code": _error(value.get("failure_code")),
                "classification_attempts": _attempts(value.get("classification_attempts")),
            }
            for name, maximum in (("policy", 60), ("rubric_version", 80), ("requested_model", 180),
                                  ("selected_model", 40), ("upstream_model", 120),
                                  ("virtual_key_id", 60), ("provider_id", 60), ("mapping_id", 40)):
                record[name] = _identifier(value.get(name), maximum)
            access_revision = value.get("access_revision")
            record["access_revision"] = access_revision if type(access_revision) is int and access_revision >= 0 else None
            with self._lock:
                now = self._time()
                record["created_at"] = _iso(now)
                # Finalization can race with cancellation; the same server ID
                # represents one observation, not two statistical samples.
                self._records = deque((at, item) for at, item in self._records if item["request_id"] != request_id)
                self._records.append((now, record))
                self._prune(now)
            return request_id
        except Exception:
            # Observability must not hide a business result or leak exception text.
            return None

    def snapshot(self, limit: int = 50, before: str | None = None) -> dict:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("每页记录数必须在 1 到 200 之间")
        with self._lock:
            now = self._time()
            self._prune(now)
            all_records = [record for _, record in self._records]
            records = list(reversed(all_records))
            cursor_expired = False
            if before is not None:
                position = next((index for index, record in enumerate(records) if record["request_id"] == before), None)
                cursor_expired = position is None
                records = records[position + 1:] if position is not None else []
            page = records[:limit]
            result = {
                "records": page,
                "next_before": page[-1]["request_id"] if len(records) > limit else None,
                "cursor_expired": cursor_expired,
                "stats": _statistics(all_records),
                "retention_seconds": self.settings.retention_seconds,
                "max_records": self.settings.max_records,
                "retained_count": len(all_records), "storage": "memory",
                "started_at": _iso(self._started),
                "window_start": all_records[0]["created_at"] if all_records else None,
            }
            return deepcopy(result)
