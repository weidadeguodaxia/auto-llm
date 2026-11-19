"""Recognized Gemini upstream IDs that encode reasoning effort in their suffix."""

# Gemini 4 effort slugs listed by Google Antigravity's `agy models` example:
# https://antigravity.google/docs/cli/headless/#select-a-model-effort-or-agent
# Native API thinking levels alone do not establish that a slug exists.
_GEMINI_EFFORT_SUFFIXES = {
    'gemini-4-hydrogen': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-neon': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-carbon': ('low', 'medium', 'high'),
    'gemini-4-argon': ('medium', 'high'),
}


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
