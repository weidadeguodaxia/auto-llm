"""Anonymous, manual download of the signed price catalogue. No business credentials."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from backend.price_catalog_format import verify_envelope
from backend.tls import system_ssl_context

FEED_URL = "https://gitea.ddww.tech/guoyi/auto-llm/raw/branch/main/prices/openai-standard.json"
PUBLIC_KEY_PATH = Path(__file__).with_name("price-catalog.pub")
MAX_FEED_BYTES = 2_000_000
FETCH_SECONDS = 20


async def fetch_prices(*, transport=None):
    try:
        # Never bootstrap trust from the feed or load a key from operator credentials.
        public_key = PUBLIC_KEY_PATH.read_text(encoding="ascii").strip()
        if not public_key:
            raise ValueError
        async with asyncio.timeout(FETCH_SECONDS), httpx.AsyncClient(
            verify=system_ssl_context(), trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(10), transport=transport,
        ) as client:
            async with client.stream("GET", FEED_URL, headers={
                "Accept": "application/json, text/plain, application/octet-stream",
                "Accept-Encoding": "identity",
            }) as response:
                if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError
                length = response.headers.get("content-length")
                if length is not None and (not length.isascii() or not length.isdecimal() or int(length) > MAX_FEED_BYTES):
                    raise ValueError
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(chunk) > MAX_FEED_BYTES - len(data):
                        raise ValueError
                    data.extend(chunk)
                if length is not None and len(data) != int(length):
                    raise ValueError
        return verify_envelope(bytes(data), public_key)
    except Exception:
        # No remote response, signature, filesystem path or arbitrary exception in errors.
        raise ValueError("价格目录下载或验签失败") from None
