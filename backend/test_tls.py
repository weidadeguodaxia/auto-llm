"""System CA and safe TLS failures; only synthetic certificates and local HTTP."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from backend.classification import ClassificationInput
from backend.decision_chain import run_decision_chain
from backend.jev import JevError, JevSettings, async_classify, classify
from backend.luna import LunaClassifier, LunaError, LunaSettings
from backend.proxy import BusinessProxy, ProxyError, ProxySettings
from backend.tls import is_certificate_error, system_ssl_context


def certificate_failure():
    # Match httpx/httpcore's wrapped exception chain, without trusting its text.
    certificate = ssl.SSLCertVerificationError(1, "synthetic-private-certificate-detail")
    inner = OSError("synthetic-private-transport-detail")
    inner.__cause__ = certificate
    outer = httpx.ConnectError("synthetic-private-network-detail")
    outer.__cause__ = inner
    return outer


def jev_response():
    return {"answers": {"route": {"type": "choice", "choice": "COMPLEX"}}}


def luna_response():
    return {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": '{"tier":"REASONING"}'}}]}


def business_response():
    return {"id": "resp_synthetic_tls", "object": "response", "status": "completed",
            "model": "upstream-sol", "output": [], "error": None}


class TLSHelperTests(unittest.TestCase):
    def test_system_defaults_keep_certificate_and_hostname_verification(self):
        # Use the actual OS defaults, not an assertion that merely mirrors kwargs.
        context = system_ssl_context()
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_certificate_detection_follows_cause_and_context_without_message_guessing(self):
        self.assertTrue(is_certificate_error(certificate_failure()))
        context_wrapper = httpx.ConnectError("generic")
        context_wrapper.__context__ = ssl.SSLCertVerificationError(1, "private")
        self.assertTrue(is_certificate_error(context_wrapper))
        self.assertFalse(is_certificate_error(httpx.ConnectError("CERTIFICATE_VERIFY_FAILED text only")))
        cycle = RuntimeError("private")
        cycle.__cause__ = cycle
        self.assertFalse(is_certificate_error(cycle))


class JevSyncTLSTests(unittest.TestCase):
    def setUp(self):
        self.settings = JevSettings(api_key="synthetic-jev-tls-key", base_url="https://jev.example.test")
        self.request = ClassificationInput(task="synthetic local TLS check")

    def test_sync_jev_passes_verified_context_without_proxy_or_redirect_changes(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        original = httpx.Client
        seen = []

        def client(**kwargs):
            seen.append(kwargs)
            self.assertIs(kwargs.get("verify"), context)
            self.assertIs(kwargs.get("trust_env"), False)
            self.assertIs(kwargs.get("follow_redirects"), False)
            return original(**kwargs)

        with patch("ssl.create_default_context", return_value=context), \
                patch("backend.jev.httpx.Client", side_effect=client):
            result = classify(self.settings, self.request,
                              transport=httpx.MockTransport(lambda _: httpx.Response(200, json=jev_response())))
        self.assertEqual(result.tier, "COMPLEX")
        self.assertEqual(len(seen), 1)

    def test_sync_jev_certificate_failure_has_safe_specific_code(self):
        def upstream(_):
            raise certificate_failure()

        with self.assertRaises(JevError) as raised:
            classify(self.settings, self.request, transport=httpx.MockTransport(upstream))
        self.assertEqual(raised.exception.code, "tls_certificate")
        self.assertNotIn("synthetic-private", str(raised.exception))
        self.assertNotIn(self.settings.api_key, str(raised.exception))


class AsyncAdapterTLSTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.request = ClassificationInput(task="synthetic local TLS check")
        self.jev = JevSettings(api_key="synthetic-jev-tls-key", base_url="https://jev.example.test")
        self.luna = LunaClassifier(LunaSettings(api_key="synthetic-luna-tls-key", base_url="https://luna.example.test"))
        self.settings = ProxySettings(base_url="https://business.example.test")

    async def test_async_adapters_pass_context_and_keep_transport_safety(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        original = httpx.AsyncClient
        seen = []

        def client(**kwargs):
            seen.append(kwargs)
            self.assertIs(kwargs.get("verify"), context)
            self.assertIs(kwargs.get("trust_env"), False)
            self.assertIs(kwargs.get("follow_redirects"), False)
            return original(**kwargs)

        with patch("ssl.create_default_context", return_value=context), \
                patch("httpx.AsyncClient", side_effect=client):
            await async_classify(self.jev, self.request,
                                 transport=httpx.MockTransport(lambda _: httpx.Response(200, json=jev_response())))
            await self.luna.classify(self.request,
                                    transport=httpx.MockTransport(lambda _: httpx.Response(200, json=luna_response())))
            proxy = BusinessProxy(self.settings, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"object": "list", "data": [{"id": "upstream-sol"}]})))
            self.assertEqual(await proxy.list_models(proxy.base_url("dev-auto"), "synthetic-business-tls-key"), {"upstream-sol"})
            proxy = BusinessProxy(self.settings, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=business_response())))
            await proxy.create_response(proxy.base_url("dev-auto"), "synthetic-business-tls-key",
                                        {"model": "upstream-sol", "input": "synthetic"}, "sol")
            proxy = BusinessProxy(self.settings, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"")))
            stream = await proxy.open_stream(proxy.base_url("dev-auto"), "synthetic-business-tls-key",
                                             {"model": "upstream-sol", "input": "synthetic", "stream": True}, "sol")
            await stream.aclose()
        self.assertEqual(len(seen), 5)

    async def test_classifier_certificate_failure_is_not_generic_network(self):
        def upstream(_):
            raise certificate_failure()

        for source, call in (
            ("jev", lambda: async_classify(self.jev, self.request, transport=httpx.MockTransport(upstream))),
            ("luna", lambda: self.luna.classify(self.request, transport=httpx.MockTransport(upstream))),
        ):
            with self.subTest(source=source), self.assertRaises((JevError, LunaError)) as raised:
                await call()
            self.assertEqual(raised.exception.code, "tls_certificate")
            self.assertNotIn("synthetic-private", str(raised.exception))

    async def test_proxy_certificate_failures_release_slots_without_retry(self):
        calls = []

        def upstream(request):
            calls.append(request)
            raise certificate_failure()

        proxy = BusinessProxy(self.settings, transport=httpx.MockTransport(upstream), max_concurrent=1)
        for stream in (False, True):
            with self.subTest(stream=stream), self.assertRaises(ProxyError) as raised:
                if stream:
                    await proxy.open_stream(proxy.base_url("dev-auto"), "synthetic-business-tls-key",
                                            {"model": "upstream-sol", "stream": True}, "sol")
                else:
                    await proxy.list_models(proxy.base_url("dev-auto"), "synthetic-business-tls-key")
            self.assertEqual((raised.exception.status_code, raised.exception.code), (502, "tls_certificate"))
            self.assertNotIn("synthetic-private", str(raised.exception))
            self.assertFalse(proxy._slots.locked())
        self.assertEqual(len(calls), 2)

    async def test_ca_context_failure_fails_closed_without_network_or_sensitive_error(self):
        calls = []

        def upstream(request):
            calls.append(request)
            return httpx.Response(200, json=luna_response())

        proxy = BusinessProxy(self.settings, transport=httpx.MockTransport(upstream))
        for name, call in (
            ("jev", lambda: async_classify(self.jev, self.request, transport=httpx.MockTransport(upstream))),
            ("luna", lambda: self.luna.classify(self.request, transport=httpx.MockTransport(upstream))),
            ("business", lambda: proxy.list_models(proxy.base_url("dev-auto"), "synthetic-business-tls-key")),
            ("stream", lambda: proxy.open_stream(proxy.base_url("dev-auto"), "synthetic-business-tls-key", {"stream": True}, "sol")),
        ):
            with self.subTest(name=name), patch("ssl.create_default_context", side_effect=OSError("synthetic-private-ca-path")):
                with self.assertRaises((JevError, LunaError, ProxyError)) as raised:
                    await call()
            self.assertEqual(raised.exception.code, "invalid_configuration")
            self.assertNotIn("synthetic-private", str(raised.exception))
        self.assertEqual(calls, [])

    async def test_stream_read_certificate_failure_is_a_safe_terminal_error(self):
        class FailedRead(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise certificate_failure()
                yield b""  # Defines an async iterator without producing data.

        proxy = BusinessProxy(self.settings, transport=httpx.MockTransport(lambda _:
            httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=FailedRead())), max_concurrent=1)
        stream = await proxy.open_stream(proxy.base_url("dev-auto"), "synthetic-business-tls-key", {"stream": True}, "sol")
        output = b"".join([part async for part in stream])
        self.assertIn(b'"code":"tls_certificate"', output)
        self.assertNotIn(b"synthetic-private", output)
        self.assertEqual((stream.outcome, stream.error_code), ("failed", "tls_certificate"))
        self.assertFalse(proxy._slots.locked())

    async def test_jev_certificate_failure_can_fall_back_to_luna(self):
        def failed(_):
            raise certificate_failure()

        async def jev(request):
            return await async_classify(self.jev, request, transport=httpx.MockTransport(failed))

        async def luna(request):
            return await self.luna.classify(request, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=luna_response())))

        result = await run_decision_chain(self.request, jev, luna)
        self.assertEqual((result.result.source, result.result.tier), ("luna", "REASONING"))
        self.assertEqual(result.failure_code, "tls_certificate")
        self.assertEqual([row["status"] for row in result.attempts], ["failed", "success"])
        self.assertEqual(result.attempts[0]["error_code"], "tls_certificate")
        self.assertNotIn("synthetic-private", repr(result))


@unittest.skipUnless(shutil.which("openssl"), "openssl required for synthetic local TLS certificates")
class LocalSystemCATests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="auto-llm-synthetic-tls-")
        cls.addClassCleanup(cls.directory.cleanup)
        root = Path(cls.directory.name)
        cls.ca = root / "ca.crt"
        key = root / "server.key"
        cert = root / "server.crt"

        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=root, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=Auto LLM Synthetic Test CA", "-keyout", "ca.key", "-out", "ca.crt",
                "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                "-keyout", "server.key", "-out", "server.csr")
        (root / "server.ext").write_text("subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n")
        openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", "1", "-extfile", "server.ext", "-out", "server.crt")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        try:
            cls.listener = socket.socket()
            cls.listener.bind(("127.0.0.1", 0))
        except PermissionError:
            if hasattr(cls, "listener"):
                cls.listener.close()
            raise unittest.SkipTest("sandbox blocks loopback sockets; run local test with permitted sockets")
        cls.listener.listen(5)
        cls.listener.settimeout(0.1)
        cls.port = cls.listener.getsockname()[1]
        cls.stopped = threading.Event()

        def serve():
            while not cls.stopped.is_set():
                try:
                    raw, _ = cls.listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                raw.settimeout(2)
                try:
                    with context.wrap_socket(raw, server_side=True) as connection:
                        connection.recv(4096)
                        connection.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except (OSError, ssl.SSLError):
                    raw.close()

        cls.thread = threading.Thread(target=serve, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.close_server)

    @classmethod
    def close_server(cls):
        cls.stopped.set()
        cls.listener.close()
        cls.thread.join(timeout=3)

    def request(self, context, hostname="localhost"):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as raw:
            with context.wrap_socket(raw, server_hostname=hostname) as connection:
                connection.sendall(b"GET /v1/models HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                return connection.recv(4096)

    def test_system_configured_ca_is_used_without_disabling_verification(self):
        # Override only this process's standard OpenSSL CA path. Do not install or
        # modify an OS certificate, and do not send an API credential.
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.ca)}):
            context = system_ssl_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIn(b"401 Unauthorized", self.request(context))

    def test_untrusted_synthetic_ca_is_rejected(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.request(context)

    def test_trusted_ca_does_not_disable_hostname_validation(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.ca)}):
            context = system_ssl_context()
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.request(context, hostname="wrong-host.example.test")


if __name__ == "__main__":
    unittest.main()
