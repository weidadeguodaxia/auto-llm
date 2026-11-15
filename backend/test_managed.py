"""Integration coverage for managed mode; all secrets and databases are synthetic."""
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi.testclient import TestClient

from backend.config_store import ConfigStore
from backend.access_store import AccessStore
from backend.jev import JevSettings
from backend.luna import LunaClassifier, LunaSettings
from backend.proxy import BusinessProxy, ProxySettings
from backend.security import ADMIN_COOKIE, Security, SecuritySettings, make_password_hash

# A standalone test import must not read the real .env or use process security settings.
with patch("backend.jev.dotenv_values", return_value={}), \
        patch.dict(os.environ, {}, clear=True):
    from backend import main


class ManagedApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "synthetic-admin-password"
        cls.password_hash = make_password_hash(cls.password)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "config.sqlite3"
        self.store = ConfigStore(self.path)
        self.addCleanup(self.store.close)
        self.original = main.CONFIG.model_copy(deep=True)
        self.original_rubrics = deepcopy(main._rubric_versions)
        self.addCleanup(setattr, main, "CONFIG", self.original)
        self.addCleanup(setattr, main, "_rubric_versions", self.original_rubrics)
        self.store.save(self.original.model_dump(), expected_revision=0)
        self.security = Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))
        for name, value in [("SECURITY", self.security), ("CONFIG_STORE", self.store), ("_CONFIG_REVISION", -1),
                            ("PROXY", BusinessProxy(ProxySettings())),
                            ("JEV_SETTINGS", JevSettings()), ("LUNA_CLASSIFIER", LunaClassifier(LunaSettings()))]:
            active = patch.object(main, name, value)
            active.start()
            self.addCleanup(active.stop)
        self.client = TestClient(main.app, base_url="https://testserver")
        self.addCleanup(self.client.close)

    def login(self, client=None):
        client = client or self.client
        response = client.post("/api/auth/login", json={"password": self.password},
                               headers={"Origin": "https://testserver"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["csrf_token"]

    def current(self, client=None):
        response = (client or self.client).get("/api/config")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json(), response.headers["etag"]

    def test_admin_login_cookie_logout_and_no_cache(self):
        status = self.client.get("/api/auth/status")
        self.assertEqual(status.json(), {"mode": "managed", "configured": True,
                                        "authenticated": False, "csrf_token": None})
        self.assertEqual(status.headers["cache-control"], "no-store")
        response = self.client.post("/api/auth/login", json={"password": self.password})
        self.assertEqual(response.status_code, 200)
        cookie = response.headers["set-cookie"].lower()
        for attribute in [ADMIN_COOKIE, "httponly", "secure", "samesite=strict", "path=/"]:
            self.assertIn(attribute, cookie)
        self.assertNotIn(self.password, response.text)
        self.assertNotIn(self.password_hash, response.text)
        csrf = response.json()["csrf_token"]
        self.assertEqual(self.client.get("/api/auth/status").json()["csrf_token"], csrf)
        denied = self.client.post("/api/auth/logout")
        self.assertEqual(denied.status_code, 403)
        logout = self.client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
        self.assertEqual(logout.status_code, 200)
        self.assertFalse(logout.json()["authenticated"])
        self.assertEqual(self.client.get("/api/config").status_code, 401)

    def test_unauthenticated_admin_endpoints_and_wrong_password_are_safe(self):
        for path in ["/api/config", "/api/config/revisions", "/api/decision-settings"]:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.post("/api/route-preview", json={"input": "example"}).status_code, 401)
        bad = "synthetic-wrong-secret"
        response = self.client.post("/api/auth/login", json={"password": bad})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(bad, response.text)
        self.assertNotIn(self.password_hash, response.text)

    def test_cross_origin_and_wrong_session_csrf_are_rejected(self):
        self.assertEqual(self.client.post("/api/auth/login", json={"password": self.password},
                                          headers={"Origin": "https://other.example"}).status_code, 403)
        csrf = self.login()
        other = TestClient(main.app, base_url="https://testserver")
        self.addCleanup(other.close)
        other_csrf = self.login(other)
        config, etag = self.current()
        for headers in [{}, {"X-CSRF-Token": "wrong"}, {"X-CSRF-Token": other_csrf},
                        {"X-CSRF-Token": csrf, "Origin": "https://other.example"}]:
            with self.subTest(headers=headers):
                response = self.client.put("/api/config", json=config,
                                           headers={"If-Match": etag, **headers})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.store.revision, 1)

    def test_config_save_requires_current_etag_and_invalid_save_is_atomic(self):
        csrf = self.login()
        config, etag = self.current()
        self.assertEqual(etag, '"1"')
        config["policies"][0]["name"] = "synthetic-update"
        headers = {"X-CSRF-Token": csrf}
        self.assertEqual(self.client.put("/api/config", json=config, headers=headers).status_code, 428)
        self.assertEqual(self.client.put("/api/config", json=config,
                                         headers={**headers, "If-Match": '"0"'}).status_code, 409)
        invalid = deepcopy(config)
        invalid["policies"][0]["final_default"] = "missing-model"
        self.assertEqual(self.client.put("/api/config", json=invalid,
                                         headers={**headers, "If-Match": etag}).status_code, 422)
        self.assertEqual(self.store.revision, 1)
        self.assertEqual(self.current()[0], self.original.model_dump())
        saved = self.client.put("/api/config", json=config, headers={**headers, "If-Match": etag})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.headers["etag"], '"2"')
        self.assertEqual(self.current()[0]["policies"][0]["name"], "synthetic-update")

    def test_two_admin_windows_prevent_lost_updates(self):
        other = TestClient(main.app, base_url="https://testserver")
        self.addCleanup(other.close)
        csrf_a, csrf_b = self.login(), self.login(other)
        config_a, etag_a = self.current()
        config_b, etag_b = self.current(other)
        self.assertEqual(etag_a, etag_b)
        config_a["policies"][0]["name"] = "first administrator"
        config_b["policies"][0]["name"] = "second administrator"
        saved = self.client.put("/api/config", json=config_a,
                                headers={"X-CSRF-Token": csrf_a, "If-Match": etag_a})
        self.assertEqual(saved.status_code, 200)
        stale = other.put("/api/config", json=config_b,
                          headers={"X-CSRF-Token": csrf_b, "If-Match": etag_b})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.current(other)[0]["policies"][0]["name"], "first administrator")
        self.assertEqual(self.store.revision, 2)

    def test_external_connection_updates_refresh_config_and_etag_together(self):
        csrf = self.login()
        before, etag = self.current()
        external = ConfigStore(self.path)
        self.addCleanup(external.close)
        updated = deepcopy(before)
        updated["policies"][0]["name"] = "external process update"
        self.assertEqual(external.save(updated, expected_revision=1), 2)
        refreshed, current_etag = self.current()
        self.assertEqual(refreshed, updated)
        self.assertEqual(current_etag, '"2"')
        before["policies"][0]["name"] = "stale browser update"
        stale = self.client.put("/api/config", json=before,
                                headers={"X-CSRF-Token": csrf, "If-Match": etag})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(external.load(), updated)

    def test_config_and_etag_are_coherent_during_external_revision_advance(self):
        self.login()
        initial, _ = self.current()
        external = ConfigStore(self.path)
        self.addCleanup(external.close)
        changed = deepcopy(initial)
        changed["policies"][0]["name"] = "external second revision"
        external.save(changed, expected_revision=1)
        next_config = deepcopy(changed)
        next_config["policies"][0]["name"] = "external third revision"
        original_revision = ConfigStore.revision.fget
        advanced = False

        def interleaved_revision():
            nonlocal advanced
            current = original_revision(self.store)
            if not advanced:
                external.save(next_config, expected_revision=current)
                advanced = True
            return current

        with patch.object(ConfigStore, "revision", new_callable=PropertyMock) as revision:
            revision.side_effect = interleaved_revision
            response = self.client.get("/api/config")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(advanced)
        tagged_revision = int(response.headers["etag"].strip('"'))
        self.assertEqual(response.json(), external.get_revision(tagged_revision))

    def test_catalog_and_routing_each_refresh_external_config(self):
        csrf = self.login()
        config, _ = self.current()
        external = ConfigStore(self.path)
        self.addCleanup(external.close)
        config["default_policy"] = "hermes-auto"
        for model in config["models"]:
            if model["id"] == "sol":
                model["provider_id"] = "business"
        for policy in config["policies"]:
            policy["upstream_overrides"].pop("sol", None)
        external.save(config, expected_revision=1)
        access = AccessStore(self.path.parent / "access.json")
        access.create_provider({"id": "business", "name": "业务服务商", "base_url": "https://synthetic.example/v1",
                                "api_key": "synthetic-provider-key"}, 0)
        _, token = access.create_key({"name": "本地调用", "provider_ids": ["business"], "model_ids": ["sol"]}, 1)
        with patch.object(main, "ACCESS_STORE", access):
            catalog = self.client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(catalog.status_code, 200)
        self.assertEqual({item["id"] for item in catalog.json()["data"]}, {"business--sol"})
        for model in config["models"]:
            if model["id"] == "sol":
                model["upstream"] = "external-upstream-alias"
        external.save(config, expected_revision=2)
        preview = self.client.post("/api/route-preview", headers={"X-CSRF-Token": csrf},
                                   json={"input": "example", "model": "sol", "decision_mode": "simulation"})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["policy"], "hermes-auto")
        self.assertEqual(preview.json()["upstream_model"], "external-upstream-alias")

    def test_legacy_revision_reads_and_restore_do_not_revive_keyword_rules(self):
        legacy = self.original.model_dump()
        legacy["policies"][0]["rules"] = [{"id": "old-rule", "label": "历史规则",
            "keywords": ["安全"], "target": "luna", "priority": 1}]
        self.store.save(legacy, expected_revision=1)
        csrf = self.login()
        current, etag = self.current()
        self.assertEqual(etag, '"2"')
        self.assertNotIn("rules", current["policies"][0])
        # Reading must not rewrite the deployed database or historical revisions.
        self.assertEqual(self.store.get_revision(2), legacy)
        restored = self.client.post("/api/config/restore", json={"revision": 2},
            headers={"X-CSRF-Token": csrf, "If-Match": etag})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertNotIn("rules", restored.json()["policies"][0])
        self.assertNotIn("rules", self.store.load()["policies"][0])
        self.assertEqual(self.store.get_revision(2), legacy)

    def test_revision_restore_creates_new_revision_and_survives_reopen(self):
        csrf = self.login()
        initial, etag = self.current()
        changed = deepcopy(initial)
        changed["policies"][0]["name"] = "changed"
        saved = self.client.put("/api/config", json=changed,
                                headers={"X-CSRF-Token": csrf, "If-Match": etag})
        self.assertEqual(saved.status_code, 200)
        etag = saved.headers["etag"]
        self.assertEqual(self.client.post("/api/config/restore", json={"revision": 1},
                                          headers={"X-CSRF-Token": csrf}).status_code, 428)
        restored = self.client.post("/api/config/restore", json={"revision": 1},
                                    headers={"X-CSRF-Token": csrf, "If-Match": etag})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.headers["etag"], '"3"')
        self.assertEqual(restored.json(), initial)
        revisions = self.client.get("/api/config/revisions").json()
        self.assertEqual(revisions["revision"], 3)
        self.assertEqual([entry["revision"] for entry in revisions["revisions"]], [3, 2, 1])
        self.assertTrue(revisions["revisions"][0]["active"])
        reopened = ConfigStore(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.revision, 3)
        self.assertEqual(reopened.load(), initial)

    def test_credentials_are_not_echoed_or_stored_and_identities_stay_separate(self):
        key_a, key_b = "synthetic-upstream-key-a", "synthetic-upstream-key-b"
        self.assertEqual(self.client.get("/api/config", headers={"Authorization": f"Bearer {key_a}"}).status_code, 401)
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        for key in (key_a, key_b):
            response = self.client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
            self.assertEqual(response.status_code, 401)  # Arbitrary upstream keys are not virtual grants.
            self.assertNotIn(key, response.text)
        self.login()
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        self.assertEqual(self.client.post("/v1/responses", json={"model": "auto", "input": "hello"}).status_code, 401)
        response = self.client.post("/v1/responses", json={"model": "auto", "input": "hello"},
                                    headers={"Authorization": f"Bearer {key_a}"})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(key_a, response.text)
        for path in ["/api/auth/status", "/api/config", "/api/config/revisions", "/api/decision-settings"]:
            response = self.client.get(path)
            for secret in [key_a, key_b, self.password, self.password_hash]:
                with self.subTest(path=path):
                    self.assertNotIn(secret, response.text)
        self.assertNotIn(key_a.encode(), self.path.read_bytes())
        self.assertNotIn(key_b.encode(), self.path.read_bytes())
        self.assertNotIn(self.password_hash.encode(), self.path.read_bytes())

    def test_unconfigured_managed_mode_rejects_admin_access(self):
        with patch.object(main, "SECURITY", Security(SecuritySettings(mode="managed"))):
            self.assertFalse(self.client.get("/api/auth/status").json()["configured"])
            self.assertEqual(self.client.get("/api/config").status_code, 503)
            self.assertEqual(self.client.post("/api/auth/login", json={"password": "example"}).status_code, 503)

    def test_lifespan_creates_database_and_restores_after_restart(self):
        path = Path(self.directory.name) / "lifespan" / "config.sqlite3"
        security = Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))
        with patch.object(main, "CONFIG_STORE", None), patch.object(main, "SECURITY", security), \
                patch.dict(os.environ, {"AUTO_LLM_CONFIG_DB": str(path)}, clear=True):
            with TestClient(main.app, base_url="https://testserver") as first:
                csrf = self.login(first)
                config, etag = self.current(first)
                config["policies"][0]["name"] = "persisted across restart"
                saved = first.put("/api/config", json=config,
                                  headers={"X-CSRF-Token": csrf, "If-Match": etag})
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(saved.headers["etag"], '"2"')
            self.assertIsNone(main.CONFIG_STORE)
            main.CONFIG = self.original.model_copy(deep=True)
            main._rubric_versions = deepcopy(self.original_rubrics)
            with TestClient(main.app, base_url="https://testserver") as second:
                self.login(second)
                restored, restored_etag = self.current(second)
                self.assertEqual(restored_etag, '"2"')
                self.assertEqual(restored["policies"][0]["name"], "persisted across restart")
            self.assertIsNone(main.CONFIG_STORE)


if __name__ == "__main__":
    unittest.main()
