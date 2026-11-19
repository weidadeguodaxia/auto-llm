"""Offline reference catalog safety checks."""
import unittest
from backend.reference_prices import catalog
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

    def test_reference_price_is_not_a_billable_rate(self):
        with self.assertRaises(quota_pricing.QuotaPriceError):
            quota_pricing.model_rate({'models': {}, 'image_models': {}, 'contract_rates': {}}, 'gemini-3.1-flash-lite')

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
