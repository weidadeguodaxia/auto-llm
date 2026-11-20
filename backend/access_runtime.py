"""Resolve type-wide mappings against one virtual-key/connection snapshot."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from backend.effort_variants import split_effort_variant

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
    bare_none: bool = False


def model_id(model, provider: dict) -> str:
    """Internal connection identity, also accepted as an undisclosed legacy alias."""
    return f"{provider['id']}--{model.id}"


def public_model_id(model) -> str:
    return model.name or model.id


def mapping_upstream(model, effort=None) -> str | None:
    if model.upstream_efforts:
        if effort == "none" and model.upstream_bare_none:
            return model.upstream
        return f"{model.upstream}-{effort}" if effort in model.upstream_efforts else None
    return model.upstream


def mapping_target(model, provider: dict, effort=None) -> DirectTarget | None:
    upstream = mapping_upstream(model, effort)
    if (model.provider_type == provider["type"] and upstream
            and (not provider["model_whitelist"] or upstream in provider["model_whitelist"])):
        return DirectTarget(provider, upstream, model.id, effort == "none" and model.upstream_bare_none is True)
    return None


def provider_allows(model, provider: dict) -> bool:
    return any(mapping_target(model, provider, effort) for effort in model.upstream_efforts or (None,))


def bound_to(key, model, provider):
    ids = key.get("model_bindings", {}).get(model.id)
    return ids is None or provider["id"] in ids


def permitted_targets(config, snapshot: dict, key: dict, *, directory=False) -> dict[str, ModelTarget]:
    providers = {item["id"]: item for item in snapshot["providers"]}
    if key["auto_enabled"]:
        policy = next((item for item in config.policies if item.id == key["policy_id"]), None)
        ids = set(policy.allowed_models) if policy else set()
    else:
        ids = set(key["model_ids"])
    bindings = key.get("model_bindings", {})
    if directory or not key["auto_enabled"]:
        ids.update(bindings)
    result = {}
    # Stable choice for automatic routing: first eligible provider in this Key's
    # saved order. No retries or failover after a business request is sent.
    for identity in key["provider_ids"]:
        provider = providers.get(identity)
        if provider is None or not provider["enabled"] or not provider.get("api_key"):
            continue
        for model in config.models:
            visible = (model.provider_type == provider["type"] and bool(model.upstream)
                       and bound_to(key, model, provider)
                       and ((not key["auto_enabled"] and model.id not in bindings) or provider_allows(model, provider)))
            if model.id != "auto" and model.id in ids and model.enabled and visible:
                result[model_id(model, provider)] = ModelTarget(model, provider)
    return result


def permitted_models(config, snapshot: dict, key: dict) -> dict:
    return {target.model.id: target.model for target in permitted_targets(config, snapshot, key).values()}


def effort_families(config) -> dict:
    """Prefer explicit imports; derive families only for unoccupied legacy names."""
    occupied = {value for model in config.models for value in (model.id, public_model_id(model))}
    families = {}
    for model in config.models:
        name = public_model_id(model)
        if model.upstream_efforts:
            families[name] = dict.fromkeys(model.upstream_efforts, model)
            continue
        if model.upstream == name and (variant := split_effort_variant(name)):
            base, effort = variant
            if base not in occupied:
                families.setdefault(base, {})[effort] = model
    return families


def effort_groups(families, targets) -> dict:
    """Project configured variants onto this key's visible and usable connections."""
    by_id = {}
    for base, levels in families.items():
        for effort, model in levels.items():
            by_id.setdefault(model.id, []).append((base, effort))
    groups = {}
    for target in targets.values():
        for base, effort in by_id.get(target.model.id, ()):
            if member := mapping_target(target.model, target.provider, effort):
                groups.setdefault(base, {}).setdefault(effort, member)
    return groups


def effort_default(group) -> str:
    if (none := group.get("none")) is not None and none.bare_none:
        return "none"
    return next(effort for effort in ("medium", "low", "high", "xhigh", "minimal", "none", "max", "ultra") if effort in group)


def resolve_direct_target(config, snapshot: dict, key: dict, requested_model: str, *, effort=None) -> DirectTarget | None:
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
                if bound_to(key, model, provider) and (target := mapping_target(model, provider, effort)):
                    return target
        # A known disabled/unauthorized mapping must not fall through as raw input.
        return None

    # Accept historic provider--mapping inputs without publishing those aliases.
    # They remain bound to their original connection and never fall through.
    for provider in providers.values():
        for model in models.values():
            if model.provider_type == provider["type"] and model_id(model, provider) == requested_model:
                if provider in selected and model.enabled and bound_to(key, model, provider):
                    return mapping_target(model, provider, effort)
                return None

    # Direct OpenAI-compatible clients may send any upstream model name. A
    # configured whitelist is the enforcement boundary; an empty list is open.
    # A direct wire ID (including an effort suffix) for an explicitly
    # bound mapping must not silently go to another provider.
    wire_bindings = [model for model in models.values() if model.id in key.get("model_bindings", {})
                     and any(mapping_upstream(model, level) == requested_model
                             for level in model.upstream_efforts or (None,))]
    for provider in selected:
        if wire_bindings and not any(model.enabled and bound_to(key, model, provider) for model in wire_bindings):
            continue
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
        for mid, ids in key.get("model_bindings", {}).items():
            if mid not in models or any(providers[pid]["type"] != models[mid].provider_type for pid in ids):
                raise HTTPException(422, "模型绑定引用了不存在的映射或不匹配的服务商")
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
                               and bound_to(key, model, providers[provider_id])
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
