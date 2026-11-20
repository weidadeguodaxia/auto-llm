"""Durable usage acceptance with synthetic keys and mocked upstreams only."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import html
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend.price_feed import display_prices
from backend.pricing import estimate, fetch_prices, parse_prices, PRICING_URL
from backend.usage import PriceReplayError, UsageCapture, UsageStore
from backend.test_access_api import AccessApiFixture, main
from backend.test_price_feed import catalog
from backend.test_streaming_api import AsgiExchange, SyntheticStream, response_event, sse
from backend.proxy import BusinessProxy, ProxySettings


def price_page(rows=None):
    rows = rows or [["up-a-sol", 10, 1, 50], ["up-a-luna", 1, 0.1, 2], ["up-b-sol", 2, 0.2, 4]]
    def encode(value):
        if isinstance(value, list): return [1, [encode(item) for item in value]]
        if isinstance(value, dict): return [0, {key: encode(item) for key, item in value.items()}]
        return [0, value]
    props = {"tier": encode("standard"), "rows": encode(rows)}
    return '<astro-island component-export="TextTokenPricingTables" props="' + html.escape(json.dumps(props), quote=True) + '"></astro-island>'


class PriceTests(unittest.IsolatedAsyncioTestCase):
    def test_catalog_replay_guard_survives_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite3"
            first = UsageStore(path)
            doc = catalog(at="2026-11-18T03:20:30+00:00")
            try:
                first.save_prices(doc)
            finally:
                first.close()
            second = UsageStore(path)
            try:
                # Same instant, different ISO spelling. Duplicate must keep stored data.
                before = second.prices()
                duplicate = second.save_prices(catalog(at="2026-11-18T03:20:30Z"))
                self.assertEqual(duplicate, {**before, "synced_at": duplicate["synced_at"]})
                for refused in ({"models": {}}, catalog(at=doc["collected_at"], rate=2),
                                catalog(at="2026-11-18T03:20:29.999999Z")):
                    with self.assertRaises(PriceReplayError):
                        second.save_prices(refused)
                    self.assertEqual(second.prices(), duplicate)
                newer = catalog(at="2026-11-18T03:20:31Z", rate=2)
                self.assertEqual(second.save_prices(newer)["version"], newer["version"])
            finally:
                second.close()

    def test_parse_standard_only_including_five_columns(self):
        page = price_page([["up-a-sol", 10, 1, 12.5, 50], [{"label": "up-a-luna", "deprecated": True}, 1, "-", 2], ["up-b-sol (<272K context length)", 2, None, 4]])
        result = parse_prices(page)
        self.assertEqual(result["models"]["up-a-sol"], {"input": 10, "cached_input": 1, "cache_write": 12.5, "output": 50})
        self.assertIsNone(result["models"]["up-a-luna"]["cached_input"])
        for invalid in ("<html>changed</html>", price_page([["a", 1, 2, 3, 4, 5]]), price_page([["a", 1, 2, 3]]*3)):
            with self.assertRaises(ValueError): parse_prices(invalid)

    async def test_fetch_exact_official_url_no_auth_or_redirects(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, text=price_page(), headers={"content-type": "text/html"})
        result = await fetch_prices(transport=httpx.MockTransport(handler))
        self.assertEqual(len(result["models"]), 3)
        self.assertEqual(str(calls[0].url), PRICING_URL)
        self.assertNotIn("authorization", calls[0].headers)
        with self.assertRaises(httpx.HTTPStatusError):
            await fetch_prices(transport=httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "https://elsewhere.invalid"})))

    def test_estimate_cache_reasoning_and_unknown_boundaries(self):
        document = parse_prices(price_page())
        row = {"upstream_model": "up-a-sol-2026-11-14", "input_tokens": 1000, "output_tokens": 100,
               "cached_tokens": 800, "reasoning_tokens": 60, "cache_write_tokens": None}
        estimate(row, document)
        self.assertEqual(row["cost_usd"], 0.0078)
        for overrides in ({"upstream_model": "auto-sol"}, {"cached_tokens": None}, {"input_tokens": 300000}, {"cache_write_tokens": 10}):
            sample = {**row, **overrides}; sample.pop("cost_usd", None)
            estimate(sample, document)
            self.assertNotIn("cost_usd", sample)
        sample = dict(row); sample.pop("cost_usd")
        estimate(sample, document, supported=False)
        self.assertNotIn("cost_usd", sample)


class UsageApiTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        self.usage = UsageStore(self.directory / "usage.sqlite3")
        self.addCleanup(self.usage.close)
        self.stack.enter_context(patch.object(main, "_usage_store", return_value=self.usage))
        self.usage.save_prices(parse_prices(price_page()))

    async def call(self, token, *, model="alpha--sol-a", stream=False, extra=None):
        return await self.client.post("/v1/responses", headers={"Authorization": f"Bearer {token}", "User-Agent": "synthetic-client/1"},
            json={"model": model, "input": "synthetic-private-prompt-never-store", "stream": stream, **(extra or {})})

    async def records(self, query=""):
        await self.login()
        result = await self.client.get("/api/usage" + query)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def test_sync_metadata_key_name_persistence_and_no_bodies(self):
        created = await self.make_key(name="统计测试甲")
        result = await self.call(created["api_key"])
        self.assertEqual(result.status_code, 200)
        data = await self.records()
        row = data["records"][0]
        self.assertEqual(row["key_name"], "统计测试甲")
        self.assertEqual((row["requested_model"], row["upstream_model"]), ("alpha--sol-a", "up-a-sol"))
        self.assertEqual((row["source_ip"], row["user_agent"], row["endpoint"], row["request_type"]), ("127.0.0.1", "synthetic-client/1", "/v1/responses", "sync"))
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["reasoning_tokens"], row["cached_tokens"]), (5, 2, None, None))
        self.assertIsNone(row["ttft_ms"])
        self.assertIsNone(row["cost_usd"])
        self.assertGreater(row["tokens_per_second"], 0)
        self.assertEqual(UsageStore(self.usage.path).query(start=0, end=time.time())["stats"]["total"], 1)
        self.assertEqual(self.usage.path.stat().st_mode & 0o777, 0o600)
        raw = self.usage.path.read_bytes()
        for value in (created["api_key"], "synthetic-private-prompt-never-store", "synthetic-provider-alpha-secret"):
            self.assertNotIn(value.encode(), raw)

    async def test_cached_cost_and_immutable_price_snapshot(self):
        created = await self.make_key()
        original = self.upstream
        def upstream(request):
            response = original(request)
            body = response.json()
            body["usage"] = {"input_tokens": 1000, "output_tokens": 100, "input_tokens_details": {"cached_tokens": 800}, "output_tokens_details": {"reasoning_tokens": 60}}
            return httpx.Response(200, json=body)
        proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(upstream))
        with patch.object(main, "PROXY", proxy):
            with patch("backend.usage_api.fetch_prices", new_callable=AsyncMock) as feed:
                await self.call(created["api_key"])
                feed.assert_not_awaited()
        row = (await self.records())["records"][0]
        self.assertEqual(row["cost_usd"], 0.0078)
        doc = parse_prices(price_page())
        doc["models"]["up-a-sol"]["input"] = 999
        self.usage.save_prices(doc)
        self.assertEqual((await self.records())["records"][0]["cost_usd"], 0.0078)
        self.assertEqual(row["reasoning_tokens"], 60)

    async def test_filters_pagination_key_isolation_and_stats(self):
        a = await self.make_key(name="统计甲")
        b = await self.make_key(name="统计乙", providers=["beta"], models=["sol-b"])
        await self.call(a["api_key"])
        await self.call(b["api_key"], model="beta--sol-b")
        await self.call(a["api_key"], model="not-on-alpha-whitelist")
        all_rows = await self.records("?page_size=1")
        self.assertEqual(all_rows["stats"]["total"], 3)
        self.assertEqual(len(all_rows["records"]), 1)
        self.assertEqual(all_rows["stats"]["errors_4xx"], 1)
        only_a = await self.records("?key_id=" + a["virtual_key"]["id"])
        self.assertEqual(only_a["stats"]["total"], 2)
        self.assertEqual({r["key_name"] for r in only_a["records"]}, {"统计甲"})
        for query in ("?status=403", "?status=errors", "?search=not-on-alpha"):
            self.assertEqual((await self.records(query))["stats"]["total"], 1)
        self.assertEqual((await self.records("?status=success"))["stats"]["total"], 2)
        self.assertEqual((await self.records("?model=beta--sol-b"))["stats"]["total"], 1)
        self.assertEqual((await self.records("?endpoint=/missing"))["stats"]["total"], 0)
        self.assertEqual((await self.records("?search=%27%20OR%201=1"))["stats"]["total"], 0)

    async def test_unauthorized_admin_virtual_keys_and_csrf(self):
        feed = self.enterContext(patch("backend.usage_api.fetch_prices", new_callable=AsyncMock))
        created = await self.make_key()
        await self.client.post("/api/auth/logout", json={}, headers=self.write_headers)
        for path in ("/api/usage", "/api/usage/prices"):
            self.assertEqual((await self.client.get(path)).status_code, 401)
            self.assertEqual((await self.client.get(path, headers={"Authorization": f"Bearer {created['api_key']}"})).status_code, 401)
        for method, path in (("POST", "/api/usage/prices/sync"), ("DELETE", "/api/usage")):
            self.assertEqual((await self.client.request(method, path, json={})).status_code, 401)
        await self.login()
        for path, method in (("/api/usage/prices/sync", "POST"), ("/api/usage", "DELETE")):
            self.assertEqual((await self.client.request(method, path, json={})).status_code, 403)
        result = await self.client.post("/v1/responses", headers={"Authorization": "Bearer sk-auto-not-a-valid-real-key"}, json={"model": "x", "input": "x"})
        self.assertEqual(result.status_code, 401)
        self.assertEqual((await self.records())["stats"]["total"], 0)
        self.assertEqual(self.calls, [])
        feed.assert_not_awaited()

    async def test_validation_and_upstream_errors_without_sensitive_details(self):
        created = await self.make_key()
        response = await self.client.post("/v1/responses", headers={"Authorization": f"Bearer {created['api_key']}"}, json={"model": "alpha--sol-a"})
        self.assertEqual(response.status_code, 422)
        proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(lambda request: httpx.Response(429, json={"error": {"message": "synthetic-private-upstream-error sk-dangerous-secret"}})))
        with patch.object(main, "PROXY", proxy):
            self.assertEqual((await self.call(created["api_key"])).status_code, 429)
        rows = (await self.records())["records"]
        self.assertIn("rate_limit", rows[0]["error_summary"])
        self.assertEqual(rows[1]["status"], 422)
        self.assertNotIn("synthetic-private-upstream-error", self.usage.path.read_bytes().decode(errors="ignore"))

    async def test_sync_price_atomic_failure_and_clear_cutoff(self):
        created = await self.make_key()
        await self.call(created["api_key"])
        cutoff = time.time()
        await asyncio.sleep(0.01)
        await self.call(created["api_key"])
        before = self.usage.prices()
        with patch("backend.usage_api.fetch_prices", new=AsyncMock(side_effect=ValueError("synthetic-sensitive-network"))):
            r = await self.client.post("/api/usage/prices/sync", json={}, headers=self.write_headers)
            self.assertEqual(r.status_code, 502)
            self.assertNotIn("sensitive", r.text)
        self.assertEqual(self.usage.prices(), before)
        document = catalog()
        with patch("backend.usage_api.fetch_prices", new=AsyncMock(return_value=document)):
            r = await self.client.post("/api/usage/prices/sync", json={}, headers=self.write_headers)
            self.assertEqual(r.status_code, 200)
        snapshot = r.json()["prices"]
        stored = {**document, "synced_at": snapshot["synced_at"]}
        self.assertEqual(snapshot, display_prices(stored))
        self.assertEqual(self.usage.prices(), stored)
        r = await self.client.request("DELETE", "/api/usage", json={"confirm": "清空请求记录", "before": cutoff}, headers=self.write_headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["removed"], 1)
        self.assertEqual((await self.records())["stats"]["total"], 1)
        self.assertEqual(self.usage.prices(), stored)

    async def test_broken_statistics_does_not_break_business(self):
        created = await self.make_key()
        with patch.object(self.usage, "record", side_effect=OSError("synthetic-sensitive-disk")):
            with self.assertLogs("backend.usage", level="WARNING") as logs:
                self.assertEqual((await self.call(created["api_key"])).status_code, 200)
        self.assertIn("usage_record_write_failed", str(logs.output))
        self.assertNotIn("sensitive-disk", str(logs.output))

    async def test_stream_usage_and_first_content_ignore_created(self):
        created = await self.make_key()
        release = asyncio.Event()
        async def chunks():
            yield response_event("response.created")
            await release.wait()
            yield sse("response.output_text.delta", delta="synthetic completion", sequence_number=1)
            yield response_event(usage={"input_tokens": 1000, "output_tokens": 100, "input_tokens_details": {"cached_tokens": 800}, "output_tokens_details": {"reasoning_tokens": 60}})
        stream = SyntheticStream(chunks)
        proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})))
        with patch.object(main, "PROXY", proxy):
            exchange = AsgiExchange(main.app, {"model": "alpha--sol-a", "input": "synthetic-private-task", "stream": True}, key=created["api_key"])
            self.addAsyncCleanup(exchange.close)
            await exchange.wait_for(lambda: b"response.created" in exchange.content)
            self.assertEqual(self.usage.query(start=0, end=time.time())["stats"]["total"], 0)
            await asyncio.sleep(0.03)
            release.set()
            await exchange.finish()
        row = (await self.records())["records"][0]
        self.assertEqual(row["request_type"], "stream")
        self.assertGreaterEqual(row["ttft_ms"], 30)
        self.assertGreaterEqual(row["duration_ms"], row["ttft_ms"])
        self.assertEqual(row["cost_usd"], 0.0078)
        self.assertEqual(row["status"], 200)
        self.assertTrue(stream.closed.is_set())

    async def test_disconnect_records_499_without_fake_tokens(self):
        created = await self.make_key()
        async def chunks():
            yield response_event("response.created")
            await asyncio.Event().wait()
        stream = SyntheticStream(chunks)
        proxy = BusinessProxy(ProxySettings(), transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})))
        with patch.object(main, "PROXY", proxy):
            exchange = AsgiExchange(main.app, {"model": "alpha--sol-a", "input": "x", "stream": True}, key=created["api_key"])
            self.addAsyncCleanup(exchange.close)
            await exchange.wait_for(lambda: b"response.created" in exchange.content)
            exchange.disconnected.set()
            await exchange.finish()
        row = (await self.records())["records"][0]
        self.assertEqual((row["status"], row["outcome"]), (499, "cancelled"))
        self.assertIsNone(row["output_tokens"])
        self.assertIsNone(row["ttft_ms"])
        self.assertTrue(stream.closed.is_set())

    async def test_invalid_filter_inputs(self):
        await self.login()
        for query in ("?start=nan", "?end=inf", "?start=2&end=1", "?page=0", "?page_size=501", "?status=bad"):
            r = await self.client.get("/api/usage" + query)
            self.assertEqual(r.status_code, 422, r.text)
