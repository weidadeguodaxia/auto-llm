"""Explicit official-price synchronization; no model calls and no credential use."""
from __future__ import annotations

from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import math
import re
import uuid

import httpx

from backend.tls import system_ssl_context

PRICING_URL = "https://developers.openai.com/api/docs/pricing"
MAX_PRICE_BYTES = 4 * 1024 * 1024


def _decode(node):
    # Astro's JSON serialization tags primitives, arrays, and objects.
    tag, value = node
    if tag == 1:
        return [_decode(item) for item in value]
    if tag == 0 and isinstance(value, dict):
        return {key: _decode(item) for key, item in value.items()}
    if tag == 0:
        return value
    raise ValueError("unsupported price serialization")


class PriceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag != "astro-island" or attrs.get("component-export") != "TextTokenPricingTables":
            return
        props = {key: _decode(value) for key, value in json.loads(attrs["props"]).items()}
        if props.get("tier") == "standard" and props.get("modelGroup", "flagship") == "flagship":
            if self.rows is not None:
                raise ValueError("ambiguous pricing table")
            self.rows = props["rows"]


def parse_prices(html):
    parser = PriceParser()
    parser.feed(html)
    prices = {}
    for row in parser.rows or []:
        if not isinstance(row, list) or len(row) not in {4, 5}:
            raise ValueError("unknown pricing columns")
        label = row[0].get("label") if isinstance(row[0], dict) else row[0]
        match = re.fullmatch(r"([a-z0-9][a-z0-9._-]*)(?: \(<272K context length\))?", label or "")
        if not match:
            raise ValueError("unknown pricing model")
        name = match[1]
        values = row[1:]
        if any(value not in (None, "-") and (type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100000) for value in values):
            raise ValueError("invalid price")
        inp, cache, output = values[0], values[1], values[-1]
        if type(inp) not in (int, float) or type(output) not in (int, float) or name in prices:
            raise ValueError("incomplete or duplicate price")
        prices[name] = {"input": inp, "cached_input": cache if type(cache) in (int, float) else None,
                        "output": output, "cache_write": values[2] if len(values) == 4 and type(values[2]) in (int, float) else None}
    if len(prices) < 3:
        raise ValueError("pricing table missing")
    return {"version": uuid.uuid4().hex, "synced_at": datetime.now(timezone.utc).isoformat(), "source": PRICING_URL,
            "currency": "USD", "unit": "per_million_tokens", "tier": "standard", "models": prices}


async def fetch_prices(*, transport=None):
    async with httpx.AsyncClient(verify=system_ssl_context(), trust_env=False, follow_redirects=False,
                                 timeout=20, transport=transport) as client:
        async with client.stream("GET", PRICING_URL, headers={"Accept": "text/html"}) as response:
            response.raise_for_status()
            if "text/html" not in response.headers.get("content-type", ""):
                raise ValueError("unexpected price content")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_PRICE_BYTES:
                    raise ValueError("pricing page too large")
    return parse_prices(data.decode("utf-8"))


def estimate(row, document, supported=True):
    row["cost_note"] = "尚未同步官方价格"
    if not document:
        return
    row["price_version"] = document["version"]
    model = row["upstream_model"] or ""
    prices = document["models"]
    price = prices.get(model)
    if price is None:
        # Only documented date snapshots inherit an exact base model's price.
        price = prices.get(re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model))
    if price is None:
        row["cost_note"] = "官方价格未匹配此上游模型"
        return
    inp, out, cached = (row[name] for name in ("input_tokens", "output_tokens", "cached_tokens"))
    if inp is None or out is None or cached is None or cached > inp:
        row["cost_note"] = "Token 或缓存用量不完整，无法估价"
        return
    if not supported or inp > 272000 or (row.get("cache_write_tokens") or 0) > 0:
        row["cost_note"] = "特殊计费、长上下文、工具或多模态费用未估算"
        return
    if cached and price["cached_input"] is None:
        row["cost_note"] = "缺少缓存读取价格"
        return
    # Reasoning tokens are a subset of output_tokens; never add them twice.
    row["cost_usd"] = round(((inp-cached)*price["input"] + cached*(price["cached_input"] or 0) + out*price["output"])/1_000_000, 10)
    row["cost_note"] = "按官方 Standard 文本 Token 价格估算（USD），非上游账单"
