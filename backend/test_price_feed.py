"""Consumer contract: real Ed25519 verification, ephemeral keys and no network."""
import asyncio
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend import price_catalog_format as fmt, price_feed


def public_b64(key):
    return base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")


def catalog(at="2026-11-18T00:00:00Z", rate=1):
    text = dict(input=rate, cached_input=None, output=2, cache_write=None, cache_write_30m=None, cache_write_12h=None)
    doc = {**fmt.FIXED, "collected_at": at, "models": {"sample": text}, "long_context_models": {},
           "image_models": {"image-test": {"text": {"input": 1, "cached_input": None, "output": None},
                                           "image": {"input": None, "cached_input": None, "output": 3}}},
           "image_price_note": "offline fixture"}
    return {**doc, "version": fmt.content_version(doc)}


def envelope(doc, key):
    signature = base64.b64encode(key.sign(fmt.signing_bytes(doc))).decode("ascii")
    return json.dumps({"document": doc, "signature": signature}).encode()


class FeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "price-catalog.pub"
        self.path.write_text(public_b64(self.key) + "\n", encoding="ascii")
        self.enterContext(patch.object(price_feed, "PUBLIC_KEY_PATH", self.path))
        self.calls = []

    async def fetch(self, response):
        def handler(request):
            self.calls.append(request)
            self.assertEqual(str(request.url), "https://gitea.ddww.tech/guoyi/auto-llm/raw/branch/main/prices/openai-standard.json")
            self.assertEqual(request.method, "GET")
            self.assertFalse({"authorization", "cookie", "proxy-authorization", "x-api-key"} & request.headers.keys())
            self.assertEqual(request.headers["accept-encoding"], "identity")
            return response
        return await price_feed.fetch_prices(transport=httpx.MockTransport(handler))

    async def test_only_packaged_key_can_authenticate_envelope(self):
        doc = catalog()
        signed = envelope(doc, self.key)
        self.assertEqual(await self.fetch(httpx.Response(200, content=signed)), doc)
        tampered = json.loads(signed)
        tampered["document"] = catalog(rate=8)  # valid content hash; stale signature
        for raw in (json.dumps(tampered).encode(), envelope(doc, Ed25519PrivateKey.generate()), b"PRIVATE"):
            with self.assertRaisesRegex(ValueError, "^价格目录下载或验签失败$"):
                await self.fetch(httpx.Response(200, content=raw))
        self.path.unlink()
        with self.assertRaises(ValueError):
            await self.fetch(httpx.Response(200, content=signed))
        self.assertEqual(len(self.calls), 4)

    async def test_reject_redirect_encoding_and_oversize_before_verification(self):
        responses = [
            httpx.Response(302, headers={"location": "https://elsewhere.invalid/PRIVATE"}),
            httpx.Response(206, content=b"part"),
            httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"compressed")),
            httpx.Response(200, headers={"content-length": "9"}, stream=httpx.ByteStream(b"x")),
            httpx.Response(200, stream=httpx.ByteStream(b"x" * 9)),
            httpx.Response(200, headers={"content-length": "8"}, stream=httpx.ByteStream(b"x")),
        ]
        with patch.object(price_feed, "MAX_FEED_BYTES", 8), patch.object(price_feed, "verify_envelope") as verify:
            for response in responses:
                with self.assertRaisesRegex(ValueError, "^价格目录下载或验签失败$"):
                    await self.fetch(response)
            verify.assert_not_called()
        self.assertEqual(len(self.calls), len(responses))

    async def test_deadline_and_cancellation(self):
        started = asyncio.Event()
        async def stall(_):
            started.set()
            await asyncio.Event().wait()
        transport = httpx.MockTransport(stall)
        with patch.object(price_feed, "FETCH_SECONDS", .05), self.assertRaises(ValueError):
            await asyncio.wait_for(price_feed.fetch_prices(transport=transport), 2)
        started.clear()
        task = asyncio.create_task(price_feed.fetch_prices(transport=transport))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
