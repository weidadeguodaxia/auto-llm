"""Editable classifier settings acceptance; synthetic credentials and no real network."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend.classification import ClassificationError, ClassificationResult
from backend.classifier_store import ClassifierConnectionStore, ClassifierStoreError
from backend.config_store import ConfigStore
from backend.jev import JevSettings
from backend.luna import LunaClassifier, LunaSettings
from backend.observability import ObservationStore
from backend.security import Security, SecuritySettings, make_password_hash

with patch("backend.jev.dotenv_values", return_value={}), patch.dict(os.environ, {}, clear=True):
    from backend import main


class ClassifierSettingsApiTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "synthetic-classifier-admin-password"
        cls.password_hash = make_password_hash(cls.password)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = directory / "private" / "classifier-connections.json"
        self.connections = ClassifierConnectionStore(self.path)
        self.config = main.CONFIG.model_copy(deep=True)
        self.config_store = ConfigStore(directory / "config.sqlite3")
        self.stack.callback(self.config_store.close)
        self.config_store.save(self.config.model_dump(), expected_revision=0)
        self.jev_defaults = JevSettings(api_key="synthetic-env-jev-key",
            base_url="https://jev.original.example.test", model="jev-original", timeout_seconds=6)
        self.luna_defaults = LunaSettings(api_key="synthetic-env-luna-key",
            base_url="https://luna.original.example.test/v1", model="luna-original", timeout_seconds=20)
        self.luna = LunaClassifier(self.luna_defaults)
        self.observations = ObservationStore()
        for name, value in (
            ("SECURITY", Security(SecuritySettings(mode="managed", admin_password_hash=self.password_hash))),
            ("CONFIG", self.config), ("CONFIG_STORE", self.config_store), ("_CONFIG_REVISION", 1),
            ("CLASSIFIER_STORE", self.connections), ("JEV_SETTINGS", self.jev_defaults),
            ("LUNA_CLASSIFIER", self.luna), ("OBSERVATIONS", self.observations),
            ("_rubric_versions", {self.config.rubric.version: dict(self.config.rubric.tiers)}),
        ):
            self.stack.enter_context(patch.object(main, name, value))
        self.jev_call = self.stack.enter_context(patch.object(main, "classify", new_callable=AsyncMock))
        self.jev_call.return_value = ClassificationResult(tier="COMPLEX", source="jev", rubric_version="v1")
        self.luna_calls = []
        calls = self.luna_calls

        async def luna_call(classifier, data, **restrictions):
            calls.append((classifier.settings, data, restrictions))
            return ClassificationResult(tier="REASONING", source="luna", rubric_version=data.rubric.version)

        self.stack.enter_context(patch.object(LunaClassifier, "classify", new=luna_call))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                       base_url="https://console.example.test")
        self.addAsyncCleanup(self.client.aclose)
        self.csrf = None

    async def login(self):
        result = await self.client.post("/api/auth/login", json={"password": self.password})
        self.assertEqual(result.status_code, 200, result.text)
        self.csrf = result.json()["csrf_token"]

    def payload(self, source="jev", *, revision=0, **changes):
        defaults = self.jev_defaults if source == "jev" else self.luna_defaults
        data = {"base_url": defaults.base_url, "model": defaults.model,
                "timeout_seconds": defaults.timeout_seconds, "expected_revision": revision}
        if source == "luna":
            data["json_mode"] = defaults.json_mode
        return {**data, **changes}

    async def save(self, source="jev", *, csrf=True, body=None, **changes):
        return await self.client.put("/api/decision-settings/" + source,
            json=body if body is not None else self.payload(source, **changes),
            headers={"X-CSRF-Token": self.csrf} if csrf and self.csrf else {})

    async def status(self):
        response = await self.client.get("/api/decision-settings")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        return response.json()

    async def preview(self):
        return await self.client.post("/api/route-preview",
            json={"model": "auto", "input": "synthetic bounded task", "decision_mode": "configured"},
            headers={"X-CSRF-Token": self.csrf})

    async def test_save_requires_independent_admin_csrf_and_managed_mode(self):
        result = await self.save()
        self.assertEqual(result.status_code, 401)
        result = await self.client.put("/api/decision-settings/jev", json=self.payload(),
            headers={"Authorization": "Bearer synthetic-business-key"})
        self.assertEqual(result.status_code, 401)
        await self.login()
        self.assertEqual((await self.save(csrf=False)).status_code, 403)
        with patch.object(main, "SECURITY", Security(SecuritySettings(mode="demo"))):
            demo = await self.status()
            self.assertFalse(demo["editable"])
            self.assertEqual((await self.save()).status_code, 409)
        self.assertFalse(self.path.exists())
        self.jev_call.assert_not_awaited()
        self.assertEqual(self.luna_calls, [])

    async def test_save_is_write_only_immediate_and_does_not_call_classifiers(self):
        await self.login()
        before = await self.status()
        self.assertTrue(before["editable"])
        self.assertEqual(before["connection_revision"], 0)
        new_key = "synthetic-new-jev-key"
        result = await self.save(api_key=new_key, model="jev-edited", timeout_seconds=8)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["connection_revision"], 1)
        self.assertEqual(result.json()["model"], "jev-edited")
        self.assertEqual(result.json()["source"], "managed_file")
        self.assertTrue(result.json()["api_key_configured"])
        self.assertNotIn(new_key, result.text)
        self.assertNotIn(self.jev_defaults.api_key, result.text)
        self.jev_call.assert_not_awaited()
        self.assertEqual(self.luna_calls, [])
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(main.JEV_SETTINGS, self.jev_defaults)
        result = await self.preview()
        self.assertEqual(result.status_code, 200, result.text)
        settings = self.jev_call.await_args.args[0]
        self.assertEqual((settings.api_key, settings.model, settings.timeout_seconds), (new_key, "jev-edited", 8))
        self.assertNotIn(new_key, json.dumps(self.observations.snapshot()))

    async def test_blank_key_preserves_and_explicit_clear_survives_store_reload(self):
        await self.login()
        kept = await self.save(api_key="", model="jev-retained")
        self.assertEqual(kept.status_code, 200, kept.text)
        await self.preview()
        self.assertEqual(self.jev_call.await_args.args[0].api_key, self.jev_defaults.api_key)
        cleared = await self.save(revision=1, clear_api_key=True, model="jev-retained")
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertFalse(cleared.json()["api_key_configured"])
        self.assertFalse(cleared.json()["configured"])
        with patch.object(main, "CLASSIFIER_STORE", ClassifierConnectionStore(self.path)):
            current = await self.status()
            self.assertFalse(current["api_key_configured"])
            self.assertFalse(current["configured"])
            self.assertEqual(current["connection_revision"], 2)
        self.assertEqual(main.JEV_SETTINGS.api_key, "synthetic-env-jev-key")

    async def test_changed_destination_requires_new_key_and_binds_it_atomically(self):
        await self.login()
        new_url = "https://jev.replacement.example.test/v1/systemone"
        rejected = await self.save(base_url=new_url)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual((await self.status())["connection_revision"], 0)
        self.assertFalse(self.path.exists())
        key = "synthetic-target-bound-key"
        saved = await self.save(base_url=new_url, api_key=key)
        self.assertEqual(saved.status_code, 200, saved.text)
        result = await self.preview()
        self.assertEqual(result.status_code, 200, result.text)
        settings = self.jev_call.await_args.args[0]
        self.assertEqual((settings.endpoint, settings.api_key), (new_url, key))
        self.assertNotIn(key, (await self.client.get("/api/decision-settings")).text)

    async def test_destination_can_change_with_explicit_key_clear_without_env_revival(self):
        await self.login()
        result = await self.save(base_url="https://jev.disabled.example.test", clear_api_key=True)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse(result.json()["api_key_configured"])
        self.assertFalse(result.json()["configured"])
        self.jev_call.assert_not_awaited()
        with patch.object(main, "CLASSIFIER_STORE", ClassifierConnectionStore(self.path)):
            self.assertFalse((await self.status())["api_key_configured"])

    async def test_revision_conflict_cannot_replace_existing_credentials(self):
        await self.login()
        first_key = "synthetic-first-revision-key"
        saved = await self.save(api_key=first_key)
        self.assertEqual(saved.status_code, 200, saved.text)
        stale_key = "synthetic-stale-revision-key"
        result = await self.save("luna", revision=0, api_key=stale_key)
        self.assertEqual(result.status_code, 409, result.text)
        status = await self.status()
        self.assertEqual(status["connection_revision"], 1)
        self.assertEqual(status["luna"]["source"], "server_environment")
        self.assertNotIn(stale_key, self.path.read_text())
        await self.preview()
        self.assertEqual(self.jev_call.await_args.args[0].api_key, first_key)

    async def test_failed_persistence_keeps_effective_settings_unchanged(self):
        await self.login()
        with patch.object(self.connections, "save", side_effect=ClassifierStoreError("storage_error")):
            result = await self.save(api_key="synthetic-never-written-key")
        self.assertEqual(result.status_code, 503, result.text)
        self.assertFalse(self.path.exists())
        self.assertEqual((await self.status())["connection_revision"], 0)
        await self.preview()
        self.assertEqual(self.jev_call.await_args.args[0].api_key, self.jev_defaults.api_key)

    async def test_validation_never_echoes_submitted_secret_or_malformed_values(self):
        await self.login()
        key = "synthetic-secret-do-not-echo"
        bodies = [
            self.payload(api_key=key, clear_api_key=True),
            self.payload(api_key=key, base_url="https://" + key + "@example.test"),
            self.payload(api_key=key, timeout_seconds=0),
            self.payload(api_key=key, expected_revision="malformed-private-revision"),
            self.payload(api_key=key, unexpected="malformed-private-value"),
        ]
        for body in bodies:
            with self.subTest(keys=list(body)):
                result = await self.save(body=body)
                self.assertEqual(result.status_code, 422, result.text)
                for private in (key, "malformed-private-revision", "malformed-private-value"):
                    self.assertNotIn(private, result.text)
        self.assertFalse(self.path.exists())
        self.assertEqual((await self.status())["connection_revision"], 0)

    async def test_luna_rejects_recursive_targets_and_dynamic_policy_aliases(self):
        await self.login()
        for changes in ({"base_url": "https://console.example.test", "api_key": "synthetic-recursion-key"},
                        {"model": "dev-auto"}, {"model": "auto"}):
            result = await self.save("luna", **changes)
            self.assertEqual(result.status_code, 422, result.text)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.luna_calls, [])

    async def test_saved_luna_is_used_by_explicit_probe_without_automatic_requests(self):
        await self.login()
        key = "synthetic-edited-luna-key"
        result = await self.save("luna", base_url="https://luna.edited.example.test/v1", api_key=key,
                                 model="luna-edited", timeout_seconds=12, json_mode=False)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.luna_calls, [])
        denied = await self.client.post("/api/classifiers/test", json={"source": "luna", "mode": "live"},
                                       headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(denied.status_code, 422)
        self.assertEqual(self.luna_calls, [])
        tested = await self.client.post("/api/classifiers/test",
            json={"source": "luna", "mode": "live", "allow_paid_requests": True},
            headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(tested.status_code, 200, tested.text)
        settings, _, _ = self.luna_calls[0]
        self.assertEqual((settings.api_key, settings.model, settings.timeout_seconds, settings.json_mode),
                         (key, "luna-edited", 12, False))
        self.jev_call.assert_not_awaited()
        self.assertNotIn(key, tested.text)
        self.assertNotIn(key, json.dumps(self.observations.snapshot()))

    async def test_running_decision_retains_both_connections_from_its_start_snapshot(self):
        await self.login()
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked_jev(settings, data):
            entered.set()
            await release.wait()
            raise ClassificationError("authentication", "jev")

        self.jev_call.side_effect = blocked_jev
        pending = asyncio.create_task(self.preview())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            key = "synthetic-luna-after-request-start"
            saved = await self.save("luna", api_key=key, base_url="https://luna.after.example.test/v1")
            self.assertEqual(saved.status_code, 200, saved.text)
            release.set()
            result = await asyncio.wait_for(pending, 2)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.luna_calls[0][0].api_key, self.luna_defaults.api_key)
            self.assertEqual(self.luna_calls[0][0].base_url, self.luna_defaults.base_url)
            next_result = await self.preview()
            self.assertEqual(next_result.status_code, 200, next_result.text)
            self.assertEqual(self.luna_calls[1][0].api_key, key)
            self.assertEqual(self.luna_calls[1][0].base_url, "https://luna.after.example.test/v1")
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
