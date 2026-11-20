"""Gemini wire IDs and recognized reasoning-effort suffixes."""

# Gemini 4 effort slugs listed by Google Antigravity's `agy models` example:
# https://antigravity.google/docs/cli/headless/#select-a-model-effort-or-agent
# Include gateway-specific variants observed in /models. A tiered wire ID is
# distinct from plain Hydrogen; the catalog, not this table, grants a level.
_GEMINI_EFFORT_SUFFIXES = {
    'gemini-4-hydrogen': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-hydrogen-tiered': ('high', 'xhigh'),
    'gemini-4-neon': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-carbon': ('low', 'medium', 'high'),
    'gemini-4-argon': ('low', 'medium', 'high'),
}


def is_gemini_model(model: str) -> bool:
    return model.startswith('gemini-')


def gemini_effort_levels(base: str | None) -> tuple[str, ...]:
    return _GEMINI_EFFORT_SUFFIXES.get(base, ())


def valid_gemini_efforts(base: str | None, levels: object) -> bool:
    allowed = gemini_effort_levels(base)
    return (isinstance(levels, list) and 0 < len(levels) <= len(allowed)
            and all(isinstance(level, str) and level in allowed for level in levels)
            and len(levels) == len(set(levels)))


def gemini_effort_base(model):
    base, separator, effort = model.rpartition('-')
    if separator and effort in gemini_effort_levels(base):
        return base
    return None
