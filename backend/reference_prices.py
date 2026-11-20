"""Bundled models.dev display catalog and curated Standard quota fallbacks."""
import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from backend.effort_variants import split_effort_variant
from backend.gemini_efforts import gemini_effort_base


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name('models-reference.json').read_text(encoding='utf-8'))


def billing_base(model):
    if model.startswith('claude-') and (variant := split_effort_variant(model)):
        return variant[0]
    return gemini_effort_base(model) or model


@lru_cache(maxsize=1)
def billing_rates():
    try:
        doc = catalog()
    except (ValueError, OSError):
        return {}
    if doc.get('currency') != 'USD' or doc.get('unit') != 'per_million_tokens':
        return {}
    result = {}
    seen, duplicates = set(), set()
    for provider in doc.get('providers', []):
        vendor = provider['id']
        if vendor not in ('anthropic', 'google'):
            continue
        prefix = 'claude-' if vendor == 'anthropic' else 'gemini-'
        for row in provider['models']:
            name = row['id']
            if not name.startswith(prefix) or row.get('canonical_model_id') != f'{vendor}/{name}':
                continue
            if name in seen:
                duplicates.add(name)
                continue
            seen.add(name)
            cost = row['cost']
            if not isinstance(cost, dict) or cost.keys() - {'input', 'output', 'cache_read', 'cache_write', 'input_audio'}:
                continue  # Do not flatten tiers or media-specific costs into the text rate.
            if vendor != 'google' and 'input_audio' in cost:
                continue
            fields = {'input': cost.get('input'), 'output': cost.get('output'), 'cached_input': cost.get('cache_read')}
            if any((value is None and key != 'cached_input') or
                   (value is not None and (type(value) not in (int, float) or not 0 <= value <= 1_000_000
                                           or Decimal(str(value)).as_tuple().exponent < -6))
                   for key, value in fields.items()):
                continue
            result[name] = {**fields, 'vendor': vendor}
    for name in duplicates:
        result.pop(name, None)
    return result
