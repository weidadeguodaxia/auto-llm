#!/usr/bin/env python3
"""Capture models.dev reference prices for inclusion in an application release.

Review the resulting diff; supported first-party text rows can affect quota billing.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

URL = 'https://models.dev/api.json'
OUTPUT = Path(__file__).resolve().parents[1] / 'backend' / 'models-reference.json'


def main():
    with urlopen(Request(URL, headers={'User-Agent': 'AutoLLM-reference-catalog/1.0'}), timeout=30) as response:
        raw = response.read(20_000_001)
    if len(raw) > 20_000_000:
        raise ValueError('source too large')
    data = json.loads(raw)
    providers = []
    for provider_id, provider in sorted(data.items()):
        models = []
        for model_id, model in sorted(provider.get('models', {}).items()):
            cost = model.get('cost')
            if not isinstance(cost, dict):
                cost = {}
            models.append({'id': model_id, 'name': model.get('name') or model_id,
                           'canonical_model_id': model.get('canonical_model_id'),
                           'cost': cost, 'last_updated': model.get('last_updated')})
        if models:
            providers.append({'id': provider_id, 'name': provider.get('name') or provider_id, 'models': models})
    if not providers or sum(len(p['models']) for p in providers) < 100:
        raise ValueError('source incomplete')
    doc = {'source': URL, 'collected_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
           'currency': 'USD', 'unit': 'per_million_tokens', 'providers': providers}
    OUTPUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n', encoding='utf-8')
    print(f"{len(providers)} providers, {sum(len(p['models']) for p in providers)} model entries -> {OUTPUT}")


if __name__ == '__main__':
    main()
