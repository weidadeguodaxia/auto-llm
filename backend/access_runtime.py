"""Resolve type-wide mappings against one virtual-key/connection snapshot."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from backend.gemini_efforts import gemini_effort_base

AUTOMATIC_MODEL = "自动优选"


@dataclass(frozen=True)
class ModelTarget:
    model: Any
    provider: dict


@dataclass(frozen=True)
class DirectTarget:
    provider: dict
    upstream_model: str
    mapping_id: str | None = None


def model_id(model, provider: dict) -> str:
    """Internal connection identity, also accepted as an undisclosed legacy alias."""
    return f"{provider['id']}--{model.id}"


def public_model_id(model) -> str:
    return model.name or model.id


def provider_allows(model, provider: dict) -> bool:
    return (model.provider_type == provider["type"] and bool(model.upstream)
            and (not provider["model_whitelist"] or model.upstream in provider["model_whitelist"]))


def permitted_targets(config, snapshot: dict, key: dict) -> dict[str, ModelTarget]:
    providers = {item["id"]: item for item in snapshot["providers"]}
    if key["auto_enabled"]:
        policy = next((item for item in config.policies if item.id == key["policy_id"]), None)
        ids = set(policy.allowed_models) if policy else set()
    else:
        ids = set(key["model_ids"])
    result = {}
    # Stable choice for automatic routing: first eligible provider in this Key's
    # saved order. No retries or failover after a business request is sent.
    for identity in key["provider_ids"]:
        provider = providers.get(identity)
        if provider is None or not provider["enabled"] or not provider.get("api_key"):
            continue
        for model in config.models:
            visible = (model.provider_type == provider["type"] and bool(model.upstream)
                       and (not key["auto_enabled"] or provider_allows(model, provider)))
            if model.id != "auto" and model.id in ids and model.enabled and visible:
                result[model_id(model, provider)] = ModelTarget(model, provider)
    return result


def permitted_models(config, snapshot: dict, key: dict) -> dict:
    return {target.model.id: target.model for target in permitted_targets(config, snapshot, key).values()}


def effort_families(config) -> dict:
    """A real public mapping (or historical ID) always wins over a derived name."""
    occupied = {value for model in config.models for value in (model.id, public_model_id(model))}
    families = {}
    for model in config.models:
        name = public_model_id(model)
        base = gemini_effort_base(name)
        if base and base not in occupied and model.upstream == name:
            families.setdefault(base, {})[name[len(base) + 1:]] = model
    return families


def effort_groups(families, targets) -> dict:
    """Project configured variants onto this key's visible and usable connections."""
    by_id = {model.id: (base, effort) for base, levels in families.items() for effort, model in levels.items()}
    groups = {}
    for target in targets.values():
        if target.model.id in by_id and provider_allows(target.model, target.provider):
            base, effort = by_id[target.model.id]
            groups.setdefault(base, {}).setdefault(effort, target)
    return groups


def effort_default(group) -> str:
    return next(effort for effort in ("medium", "low", "high", "xhigh") if effort in group)


def resolve_direct_target(config, snapshot: dict, key: dict, requested_model: str) -> DirectTarget | None:
    """Resolve a listed mapping ID or pass an upstream model name through.

    Virtual-key model_ids controls catalog visibility only. Provider selection,
    status, credentials, and an optional provider whitelist govern requests.
    """
    providers = {item["id"]: item for item in snapshot["providers"]}
    selected = [providers[identity] for identity in key["provider_ids"]
                if identity in providers and providers[identity]["enabled"] and providers[identity].get("api_key")]
    models = {item.id: item for item in config.models if item.id != "auto"}

    # A public mapping identifies a model, never a connection. Pick the first
    # eligible connection in the Key's saved order, including unlisted mappings.
    matches = [model for model in models.values() if requested_model in {model.id, public_model_id(model)}]
    if matches:
        if len(matches) != 1:
            return None
        model = matches[0]
        if model.enabled:
            for provider in selected:
                if provider_allows(model, provider):
                    return DirectTarget(provider, model.upstream, model.id)
        # A known disabled/unauthorized mapping must not fall through as raw input.
        return None

    # Accept historic provider--mapping inputs without publishing those aliases.
    # They remain bound to their original connection and never fall through.
    for provider in providers.values():
        for model in models.values():
            if model.provider_type == provider["type"] and model_id(model, provider) == requested_model:
                if provider in selected and model.enabled and provider_allows(model, provider):
                    return DirectTarget(provider, model.upstream, model.id)
                return None

    # Direct OpenAI-compatible clients may send any upstream model name. A
    # configured whitelist is the enforcement boundary; an empty list is open.
    for provider in selected:
        if not provider["model_whitelist"] or requested_model in provider["model_whitelist"]:
            return DirectTarget(provider, requested_model)
    return None


def validate_references(config, snapshot: dict) -> None:
    """Validate structural grants; stopped connections fail closed at request time."""
    providers = {item["id"]: item for item in snapshot["providers"]}
    models = {item.id: item for item in config.models if item.id != "auto"}
    policies = {item.id: item for item in config.policies}
    public_ids: set[str] = set()
    for provider in providers.values():
        for model in models.values():
            if model.provider_type != provider["type"]:
                continue
            identity = model_id(model, provider)
            if identity in public_ids or identity in models:
                raise HTTPException(422, "服务商与映射组合产生重复的客户端模型 ID，请调整映射 ID")
            public_ids.add(identity)
    names = {public_model_id(model) for model in models.values()}
    if names & public_ids:
        raise HTTPException(422, "客户端模型名与历史服务商映射 ID 冲突，请调整模型名")
    for key in snapshot["virtual_keys"]:
        if not key["enabled"]:
            continue
        if not set(key["provider_ids"]) <= providers.keys():
            raise HTTPException(422, "虚拟 Key 引用的服务商不存在")
        if key["auto_enabled"]:
            policy = policies.get(key["policy_id"])
            if policy is None:
                raise HTTPException(422, "虚拟 Key 引用的路由策略不存在")
            ids = policy.allowed_models
        else:
            ids = key["model_ids"]
        for identity in ids:
            model = models.get(identity)
            if (model is None or not model.enabled or not model.upstream
                    or not any(model.provider_type == providers[provider_id]["type"]
                               and (not key["auto_enabled"] or provider_allows(model, providers[provider_id]))
                               for provider_id in key["provider_ids"])):
                raise HTTPException(422, "目录模型须有已选的同类型服务商；自动策略候选还须符合服务商白名单")


def catalog(config, key, targets, groups, families) -> dict:
    grouped = {model.id: base for base, levels in families.items() for model in levels.values()}
    available = {target.model.id for target in targets.values()}
    entries = []
    if key["auto_enabled"]:
        policy = next((item for item in config.policies if item.id == key["policy_id"]), None)
        # Never silently drop a policy candidate without an eligible connection.
        if policy is not None and set(policy.allowed_models) <= available:
            entries.append({"id": AUTOMATIC_MODEL, "object": "model", "owned_by": "auto-llm",
                            "display_name": AUTOMATIC_MODEL})
    seen = set()
    for target in targets.values():
        model = target.model
        base = grouped.get(model.id)
        if base and base not in groups:
            continue
        name = base or public_model_id(model)
        if name in seen:
            continue
        seen.add(name)
        entries.append({"id": name, "object": "model", "owned_by": "auto-llm",
                        "display_name": name})
    return {"object": "list", "data": entries}
