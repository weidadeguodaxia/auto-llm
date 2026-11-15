import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

from backend.security import ADMIN_COOKIE, Security, SecuritySettings, load_security_settings, make_password_hash


def request(method="GET", token=None, csrf=None, origin=None, key=None, client="127.0.0.1", **headers):
    values = {"host": "console.example.test"}
    if token is not None:
        values["cookie"] = f"{ADMIN_COOKIE}={token}"
    if csrf is not None:
        values["x-csrf-token"] = csrf
    if origin is not None:
        values["origin"] = origin
    if key is not None:
        values["authorization"] = f"Bearer {key}"
    values.update(headers)
    return Request({"type": "http", "http_version": "1.1", "method": method,
                    "scheme": "https", "server": ("console.example.test", 443),
                    "client": (client, 23456), "path": "/api/config", "query_string": b"",
                    "headers": [(name.encode(), value.encode()) for name, value in values.items()]})


class SecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "synthetic-admin-password"
        cls.password_hash = make_password_hash(cls.password)

    def setUp(self):
        self.security = Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))

    def assert_http(self, status, action):
        with self.assertRaises(HTTPException) as raised:
            action()
        self.assertEqual(raised.exception.status_code, status)
        return raised.exception

    def login(self):
        return self.security.login(request("POST", origin="https://console.example.test"), self.password)

    def test_environment_is_process_only_and_safe_defaults(self):
        with patch.dict("os.environ", {}, clear=True):
            settings = load_security_settings()
            self.assertEqual(settings.mode, "demo")
            self.assertTrue(settings.cookie_secure)
        with patch.dict("os.environ", {"AUTO_LLM_MODE": "managed", "AUTO_LLM_COOKIE_SECURE": "false",
                                       "AUTO_LLM_ADMIN_PASSWORD_HASH": self.password_hash}, clear=True):
            settings = load_security_settings()
            self.assertFalse(settings.cookie_secure)
            self.assertEqual(settings.admin_password_hash, self.password_hash)
            self.assertNotIn(self.password_hash, repr(settings))
        for name, value in [("AUTO_LLM_MODE", "unknown"), ("AUTO_LLM_COOKIE_SECURE", "unknown")]:
            with patch.dict("os.environ", {name: value}, clear=True), self.assertRaises(ValueError):
                load_security_settings()

    def test_password_hash_is_salted_and_no_plaintext_is_retained(self):
        second = make_password_hash(self.password)
        self.assertTrue(self.password_hash.startswith("pbkdf2_sha256$600000$"))
        self.assertNotEqual(second, self.password_hash)
        self.assertNotIn(self.password, self.password_hash)
        for invalid in ["", "  ", "x" * 4097, "\ud800"]:
            with self.assertRaises(ValueError):
                make_password_hash(invalid)

    def test_managed_unconfigured_or_invalid_hash_fails_closed(self):
        for value in ["", "not-a-valid-hash", "pbkdf2_sha256$999999999999$" + "a" * 32 + "$" + "b" * 64]:
            security = Security(SecuritySettings(mode="managed", admin_password_hash=value))
            status = security.status(request())
            self.assertFalse(status["configured"])
            self.assertFalse(status["authenticated"])
            self.assertIsNone(status["csrf_token"])
            self.assert_http(503, lambda: security.require_admin(request()))
            self.assert_http(503, lambda: security.login(request("POST"), self.password))

    def test_anonymous_admin_is_denied_and_has_no_csrf(self):
        self.assert_http(401, lambda: self.security.require_admin(request()))
        self.assertEqual(self.security.status(request()), {
            "mode": "managed", "configured": True, "authenticated": False, "csrf_token": None})

    def test_login_logout_and_session_rotation(self):
        token, csrf = self.login()
        self.assertNotEqual(token, csrf)
        self.assertNotIn(token, self.security._sessions)
        status = self.security.status(request(token=token))
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["csrf_token"], csrf)
        self.assertNotIn(token, json.dumps(status))
        self.assertNotIn(self.password_hash, json.dumps(status))
        self.security.require_admin(request(token=token))
        self.security.require_admin(request("PUT", token=token, csrf=csrf))
        new_token, new_csrf = self.security.login(request("POST", token=token), self.password)
        self.assertNotEqual(new_csrf, csrf)
        self.assert_http(401, lambda: self.security.require_admin(request(token=token)))
        self.security.logout(request("POST", token=new_token, csrf=new_csrf))
        self.assert_http(401, lambda: self.security.require_admin(request(token=new_token)))

    def test_wrong_password_never_echoes_credentials(self):
        error = self.assert_http(401, lambda: self.security.login(request("POST"), "wrong-sensitive-password"))
        self.assertNotIn("sensitive", str(error.detail))
        self.assertNotIn(self.password_hash, str(error.detail))

    def test_cross_site_login_and_admin_operations_are_denied(self):
        for origin in ["https://evil.example.test", "http://console.example.test",
                       "https://console.example.test:444", "null", "https://u:p@console.example.test",
                       "https://console.example.test?secret=value", "https://console.example.test/path"]:
            with self.subTest(origin=origin):
                self.assert_http(403, lambda: self.security.login(request("POST", origin=origin), self.password))
        token, csrf = self.login()
        self.assert_http(403, lambda: self.security.require_admin(request(
            "PUT", token=token, csrf=csrf, origin="https://evil.example.test")))
        self.assert_http(403, lambda: self.security.status(request(token=token, origin="https://evil.example.test")))
        self.assert_http(403, lambda: self.security.login(request("POST", **{"sec-fetch-site": "cross-site"}), self.password))
        self.security.require_admin(request("PUT", token=token, csrf=csrf, origin="https://console.example.test:443"))

    def test_csrf_is_mandatory_and_bound_to_each_session(self):
        token, csrf = self.login()
        other_token, other_csrf = self.login()
        for supplied in [None, "invalid", other_csrf]:
            with self.subTest(supplied=supplied):
                self.assert_http(403, lambda: self.security.require_admin(request("PUT", token=token, csrf=supplied)))
        self.security.require_admin(request("PUT", token=token, csrf=csrf))
        self.security.require_admin(request("PUT", token=other_token, csrf=other_csrf))

    def test_idle_expiration_and_activity_extension(self):
        with patch("backend.security.time.monotonic", return_value=100):
            token, _ = self.login()
        with patch("backend.security.time.monotonic", return_value=1899):
            self.security.require_admin(request(token=token))
        with patch("backend.security.time.monotonic", return_value=3699):
            self.assert_http(401, lambda: self.security.require_admin(request(token=token)))
        self.assertEqual(len(self.security._sessions), 0)

    def test_absolute_expiration_despite_activity(self):
        self.security = Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash,
                                                  session_ttl_seconds=10, idle_seconds=20))
        with patch("backend.security.time.monotonic", return_value=100):
            token, _ = self.login()
        with patch("backend.security.time.monotonic", return_value=109):
            self.security.require_admin(request(token=token))
        with patch("backend.security.time.monotonic", return_value=110):
            self.assert_http(401, lambda: self.security.require_admin(request(token=token)))

    def test_sessions_are_bounded_and_instances_are_isolated(self):
        with patch("backend.security._MAX_SESSIONS", 2):
            first, _ = self.login()
            self.login()
            current, _ = self.login()
        self.assertEqual(len(self.security._sessions), 2)
        self.assert_http(401, lambda: self.security.require_admin(request(token=first)))
        self.security.require_admin(request(token=current))
        another = Security(self.security.settings)
        self.assert_http(401, lambda: another.require_admin(request(token=current)))

    def test_proxy_requires_its_own_bearer_key_and_never_uses_admin_cookie(self):
        token, _ = self.login()
        self.assert_http(401, lambda: self.security.proxy_context(request(token=token)))
        self.assert_http(401, lambda: self.security.proxy_context(request(authorization="Basic wrong")))
        first = self.security.proxy_context(request(key="synthetic-upstream-key-a"))
        repeated = self.security.proxy_context(request(key="synthetic-upstream-key-a"))
        second = self.security.proxy_context(request(key="synthetic-upstream-key-b"))
        self.assertEqual(first.api_key, "synthetic-upstream-key-a")
        self.assertEqual(first.identity, repeated.identity)
        self.assertNotEqual(first.identity, second.identity)
        self.assertNotIn(first.api_key, first.identity)
        self.assertNotIn(first.api_key, repr(first))
        another = Security(self.security.settings)
        self.assertNotEqual(first.identity, another.proxy_context(request(key=first.api_key)).identity)
        self.assert_http(401, lambda: self.security.require_admin(request(key=first.api_key)))

    def test_demo_preserves_explicit_unprotected_behavior(self):
        demo = Security(SecuritySettings())
        demo.require_admin(request("PUT"))
        self.assertTrue(demo.status(request())["authenticated"])
        self.assertEqual(demo.proxy_context(request()).api_key, "")
        self.assertEqual(demo.proxy_context(request()).identity, "demo")
        self.assert_http(409, lambda: demo.login(request("POST"), self.password))

    def test_login_rate_limit_cools_down_and_success_clears_failures(self):
        with patch("backend.security.hashlib.pbkdf2_hmac", return_value=b"bad"):
            with patch("backend.security.time.monotonic", return_value=100):
                for _ in range(10):
                    self.assert_http(401, lambda: self.security.login(request("POST"), "wrong"))
                self.assert_http(429, lambda: self.security.login(request("POST"), "wrong"))
            with patch("backend.security.time.monotonic", return_value=161):
                self.assert_http(401, lambda: self.security.login(request("POST"), "wrong"))
        self.login()
        self.assertEqual(self.security._login_failures, {})

    def test_login_attempt_bookkeeping_is_bounded(self):
        with patch("backend.security._MAX_LOGIN_SOURCES", 2), patch("backend.security.hashlib.pbkdf2_hmac", return_value=b"bad"):
            for client in ["one", "two", "three"]:
                self.assert_http(401, lambda: self.security.login(request("POST", client=client), "wrong"))
        self.assertEqual(len(self.security._login_failures), 2)

    def test_password_work_is_bounded(self):
        self.security._password_slots.acquire()
        self.security._password_slots.acquire()
        try:
            self.assert_http(429, lambda: self.login())
        finally:
            self.security._password_slots.release()
            self.security._password_slots.release()


if __name__ == "__main__":
    unittest.main()
