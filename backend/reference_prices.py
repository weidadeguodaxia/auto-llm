"""Bundled third-party reference prices, deliberately isolated from billing."""
import json
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name('models-reference.json').read_text(encoding='utf-8'))
