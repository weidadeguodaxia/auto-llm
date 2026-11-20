"""Reasoning levels encoded as terminal suffixes in upstream model IDs."""

from typing import Literal, get_args

from backend.gemini_efforts import gemini_effort_levels, is_gemini_model

WireEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
WIRE_EFFORTS = get_args(WireEffort)


def levels_for_base(base: str | None) -> tuple[str, ...]:
    if not base or base != base.strip() or base.startswith("-") or base.endswith("-"):
        return ()
    if is_gemini_model(base):
        return gemini_effort_levels(base)
    # Do not interpret nested suffixes as a second family for the same wire ID.
    stem, _, suffix = base.rpartition("-")
    return () if stem and suffix in WIRE_EFFORTS else WIRE_EFFORTS


def split_effort_variant(model: str) -> tuple[str, str] | None:
    base, _, effort = model.rpartition("-")
    return (base, effort) if effort in levels_for_base(base) else None


def valid_upstream_efforts(base: str | None, levels: object, bare_none: bool = False) -> bool:
    allowed = levels_for_base(base)
    return (isinstance(levels, list) and 0 < len(levels) <= len(allowed)
            and all(isinstance(level, str) and level in allowed for level in levels)
            and len(levels) == len(set(levels))
            and (not bare_none or ("none" in levels and len(levels) > 1)))


def group_upstream_models(models: set[str]) -> list[dict]:
    groups: dict[str, set[str]] = {}
    for model in models:
        if variant := split_effort_variant(model):
            base, effort = variant
            groups.setdefault(base, set()).add(effort)
        else:
            groups.setdefault(model, set())
    result = []
    for model, levels in sorted(groups.items()):
        entry = {"id": model}
        if levels:
            if model in models and "none" not in levels and "none" in levels_for_base(model):
                entry["upstream_bare_none"] = True
                levels.add("none")
            entry["upstream_efforts"] = [level for level in WIRE_EFFORTS if level in levels]
        result.append(entry)
    return result
