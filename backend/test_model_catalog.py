"""Capability synchronization and client catalogs, with no real credentials or network."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from backend.model_catalog import (CATALOG_URL, DOCS_ROOT, CatalogSyncBusy, ModelCatalog, UnsupportedEffort,
                                   parse_api_efforts, parse_official, validate_document)
from backend.test_access_api import AccessApiFixture, main


def row(efforts=("low", "medium", "high"), *, api=None):
    return {"codex_levels": [{"effort": effort, "description": effort} for effort in efforts],
            "codex_default": "medium", "api_efforts": list(api or efforts)}


class CatalogUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "models.json"
        self.catalog = ModelCatalog(self.path)

    def test_api_document_parser_requires_explicit_complete_effort_list(self):
        parsed = parse_api_efforts("reasoning.effort supports <code>none</code>, low, medium (default), high, xhigh, and max.")
        self.assertEqual(parsed, (["none", "low", "medium", "high", "xhigh", "max"], "medium"))
        self.assertEqual(parse_api_efforts("Reasoning.effort supports: low, medium and high."),
                         (["low", "medium", "high"], None))
        self.assertEqual(
            parse_api_efforts("For a fixed reasoning effort, choose low, medium, high, xhigh, or max."),
            (["low", "medium", "high", "xhigh", "max"], None),
        )
        for text in ("supports all levels", "reasoning.effort supports low and a future value.",
                     "reasoning.effort supports low, low, high."):
            self.assertIsNone(parse_api_efforts(text))

    def test_codex_only_mode_is_not_a_wire_effort(self):
        parsed = parse_official({"models": [
            {"slug": "test-model", "default_reasoning_level": "low",
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"},
                                            {"effort": "persistent"}, {"effort": "future_mode"}]},
            {"slug": "mode-default-model", "default_reasoning_level": "persistent",
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "persistent"}]},
        ]})
        self.assertEqual(parsed["test-model"]["codex_levels"], [{"effort": "low", "description": "low"}])
        self.assertEqual(parsed["test-model"]["codex_default"], "low")
        self.assertTrue(parsed["test-model"]["supports_persistent_reasoning"])
        self.assertEqual(parsed["mode-default-model"]["codex_levels"], [{"effort": "low", "description": "low"}])
        self.assertIsNone(parsed["mode-default-model"]["codex_default"])
        self.assertTrue(parsed["mode-default-model"]["supports_persistent_reasoning"])

    def test_persistent_reasoning_catalog_and_effort_validation(self):
        astra = self.catalog.lookup("gpt-6.3-astra")
        self.assertIsNotNone(astra)
        self.assertTrue(astra["supports_persistent_reasoning"])
        self.assertEqual(astra["api_efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertTrue(self.catalog.supports_persistent_reasoning(["gpt-6.3-astra"]))
        self.assertTrue(self.catalog.supports_persistent_reasoning(["gpt-6.3-astra-2026-12-10"]))
        self.assertFalse(self.catalog.supports_persistent_reasoning(["gpt-6.3-astra", "gpt-6-luna"]))
        # Codex persistent mode sends reasoning.effort="disabled"; Responses API sends experimental.persistent.
        self.catalog.validate_effort({"reasoning": {"effort": "disabled"}}, ["gpt-6.3-astra"])
        self.catalog.validate_effort(
            {"reasoning": {"experimental": {"persistent": {"deadline": "24h"}}}},
            ["gpt-6.3-astra"],
        )
        with self.assertRaises(UnsupportedEffort):
            self.catalog.validate_effort({"reasoning": {"effort": "disabled"}}, ["gpt-6-luna"])
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            self.catalog.validate_effort(
                {"reasoning": {"effort": "high", "experimental": {"persistent": {"deadline": "24h"}}}},
                ["gpt-6.3-astra"],
            )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_malformed_and_cached_non_wire_efforts_are_rejected(self):
        for bad_levels in (
            [{"effort": ""}],
            [{"effort": "Persistent"}],
            [{"effort": "bad effort"}],
            [{"effort": 123}],
            [{"effort": "persistent"}, {"effort": "persistent"}],
        ):
            with self.assertRaises(ValueError):
                parse_official({"models": [{"slug": "test-model", "supported_reasoning_levels": bad_levels}]})
        with self.assertRaises(ValueError):
            validate_document({
                "source": CATALOG_URL,
                "synced_at": 1,
                "models": {"test-model": {"codex_levels": [{"effort": "persistent", "description": "persistent"}],
                                          "codex_default": None}},
            })

    def test_corrupt_cache_uses_bundled_valid_snapshot(self):
        self.path.write_text("[]")
        with self.assertLogs("backend.model_catalog", level="WARNING"):
            recovered = ModelCatalog(self.path)
        self.assertEqual(recovered.document, self.catalog.document)

    def test_api_and_client_defaults_are_distinct_and_snapshots_are_exact(self):
        sol = self.catalog.lookup("gpt-6.1-sol")
        self.assertEqual(sol["api_default"], "medium")
        self.assertNotIn("none", sol["api_efforts"])
        self.assertEqual(self.catalog.lookup("gpt-6.1-sol-2026-11-01"), sol)
        self.assertIsNone(self.catalog.lookup("gpt-6.1-sol-custom"))
        self.catalog.validate_effort({"reasoning": {"effort": "none"}}, ["gpt-6.1-terra"])
        self.catalog.validate_effort({"reasoning": {"effort": "none"}}, ["gpt-6-luna"])
        with self.assertRaises(UnsupportedEffort):
            self.catalog.validate_effort({"reasoning": {"effort": "none"}}, ["gpt-6.1-sol"])

    async def test_sync_sends_no_auth_and_keeps_last_api_metadata_on_page_failure(self):
        self.catalog.document = {"source": CATALOG_URL, "synced_at": 0, "models": {"test-model": row()}}
        def upstream(request):
            self.assertNotIn("authorization", request.headers)
            if str(request.url) == CATALOG_URL:
                return httpx.Response(200, json={"models": [{"slug": "test-model", "default_reasoning_level": "high",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "ultra"}]}]})
            self.assertEqual(str(request.url), DOCS_ROOT + "test-model")
            return httpx.Response(503, text="synthetic-private-error-never-record")
        result = await self.catalog.sync(transport=httpx.MockTransport(upstream))
        self.assertEqual(result["models"]["test-model"]["api_efforts"], ["low", "medium", "high"])
        self.assertNotIn("synthetic-private-error", self.path.read_text())
        self.assertEqual(ModelCatalog(self.path).document, result)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    async def test_successful_api_refresh_filters_stale_codex_options(self):
        def upstream(request):
            if str(request.url) == CATALOG_URL:
                return httpx.Response(200, json={"models": [{"slug": "test-model", "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]}]})
            return httpx.Response(200, text="reasoning.effort supports medium (default), high, and max.")
        await self.catalog.sync(transport=httpx.MockTransport(upstream))
        metadata = self.catalog.reasoning_metadata(["test-model"])
        self.assertEqual(metadata["supported_reasoning_levels"], [{"effort": "high", "description": "high"}])
        self.assertEqual(metadata["default_reasoning_level"], "high")

    async def test_invalid_remote_catalog_does_not_replace_last_valid_cache(self):
        self.path.write_text(json.dumps(self.catalog.document))
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            await self.catalog.sync(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"models": []})))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(before), self.catalog.document)

    async def test_refresh_lock_rejects_overlap_and_cancel_preserves_cache(self):
        self.path.write_text(json.dumps(self.catalog.document))
        before = self.path.read_bytes()
        started = asyncio.Event()
        calls = []

        async def blocked(request):
            calls.append(request)
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(self.catalog.sync(transport=httpx.MockTransport(blocked)))
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.assertTrue(self.catalog.syncing)
            with self.assertRaises(CatalogSyncBusy):
                await self.catalog.sync(transport=httpx.MockTransport(blocked))
            self.assertEqual(len(calls), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.catalog.syncing)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.catalog.document, json.loads(before))

    async def test_total_timeout_releases_lock_and_preserves_snapshot(self):
        self.path.write_text(json.dumps(self.catalog.document))
        before = self.path.read_bytes()

        async def blocked(request):
            await asyncio.Event().wait()

        with patch("backend.model_catalog.SYNC_TIMEOUT_SECONDS", 0.02):
            with self.assertRaises(TimeoutError):
                await self.catalog.sync(transport=httpx.MockTransport(blocked))
        self.assertFalse(self.catalog.syncing)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.catalog.document, json.loads(before))

    async def test_failed_atomic_write_does_not_replace_memory_or_disk(self):
        self.path.write_text(json.dumps(self.catalog.document))
        before = self.path.read_bytes()

        def upstream(request):
            if str(request.url) == CATALOG_URL:
                return httpx.Response(200, json={"models": [{"slug": "new-model", "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}]}]})
            return httpx.Response(200, text="reasoning.effort supports low.")

        with patch("backend.model_catalog.os.replace", side_effect=OSError("synthetic-private-path")):
            with self.assertRaises(OSError):
                await self.catalog.sync(transport=httpx.MockTransport(upstream))
        self.assertFalse(self.catalog.syncing)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.catalog.document, json.loads(before))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class CatalogApiTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        self.catalog = ModelCatalog(self.directory / "catalog.json")
        self.catalog.document = {"source": CATALOG_URL, "synced_at": 1, "models": {
            "up-a-sol": row(), "up-a-luna": row(api=("none", "low", "medium", "high")),
        }}
        self.stack.enter_context(patch.object(main, "_model_catalog", return_value=self.catalog))

    async def test_both_wrappers_preserve_key_isolation_and_mapping_identity(self):
        key = await self.make_key(models=["sol-a"])
        response = await self.models(key["api_key"])
        data = response.json()
        self.assertEqual([item["id"] for item in data["data"]], ["auto-sol"])
        self.assertEqual([item["slug"] for item in data["models"]], ["auto-sol"])
        self.assertEqual(data["models"][0]["default_reasoning_level"], "medium")
        self.assertEqual([v["effort"] for v in data["models"][0]["supported_reasoning_levels"]], ["low", "medium", "high"])
        self.assertNotIn(key["api_key"], response.text)
        self.assertNotIn("synthetic-provider-alpha-secret", response.text)
        self.assertEqual(self.calls, [])

    async def test_imported_base_mapping_persists_and_routes_only_real_authorized_variants(self):
        base = "gemini-4-neon"
        alpha = self.access.snapshot()["providers"][0]
        self.access.update_provider("alpha", {"model_whitelist": [*alpha["model_whitelist"], base, base + "-high"]},
                                    self.access.revision)
        self.access.update_provider("beta", {"model_whitelist": [base + "-low", base + "-xhigh"]}, self.access.revision)
        await self.login()
        initial = await self.client.get("/api/config")
        config = initial.json()
        config["models"].append({"id": "neon", "name": base, "upstream": base, "description": base,
                                 "upstream_efforts": ["low", "high"]})
        saved = await self.client.put("/api/config", json=config,
                                      headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        reloaded = (await self.client.get("/api/config")).json()
        self.assertEqual(reloaded["models"][-1]["upstream_efforts"], ["low", "high"])

        key = (await self.make_key(providers=["alpha", "beta"], models=["neon"]))["api_key"]
        catalog = (await self.models(key)).json()
        self.assertEqual([entry["id"] for entry in catalog["data"]], [base])
        self.assertEqual([entry["slug"] for entry in catalog["models"]], [base])
        self.assertEqual(catalog["data"][0]["api_supported_reasoning_efforts"], ["low", "high"])
        self.assertEqual(catalog["models"][0]["default_reasoning_level"], "low")
        self.assertEqual(self.calls, [])
        for alias, effort, host, upstream_effort in (
            (base, "high", "alpha", "high"),
            (base, "low", "beta", "low"),
            (base, None, "beta", "low"),
            ("neon", "low", "beta", "low"),
            ("alpha--neon", None, "alpha", "high"),
        ):
            result = await self.post(key, {"model": alias, "input": "fixture",
                                          "reasoning": {"effort": effort, "summary": "auto"}})
            self.assertEqual(result.status_code, 200, result.text)
            sent = self.calls[-1]
            self.assertEqual(sent.url.host, host + ".example.test")
            self.assertEqual(json.loads(sent.content)["model"], base + "-" + upstream_effort)
            self.assertEqual(json.loads(sent.content)["reasoning"], {"summary": "auto"})

        only_alpha = (await self.make_key(providers=["alpha"], models=["neon"]))["api_key"]
        self.assertEqual((await self.models(only_alpha)).json()["data"][0]["api_supported_reasoning_efforts"], ["high"])
        for token, effort, status in ((key, "xhigh", 400), (only_alpha, "low", 403)):
            result = await self.post(token, {"model": base, "input": "fixture", "reasoning": {"effort": effort}})
            self.assertEqual(result.status_code, status, result.text)
        self.access.update_provider("alpha", {"model_whitelist": [base]}, self.access.revision)
        self.assertEqual((await self.models(only_alpha)).json()["data"], [])
        result = await self.post(only_alpha, {"model": base, "input": "fixture"})
        self.assertEqual(result.status_code, 403, result.text)
        self.assertEqual(len(self.calls), 5)

    async def test_argon_low_and_tiered_hydrogen_round_trip_separately_from_plain(self):
        families = {"gemini-4-argon": ["low"], "gemini-4-hydrogen": ["high"],
                    "gemini-4-hydrogen-tiered": ["high", "xhigh"]}
        for base, levels in families.items():
            self.config.models.append(main.DemoModel(id=base, upstream=base, description=base, upstream_efforts=levels))
        key = (await self.make_key(providers=["beta"], models=list(families)))["api_key"]
        data = (await self.models(key)).json()["data"]
        self.assertEqual({row["id"]: row["api_supported_reasoning_efforts"] for row in data}, families)
        for base, levels in families.items():
            for level in levels:
                result = await self.post(key, {"model": base, "input": "fixture", "reasoning": {"effort": level}})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(json.loads(self.calls[-1].content)["model"], f"{base}-{level}")

    def test_imported_efforts_require_a_valid_base_and_unique_valid_levels(self):
        for upstream, efforts in (
            ("gemini-4-neon", []), ("gemini-4-neon", ["high", "high"]),
            ("gemini-4-neon-high", ["high"]), ("gemini-4-argon", ["xhigh"]),
            ("gemini-4-hydrogen-tiered", ["low"]), (None, ["medium"]),
            ("gateway-model", ["extreme"]), ("gateway-model-low", ["high"]),
        ):
            with self.subTest(upstream=upstream, efforts=efforts), self.assertRaises(ValueError):
                main.DemoModel(id="fixture", upstream=upstream, upstream_efforts=efforts, description="fixture")

    async def test_batch_import_preserves_observed_bare_id_as_none(self):
        base = "claude-sonnet-5-5"
        names = {base, f"{base}-low", f"{base}-medium", f"{base}-high",
                 "standalone", "explicit", "explicit-none", "explicit-high", "gemini-4-argon", "gemini-4-argon-high"}
        await self.login()
        with patch.object(type(self.proxy), "list_models", return_value=names):
            response = await self.client.post("/api/providers/alpha/grouped-models", json={}, headers=self.write_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"], [
            {"id": base, "upstream_efforts": ["none", "low", "medium", "high"], "upstream_bare_none": True},
            {"id": "explicit", "upstream_efforts": ["none", "high"]},
            {"id": "gemini-4-argon", "upstream_efforts": ["high"]},
            {"id": "standalone"},
        ])
        listed = response.json()["data"][0]
        initial = await self.client.get("/api/config")
        config = initial.json()
        config["models"].append({
            "id": "sonnet", "name": base, "upstream": base, "description": "fixture",
            "upstream_efforts": listed["upstream_efforts"], "upstream_bare_none": listed["upstream_bare_none"],
        })
        saved = await self.client.put("/api/config", json=config,
                                      headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIs(self.config_store.load()["models"][-1]["upstream_bare_none"], True)

        self.access.update_provider("alpha", {"model_whitelist": [base, f"{base}-high"]}, self.access.revision)
        token = (await self.make_key(models=["sonnet"]))["api_key"]
        data = (await self.models(token)).json()
        self.assertEqual([v["id"] for v in data["data"]], [base])
        self.assertEqual(data["data"][0]["api_supported_reasoning_efforts"], ["none", "high"])
        self.assertEqual(data["models"][0]["default_reasoning_level"], "none")
        for effort, upstream in ((None, base), ("none", base), ("high", f"{base}-high")):
            body = {"model": base, "input": "fixture"}
            if effort is not None:
                body["reasoning"] = {"effort": effort, "summary": "auto"}
            result = await self.post(token, body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["model"], base)
            sent = json.loads(self.calls[-1].content)
            self.assertEqual(sent["model"], upstream)
            self.assertEqual(sent.get("reasoning"), {"summary": "auto"} if effort is not None else None)

        self.access.update_provider("alpha", {"model_whitelist": [f"{base}-high", f"{base}-none"]}, self.access.revision)
        data = (await self.models(token)).json()
        self.assertEqual(data["data"][0]["api_supported_reasoning_efforts"], ["high"])
        self.assertEqual(data["models"][0]["default_reasoning_level"], "high")
        denied = await self.post(token, {"model": base, "input": "fixture", "reasoning": {"effort": "none"}})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(len(self.calls), 3)

    def test_bare_none_requires_a_non_gemini_family_with_other_levels(self):
        for base, levels in (("x", None), ("x", ["none"]), ("x", ["high"]), ("gemini-4-neon", ["none", "high"])):
            with self.subTest(base=base, levels=levels), self.assertRaises(ValueError):
                main.DemoModel(id="fixture", upstream=base, description="fixture",
                               upstream_efforts=levels, upstream_bare_none=True)

    async def test_non_gemini_batch_import_catalog_and_request_round_trip(self):
        base = "gpt-fixture"
        levels = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
        wires = {f"{base}-{level}" for level in levels}
        names = {base, *wires, f"{base}-high-preview", "gemini-4-argon-low", "gemini-4-argon-xhigh"}
        await self.login()
        path = "/api/providers/alpha/models"
        with patch.object(type(self.proxy), "list_models", return_value=names):
            raw = await self.client.post(path, json={}, headers=self.write_headers)
            grouped = await self.client.post(path, params={"group_efforts": "true"}, json={}, headers=self.write_headers)
        self.assertEqual(raw.status_code, 200, raw.text)
        self.assertEqual(raw.json()["data"], [{"id": name} for name in sorted(names)])
        self.assertEqual(grouped.status_code, 200, grouped.text)
        self.assertEqual(grouped.json()["data"], [
            {"id": "gemini-4-argon", "upstream_efforts": ["low"]},
            {"id": "gemini-4-argon-xhigh"},
            {"id": base, "upstream_efforts": levels},
            {"id": f"{base}-high-preview"},
        ])
        item = grouped.json()["data"][2]
        initial = await self.client.get("/api/config")
        config = initial.json()
        config["models"].append({"id": "grouped", "name": item["id"], "upstream": item["id"],
                                 "description": item["id"], "upstream_efforts": item["upstream_efforts"]})
        saved = await self.client.put("/api/config", json=config,
                                      headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.config_store.load()["models"][-1]["upstream_efforts"], levels)

        # Only the bound connection's usable levels appear, even if another
        # authorized connection would permit that wire ID as a direct request.
        self.access.update_provider("alpha", {"model_whitelist": [f"{base}-none", f"{base}-ultra"]}, self.access.revision)
        key = await self.client.post("/api/virtual-keys", json={
            **self.key_payload(providers=["alpha", "beta"], models=["grouped"]),
            "model_bindings": {"grouped": ["alpha"]},
        }, headers=self.write_headers)
        self.assertEqual(key.status_code, 200, key.text)
        token = key.json()["api_key"]
        catalog = (await self.models(token)).json()
        self.assertEqual([entry["id"] for entry in catalog["data"]], [base])
        self.assertEqual([entry["slug"] for entry in catalog["models"]], [base])
        self.assertEqual(catalog["data"][0]["api_supported_reasoning_efforts"], ["none", "ultra"])
        self.assertEqual([v["effort"] for v in catalog["models"][0]["supported_reasoning_levels"]], ["none", "ultra"])
        self.assertEqual(catalog["models"][0]["default_reasoning_level"], "none")
        self.assertEqual(self.calls, [])
        denied = await self.post(token, {"model": base, "input": "fixture", "reasoning": {"effort": "high"}})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(self.calls, [])
        result = await self.post(token, {"model": base, "input": "fixture", "stream": True,
                                         "reasoning": {"effort": "ultra", "summary": "auto"}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.calls[-1].url.host, "alpha.example.test")
        self.assertEqual(json.loads(self.calls[-1].content)["model"], f"{base}-ultra")
        self.assertEqual(json.loads(self.calls[-1].content)["reasoning"], {"summary": "auto"})
        self.assertIn(f'"model":"{base}"', result.text.replace(" ", ""))
        result = await self.post(token, {"model": base, "input": "fixture"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], f"{base}-none")

    async def test_existing_non_gemini_variants_group_without_rewriting_mappings(self):
        base = "fixture-gateway"
        for suffix in ("low", "medium", "high-preview"):
            name = f"{base}-{suffix}"
            self.config.models.append(main.DemoModel(id=name, upstream=name, description=name))
        token = (await self.make_key(providers=["beta"], models=[
            f"{base}-low", f"{base}-medium", f"{base}-high-preview",
        ]))["api_key"]
        catalog = (await self.models(token)).json()
        self.assertEqual({entry["id"]: entry["api_supported_reasoning_efforts"] for entry in catalog["data"]},
                         {base: ["low", "medium"], f"{base}-high-preview": None})
        for public_name in (base, f"{base}-medium"):
            result = await self.post(token, {"model": public_name, "input": "fixture"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["model"], public_name)
            self.assertEqual(json.loads(self.calls[-1].content)["model"], f"{base}-medium")

    async def test_automatic_group_uses_wire_capabilities_not_unpublished_bare_model(self):
        base = "gpt-fixture"
        self.catalog.document["models"][base] = row(("low", "medium", "high"))
        self.config.models.append(main.DemoModel(id="grouped", name=base, upstream=base,
                                                 description="fixture", upstream_efforts=["ultra"]))
        self.config.policies.append(main.Policy(id="grouped", name="fixture", allowed_models=["grouped"],
                                                tier_models=dict.fromkeys(self.config.rubric.tiers, "grouped"),
                                                final_default="grouped"))
        token = (await self.make_key(providers=["beta"], auto=True, policy="grouped"))["api_key"]
        result = await self.post(token, {"model": "自动优选", "input": "fixture", "reasoning": {"effort": "ultra"}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], f"{base}-ultra")

    async def test_gemini_effort_variants_are_grouped_and_round_trip_to_upstream(self):
        for effort in ("low", "medium", "high"):
            self.config.models.append(main.DemoModel(
                id=f"gemini-{effort}", name=f"gemini-4-hydrogen-{effort}",
                upstream=f"gemini-4-hydrogen-{effort}", description="fixture",
            ))
        key = await self.make_key(providers=["beta"], models=["gemini-low", "gemini-medium"])
        data = (await self.models(key["api_key"])).json()
        self.assertEqual([entry["id"] for entry in data["data"]], ["gemini-4-hydrogen"])
        self.assertEqual([entry["slug"] for entry in data["models"]], ["gemini-4-hydrogen"])
        for entry in (data["data"][0], data["models"][0]):
            self.assertEqual([level["effort"] for level in entry["supported_reasoning_levels"]], ["low", "medium"])
            self.assertEqual(entry["default_reasoning_level"], "medium")
        for effort in ("low", "medium"):
            body = {"model": "gemini-4-hydrogen", "input": "fixture",
                    "reasoning": {"effort": effort, "summary": "auto"}}
            result = await self.post(key["api_key"], body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["model"], "gemini-4-hydrogen")
            sent = json.loads(self.calls[-1].content)
            self.assertEqual(sent, {**body, "model": f"gemini-4-hydrogen-{effort}",
                                    "reasoning": {"summary": "auto"}, "max_output_tokens": 32768})
        result = await self.post(key["api_key"], {"model": "gemini-4-hydrogen", "input": "fixture"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "gemini-4-hydrogen-medium")
        count = len(self.calls)
        result = await self.post(key["api_key"], {"model": "gemini-4-hydrogen", "input": "fixture",
                                                  "reasoning": {"effort": "none"}})
        self.assertEqual(result.status_code, 400, result.text)
        self.assertEqual(len(self.calls), count)
        # A hidden model can still be requested directly when the provider permits it.
        hidden = await self.post(key["api_key"], {"model": "gemini-4-hydrogen", "input": "fixture", "reasoning": {"effort": "high"}})
        self.assertEqual(hidden.status_code, 200, hidden.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "gemini-4-hydrogen-high")
        # Existing suffix-based clients remain compatible.
        result = await self.post(key["api_key"], {"model": "gemini-4-hydrogen-low", "input": "fixture"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "gemini-4-hydrogen-low")
        stream = await self.post(key["api_key"], {"model": "gemini-4-hydrogen", "input": "fixture",
                                                   "stream": True, "reasoning": {"effort": "low"}})
        self.assertEqual(stream.status_code, 200, stream.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "gemini-4-hydrogen-low")
        self.assertIn('"model":"gemini-4-hydrogen"', stream.text.replace(" ", ""))

    async def test_gemini_group_never_advertises_disallowed_provider_variant(self):
        for effort, upstream in (("low", "up-a-sol"), ("medium", "gemini-4-hydrogen-medium")):
            self.config.models.append(main.DemoModel(
                id=f"gemini-{effort}", name=f"gemini-4-hydrogen-{effort}",
                upstream=upstream, description="fixture",
            ))
        key = await self.make_key(providers=["alpha"], models=["gemini-low", "gemini-medium"])
        data = (await self.models(key["api_key"])).json()
        self.assertEqual({entry["id"] for entry in data["data"]},
                         {"gemini-4-hydrogen-low"})
        result = await self.post(key["api_key"], {"model": "gemini-4-hydrogen", "input": "fixture",
                                                  "reasoning": {"effort": "medium"}})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(self.calls, [])

    async def test_gemini_base_name_collision_does_not_shadow_existing_mapping(self):
        self.config.models.extend([
            main.DemoModel(id="gemini-low", name="gemini-4-hydrogen-low",
                           upstream="gemini-4-hydrogen-low", description="fixture"),
            main.DemoModel(id="base-model", name="gemini-4-hydrogen",
                           upstream="different-explicit-upstream", description="fixture"),
        ])
        key = await self.make_key(providers=["beta"], models=["gemini-low", "base-model"])
        rows = (await self.models(key["api_key"])).json()["data"]
        self.assertEqual({entry["id"] for entry in rows},
                         {"gemini-4-hydrogen-low", "gemini-4-hydrogen"})
        result = await self.post(key["api_key"], {"model": "gemini-4-hydrogen", "input": "fixture",
                                                  "reasoning": {"effort": "low"}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(json.loads(self.calls[-1].content)["model"], "different-explicit-upstream")

    async def test_client_version_does_not_change_catalog_identity_visibility_or_efforts(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        baseline = (await self.models(key["api_key"])).json()
        for version in ("0.164.0", "unknown-client"):
            response = await self.models(key["api_key"], client_version=version)
            self.assertEqual(response.json(), baseline)
        self.assertEqual([m["id"] for m in baseline["data"]], [m["slug"] for m in baseline["models"]])
        for entry, model in zip(baseline["data"], baseline["models"]):
            self.assertEqual(entry["display_name"], model["display_name"])
            self.assertEqual(model["visibility"], "list")
            self.assertTrue(model["supported_in_api"])
            self.assertEqual(entry["supported_reasoning_levels"], model["supported_reasoning_levels"])
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_empty_and_multi_provider_catalogs_preserve_both_wrappers(self):
        empty = await self.make_key(models=[])
        multiple = await self.make_key(providers=["alpha", "beta"], models=["sol-a"])
        empty_catalog = (await self.models(empty["api_key"])).json()
        self.assertEqual(empty_catalog["data"], [])
        self.assertEqual(empty_catalog["models"], [])
        full = (await self.models(multiple["api_key"])).json()
        self.assertEqual([m["slug"] for m in full["models"]], ["auto-sol"])
        for entry, model in zip(full["data"], full["models"]):
            self.assertEqual(entry["id"], model["slug"])
            self.assertEqual(entry["display_name"], model["display_name"])
            self.assertEqual(entry["owned_by"], "auto-llm")
            self.assertNotIn("provider_name", entry)
            self.assertNotIn("provider_id", entry)
        self.assertEqual((await self.models("synthetic-invalid-key")).status_code, 401)
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_known_invalid_effort_is_rejected_before_upstream(self):
        key = await self.make_key()
        response = await self.post(key["api_key"], {"model": "alpha--sol-a", "input": "synthetic task",
                                                   "reasoning": {"effort": "none"}})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["param"], "reasoning.effort")
        self.assertEqual(response.json()["error"]["supported_values"], ["low", "medium", "high"])
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_valid_effort_and_other_reasoning_fields_are_preserved(self):
        key = await self.make_key()
        reasoning = {"effort": "high", "summary": "auto"}
        response = await self.post(key["api_key"], {"model": "alpha--sol-a", "input": "synthetic task", "reasoning": reasoning})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(json.loads(self.calls[-1].content)["reasoning"], reasoning)

    async def test_auto_catalog_and_requests_use_candidate_intersection_before_classification(self):
        key = await self.make_key(auto=True, policy="policy-alpha")
        self.catalog.document["models"]["up-a-luna"] = row(("none", "medium", "high"))
        response = await self.models(key["api_key"])
        automatic = next(item for item in response.json()["models"] if item["slug"] == "自动优选")
        self.assertEqual([v["effort"] for v in automatic["supported_reasoning_levels"]], ["medium", "high"])
        result = await self.post(key["api_key"], {"model": "自动优选", "input": "synthetic task", "reasoning": {"effort": "none"}})
        self.assertEqual(result.status_code, 400)
        self.classify.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_unknown_model_is_not_assigned_guessed_capabilities(self):
        key = await self.make_key(providers=["beta"], models=["sol-b"])
        response = await self.models(key["api_key"])
        self.assertEqual(response.json()["models"][0]["supported_reasoning_levels"], [])
        self.assertIsNone(response.json()["models"][0]["default_reasoning_level"])
        self.assertEqual(
            response.json()["models"][0]["experimental_supported_tools"],
            ["request_user_input_async", "send_user_message_async", "send_message_to_user_async"],
        )
        result = await self.post(key["api_key"], {"model": "unknown-raw-model", "input": "synthetic task", "reasoning": {"effort": "none"}})
        self.assertEqual(result.status_code, 200)

    async def test_catalog_enables_async_user_input_and_preserves_auto_continuation(self):
        key = await self.make_key(auto=True, policy="policy-alpha", models=["sol-a"])
        catalog = (await self.models(key["api_key"])).json()
        slugs = [entry["slug"] for entry in catalog["models"]]
        self.assertIn("自动优选", slugs)
        self.assertIn("auto-sol", slugs)
        for entry in catalog["models"]:
            self.assertEqual(
                entry["experimental_supported_tools"],
                ["request_user_input_async", "send_user_message_async", "send_message_to_user_async"],
            )
        args = json.dumps({"questions": [{"title": "请选择派发方式", "options": ["自动派发（推荐）", "手动派发"]}]},
                          ensure_ascii=False)
        tool_call = {"id": "fc_ask_1", "type": "function_call", "call_id": "call_ask_1",
                     "name": "request_user_input_async", "arguments": args, "status": "completed"}

        async def upstream(request):
            self.calls.append(request)
            body = json.loads(request.content)
            if len(self.calls) == 1:
                return httpx.Response(200, json={"id": "resp_ask_1", "object": "response", "status": "completed",
                                                 "model": body["model"], "output": [tool_call]})
            return httpx.Response(200, json={"id": "resp_ask_2", "object": "response", "status": "completed",
                                             "model": body["model"], "output": []})

        self.proxy.transport = httpx.MockTransport(upstream)
        first = await self.post(key["api_key"], {
            "model": "自动优选",
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "核对派发流程"}]}],
        })
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.classify.await_count, 1)
        second = await self.post(key["api_key"], {
            "model": "自动优选",
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "核对派发流程"}]},
                tool_call,
                {"type": "function_call_output", "call_id": "call_ask_1", "output": '{"accepted":true}'},
            ],
        })
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(self.classify.await_count, 1)
        self.assertEqual(json.loads(self.calls[0].content)["model"], json.loads(self.calls[1].content)["model"])

    async def test_default_context_window_caps_at_272k_and_supports_mapping_overrides(self):
        self.catalog.document["models"]["gpt-6.2-sol"] = {**row(), "context_window": 500_000}
        self.catalog.document["models"]["gpt-6.3-astra"] = {**row(), "context_window": 272_000}
        self.catalog.document["models"]["up-small"] = {**row(), "context_window": 200_000}
        self.config.models.extend([
            main.DemoModel(id="sol62", name="sol-6.2", upstream="gpt-6.2-sol", description="500k official"),
            main.DemoModel(id="astra63", name="astra-6.3", upstream="gpt-6.3-astra", description="272k official"),
            main.DemoModel(id="neon", name="gemini-4-neon", upstream="gemini-4-neon",
                           upstream_efforts=["low", "high"], description="unknown official"),
            main.DemoModel(id="small", name="small-200k", upstream="up-small", description="200k"),
        ])
        key = await self.make_key(providers=["beta"], models=["sol62", "astra63", "neon", "small"])
        models = {m["slug"]: m for m in (await self.models(key["api_key"])).json()["models"]}
        self.assertEqual(models["sol-6.2"]["context_window"], 272_000)
        self.assertNotIn("auto_compact_token_limit", models["sol-6.2"])
        self.assertEqual(models["astra-6.3"]["context_window"], 272_000)
        self.assertEqual(models["gemini-4-neon"]["context_window"], 128_000)
        self.assertNotIn("auto_compact_token_limit", models["gemini-4-neon"])
        # Smaller official windows (<= 272k) remain unchanged when not overridden.
        self.assertEqual(models["small-200k"]["context_window"], 200_000)

        # Administrator saves explicit overrides via /api/config and persists through ConfigStore.
        await self.login()
        initial = await self.client.get("/api/config")
        current = initial.json()
        for item in current["models"]:
            if item["id"] == "sol62":
                item["context_window"] = 500_000
                item["auto_compact_token_limit"] = 240_000
            elif item["id"] == "neon":
                item["context_window"] = 1_000_000
                item["auto_compact_token_limit"] = 250_000
            elif item["id"] == "astra63":
                item["auto_compact_token_limit"] = 230_000
        saved = await self.client.put("/api/config", json=current,
                                      headers={**self.write_headers, "If-Match": initial.headers["etag"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        stored = {m["id"]: m for m in self.config_store.load()["models"]}
        self.assertEqual(stored["sol62"]["context_window"], 500_000)
        self.assertEqual(stored["sol62"]["auto_compact_token_limit"], 240_000)
        self.assertEqual(stored["neon"]["context_window"], 1_000_000)
        self.assertEqual(stored["neon"]["auto_compact_token_limit"], 250_000)

        updated = {m["slug"]: m for m in (await self.models(key["api_key"])).json()["models"]}
        self.assertEqual(updated["sol-6.2"]["context_window"], 500_000)
        self.assertEqual(updated["sol-6.2"]["auto_compact_token_limit"], 240_000)
        self.assertEqual(updated["astra-6.3"]["context_window"], 272_000)
        self.assertEqual(updated["astra-6.3"]["auto_compact_token_limit"], 230_000)
        self.assertEqual(updated["gemini-4-neon"]["context_window"], 1_000_000)
        self.assertEqual(updated["gemini-4-neon"]["auto_compact_token_limit"], 250_000)

        # Compact threshold exceeding effective default window is clamped to effective window.
        after_save = await self.client.get("/api/config")
        with_clamped = after_save.json()
        with_clamped["models"].append({
            "id": "unknown-compact", "name": "unknown-compact", "upstream": "unknown-x",
            "auto_compact_token_limit": 240_000, "description": "clamped",
        })
        saved_clamped = await self.client.put(
            "/api/config", json=with_clamped,
            headers={**self.write_headers, "If-Match": after_save.headers["etag"]},
        )
        self.assertEqual(saved_clamped.status_code, 200, saved_clamped.text)
        key_clamped = await self.make_key(providers=["beta"], models=["unknown-compact"])
        clamped = (await self.models(key_clamped["api_key"])).json()["models"][0]
        self.assertEqual(clamped["context_window"], 128_000)
        self.assertEqual(clamped["auto_compact_token_limit"], 128_000)

    async def test_automatic_catalog_aggregates_candidate_context_and_compact_limits(self):
        self.catalog.document["models"]["gpt-6.2-sol"] = {**row(), "context_window": 500_000}
        self.catalog.document["models"]["gpt-6.3-astra"] = {**row(), "context_window": 272_000}
        self.config.models.extend([
            main.DemoModel(id="sol62", name="sol-6.2", upstream="gpt-6.2-sol",
                           context_window=500_000, auto_compact_token_limit=240_000, description="sol"),
            main.DemoModel(id="astra63", name="astra-6.3", upstream="gpt-6.3-astra", description="astra"),
        ])
        self.config.policies.append(main.Policy(
            id="policy-context", name="Context Policy", description="test",
            allowed_models=["sol62", "astra63"],
            tier_models={"SIMPLE": "sol62", "MEDIUM": "sol62", "COMPLEX": "astra63", "REASONING": "astra63"},
            final_default="sol62",
        ))
        key = await self.make_key(providers=["beta"], auto=True, policy="policy-context")
        auto_entry = next(m for m in (await self.models(key["api_key"])).json()["models"] if m["slug"] == "自动优选")
        self.assertEqual(auto_entry["context_window"], 272_000)
        self.assertEqual(auto_entry["auto_compact_token_limit"], 240_000)

        # When all candidates explicitly opt into 500k, automatic routing follows.
        for model in self.config.models:
            if model.id == "astra63":
                model.context_window = 500_000
                model.auto_compact_token_limit = 450_000
        auto_wide = next(m for m in (await self.models(key["api_key"])).json()["models"] if m["slug"] == "自动优选")
        self.assertEqual(auto_wide["context_window"], 500_000)
        self.assertEqual(auto_wide["auto_compact_token_limit"], 240_000)

    async def test_invalid_context_window_or_compact_limit_is_rejected(self):
        from backend.config_store import ConfigStoreError, _validate_config
        await self.login()
        initial = await self.client.get("/api/config")
        base = initial.json()
        etag = initial.headers["etag"]
        for bad in (
            {"context_window": 999},
            {"context_window": 10_000_001},
            {"context_window": True},
            {"auto_compact_token_limit": 500},
            {"context_window": 200_000, "auto_compact_token_limit": 250_000},
        ):
            candidate = json.loads(json.dumps(base))
            candidate["models"][0].update(bad)
            response = await self.client.put("/api/config", json=candidate,
                                             headers={**self.write_headers, "If-Match": etag})
            self.assertEqual(response.status_code, 422, f"expected 422 for {bad}, got {response.status_code}")
            with self.assertRaises(ConfigStoreError):
                _validate_config(candidate)
