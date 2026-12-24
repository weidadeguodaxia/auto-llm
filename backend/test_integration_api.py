"""Only synthetic credentials, temporary stores and in-process HTTP."""
import json
from hashlib import sha256
from unittest.mock import patch

from backend.config_store import ConfigStore
from backend.security import Security, SecuritySettings
from backend.test_access_api import AccessApiFixture, main

SETTINGS = "/api/settings/integration-token"
API = "/api/integration"


def auth(token):
    return {"Authorization": f"Bearer {token}"}


class IntegrationApiTests(AccessApiFixture):
    async def issue(self):
        if self.csrf is None:
            await self.login()
        response = await self.client.post(SETTINGS, headers=self.write_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()["token"]

    async def test_token_lifecycle_storage_and_boundaries(self):
        keys_path = API + "/virtual-keys"
        self.assertEqual((await self.client.get(SETTINGS)).status_code, 401)
        self.assertEqual((await self.client.post(SETTINGS)).status_code, 401)
        await self.login()
        self.assertEqual((await self.client.post(SETTINGS)).status_code, 403)
        self.assertEqual((await self.client.delete(SETTINGS)).status_code, 403)
        self.assertEqual((await self.client.get(keys_path)).status_code, 401)
        key = await self.make_key(name="业务")
        self.assertEqual((await self.client.get(keys_path, headers=auth(key["api_key"]))).status_code, 401)
        token = await self.issue()
        self.assertEqual(self.config_store.integration_token()[0], sha256(token.encode()).digest())
        self.assertNotIn(token.encode(), self.config_store.path.read_bytes())
        with patch.object(main, "CONFIG_STORE", ConfigStore(self.config_store.path)) as restored:
            try:
                listed = await self.client.get(keys_path, headers=auth(token))
                self.assertEqual(listed.status_code, 200)
            finally:
                restored.close()
        self.assertEqual(set(listed.json()["virtual_keys"][0]), {"id", "name", "enabled", "created_at"})
        self.assertNotIn(key["api_key"], listed.text)
        status = await self.client.get(SETTINGS)
        self.assertEqual(set(status.json()), {"configured", "updated_at", "provision_keys", "reveal_keys"})
        self.assertIs(status.json()["provision_keys"], False)
        self.assertIs(status.json()["reveal_keys"], False)
        self.assertNotIn(token, status.text)
        self.assertEqual((await self.models(token)).status_code, 401)
        self.assertEqual((await self.client.get(keys_path, headers=[("Authorization", "Bearer " + token)] * 2)).status_code, 401)
        self.assertEqual((await self.client.post(SETTINGS, headers={
            **self.write_headers, "Origin": "https://other.example.test"})).status_code, 403)
        new = await self.issue()
        self.assertNotEqual(token, new)
        self.assertEqual((await self.client.get(keys_path, headers=auth(token))).status_code, 401)
        revoked = await self.client.delete(SETTINGS, headers=self.write_headers)
        self.assertEqual(revoked.json(), {"configured": False, "updated_at": None})
        self.assertEqual((await self.client.get(keys_path, headers=auth(new))).status_code, 401)
        self.client.cookies.clear()
        self.assertEqual((await self.client.get("/api/access", headers=auth(token))).status_code, 401)
        self.assertEqual((await self.client.get(SETTINGS, headers=auth(token))).status_code, 401)
        with patch.object(main, "SECURITY", Security(SecuritySettings())):
            self.assertEqual((await self.client.get(keys_path, headers=auth(new))).status_code, 404)
            self.assertEqual((await self.client.get(SETTINGS)).status_code, 409)
        self.assertEqual(self.calls, [])

    async def test_admin_status_restores_grants_after_reopening_and_rotation(self):
        await self.login()
        for provision, reveal in [(True, True), (False, True), (True, False), (False, False)]:
            grants = {"provision_keys": provision, "reveal_keys": reveal}
            issued = (await self.client.post(SETTINGS, headers=self.write_headers, json=grants)).json()
            token = issued.pop("token")
            with patch.object(main, "CONFIG_STORE", ConfigStore(self.config_store.path)) as restored:
                try:
                    status = await self.client.get(SETTINGS)
                finally:
                    restored.close()
            self.assertEqual(status.json(), issued)
            self.assertEqual(status.json(), {"configured": True, "updated_at": issued["updated_at"], **grants})
            self.assertNotIn(token, status.text)
            self.assertEqual(status.headers["cache-control"], "no-store")

    async def test_legacy_grants_backfill_only_after_auth_and_never_authorize(self):
        await self.login()
        issued = (await self.client.post(SETTINGS, headers=self.write_headers, json={"reveal_keys": True})).json()
        token = issued.pop("token")
        row = self.config_store.integration_token()
        self.config_store.set_integration_token(row._replace(provision_keys=None, reveal_keys=None))
        forged = token.replace("integration-reveal-", "integration-provision-reveal-")
        self.assertEqual((await self.client.get(API + "/virtual-keys", headers=auth(forged))).status_code, 401)
        self.assertEqual((await self.client.get(SETTINGS)).json(), {**issued, "provision_keys": None, "reveal_keys": None})
        with patch.object(self.config_store, "backfill_integration_grants", side_effect=OSError):
            self.assertEqual((await self.client.get(API + "/virtual-keys", headers=auth(token))).status_code, 200)
        self.assertIsNone(self.config_store.integration_token().reveal_keys)
        self.assertEqual((await self.client.get(API + "/virtual-keys", headers=auth(token))).status_code, 200)
        self.assertEqual((await self.client.get(SETTINGS)).json(), issued)
        self.config_store.set_integration_token(row._replace(provision_keys=1))
        self.assertEqual((await self.client.get(API + "/virtual-key-options", headers=auth(token))).status_code, 403)

    async def test_provisioning_is_opt_in_and_does_not_expand_other_credentials(self):
        regular = await self.issue()
        key = await self.make_key(name="既有 Key")
        endpoint = API + "/virtual-keys"
        body = {"name": "新用户", "provider_ids": ["alpha"]}
        for token, code in ((regular, 403), (key["api_key"], 401),
                            (regular.replace("integration-", "integration-provision-"), 401)):
            self.assertEqual((await self.client.post(endpoint, json=body, headers=auth(token))).status_code, code)
            response = await self.client.patch(endpoint + "/" + key["virtual_key"]["id"],
                                              json={"plan_id": None}, headers=auth(token))
            self.assertEqual(response.status_code, code)
        self.assertEqual((await self.client.get(API + "/plans", headers=auth(regular))).status_code, 200)
        self.assertEqual((await self.client.get(API + "/plans")).status_code, 401)
        self.assertEqual((await self.client.post(SETTINGS, json={"provision_keys": True})).status_code, 403)
        self.assertEqual((await self.client.post(SETTINGS, headers=self.write_headers,
                                                 json={"provision_keys": "false"})).status_code, 422)
        self.assertEqual(len(self.access.snapshot()["virtual_keys"]), 1)

    async def test_reveal_is_independent_and_only_returns_the_selected_virtual_key(self):
        first = await self.make_key(name="同名")
        second = await self.make_key(name="同名")
        key_id = second["virtual_key"]["id"]
        path = f"{API}/virtual-keys/{key_id}/reveal"

        async def rotate(**grants):
            result = await self.client.post(SETTINGS, headers=self.write_headers, json=grants)
            self.assertEqual(result.status_code, 200)
            return result.json()["token"]

        invalid = await self.client.post(SETTINGS, headers=self.write_headers, json={"reveal_keys": "true"})
        self.assertEqual(invalid.status_code, 422)
        regular = await self.issue()
        for headers, status in [({}, 401), (auth(first["api_key"]), 401), (auth(regular), 403),
                                (auth(regular.replace("integration-", "integration-reveal-")), 401)]:
            denied = await self.client.post(path, headers=headers)
            self.assertEqual(denied.status_code, status)
            self.assertEqual(denied.headers["cache-control"], "no-store")
            self.assertNotIn(second["api_key"], denied.text)
        provision = await rotate(provision_keys=True)
        self.assertEqual((await self.client.post(path, headers=auth(provision))).status_code, 403)
        reveal = auth(await rotate(reveal_keys=True))
        self.assertEqual((await self.client.get(API + "/virtual-key-options", headers=reveal)).status_code, 403)
        self.assertEqual((await self.client.post(API + "/virtual-keys", headers=reveal,
                                                 json={"name": "其他", "provider_ids": ["alpha"]})).status_code, 403)
        self.assertIn((await self.client.get(path, headers=reveal)).status_code, (404, 405))
        before = self.access.path.read_bytes()
        result = await self.client.post(path, headers=reveal)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"api_key": second["api_key"]})
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(self.access.path.read_bytes(), before)
        both = auth(await rotate(reveal_keys=True, provision_keys=True))
        self.client.cookies.clear()
        self.assertEqual((await self.client.post(path, headers=reveal)).status_code, 401)
        updated = await self.client.patch(f"{API}/virtual-keys/{key_id}", headers=both, json={"enabled": False})
        self.assertEqual(updated.status_code, 200)
        self.assertNotIn(second["api_key"], updated.text)
        self.assertNotIn(second["api_key"], (await self.client.get(API + "/virtual-keys", headers=both)).text)
        self.assertEqual((await self.client.post(path, headers=both)).json(), {"api_key": second["api_key"]})
        self.assertEqual(self.calls, [])

    async def test_reveal_missing_and_digest_only_keys(self):
        key = await self.make_key()
        token = (await self.client.post(SETTINGS, headers=self.write_headers, json={"reveal_keys": True})).json()["token"]
        document = json.loads(self.access.path.read_text())
        del document["virtual_keys"][0]["key_secret_ref"]
        self.access.path.write_text(json.dumps(document))
        for key_id, status in [("missing", 404), ("INVALID", 422), (key["virtual_key"]["id"], 409)]:
            result = await self.client.post(f"{API}/virtual-keys/{key_id}/reveal", headers=auth(token))
            self.assertEqual(result.status_code, status)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertNotIn(key["api_key"], result.text)
            self.assertNotIn(token, result.text)
        self.assertEqual(result.json()["detail"]["code"], "key_unavailable")

    async def test_virtual_key_options_require_provisioning_and_match_enabled_key_grants(self):
        path = API + "/virtual-key-options"
        regular = await self.issue()
        self.assertEqual((await self.client.get(path)).status_code, 401)
        self.assertEqual((await self.client.get(path, headers=auth(regular))).status_code, 403)
        token = (await self.client.post(SETTINGS, json={"provision_keys": True},
                                        headers=self.write_headers)).json()["token"]
        self.client.cookies.clear()
        h = auth(token)
        self.access.create_provider({"id": "empty", "name": "未配置", "base_url": "https://empty.example.test/v1"},
                                    self.access.revision)
        self.access.update_provider("beta", {"model_whitelist": ["up-b-sol"]}, self.access.revision)
        async def options(*ids):
            return await self.client.get(path, params=[("provider_ids", i) for i in ids], headers=h)

        rev = self.access.revision
        providers = [{"id": "alpha", "name": "服务商甲"}, {"id": "beta", "name": "服务商乙"}]
        for ids, policies in [
                ([], []), (["alpha"], [("policy-alpha", "甲策略")]), (["beta"], [("policy-beta", "乙策略")]),
                (["beta", "alpha"], [("policy-alpha", "甲策略"), ("policy-beta", "乙策略"), ("policy-mixed", "跨服务商策略")])]:
            response = await options(*ids)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json(), {"providers": providers,
                             "policies": [{"id": i, "name": n} for i, n in policies]})
        for ids in (["unknown"], ["empty"], ["alpha", "alpha"], [""]):
            self.assertEqual((await options(*ids)).status_code, 422)
        self.assertEqual(self.access.revision, rev)
        payload = {"name": "集成", "auto_enabled": True, "policy_id": "policy-mixed", "provider_ids": ["beta", "alpha"]}
        created = await self.client.post(API + "/virtual-keys", headers=h, json=payload)
        self.assertEqual(created.status_code, 201)
        self.assertEqual((await self.client.get(path, headers=auth(created.json()["api_key"]))).status_code, 401)
        self.access.update_provider("beta", {"enabled": False}, self.access.revision)
        self.assertEqual((await options()).json()["providers"], providers[:1])
        self.assertEqual((await options("beta", "alpha")).status_code, 422)
        self.assertEqual((await self.client.post(API + "/virtual-keys", headers=h, json=payload)).status_code, 422)
        self.assertEqual(self.calls, [])

    async def test_provision_list_plans_patch_and_keep_secret_and_spend(self):
        await self.login()
        token = (await self.client.post(SETTINGS, json={"provision_keys": True},
                                        headers=self.write_headers)).json()["token"]
        self.client.cookies.clear()
        h = auth(token)
        endpoint = API + "/virtual-keys"
        quota = main._quota_store()
        self.addCleanup(main._usage_store().close)
        plan = quota.save_plan(None, "小组套餐", 12, 34)
        plans = (await self.client.get(API + "/plans", headers=h)).json()
        self.assertEqual(plans["default_plan_id"], "default")
        self.assertIn(plan, plans["plans"])
        for bad in ({}, {"name": "未授权", "provider_ids": ["missing"]},
                    {"name": "缺少策略", "provider_ids": ["alpha"], "auto_enabled": True},
                    {"name": "伪造", "provider_ids": ["alpha"], "api_key": token}):
            resp = await self.client.post(endpoint, headers=h, json=bad)
            self.assertEqual(resp.status_code, 422)
            self.assertNotIn(token, resp.text)
        self.assertEqual(self.access.snapshot()["virtual_keys"], [])

        resp = await self.client.post(endpoint, headers=h, json={"name": "业务一", "provider_ids": ["alpha"],
                                                                  "model_ids": ["sol-a"]})
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        key, raw = resp.json()["virtual_key"], resp.json()["api_key"]
        self.assertEqual(self.access.authenticate(raw)["id"], key["id"])
        self.assertNotIn(raw, self.access.path.read_text())
        self.assertEqual((await self.models(raw)).status_code, 200)
        self.assertEqual((await self.client.get("/api/access", headers=h)).status_code, 401)
        self.assertEqual((await self.models(token)).status_code, 401)
        self.assertEqual((await self.client.post(f'/api/virtual-keys/{key["id"]}/reveal', headers=h)).status_code, 401)
        path = endpoint + "/" + key["id"]
        quota.admit(key["id"], "previous")
        quota.settle("previous", 2)
        original = quota.status(key["id"])
        self.assertEqual(original["plan_id"], None)
        for bad, code in (({"plan_id": "missing"}, 404), ({"name": "不应写入", "plan_id": plan["id"]}, 422),
                          ({"enabled": None}, 422), ({}, 422), ({"provider_ids": ["missing"]}, 422),
                          ({"model_ids": ["missing"]}, 422)):
            response = await self.client.patch(path, json=bad, headers=h)
            self.assertEqual(response.status_code, code, response.text)
        self.assertEqual(self.access.authenticate(raw)["name"], "业务一")
        self.assertEqual(quota.status(key["id"]), original)
        resp = await self.client.patch(path, json={"plan_id": plan["id"]}, headers=h)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["effective_plan_id"], plan["id"])
        self.assertNotIn(raw, resp.text)
        status = quota.status(key["id"])
        for period in ("5h", "7d"):
            self.assertEqual(status["windows"][period]["used_usd"], "2")
            self.assertEqual(status["windows"][period]["expires_at"], original["windows"][period]["expires_at"])
        self.assertEqual(quota.audit(key["id"])[0]["actor"], "integration-api")
        resp = await self.client.patch(path, json={"name": "新名称", "enabled": False}, headers=h)
        self.assertEqual(resp.json()["virtual_key"]["name"], "新名称")
        self.assertNotIn(raw, resp.text)
        self.assertEqual((await self.models(raw)).status_code, 401)
        resp = await self.client.patch(path, json={"plan_id": None}, headers=h)
        self.assertEqual(resp.json()["effective_plan_id"], "default")
        self.assertEqual((await self.client.patch(path, json={"enabled": True}, headers=h)).status_code, 200)
        self.assertEqual(self.access.authenticate(raw)["provider_ids"], ["alpha"])
        self.assertNotIn(raw, (await self.client.get(endpoint, headers=h)).text)
        self.assertEqual((await self.client.patch(endpoint + "/missing", json={"plan_id": None}, headers=h)).status_code, 404)
        self.assertEqual(self.calls, [])

    async def test_selectors_stats_and_quota_do_not_leak_secrets_or_other_keys(self):
        first = await self.make_key(name="统计")
        second = await self.make_key(name="另一个")
        key_id, second_id = first["virtual_key"]["id"], second["virtual_key"]["id"]
        token = await self.issue()
        self.client.cookies.clear()
        usage, quota = main._usage_store(), main._quota_store()
        self.addCleanup(usage.close)
        for i, (time, row_id, tokens) in enumerate(((15, key_id, 4), (3601, key_id, 20), (3601, second_id, 500),
                                                       (8001, key_id, 1000))):
            usage.record(dict(id=str(i), created_at=time, key_id=row_id, key_name="旧名称",
                              status=200, outcome="completed", input_tokens=tokens, output_tokens=1,
                              user_agent="private-agent", cost_usd=2.50))
        usage.writer.run(lambda db: db.execute("INSERT INTO quota_settings VALUES(1,1)").rowcount)
        plan = quota.save_plan(None, "集成套餐", 10, 40)
        quota.assign(key_id, plan["id"])
        quota.admit(key_id, "settled")
        quota.settle("settled", "2.5")

        async def post(path, payload):
            return await self.client.post(API + path, headers=auth(token), json=payload)

        for selector in ({"key_name": "统计"}, {"key_id": key_id}, {"api_key": first["api_key"]}):
            result = await post("/usage", {**selector, "start": 0, "end": 7200})
            self.assertEqual(result.status_code, 200, result.text)
            stats = result.json()["stats"]
            self.assertEqual((stats["total"], stats["input_tokens"], stats["cost_usd"]), (2, 24, 5))
            result = await post("/quota", selector)
            self.assertEqual(result.status_code, 200, result.text)
            body = result.json()
            self.assertEqual((body["enabled"], body["effective_plan"], body["windows"]["5h"]["remaining_usd"]),
                             (True, plan, "7.5"))
            self.assertIsInstance(body["windows"]["7d"]["expires_at"], int)
            self.assertNotIn(first["api_key"], result.text)

        disabled = self.key_payload(name="统计", models=[])
        disabled.pop("expected_revision")
        disabled["enabled"] = False
        self.access.update_key(second_id, disabled, self.access.revision)
        self.assertEqual((await post("/quota", {"key_name": "统计"})).status_code, 409)
        result = await post("/quota", {"api_key": second["api_key"]})
        self.assertEqual((result.status_code, result.json()["virtual_key"]["enabled"]), (200, False))
        self.assertEqual(result.json()["effective_plan_id"], "default")
        self.assertEqual((await self.models(second["api_key"])).status_code, 401)
        self.assertEqual((await post("/quota", {"key_id": "missing"})).status_code, 404)
        self.assertEqual((await post("/quota", {"api_key": "unknown"})).status_code, 404)
        for payload in ({"api_key": first["api_key"], "key_name": "统计"},
                        {"api_key": "bad-key" * 600}, {"api_key": {"value": first["api_key"]}},
                        {"api_key": first["api_key"], "unknown": token}, {}):
            invalid = await post("/quota", payload)
            self.assertEqual(invalid.status_code, 422, invalid.text)
            self.assertEqual(invalid.headers["cache-control"], "no-store")
            self.assertNotIn(first["api_key"], invalid.text)
            self.assertNotIn(token, invalid.text)

    async def test_reset_is_scoped_confirmed_and_audited_without_clearing_history(self):
        first, second = await self.make_key(name="甲"), await self.make_key(name="乙")
        a, b = first["virtual_key"]["id"], second["virtual_key"]["id"]
        token = await self.issue()
        quota, usage = main._quota_store(), main._usage_store()
        self.addCleanup(usage.close)
        plan = quota.save_plan(None, "自定义", 20, 80)
        quota.assign(b, plan["id"])
        for key in (a, b):
            quota.admit(key, key + "-settled")
            quota.settle(key + "-settled", 5)
        quota.admit(a, "pending")
        quota.pending("pending")
        usage.record(dict(id="historic", created_at=10, key_id=a, key_name="甲"))
        reason = "合成集成测试"

        async def reset(path, payload, headers=None):
            return await self.client.post(API + "/quota/" + path, json={"reason": reason, **payload},
                                          headers=auth(token) if headers is None else headers)

        def used(key, period):
            return quota.status(key)["windows"][period]["used_usd"]

        body = {"key_name": "甲", "period": "5h"}
        self.assertEqual((await reset("reset", {**body, "confirm": True}, self.write_headers)).status_code, 401)
        for confirm in (False, "true", 1):
            self.assertEqual((await reset("reset", {**body, "confirm": confirm})).status_code, 422)
        self.assertEqual((await reset("reset-all", {"confirm": True})).status_code, 422)
        self.assertEqual((await reset("reset-all", {"confirm": True, "plan_id": "missing"})).status_code, 404)
        self.assertEqual((used(a, "5h"), used(b, "5h")), ("5", "5"))
        self.assertEqual((await reset("reset", {**body, "confirm": True})).status_code, 200)
        self.assertEqual((used(a, "5h"), used(a, "7d"), used(b, "5h")), ("0", "5", "5"))
        self.assertEqual(quota.audit(a)[0]["actor"], "integration-api")
        self.assertEqual(quota.audit(a)[0]["reason"], reason)
        result = await reset("reset-all", {"confirm": True, "plan_id": plan["id"]})
        self.assertEqual((result.status_code, result.json()), (200, {"count": 1}))
        self.assertEqual((used(a, "7d"), used(b, "7d")), ("5", "0"))
        result = await reset("reset", {"confirm": True, "period": "all", "api_key": first["api_key"]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(quota.status(a)["pending_count"], 1)
        self.assertIsNone(quota.status(a)["windows"]["7d"]["expires_at"])
        self.assertEqual(usage.key_stats(a, start=0, end=100)["total"], 1)
        result = await reset("reset-all", {"confirm": True, "plan_id": None})
        self.assertEqual(result.json(), {"count": 2})
