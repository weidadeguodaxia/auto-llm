"""Offline tests for the manual price feed. No service, business API, or production DB."""
import asyncio
from contextlib import closing
import hashlib
import html
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend import price_feed, pricing, usage_api
from backend.test_price_feed import catalog, envelope, public_b64
from backend.usage import UsageStore


def island(component, **props):
    def encode(value):
        if isinstance(value, list):
            return [1, [encode(x) for x in value]]
        if isinstance(value, dict):
            return [0, {k: encode(v) for k, v in value.items()}]
        return [0, value]
    data = html.escape(json.dumps({k: encode(v) for k, v in props.items()}), quote=True)
    return f'<astro-island component-export="{component}" props="{data}"></astro-island>'


def pane(section, tier, content):
    return (f'<div data-content-switcher-id="{section}"><div><div data-content-switcher-pane="true" '
            f'data-value="{tier}">{content}</div></div></div>')


HEADINGS = ['Category', 'Model', 'Input', 'Output', 'Cached input', '30m write', '12h write']
FLAG = island('TextTokenPricingTables', tier='standard', collapsedLatestRowCount=1,
              rows=[['primary', 4, 0.2, 5, 21], ['small (<272K context length)', 1, '-', '-', 7],
                    [{'label': 'old', 'deprecated': True}, 2, None, 9]],
              longContextRows={'primary': {'input': 88, 'output': 99, 'cacheWrite': 44, 'cachedInput': 11},
                               'old': {'input': '-', 'output': '-', 'cacheWrite': '-', 'cachedInput': '-'}})
GROUPS = [{'model': 'Codex', 'contextQueryParam': 'specialized-context-length',
           'longContextPrices': {'special': [30, 900, 4, 5, 6]},
           'rows': [[{'label': 'special', 'deprecated': True}, 3, 17, 0.1, 4, 9]]},
          {'model': 'Moderation', 'rows': [['free', 'Free', '-', '-', '-', '-']]},
          {'model': 'Embedding', 'rows': [['vector', 0.1, '-', '-', '-', '-']]}]


def selector(param):
    attrs = html.escape(json.dumps({'queryParam': [0, param]}), quote=True)
    return (f'<astro-island component-url="/_astro/PricingContextSelector.react.fake.js" props="{attrs}">'
            '<button role="radio" aria-label="Short: ≤272K input tokens" aria-checked="true"></button>'
            '<button role="radio" aria-label="Long: &gt;272K input tokens" aria-checked="false"></button></astro-island>')


def page(*, flag=FLAG, groups=GROUPS, headings=HEADINGS):
    specialized = island('GroupedPricingTable', headings=headings, groups=groups)
    return ('<html><body>' + selector('context-length') + selector('specialized-context-length')
            + pane('latest-pricing', 'batch', flag) + pane('latest-pricing', 'standard', flag)
            + pane('specialized-pricing', 'fast', specialized) + pane('multimodal-image-pricing', 'standard', specialized)
            + pane('specialized-pricing', 'standard', specialized) + '</body></html>')


class ParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_audited_same_origin_long_table_no_cookies_or_cross_tier(self):
        component = (b'var h={ultrafast:{},standard:{"primary":{input:12,cachedInput:.8,cacheWrite:15,output:23}},'
                     b'fast:{"primary":{input:90,output:90}}},g=p()')
        path = '/_astro/pricing.test.js?dpl=test'
        short = island('TextTokenPricingTables', tier='standard', rows=[
            ['primary', 4, 0.2, 5, 21], ['small', 1, '-', 2], ['old', 4, '-', 5]])
        def body(src):
            return page(flag=short.replace('<astro-island ', f'<astro-island component-url="{src}" '))
        async def fetch(src, asset):
            calls = []
            def handle(req):
                calls.append(str(req.url))
                if len(calls) == 1:
                    self.assertEqual(str(req.url), pricing.PRICING_URL)
                    return httpx.Response(200, text=body(src), headers={
                        'content-type': 'text/html', 'set-cookie': 'tracker=synthetic; Path=/'})
                self.assertEqual(calls[1:], ['https://developers.openai.com'+path])
                self.assertFalse({'cookie', 'authorization'} & set(req.headers))
                return httpx.Response(200, content=asset, headers={'content-type': 'text/javascript'})
            return await pricing.fetch_prices(transport=httpx.MockTransport(handle), require_full_page=True)
        with patch.object(pricing, '_AUDITED_RENDERER', hashlib.sha256(b'var h=<rates>,g=p()').hexdigest()):
            doc = await fetch(path, component)
            self.assertEqual(doc['long_context_models']['primary'], dict(
                input=12, output=23, cached_input=0.8, cache_write=15, cache_write_30m=15, cache_write_12h=30))
            changed = await fetch(path, component.replace(b'input:12', b'input:14'))
            self.assertEqual(changed['long_context_models']['primary']['input'], 14)
            for src, payload in ((path, component+b'!'), ('//elsewhere.invalid/_astro/pricing.test.js', component)):
                with self.assertRaises(ValueError):
                    await fetch(src, payload)

    def test_collapsed_html_cross_checks_embedded_order_and_12h_formula(self):
        header = ''.join(f'<th scope="col">{h}</th>' for h in HEADINGS[1:])
        cells = ''.join(f'<td><span>{x}</span></td>' for x in ('primary', '$4.00', '$21', '$0.20', '$5', '$10'))
        flag = FLAG.replace('<astro-island ', '<astro-island ssr ').replace(
            '</astro-island>', f'<table><tr>{header}</tr><tr>{cells}</tr></table></astro-island>')
        self.assertEqual(len(pricing.parse_prices(page(flag=flag))['models']), 4)
        for wrong in (flag.replace('$10', '$12'), flag.replace('30m write', '2h write'), flag.replace('$21', '$5')):
            with self.assertRaises(ValueError):
                pricing.parse_prices(page(flag=wrong))

    def test_short_standard_all_rows_and_separate_write_durations(self):
        doc = pricing.parse_prices(page())
        self.assertEqual((doc['schema_version'], doc['context_length'], doc['max_input_tokens']), (2, 'short', 272000))
        self.assertEqual(doc['context_boundary'], {'metric': 'input_tokens', 'short': '<=', 'long': '>'})
        long = doc['long_context_models']
        self.assertEqual(set(long), {'primary', 'special'})
        self.assertEqual(long['primary'], dict(input=88, output=99, cached_input=11, cache_write=44,
                                               cache_write_30m=44, cache_write_12h=220))
        self.assertEqual(long['special'], dict(input=30, output=900, cached_input=4, cache_write=5,
                                               cache_write_30m=5, cache_write_12h=6))
        models = doc['models']
        self.assertEqual(set(models), {'primary', 'small', 'old', 'special'})
        self.assertEqual(models['primary'], dict(input=4, output=21, cached_input=0.2, cache_write=5,
                                                 cache_write_30m=5, cache_write_12h=10))
        self.assertEqual(models['special'], dict(input=3, output=17, cached_input=0.1, cache_write=4,
                                                 cache_write_30m=4, cache_write_12h=9))
        for name in ('small', 'old'):
            for field in ('cached_input', 'cache_write', 'cache_write_30m', 'cache_write_12h'):
                self.assertIsNone(models[name][field])

    def test_partial_ambiguous_or_unknown_shapes_fail_closed(self):
        for body in (FLAG, page(flag=''), page().replace('≤272K', '&lt;272K'), page(flag=FLAG*2), page(flag=FLAG.replace('standard', 'flex')),
                     page(flag=FLAG.replace('&lt;272K', '&gt;272K')), page(headings=HEADINGS[::-1]), page(groups=[]),
                     page(groups=GROUPS*2), page(groups=[{'model': 'New', 'rows': [['other', 1, '-', 2, 3, 4]]}]),
                     page(groups=[{'model': 'New', 'rows': [['primary', 1, 2, 3, 4, 5]]}]), page()[:-8]):
            with self.subTest(body=body[:60]), self.assertRaises(ValueError):
                pricing.parse_prices(body, require_full_page=True)

    async def test_response_limits_mime_redirect_and_no_credentials(self):
        async def fetch(response):
            def handler(req):
                self.assertEqual((req.method, str(req.url)), ('GET', pricing.PRICING_URL))
                self.assertFalse({'authorization', 'cookie'} & set(req.headers))
                self.assertEqual(req.headers['accept-encoding'], 'identity')
                return response
            return await pricing.fetch_prices(transport=httpx.MockTransport(handler), require_full_page=True)
        with patch.object(pricing, 'MAX_PRICE_BYTES', len(page().encode())):
            doc = await fetch(httpx.Response(200, text=page(), headers={'content-type': 'text/html; charset=utf-8'}))
            self.assertEqual(len(doc['models']), 4)
            for headers in ({'content-type': 'application/json; profile=text/html'},
                            {'content-type': 'text/html', 'content-length': '9999999'},
                            {'content-type': 'text/html', 'transfer-encoding': 'chunked'}):
                with self.subTest(headers=headers), self.assertRaises(ValueError):
                    await fetch(httpx.Response(200, stream=httpx.ByteStream((page()+'x').encode()), headers=headers))
            with self.assertRaises(httpx.HTTPStatusError):
                await fetch(httpx.Response(302, headers={'location': 'https://elsewhere.invalid'}))


class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_atomic_refresh_contention_and_legacy_readback(self):
        with tempfile.TemporaryDirectory() as folder:
            store = UsageStore(Path(folder) / 'usage.sqlite3')
            self.addCleanup(store.close)
            legacy = pricing.parse_prices(FLAG)
            store.save_prices(legacy)
            app = FastAPI()
            app.include_router(usage_api.build_usage_router(SimpleNamespace(require_managed_admin=lambda: None,
                                                                            _usage_store=lambda: store)))
            entered, release = asyncio.Event(), asyncio.Event()
            key = Ed25519PrivateKey.generate()
            pub = Path(folder) / 'price-catalog.pub'
            pub.write_text(public_b64(key))
            doc = catalog()
            body = envelope(doc, key)
            async def source(request):
                self.assertFalse({'authorization', 'cookie', 'x-api-key'} & request.headers.keys())
                return httpx.Response(200, content=body)
            async def fetch():
                entered.set()
                await release.wait()
                with patch.object(price_feed, 'PUBLIC_KEY_PATH', pub):
                    return await price_feed.fetch_prices(transport=httpx.MockTransport(source))
            url = '/api/usage/prices'
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                with patch.object(usage_api, 'fetch_prices', fetch):
                    task = asyncio.create_task(client.post(url+'/sync', headers={'Authorization': 'Bearer PRIVATE',
                                                                                 'Cookie': 'admin=PRIVATE'}))
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        self.assertEqual((await client.post(url+'/sync')).status_code, 409)
                        self.assertEqual((await client.get(url)).json(), {'prices': price_feed.display_prices(legacy)})
                    finally:
                        release.set()
                        synced = await task
                self.assertEqual(synced.status_code, 200)
                self.assertEqual((await client.get(url)).json(), synced.json())
                snapshot = synced.json()['prices']
                self.assertEqual(snapshot, price_feed.display_prices({**doc, 'synced_at': snapshot['synced_at']}))
                self.assertEqual(store.prices(), {**doc, 'synced_at': snapshot['synced_at']})
                with patch.object(usage_api, 'fetch_prices', fetch):
                    for conflict in (catalog(rate=2), catalog(at='2026-11-17T23:59:59Z')):
                        body = envelope(conflict, key)
                        self.assertEqual((await client.post(url+'/sync')).status_code, 409)
                    body = envelope(catalog(rate=3), Ed25519PrivateKey.generate())
                    failed = await client.post(url+'/sync')
                    self.assertEqual(failed.status_code, 502)
                    self.assertNotIn('PRIVATE', failed.text)
                body = envelope(catalog(at='2026-11-19T00:00:00Z', rate=4), key)
                with closing(sqlite3.connect(store.path)) as other, patch.object(store.writer, 'retry_seconds', 0), \
                        patch.object(usage_api, 'fetch_prices', fetch):
                    other.execute('BEGIN IMMEDIATE')
                    failed = await client.post(url+'/sync')
                    self.assertEqual(failed.status_code, 503)
                    self.assertNotIn('PRIVATE', failed.text)
                self.assertEqual((await client.get(url)).json(), synced.json())
