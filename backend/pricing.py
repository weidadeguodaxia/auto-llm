"""Explicit official-price synchronization; no model calls and no credential use."""
from __future__ import annotations

from datetime import datetime, timezone
from html.parser import HTMLParser
import hashlib
import json
import re
import uuid

import httpx

from backend.tls import system_ssl_context

PRICING_URL = "https://developers.openai.com/api/docs/pricing"
MAX_PRICE_BYTES = 4 * 1024 * 1024


def _decode(node):
    # Astro's JSON serialization tags primitives, arrays, and objects.
    if not isinstance(node, list) or len(node) != 2 or type(node[0]) is not int:
        raise ValueError("invalid price serialization")
    tag, value = node
    if tag == 1 and isinstance(value, list):
        return [_decode(item) for item in value]
    if tag == 0 and isinstance(value, dict):
        return {key: _decode(item) for key, item in value.items()}
    if tag == 0 and not isinstance(value, list):
        return value
    raise ValueError("unsupported price serialization")


# Both tables describe USD per million tokens, but their embedded column orders differ.
_FLAGSHIP = "latest-pricing"
_SPECIALIZED = "specialized-pricing"
_SPECIALIZED_HEADERS = ["Category", "Model", "Input", "Output", "Cached input", "30m write", "12h write"]
_ASSET_PATH = re.compile(r"/_astro/pricing\.[A-Za-z0-9_-]+\.js(?:\?dpl=[A-Za-z0-9_-]+)?")


class PriceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.divs = []
        self.tables = {}
        self.full_page = False
        self.html_open = False
        self.check_rendered = False
        self.visible_rows = []
        self.cell = None
        self.context_selector = None
        self.boundaries = {}
        self.component_path = None
        self.flagship_long = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "astro-island":
            self.context_selector = None
        if self.check_rendered:
            if tag == "astro-island":
                self.check_rendered = False
            if tag in ("td", "th") and self.cell is not None:
                self.visible_rows[-1].append("".join(self.cell).strip())
                self.cell = None
        if tag == "div" and self.divs:
            self.divs.pop()
        if tag == "html":
            self.html_open = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and self.context_selector is not None and attrs.get("role") == "radio":
            self.boundaries[self.context_selector].append((attrs.get("aria-label"), attrs.get("aria-checked")))
        if self.check_rendered:
            if tag == "tr":
                self.visible_rows.append([])
            elif tag == "td" or (tag == "th" and attrs.get("scope") == "col"):
                self.cell = []
        section, pane = self.divs[-1] if self.divs else (None, None)
        if tag == "html":
            self.full_page = True
            self.html_open = True
        if tag == "div":
            if "data-content-switcher-id" in attrs:
                section, pane = attrs["data-content-switcher-id"], None
                self.full_page = True
            if "data-content-switcher-pane" in attrs:
                pane = attrs.get("data-value")
            self.divs.append((section, pane))
        if tag != "astro-island":
            return
        if "/PricingContextSelector.react." in attrs.get("component-url", ""):
            props = json.loads(attrs["props"])
            key = _decode(props.get("queryParam", [0, "context-length"]))
            if key in self.boundaries:
                raise ValueError("duplicate context boundary")
            self.context_selector = key
            self.boundaries[key] = []
            return
        component = attrs.get("component-export")
        # Standalone historical flagship fragments carry their tier in props alone.
        legacy = not self.full_page and section is None and component == "TextTokenPricingTables"
        if not legacy and (pane != "standard" or (section, component) not in {
            (_FLAGSHIP, "TextTokenPricingTables"), (_SPECIALIZED, "GroupedPricingTable"),
        }):
            return
        props = json.loads(attrs["props"])
        section = _FLAGSHIP if legacy else section
        if section == _FLAGSHIP:
            if _decode(props["tier"]) != "standard" or _decode(props.get("modelGroup", [0, "flagship"])) != "flagship":
                if legacy:
                    return
                raise ValueError("unexpected flagship tier or group")
            if (_decode(props.get("contextLength", [0, "short"])) != "short" or "alternateRows" in props
                    or _decode(props.get("contextQueryParam", [0, "context-length"])) != "context-length"):
                raise ValueError("unexpected flagship context or alternate tier")
            table = _decode(props["rows"])
            self.component_path = attrs.get("component-url")
            if "longContextRows" in props:
                self.flagship_long = _decode(props["longContextRows"])
            self.check_rendered = not legacy and "ssr" in attrs
            if self.check_rendered:
                self.visible_rows = [[]]
        else:
            if _decode(props["headings"]) != _SPECIALIZED_HEADERS:
                raise ValueError("unknown specialized pricing columns")
            table = _decode(props["groups"])
        if section in self.tables or not isinstance(table, list) or not table:
            raise ValueError("ambiguous or empty pricing table")
        self.tables[section] = table


def _rate(value, *, optional=False):
    if optional and value in (None, "-"):
        return None
    if type(value) not in (int, float) or not 0 <= value <= 100000:
        raise ValueError("invalid price")
    return value


def _check_rendered(rows, prices):
    # The default HTML only shows a few rows. Use them as a schema cross-check,
    # never as the source of the full list or of its unrounded token prices.
    visible = [r for r in rows if r]
    if len(visible) < 2 or visible[0] != _SPECIALIZED_HEADERS[1:]:
        raise ValueError("unknown rendered flagship columns")
    for row in visible[1:]:
        if len(row) != 6 or row[0] not in prices:
            raise ValueError("unexpected rendered flagship model")
        for text, field in zip(row[1:], ("input", "output", "cached_input", "cache_write_30m", "cache_write_12h")):
            expected = prices[row[0]][field]
            if expected is None and text == "-":
                continue
            if expected is None or not re.fullmatch(r"\$\d+(?:\.\d+)?", text):
                raise ValueError("unknown rendered price")
            # Allow half of the displayed decimal place (formatting/rounding).
            precision = len(text.partition(".")[2])
            if abs(float(text[1:]) - expected) > 0.5 * 10**-precision + 1e-12:
                raise ValueError("embedded and rendered prices disagree")


def _parse_page(html, require_full_page):
    parser = PriceParser()
    parser.feed(html)
    parser.close()
    if (parser.html_open or _FLAGSHIP not in parser.tables
            or ((require_full_page or parser.full_page) and _SPECIALIZED not in parser.tables)):
        raise ValueError("standard pricing table missing")
    if parser.full_page:
        for selector in ("context-length", "specialized-context-length"):
            if parser.boundaries.get(selector) != [("Short: ≤272K input tokens", "true"), ("Long: >272K input tokens", "false")]:
                raise ValueError("unverified short/long context boundary")
    return parser


def parse_prices(html, *, require_full_page=False):
    return _document(_parse_page(html, require_full_page))


def _document(parser):
    prices = {}
    long_prices = {}

    def add(target, label, inp, cached, output, write, extended):
        label = label.get("label") if isinstance(label, dict) else label
        match = re.fullmatch(r"([a-z0-9][a-z0-9._-]*)(?: \(<272K context length\))?", label or "")
        if not match or match[1] in target:
            raise ValueError("unknown or duplicate pricing model")
        rate = {"input": _rate(inp), "output": _rate(output), "cached_input": _rate(cached, optional=True),
                "cache_write": _rate(write, optional=True)}
        if parser.full_page:
            rate.update(cache_write_30m=rate["cache_write"], cache_write_12h=_rate(extended, optional=True))
        target[match[1]] = rate
        return match[1]

    def add_long(name, values, members):
        if name not in members or not isinstance(values, list) or len(values) != 5:
            raise ValueError("unknown long context row")
        inp, output, cached, write, extended = (_rate(v, optional=True) for v in values)
        if inp is not None and output is not None:
            add(long_prices, name, inp, cached, output, write, extended)

    for row in parser.tables[_FLAGSHIP]:
        if not isinstance(row, list) or len(row) not in (4, 5):
            raise ValueError("unknown flagship pricing columns")
        label, inp, cached = row[:3]
        write = _rate(row[3], optional=True) if len(row) == 5 else None
        # The official component renders 12h as input * 2.5 only if a 30m rate exists.
        add(prices, label, inp, cached, row[-1], write, _rate(inp) * 2.5 if write is not None else None)
    if len(prices) < 3:
        raise ValueError("pricing table incomplete")
    if parser.visible_rows:
        _check_rendered(parser.visible_rows, prices)
    if parser.flagship_long is not None:
        for name, fields in parser.flagship_long.items():
            if set(fields) != {"input", "output", "cachedInput", "cacheWrite"}:
                raise ValueError("unknown flagship long context columns")
            inp, output, cached, write = (_rate(fields[k], optional=True) for k in ("input", "output", "cachedInput", "cacheWrite"))
            add_long(name, [inp, output, cached, write, inp * 2.5 if inp is not None and write is not None else None], prices)
    flagship_count = len(prices)
    for group in parser.tables.get(_SPECIALIZED, []):
        if group["model"] in ("Embedding", "Moderation"):
            continue  # Not generative text; no output token price.
        if not isinstance(group["rows"], list) or not group["rows"]:
            raise ValueError("empty specialized group")
        # groups[].rows is the short price; long overrides only apply within this group.
        members = set()
        for row in group["rows"]:
            if not isinstance(row, list) or len(row) != 6:
                raise ValueError("unknown specialized pricing columns")
            label, inp, output, cached, write, extended = row
            members.add(add(prices, label, inp, cached, output, write, extended))
        overrides = group.get("longContextPrices", {})
        if overrides and group.get("contextQueryParam") != "specialized-context-length":
            raise ValueError("unverified specialized context selector")
        for name, values in overrides.items():
            add_long(name, values, members)
    if parser.full_page and len(prices) == flagship_count:
        raise ValueError("specialized text prices missing")
    document = {"version": uuid.uuid4().hex, "synced_at": datetime.now(timezone.utc).isoformat(), "source": PRICING_URL,
                "currency": "USD", "unit": "per_million_tokens", "tier": "standard", "models": prices}
    if parser.full_page:
        document.update(schema_version=2, context_length="short", max_input_tokens=272000,
                        context_boundary={"metric": "input_tokens", "short": "<=", "long": ">"},
                        long_context_models=long_prices)
    return document


# The HTML omits flagship Standard long rates on the current page. Its referenced
# renderer uses props.longContextRows ?? tierDefaults[tier]. Verify the audited
# component before interpreting that fallback; never execute JS or follow imports.
# Fingerprint the renderer, NOT its rate literals: price-only edits and additions
# must be synchronizable without shipping a new service. Schema/logic drift fails closed.
_AUDITED_RENDERER = "b9a9cb08cc1623d95d40f15d79bcb0c26d7c7feed2099891ccdecbf6e36385be"


def _component_standard(data):
    prefix, marker, rest = data.partition(b"var h=")
    table, suffix_marker, suffix = rest.partition(b",g=p()")
    if (not marker or not suffix_marker or hashlib.sha256(prefix + marker + b"<rates>" + suffix_marker + suffix).hexdigest()
            != _AUDITED_RENDERER):
        raise ValueError("unverified pricing renderer")
    literal = re.sub(r"([{,])(ultrafast|standard|fast|batch|flex|input|output|cachedInput|cacheWrite):",
                     r'\1"\2":', table.decode('utf-8'))
    literal = re.sub(r":\.(\d+)", r":0.\1", literal).replace("`-`", '"-"')
    return json.loads(literal)['standard']


async def _read(client, url, accept, media_types, budget):
    async with client.stream("GET", url, headers={"Accept": accept, "Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        if (response.headers.get("content-type", "").partition(";")[0].strip().lower() not in media_types
                or response.headers.get("content-encoding", "identity").lower() != "identity"):
            raise ValueError("unexpected price content")
        if int(response.headers.get("content-length", 0)) > budget:
            raise ValueError("pricing response too large")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(chunk) > budget - len(data):
                raise ValueError("pricing response too large")
            data.extend(chunk)
        return data


async def fetch_prices(*, transport=None, require_full_page=False):
    async with httpx.AsyncClient(verify=system_ssl_context(), trust_env=False, follow_redirects=False,
                                 timeout=20, transport=transport) as client:
        data = await _read(client, PRICING_URL, "text/html", {"text/html"}, MAX_PRICE_BYTES)
        parser = _parse_page(data.decode("utf-8"), require_full_page)
        if parser.full_page and parser.flagship_long is None:
            if not _ASSET_PATH.fullmatch(parser.component_path or ""):
                raise ValueError("unverified pricing component path")
            source = httpx.URL(PRICING_URL).join(parser.component_path)
            # No cookies from the HTML response go to the asset endpoint.
            client.cookies.clear()
            component = await _read(client, source, "*/*", {"text/javascript", "application/javascript"},
                                    min(256 * 1024, MAX_PRICE_BYTES - len(data)))
            parser.flagship_long = _component_standard(component)
    return _document(parser)


# Gemini 4 effort slugs listed by Google Antigravity's `agy models` example:
# https://antigravity.google/docs/cli/headless/#select-a-model-effort-or-agent
# Native API thinking levels alone do not establish that a slug exists.
_GEMINI_EFFORT_SUFFIXES = {
    'gemini-4-hydrogen': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-neon': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-carbon': ('low', 'medium', 'high'),
    'gemini-4-argon': ('medium', 'high'),
}


def gemini_effort_base(model):
    base, separator, effort = model.rpartition('-')
    if separator and effort in _GEMINI_EFFORT_SUFFIXES.get(base, ()):
        return base
    return None


def catalog_name(document, model):
    official = document.get('models', {})
    if model in official or model in document.get('image_models', {}):
        return model
    base = gemini_effort_base(model)
    # Leave exact contracts to quota_pricing rather than shadowing them with an inferred official rate.
    if base in official and model not in document.get('contract_rates', {}):
        return base
    # Keep existing date-snapshot lookup independent of the Gemini alias rule.
    return re.sub(r'-\d{4}-\d{2}-\d{2}$', '', model)


def estimate(row, document, supported=True):
    row["cost_note"] = "尚未同步官方价格"
    if not document:
        return
    row["price_version"] = document["version"]
    model = row["upstream_model"] or ""
    name = catalog_name(document, model)
    if name in document.get('image_models', {}):
        row['cost_note'] = '缺少可核对的图像报价或终止用量，无法估价'
        return
    price = document['models'].get(name)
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
