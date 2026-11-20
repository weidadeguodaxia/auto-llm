"""Offline reference catalog safety checks."""
import unittest
from backend.reference_prices import catalog
from decimal import Decimal
from backend import quota_pricing


class ReferencePriceTests(unittest.TestCase):
    def test_bundled_catalog_has_vendor_and_platform_entries(self):
        doc = catalog()
        self.assertEqual(doc['source'], 'https://models.dev/api.json')
        self.assertEqual(doc['unit'], 'per_million_tokens')
        providers = {p['id']: p for p in doc['providers']}
        self.assertTrue({'google', 'anthropic', 'deepseek', 'openrouter'} <= providers.keys())
        google = {m['id']: m for m in providers['google']['models']}
        self.assertIn('gemini-3.1-flash-lite', google)
        self.assertIn('input', google['gemini-3.1-flash-lite']['cost'])
        self.assertTrue(any(not m['cost'] for p in providers.values() for m in p['models']))

    def test_reference_rates_are_opt_in_and_match_all_reported_claude_ids(self):
        with self.assertRaises(quota_pricing.QuotaPriceError):
            quota_pricing.model_rate({}, 'claude-opus-5-5')  # Not an official stats rate.
        for family, efforts in (('fable-5-1', ('',)), ('opus-5-5', ('', '-high', '-low', '-medium')),
                                ('sonnet-5-5', ('', '-high', '-low', '-medium'))):
            base = 'claude-' + family
            row = next(r for p in catalog()['providers'] if p['id'] == 'anthropic' for r in p['models'] if r['id'] == base)
            for effort in efforts:
                rate = quota_pricing.model_rate({}, base + effort, allow_reference=True)
                self.assertEqual(rate['reference_model'], base)
                self.assertEqual(Decimal(rate['input']), Decimal(str(row['cost']['input'])))
                self.assertEqual(Decimal(rate['output']), Decimal(str(row['cost']['output'])))
                self.assertEqual(Decimal(rate['cached_input']), Decimal(str(row['cost']['cache_read'])))
                self.assertIsNone(rate['cache_write'])

    def test_no_guessed_tier_other_platform_fast_or_write_prices(self):
        for model in ('gemini-4-hydrogen-tiered-high', 'claude-opus-5-5-unknown', 'anthropic/claude-opus-5-5'):
            with self.subTest(model=model), self.assertRaises(quota_pricing.QuotaPriceError):
                quota_pricing.model_rate({}, model, allow_reference=True)
        with self.assertRaisesRegex(quota_pricing.QuotaPriceError, 'Fast'):
            quota_pricing.quote({'fast_models': {}}, 'claude-opus-5-5', {'service_tier': 'priority'}, allow_reference=True)
        rate = quota_pricing.quote({}, 'claude-opus-5-5-high', {}, allow_reference=True)
        usage = {'input_tokens': 5, 'output_tokens': 2, 'input_tokens_details': {'cached_tokens': 1}}
        self.assertEqual(quota_pricing.charge(rate, {'usage': usage}), Decimal('0.0000562'))
        for update, error in (({'input_tokens': 272001}, '长上下文'),
                              ({'input_tokens_details': {'cached_tokens': 1, 'cache_write_tokens': 2}}, '缓存写入')):
            with self.assertRaisesRegex(quota_pricing.QuotaPriceError, error):
                quota_pricing.charge(rate, {'usage': {**usage, **update}})

    def test_exact_official_and_existing_contract_rates_win(self):
        base, variant = 'claude-opus-5-5', 'claude-opus-5-5-low'
        doc = {'models': {variant: {'input': 1, 'output': 2}}, 'contract_rates': {
            base: {'input': 3, 'output': 4}, variant: {'input': 5, 'output': 6},
        }}
        rate = lambda: quota_pricing.model_rate(doc, variant, allow_reference=True)
        self.assertEqual(rate()['input'], '1')
        doc['models'].clear()
        self.assertEqual(rate()['input'], '5')
        del doc['contract_rates'][variant]
        self.assertEqual(rate()['input'], '3')
        doc['contract_rates'].clear()
        self.assertEqual(rate()['reference_model'], base)


class ReferenceEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_admin_and_only_exposes_bundled_reference(self):
        from types import SimpleNamespace
        from fastapi import FastAPI, HTTPException
        import httpx
        from backend.quota_api import build_router
        def deny():
            raise HTTPException(401, 'admin required')
        app = FastAPI()
        app.include_router(build_router(SimpleNamespace(require_managed_admin=deny)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            self.assertEqual((await client.get('/api/quota/reference-prices')).status_code, 401)
        app = FastAPI()
        app.include_router(build_router(SimpleNamespace(require_managed_admin=lambda: None)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get('/api/quota/reference-prices')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['source'], 'https://models.dev/api.json')
