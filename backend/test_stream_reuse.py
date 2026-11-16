"""Real HTTP/1.1 sockets on loopback only; no credentials or model services."""
import asyncio
import unittest
from unittest.mock import patch

from backend.proxy import BusinessProxy, ProxyError, ProxySettings
from backend.test_streaming import terminal


class LoopbackSSE:
    def __init__(self, *, chunked=True, finish=True, tail=b"", close=False):
        self.chunked, self.tail, self.close = chunked, tail, close
        self.finish = asyncio.Event()
        if finish:
            self.finish.set()
        self.requests = []
        self.connections = []
        self.tasks = set()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *args):
        self.server.close()
        await self.server.wait_closed()
        self.finish.set()
        for writer in self.connections:
            writer.close()
        if self.tasks:
            await asyncio.gather(*list(self.tasks))

    async def handle(self, reader, writer):
        self.connections.append(writer)
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n\r\n")
                headers = dict(line.split(":", 1) for line in raw.decode().split("\r\n")[1:] if ":" in line)
                headers = {key.lower(): value.strip() for key, value in headers.items()}
                await reader.readexactly(int(headers.get("content-length", 0)))
                self.requests.append(headers)
                body = terminal()
                head = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                        b"Set-Cookie: synthetic_session=private\r\n")
                if self.close:
                    head += b"Connection: close\r\n"
                if self.chunked:
                    writer.write(head + b"Transfer-Encoding: chunked\r\n\r\n")
                    writer.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                else:
                    writer.write(head + f"Content-Length: {len(body) + len(self.tail)}\r\n\r\n".encode() + body)
                await writer.drain()
                await self.finish.wait()
                if self.chunked:
                    if self.tail:
                        writer.write(f"{len(self.tail):x}\r\n".encode() + self.tail + b"\r\n")
                    writer.write(b"0\r\n\r\n")
                else:
                    writer.write(self.tail)
                await writer.drain()
                if self.close:
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self.tasks.discard(task)


class StreamReuseTests(unittest.IsolatedAsyncioTestCase):
    def proxy(self):
        proxy = BusinessProxy(ProxySettings(), max_concurrent=1, queue_timeout=0)
        self.addAsyncCleanup(proxy.aclose)
        return proxy

    async def open(self, proxy, upstream, key="synthetic-a"):
        bound = proxy.for_provider(upstream.url)
        return await bound.open_stream(
            bound.base_url("synthetic"), key,
            {"model": "synthetic", "input": "synthetic", "stream": True}, "public")

    async def consume(self, proxy, upstream, key="synthetic-a"):
        stream = await self.open(proxy, upstream, key)
        body = b"".join([part async for part in stream])
        self.assertIn(b"response.completed", body)
        self.assertEqual(stream.outcome, "completed")
        self.assertEqual(proxy.admission.status()["active"], 0)
        return body

    async def test_completed_streams_reuse_socket_without_auth_or_cookie_leak(self):
        for chunked in (False, True):
            with self.subTest(chunked=chunked):
                async with LoopbackSSE(chunked=chunked) as upstream:
                    proxy = self.proxy()
                    for key in ("synthetic-a", "synthetic-b", "synthetic-a"):
                        await self.consume(proxy, upstream, key)
                    self.assertEqual(len(upstream.connections), 1)
                    self.assertEqual(len(upstream.requests), 3)
                    self.assertEqual([r["authorization"] for r in upstream.requests],
                                     ["Bearer synthetic-a", "Bearer synthetic-b", "Bearer synthetic-a"])
                    self.assertTrue(all("cookie" not in r for r in upstream.requests))
                    await proxy.aclose()

    async def test_small_compatibility_tail_is_drained_not_forwarded(self):
        async with LoopbackSSE(tail=b"data: [DONE]\n\n") as upstream:
            proxy = self.proxy()
            for _ in range(2):
                body = await self.consume(proxy, upstream)
                self.assertNotIn(b"[DONE]", body)
            self.assertEqual(len(upstream.connections), 1)
            await proxy.aclose()

    async def test_terminal_delivered_and_slot_retained_until_eof(self):
        async with LoopbackSSE(finish=False) as upstream:
            proxy = self.proxy()
            stream = await self.open(proxy, upstream)
            self.assertIn(b"response.completed", await asyncio.wait_for(anext(stream), .5))
            self.assertEqual(proxy.admission.status()["active"], 1)
            with self.assertRaises(ProxyError) as caught:
                await self.open(proxy, upstream)
            self.assertEqual(caught.exception.code, "busy")
            self.assertEqual(len(upstream.requests), 1)
            upstream.finish.set()
            with self.assertRaises(StopAsyncIteration):
                await asyncio.wait_for(anext(stream), .5)
            await self.consume(proxy, upstream)
            self.assertEqual(len(upstream.connections), 1)
            await proxy.aclose()

    async def test_stalled_eof_closes_socket_without_replay(self):
        async with LoopbackSSE(finish=False) as upstream:
            proxy = self.proxy()
            stream = await self.open(proxy, upstream)
            self.assertIn(b"response.completed", await anext(stream))
            with self.assertRaises(StopAsyncIteration):
                await asyncio.wait_for(anext(stream), .5)
            self.assertEqual(stream.outcome, "completed")
            self.assertIsNone(stream.error_code)
            self.assertEqual(proxy.admission.status()["active"], 0)
            self.assertEqual(len(upstream.requests), 1)
            upstream.finish.set()
            await self.consume(proxy, upstream)
            self.assertEqual(len(upstream.connections), 2)
            self.assertEqual(len(upstream.requests), 2)
            await proxy.aclose()

    async def test_cancel_during_cleanup_closes_socket_and_releases_slot(self):
        async with LoopbackSSE(finish=False) as upstream:
            proxy = self.proxy()
            stream = await self.open(proxy, upstream)
            await anext(stream)
            cleanup = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            cleanup.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cleanup
            await stream.aclose()
            self.assertEqual(proxy._slots._value, 1)
            upstream.finish.set()
            await self.consume(proxy, upstream)
            self.assertEqual(len(upstream.connections), 2)
            self.assertEqual(len(upstream.requests), 2)
            await proxy.aclose()

    async def test_excessive_tail_discards_connection_without_extra_events(self):
        async with LoopbackSSE(tail=b"x" * 1024) as upstream:
            proxy = self.proxy()
            with patch("backend.streaming._DRAIN_MAX_BYTES", 64):
                for _ in range(2):
                    body = await self.consume(proxy, upstream)
                    self.assertNotIn(b"x" * 64, body)
            self.assertEqual(len(upstream.connections), 2)
            self.assertEqual(len(upstream.requests), 2)
            await proxy.aclose()

    async def test_upstream_connection_close_allows_next_new_request(self):
        async with LoopbackSSE(close=True) as upstream:
            proxy = self.proxy()
            for _ in range(2):
                await self.consume(proxy, upstream)
            self.assertEqual(len(upstream.connections), 2)
            self.assertEqual(len(upstream.requests), 2)
            await proxy.aclose()
