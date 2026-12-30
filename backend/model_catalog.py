"""Public official model capabilities; never fetch providers or send credentials."""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
from html import unescape
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time

import httpx
from fastapi import HTTPException

from backend.tls import system_ssl_context
from backend.access_runtime import effort_default, public_model_id
from backend.effort_variants import WIRE_EFFORTS

CATALOG_URL = "https://raw.githubusercontent.com/openai/codex/main/codex-rs/models-manager/models.json"
DOCS_ROOT = "https://developers.openai.com/api/docs/models/"
SEED_PATH = Path(__file__).with_name("model-catalog.seed.json")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
CODEX_BASE_INSTRUCTIONS = (
    "You are Codex, an AI coding assistant. Help the user complete their task. "
    "Follow the user's instructions and the tools' specifications. "
    "When you need missing information, preferences, or clarification from the user "
    "and an interactive user-input tool is available, use it with concise options. "
    "When an async user-message tool is available and a blocker or key finding needs "
    "immediate user attention during ongoing work, send a concise update with it."
)
# Codex exposes interactive questions and async progress notices in Default mode
# via these standard OpenAI Responses function tools, so all mapped and automatic
# models can use them safely across gateways. send_user_message_async is kept as
# the legacy alias for older Codex clients (< 0.166.0) and deduplicates on newer ones.
CODEX_EXPERIMENTAL_TOOLS = (
    "request_user_input_async",
    "send_user_message_async",
    "send_message_to_user_async",
)
PERSISTENT_EFFORT = "persistent"
PERSISTENT_WIRE_EFFORT = "disabled"
PERSISTENT_LEVEL_ENTRY = {"effort": PERSISTENT_EFFORT, "description": "Keep working on long-running tasks"}
DEFAULT_FALLBACK_CONTEXT_WINDOW = 128_000
DEFAULT_MAX_CONTEXT_WINDOW = 272_000
MAX_BYTES = 4 * 1024 * 1024
SYNC_SECONDS = 24 * 60 * 60
SYNC_TIMEOUT_SECONDS = 60
logger = logging.getLogger(__name__)


def parse_api_efforts(html: str) -> tuple[list[str], str | None] | None:
    text = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))
    match = (re.search(r"reasoning\.effort supports\s*:?\s+([^.;]{1,300})[.;]", text, re.I)
             or re.search(r"for a fixed reasoning effort\s*,?\s*choose\s+([^.;]{1,300})[.;]", text, re.I))
    if not match:
        return None
    values = re.findall(r"\b(?:none|minimal|low|medium|high|xhigh|max)\b", match[1])
    # Do not interpret a changed/unrecognized sentence as a complete capability list.
    rest = re.sub(r"\b(?:none|minimal|low|medium|high|xhigh|max|and|or|default)\b|[\s,()]", "", match[1])
    if rest or not values or len(set(values)) != len(values):
        return None
    default = re.search(r"\b(none|minimal|low|medium|high|xhigh|max)\s*\(default\)", match[1])
    return values, default[1] if default else None


def parse_official(document: dict, *, allow_codex_modes: bool = True) -> dict:
    rows = document.get("models")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 300:
        raise ValueError("invalid model catalog")
    result = {}
    for row in rows:
        slug = row.get("slug") if isinstance(row, dict) else None
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,119}", slug) or slug in result:
            raise ValueError("invalid or duplicate model")
        levels = row.get("supported_reasoning_levels")
        if not isinstance(levels, list):
            raise ValueError("missing reasoning metadata")
        presets = []
        seen = set()
        for level in levels:
            effort = level.get("effort") if isinstance(level, dict) else None
            if not isinstance(effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort):
                raise ValueError("unknown reasoning level")
            if not allow_codex_modes and effort not in EFFORTS:
                raise ValueError("unknown reasoning level")
            if effort in seen:
                raise ValueError("duplicate reasoning level")
            seen.add(effort)
            # Codex-only orchestration/execution modes (e.g. ultra, persistent) are not wire reasoning.effort values.
            if effort in EFFORTS:
                presets.append({"effort": effort, "description": effort})
        default = row.get("default_reasoning_level")
        if default is not None and default not in seen:
            raise ValueError("invalid default effort")
        result[slug] = {"codex_levels": presets, "codex_default": default if default in EFFORTS else None}
        if PERSISTENT_EFFORT in seen:
            result[slug]["supports_persistent_reasoning"] = True
        context = row.get("context_window")
        if type(context) is int and 1 <= context <= 10_000_000:
            result[slug]["context_window"] = context
    return result


def validate_document(document: dict) -> dict:
    if (not isinstance(document, dict) or document.get("source") != CATALOG_URL
            or type(document.get("synced_at")) not in (float, int)
            or not math.isfinite(document["synced_at"]) or document["synced_at"] < 0):
        raise ValueError("invalid catalog source or timestamp")
    models = document.get("models")
    if not isinstance(models, dict) or not 1 <= len(models) <= 300:
        raise ValueError("invalid cached catalog")
    if any(not isinstance(row, dict) for row in models.values()):
        raise ValueError("invalid cached model")
    # Reuse the same strict structural validation for downloaded and cached metadata.
    parse_official({"models": [dict(slug=slug, supported_reasoning_levels=row["codex_levels"],
                                    default_reasoning_level=row.get("codex_default")) for slug, row in models.items()]},
                   allow_codex_modes=False)
    for slug, row in models.items():
        context = row.get("context_window")
        if context is not None and (type(context) is not int or not 1 <= context <= 10_000_000):
            raise ValueError("invalid context window")
        values = row.get("api_efforts")
        if values is not None and (not isinstance(values, list) or not values or
                                   any(value not in EFFORTS for value in values) or len(set(values)) != len(values)):
            raise ValueError("invalid API effort metadata")
        if row.get("api_default") is not None and row["api_default"] not in (values or []):
            raise ValueError("invalid API default")
        if row.get("api_source") not in (None, DOCS_ROOT + slug):
            raise ValueError("invalid API source")
        if "supports_persistent_reasoning" in row and type(row["supports_persistent_reasoning"]) is not bool:
            raise ValueError("invalid persistent reasoning metadata")
    return document


class UnsupportedEffort(HTTPException):
    def __init__(self, supported: list[str]):
        super().__init__(400, {"error": {
            "type": "invalid_request_error", "code": "unsupported_value", "param": "reasoning.effort",
            "message": "此模型或自动优选候选范围不支持请求的思考等级。支持：" + ", ".join(supported),
            "supported_values": supported,
        }})


class CatalogSyncBusy(Exception):
    """One automatic or administrator refresh is already in progress."""


class ModelCatalog:
    def __init__(self, cache_path: Path | str):
        self.path = Path(cache_path)
        self._sync_lock = asyncio.Lock()
        self.document = validate_document(json.loads(SEED_PATH.read_text()))
        if self.path.exists():
            try:
                cached = validate_document(json.loads(self.path.read_text()))
                if cached["synced_at"] >= self.document["synced_at"]:
                    self.document = cached
            except (ValueError, KeyError, TypeError, OSError):
                logger.warning("model_catalog_cache_invalid_using_seed")

    def lookup(self, upstream: str) -> dict | None:
        models = self.document["models"]
        # Only exact IDs and explicit dated snapshots inherit official capabilities.
        return models.get(upstream) or models.get(re.sub(r"-\d{4}-\d{2}-\d{2}$", "", upstream))

    def context_windows(self) -> dict[str, int]:
        return {
            slug: row["context_window"]
            for slug, row in self.document["models"].items()
            if type(row.get("context_window")) is int
        }

    def default_context_window(self, upstreams: list[str]) -> int:
        contexts = []
        for name in upstreams:
            row = self.lookup(name) if name else None
            official = row.get("context_window") if row else None
            if type(official) is int:
                contexts.append(min(official, DEFAULT_MAX_CONTEXT_WINDOW))
            else:
                contexts.append(DEFAULT_FALLBACK_CONTEXT_WINDOW)
        return min(contexts, default=DEFAULT_FALLBACK_CONTEXT_WINDOW)

    def model_context_settings(self, model, upstreams: list[str]) -> tuple[int, int | None]:
        explicit_context = getattr(model, "context_window", None)
        context_window = (
            explicit_context
            if type(explicit_context) is int
            else self.default_context_window(upstreams)
        )
        explicit_compact = getattr(model, "auto_compact_token_limit", None)
        compact_limit = (
            min(explicit_compact, context_window)
            if type(explicit_compact) is int
            else None
        )
        return context_window, compact_limit

    def common_api_efforts(self, upstreams: list[str]) -> list[str] | None:
        rows = [self.lookup(name) for name in upstreams]
        if not rows or any(not row or not row.get("api_efforts") for row in rows):
            return None
        return [effort for effort in EFFORTS if all(effort in row["api_efforts"] for row in rows)]

    def supports_persistent_reasoning(self, upstreams: list[str]) -> bool:
        rows = [self.lookup(name) for name in upstreams]
        return bool(rows) and all(row is not None and row.get("supports_persistent_reasoning") is True for row in rows)

    def validate_effort(self, body: dict, upstreams: list[str]) -> None:
        reasoning = body.get("reasoning")
        if not isinstance(reasoning, dict):
            return
        experimental = reasoning.get("experimental")
        has_persistent = isinstance(experimental, dict) and experimental.get("persistent") is not None
        effort = reasoning.get("effort")
        if has_persistent and effort is not None:
            raise HTTPException(400, {"error": {
                "type": "invalid_request_error", "code": "invalid_value", "param": "reasoning",
                "message": "固定思考等级 reasoning.effort 与持续推理 reasoning.experimental.persistent 不能同时设置",
            }})
        if effort is None:
            return
        if effort == PERSISTENT_WIRE_EFFORT and self.supports_persistent_reasoning(upstreams):
            return
        supported = self.common_api_efforts(upstreams)
        if supported is not None and effort not in supported:
            raise UnsupportedEffort(supported)

    def reasoning_metadata(self, upstreams: list[str]) -> dict:
        rows = [self.lookup(name) for name in upstreams]
        if not rows or any(row is None for row in rows):
            return {"supported_reasoning_levels": [], "default_reasoning_level": None}
        levels = [level for level in rows[0]["codex_levels"] if all(
            level["effort"] in {item["effort"] for item in row["codex_levels"]}
            and (not row.get("api_efforts") or level["effort"] in row["api_efforts"]) for row in rows)]
        efforts = [level["effort"] for level in levels]
        default = rows[0].get("codex_default")
        if default not in efforts:
            default = "medium" if "medium" in efforts else next(iter(efforts), None)
        return {"supported_reasoning_levels": deepcopy(levels), "default_reasoning_level": default}

    def enrich(self, catalog: dict, targets: dict, groups: dict | None = None, *,
               automatic_upstreams=None, automatic_models=None) -> dict:
        """Both OpenAI's data wrapper and Codex's models wrapper, with identical grants."""
        models = []
        by_mapping = {public_model_id(target.model): target for target in targets.values()}
        by_id = {target.model.id: target.model for target in targets.values()}
        for entry in catalog["data"]:
            group = (groups or {}).get(entry["id"])
            if group:
                upstreams = [target.upstream_model for target in group.values()]
                efforts = [effort for effort in WIRE_EFFORTS if effort in group]
                metadata = {"supported_reasoning_levels": [{"effort": e, "description": e} for e in efforts],
                            "default_reasoning_level": effort_default(group)}
                member_upstreams: dict[str, list[str]] = {}
                for member in group.values():
                    if member.mapping_id and member.mapping_id in by_id:
                        member_upstreams.setdefault(member.mapping_id, []).append(member.upstream_model)
                settings = [self.model_context_settings(by_id[mid], names)
                            for mid, names in member_upstreams.items()]
                context_window = min((cw for cw, _ in settings), default=self.default_context_window(upstreams))
                compacts = [limit for _, limit in settings if limit is not None]
                compact_limit = min(min(compacts), context_window) if compacts else None
            else:
                target = by_mapping.get(entry["id"])
                upstreams = ([target.model.upstream] if target else automatic_upstreams
                             if automatic_upstreams is not None else [t.model.upstream for t in by_mapping.values()])
                efforts = self.common_api_efforts(upstreams)
                metadata = self.reasoning_metadata(upstreams)
                if target:
                    context_window, compact_limit = self.model_context_settings(target.model, upstreams)
                else:
                    candidates = (
                        list(automatic_models)
                        if automatic_models is not None
                        else ([t.model for t in by_mapping.values()] if automatic_upstreams is None else [])
                    )
                    if candidates:
                        settings = []
                        for candidate in candidates:
                            if getattr(candidate, "upstream_efforts", None):
                                cand_upstreams = [
                                    candidate.upstream if level == "none" and getattr(candidate, "upstream_bare_none", None)
                                    else f"{candidate.upstream}-{level}"
                                    for level in candidate.upstream_efforts
                                ]
                            else:
                                cand_upstreams = [candidate.upstream] if candidate.upstream else []
                            settings.append(self.model_context_settings(candidate, cand_upstreams))
                        context_window = min((cw for cw, _ in settings), default=DEFAULT_FALLBACK_CONTEXT_WINDOW)
                        compacts = [limit for _, limit in settings if limit is not None]
                        compact_limit = min(min(compacts), context_window) if compacts else None
                    else:
                        context_window = self.default_context_window(upstreams)
                        compact_limit = None
            persistent = not group and self.supports_persistent_reasoning(upstreams)
            if persistent:
                metadata = {
                    **metadata,
                    "supported_reasoning_levels": [*metadata["supported_reasoning_levels"], dict(PERSISTENT_LEVEL_ENTRY)],
                }
            entry.update(metadata)
            entry["api_supported_reasoning_efforts"] = efforts
            if persistent:
                entry["supports_persistent_reasoning"] = True
            model_entry = {
                "slug": entry["id"], "display_name": entry["display_name"],
                "description": "Auto LLM", **metadata,
                "shell_type": "shell_command", "visibility": "list", "supported_in_api": True,
                "priority": len(models), "availability_nux": None, "upgrade": None,
                # Keep client instructions stable; remote synchronization imports capabilities only.
                "base_instructions": CODEX_BASE_INSTRUCTIONS,
                "support_verbosity": False, "default_verbosity": None, "apply_patch_tool_type": "freeform",
                "truncation_policy": {"mode": "tokens", "limit": 10000},
                "context_window": context_window,
                "experimental_supported_tools": list(CODEX_EXPERIMENTAL_TOOLS),
                "input_modalities": ["text", "image"], "default_reasoning_summary": "none",
            }
            if compact_limit is not None:
                model_entry["auto_compact_token_limit"] = compact_limit
            models.append(model_entry)
        catalog["models"] = models
        catalog["model_metadata"] = {"source": CATALOG_URL, "synced_at": self.document["synced_at"],
                                     "refresh_interval_seconds": SYNC_SECONDS}
        return catalog

    @property
    def syncing(self) -> bool:
        return self._sync_lock.locked()

    async def sync(self, *, transport=None) -> dict:
        if self.syncing:
            raise CatalogSyncBusy()
        async with self._sync_lock:
            async with asyncio.timeout(SYNC_TIMEOUT_SECONDS):
                return await self._sync(transport=transport)

    async def _sync(self, *, transport=None) -> dict:
        previous = self.document
        async with httpx.AsyncClient(verify=system_ssl_context(), trust_env=False, follow_redirects=False,
                                     timeout=20, transport=transport) as client:
            async def fetch(url):
                data = bytearray()
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_BYTES:
                            raise ValueError("model metadata too large")
                return data.decode("utf-8")

            models = parse_official(json.loads(await fetch(CATALOG_URL)))
            slots = asyncio.Semaphore(4)

            async def api_metadata(slug, row):
                old = previous["models"].get(slug, {})
                for field in ("api_efforts", "api_default", "api_source", "api_verified_at"):
                    if field in old:
                        row[field] = deepcopy(old[field])
                async with slots:
                    try:
                        parsed = parse_api_efforts(await fetch(DOCS_ROOT + slug))
                        if parsed:
                            row.update(api_efforts=parsed[0], api_default=parsed[1], api_source=DOCS_ROOT + slug,
                                       api_verified_at=time.time())
                    except (httpx.HTTPError, ValueError, UnicodeError):
                        # No arbitrary HTTP/exception text is persisted or logged.
                        pass

            await asyncio.gather(*(api_metadata(slug, row) for slug, row in models.items()))
        document = validate_document({"source": CATALOG_URL, "synced_at": time.time(), "models": models})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as file:
                temporary = file.name
                json.dump(document, file, ensure_ascii=False, indent=2, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            temporary = None
            self.document = document
        finally:
            if temporary is not None:
                os.unlink(temporary)
        return deepcopy(document)

    async def run(self):
        while True:
            await asyncio.sleep(max(60, SYNC_SECONDS - (time.time() - self.document["synced_at"])))
            try:
                await self.sync()
            except CatalogSyncBusy:
                # A manual refresh owns the same lock; never queue duplicate downloads.
                continue
            except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError, TimeoutError) as exc:
                logger.warning("model_catalog_sync_failed_using_last_valid_snapshot error_type=%s", type(exc).__name__)
                await asyncio.sleep(3600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync public official model metadata; no model requests or credentials.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(ModelCatalog(args.output).sync())
    print(json.dumps({"model_count": len(result["models"]), "synced_at": result["synced_at"],
                      "api_verified_count": sum(bool(row.get("api_efforts")) for row in result["models"].values())}))
