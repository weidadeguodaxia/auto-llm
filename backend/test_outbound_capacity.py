"""Queue and connection-reuse tests with synthetic requests/local loopback only."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx
from backend.outbound import Admission, AdmissionBusy, TransportPool
from backend.proxy import BusinessProxy, ProxySettings, ProxyError
from backend.jev import async_classify, JevSettings
from backend.luna import LunaClassifier, LunaSettings
from backend.classification import ClassificationInput
from backend.test_live_chain import jev_answer, luna_answer


class TransportPoolSettingsTests(unittest.TestCase):
    def test_defaults_and_capacity_cap(self):
        with patch.dict(os.environ, {}, clear=True):
            pool = TransportPool(256)
            self.assertEqual((pool.keepalive_connections, pool.keepalive_expiry), (64, 30))
            self.assertEqual(TransportPool(16).keepalive_connections, 16)

    def test_configured_limits_reach_transport_without_enabling_retries(self):
        with patch.dict(os.environ, {
            "AUTO_LLM_HTTP_MAX_KEEPALIVE_CONNECTIONS": "100",
            "AUTO_LLM_HTTP_KEEPALIVE_EXPIRY_SECONDS": "12.5",
        }, clear=True), patch("backend.outbound.httpx.AsyncHTTPTransport") as factory:
            pool = TransportPool(32)
            first = pool.borrow(lambda: "synthetic-tls-context")
            second = pool.borrow(lambda: self.fail("pool must not be recreated"))
            limits = factory.call_args.kwargs["limits"]
            self.assertEqual(limits.max_connections, 32)
            self.assertEqual(limits.max_keepalive_connections, 32)
            self.assertEqual(limits.keepalive_expiry, 12.5)
            self.assertEqual(factory.call_args.kwargs["retries"], 0)
            self.assertFalse(factory.call_args.kwargs["trust_env"])
            self.assertIs(first.transport, second.transport)
            factory.assert_called_once()

    def test_zero_disables_idle_reuse(self):
        with patch.dict(os.environ, {
            "AUTO_LLM_HTTP_MAX_KEEPALIVE_CONNECTIONS": "0",
            "AUTO_LLM_HTTP_KEEPALIVE_EXPIRY_SECONDS": "0",
        }, clear=True):
            pool = TransportPool(256)
            self.assertEqual((pool.keepalive_connections, pool.keepalive_expiry), (0, 0))

    def test_invalid_environment_fails_closed(self):
        cases = {
            "AUTO_LLM_HTTP_MAX_KEEPALIVE_CONNECTIONS": ("-1", "1.5", "nan", "true"),
            "AUTO_LLM_HTTP_KEEPALIVE_EXPIRY_SECONDS": ("-1", "nan", "inf", "true"),
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}, clear=True):
                    with self.assertRaises(RuntimeError):
                        TransportPool(256)


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_in_order_and_cancelled_waiter_does_not_leak_slot(self):
        gate=Admission(1,waiting=2,timeout=.5)
        await gate.acquire()
        order=[]
        async def work(i):
            async with gate:order.append(i)
        first=asyncio.create_task(work(1));second=asyncio.create_task(work(2))
        await asyncio.sleep(0)
        self.assertEqual(gate.status()['queued'],2)
        with self.assertRaises(AdmissionBusy):await gate.acquire()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):await first
        gate.release()
        await second
        self.assertEqual(order,[2]);self.assertEqual(gate.status()['active'],0)
        self.assertEqual(gate.status()['queued'],0)

    async def test_queue_timeout_does_not_issue_network_or_leak(self):
        gate=Admission(1,waiting=1,timeout=.02)
        await gate.acquire()
        with self.assertRaises(AdmissionBusy):await gate.acquire()
        self.assertEqual(gate.status()['queued'],0)
        gate.release()
        async with gate:pass

    async def test_jev_and_luna_wait_instead_of_short_circuiting(self):
        request=ClassificationInput(task='synthetic')
        for source in ('jev','luna'):
            with self.subTest(source=source):
                gate=Admission(1,waiting=2,timeout=1)
                entered,release=asyncio.Event(),asyncio.Event()
                calls=[]
                async def handler(req):
                    calls.append(req)
                    if len(calls)==1:
                        entered.set();await release.wait()
                    return httpx.Response(200,json=jev_answer() if source=='jev' else luna_answer())
                if source=='jev':
                    settings=JevSettings(api_key='synthetic',base_url='https://jev.example.test')
                    operation=lambda:async_classify(settings,request,transport=httpx.MockTransport(handler))
                else:
                    classifier=LunaClassifier(LunaSettings(api_key='synthetic',base_url='https://luna.example.test'),admission=gate)
                    operation=lambda:classifier.classify(request,transport=httpx.MockTransport(handler))
                with patch('backend.jev._admission',gate):
                    first=asyncio.create_task(operation());await entered.wait()
                    second=asyncio.create_task(operation());await asyncio.sleep(.01)
                    self.assertEqual(len(calls),1)
                    release.set();result=await asyncio.gather(first,second)
                self.assertEqual(len(calls),2)
                self.assertTrue(all(r.tier=='COMPLEX' for r in result))


class ConnectionPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuses_socket_without_reusing_auth_or_cookies(self):
        connections=[];seen=[];handlers=set()
        async def handle(reader,writer):
            task=asyncio.current_task();handlers.add(task);connections.append(writer)
            try:
                while True:
                    try:headers=await reader.readuntil(b'\r\n\r\n')
                    except asyncio.IncompleteReadError:break
                    lines=headers.decode().split('\r\n')
                    values=dict(line.split(': ',1) for line in lines[1:] if ': ' in line)
                    await reader.readexactly(int(values.get('Content-Length','0')))
                    seen.append({k.lower():v for k,v in values.items()})
                    body=json.dumps({'object':'list','data':[]}).encode()
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nSet-Cookie: upstream_session=private\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
                    await writer.drain()
            finally:
                writer.close();await writer.wait_closed();handlers.discard(task)
        server=await asyncio.start_server(handle,'127.0.0.1',0)
        self.addAsyncCleanup(server.wait_closed);self.addCleanup(server.close)
        url=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
        proxy=BusinessProxy(ProxySettings(),max_concurrent=2)
        try:
            for key in ('synthetic-a','synthetic-b','synthetic-a'):
                bound=proxy.for_provider(url)
                await bound.list_models(bound.base_url('x'),key)
            self.assertEqual(len(connections),1)
            self.assertEqual([r['authorization'] for r in seen],['Bearer synthetic-a','Bearer synthetic-b','Bearer synthetic-a'])
            self.assertTrue(all('cookie' not in r for r in seen))
        finally:
            await proxy.aclose()
            if handlers:await asyncio.gather(*handlers)

    async def test_provider_snapshots_share_bounded_queue(self):
        entered,release=asyncio.Event(),asyncio.Event();calls=[]
        async def handler(request):
            calls.append(request)
            if len(calls)==1:entered.set();await release.wait()
            return httpx.Response(200,json={'object':'list','data':[]})
        proxy=BusinessProxy(ProxySettings(),transport=httpx.MockTransport(handler),max_concurrent=1,max_waiting=1,queue_timeout=.5)
        alpha=proxy.for_provider('https://alpha.example.test');beta=proxy.for_provider('https://beta.example.test')
        first=asyncio.create_task(alpha.list_models(alpha.base_url('x'),'synthetic-a'))
        await entered.wait()
        second=asyncio.create_task(beta.list_models(beta.base_url('x'),'synthetic-b'))
        await asyncio.sleep(.01)
        with self.assertRaises(ProxyError) as caught:await beta.list_models(beta.base_url('x'),'synthetic-c')
        self.assertEqual(caught.exception.code,'busy')
        release.set();await asyncio.gather(first,second)
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[1].url.host,'beta.example.test')
        self.assertEqual(proxy.admission.status()['active'],0)
