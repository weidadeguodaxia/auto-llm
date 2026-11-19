"""Bundled third-party reference prices, deliberately isolated from billing."""
import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from backend.gemini_efforts import gemini_effort_base, gemini_effort_levels


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name('models-reference.json').read_text(encoding='utf-8'))


def missing_rate_suggestions(missing):
    """Drafts only: use an exact Google platform row for the missing base model."""
    bases = {gemini_effort_base(name) or name for name in missing}
    bases = {name for name in bases if gemini_effort_levels(name)}
    if not bases:
        return []
    try:
        doc = catalog()
    except (ValueError, OSError):
        return []  # A missing reference file must not break quota administration.
    suggestions = []
    for provider in doc['providers']:
        if provider['id'] != 'google':
            continue
        for row in provider['models']:
            name, cost = row['id'], row['cost']
            if name not in bases or row.get('canonical_model_id') != f'google/{name}':
                continue
            # The agreement editor only represents flat text tariffs. Do not
            # silently flatten long-context tiers or infer missing cache prices.
            if not {'input', 'output'} <= cost.keys() or cost.keys() - {'input', 'output', 'cache_read', 'cache_write', 'input_audio'}:
                continue
            fields = {key: cost.get(src) for key, src in (('input', 'input'), ('output', 'output'),
                      ('cached_input', 'cache_read'), ('cache_write', 'cache_write'))}
            if any((value is None and key in ('input', 'output')) or
                   (value is not None and (type(value) not in (int, float) or not 0 <= value <= 1_000_000
                                           or Decimal(str(value)).as_tuple().exponent < -6))
                   for key, value in fields.items()):
                continue
            suggestions.append({'model': name, **{k: None if v is None else format(Decimal(str(v)), 'f')
                                                   for k, v in fields.items()}})
    return sorted(suggestions, key=lambda item: item['model'])
