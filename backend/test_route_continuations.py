"""Automatic tool affinity uses synthetic upstreams and isolated stores only."""
import json
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from backend.route_continuations import ContinuationRoutes, RouteBinding, digest
from backend.test_access_api import AccessApiFixture, main


class RegistryTests(unittest.TestCase):
    def test_expiry_collision_scope_and_no_sensitive_payload_retention(self):
        now = [0]
        store = ContinuationRoutes(ttl=10, capacity=2, clock=lambda: now[0])
        binding = RouteBinding(digest('private-task'), 'policy-hash', 'provider', 'model', 'upstream', 'connection-hash')
        output = [{'type': 'function_call_output', 'call_id': 'call-private', 'output': 'private-result'}]
        store.remember('key-session', 'call-private', 'function_call', binding)
        self.assertEqual(store.resolve('key-session', binding.task, output), binding)
        for scope, task in [('other-key', binding.task), ('key-session', digest('other-task'))]:
            with self.assertRaises(HTTPException):
                store.resolve(scope, task, output)
        for secret in ('private-task', 'private-result', 'call-private'):
            self.assertNotIn(secret, repr(store._entries))
        now[0] = 11
        with self.assertRaises(HTTPException):
            store.resolve('key-session', binding.task, output)
        store.remember('key-session', 'call-private', 'function_call', binding)
        store.remember('key-session', 'call-private', 'custom_tool_call', binding)
        with self.assertRaises(HTTPException):
            store.resolve('key-session', binding.task, output)
        for i in range(3):
            store.remember('key-session', str(i), 'function_call', binding)
        self.assertEqual(len(store._entries), 2)


class AutomaticContinuationTests(AccessApiFixture):
    async def setup_auto(self):
        created = await self.make_key(auto=True, policy='policy-alpha')
        self.token = created['api_key']
        self.first = [{'role': 'user', 'content': 'inspect synthetic task'}]
        self.output = [{'type': 'function_call_output', 'call_id': 'call-1', 'output': 'synthetic result'}]
        self.responses = []
        self.stream_failure = False
        self.custom = False

    def tool_upstream(self, request):
        self.calls.append(request)
        sent = json.loads(request.content)
        kind = 'custom_tool_call' if self.custom else 'function_call'
        item = {'type': kind, 'call_id': f'call-{len(self.calls)}', 'name': 'synthetic_tool', 'arguments': '{}'}
        body = {'id': f'resp-{len(self.calls)}', 'object': 'response', 'status': 'completed',
                'model': sent['model'], 'output': [item]}
        self.responses.append(item)
        if sent.get('stream'):
            events = [{'type': 'response.output_item.done', 'item': item}]
            if self.stream_failure:
                body['status'] = 'failed'
                events.append({'type': 'response.failed', 'response': body})
            else:
                events.append({'type': 'response.completed', 'response': body})
            encoded = ''.join('data: '+json.dumps(event)+'\n\n' for event in events)
            return httpx.Response(200, content=encoded.encode(), headers={'Content-Type': 'text/event-stream'})
        return httpx.Response(200, json=body)

    async def send_auto(self, inputs, **extra):
        return await self.post(self.token, {'model': '自动优选', 'input': inputs, **extra})

    async def test_grouped_direct_continuation_keeps_effort_and_connection(self):
        await self.setup_auto()
        base = "gemini-4-hydrogen"
        for level in ("medium", "high"):
            self.config.models.append(main.DemoModel(id=f"fixture-{level}", name=f"{base}-{level}",
                                      upstream=f"{base}-{level}", description="fixture"))
        args = {"providers": ["beta"], "models": ["fixture-medium", "fixture-high"]}
        key = (await self.make_key(**args))["api_key"]
        other = (await self.make_key(**args))["api_key"]
        continuation = {"model": base, "input": self.first + self.output}
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            first = await self.post(key, {"model": base, "input": self.first, "stream": True, "reasoning": {"effort": "high"}})
            self.assertIn('response.completed', first.text)
            resumed = await self.post(key, continuation)
            self.assertEqual(resumed.status_code, 200, resumed.text)
            changed = await self.post(key, {**continuation, "reasoning": {"effort": "medium"}})
            self.assertEqual(changed.status_code, 409)
            self.assertEqual((await self.post(other, continuation)).status_code, 409)
        self.assertEqual([json.loads(r.content)["model"] for r in self.calls], [base + "-high"] * 2)
        self.assertTrue(all(r.url.host == "beta.example.test" for r in self.calls))

    async def test_single_mapping_keeps_real_variant_through_direct_and_automatic_tool_turns(self):
        await self.setup_auto()
        base = "gemini-4-neon"
        self.config.models.append(main.DemoModel(id="neon", name=base, upstream=base,
                                  upstream_efforts=["medium", "high"], description="fixture"))
        self.access.update_provider("alpha", {"model_whitelist": [base, base + "-medium", "up-a-sol", "up-a-luna"]},
                                    self.access.revision)
        self.access.update_provider("beta", {"model_whitelist": [base + "-high", "up-b-sol"]}, self.access.revision)
        policy = self.config.policies[1]
        policy.allowed_models = ["neon"]
        policy.final_default = "neon"
        policy.tier_models = dict.fromkeys(policy.tier_models, "neon")
        providers = ["alpha", "beta"]
        direct = (await self.make_key(providers=providers, models=["neon"]))["api_key"]
        auto = (await self.make_key(providers=providers, auto=True, policy=policy.id))["api_key"]
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            for key, name, stream in ((direct, base, True), (auto, "自动优选", False)):
                first = await self.post(key, {"model": name, "input": self.first, "stream": stream,
                                              "reasoning": {"effort": "high", "summary": "auto"}})
                self.assertEqual(first.status_code, 200, first.text)
                output = {**self.output[0], "call_id": self.responses[-1]["call_id"]}
                continuation = {"model": name, "input": self.first + [output]}
                resumed = await self.post(key, {**continuation, "stream": not stream})
                self.assertEqual(resumed.status_code, 200, resumed.text)
                changed = await self.post(key, {**continuation, "reasoning": {"effort": "medium"}})
                self.assertEqual(changed.status_code, 409, changed.text)
        sent = [json.loads(r.content) for r in self.calls]
        self.assertEqual([r["model"] for r in sent], [base + "-high"] * 4)
        self.assertEqual([r.get("reasoning") for r in sent], [{"summary": "auto"}, None] * 2)
        self.assertTrue(all(r.url.host == "beta.example.test" for r in self.calls))
        self.classify.assert_awaited_once()

    async def test_stream_and_nonstream_repeated_tools_keep_original_route_without_reclassification(self):
        await self.setup_auto()
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            first = await self.send_auto(self.first, stream=True)
            self.assertEqual(first.status_code, 200, first.text)
            self.classify.reset_mock()
            second_inputs = self.first + [self.responses[0]] + self.output
            result = await self.send_auto(second_inputs, stream=False, reasoning={'effort': 'high'}, tools=[])
            self.assertEqual(result.status_code, 200, result.text)
            third = await self.send_auto(second_inputs + [self.responses[1], {'type': 'function_call_output', 'call_id': 'call-2', 'output': 'next'}], stream=True)
            self.assertEqual(third.status_code, 200, third.text)
        self.classify.assert_not_awaited()
        sent = [json.loads(r.content) for r in self.calls]
        self.assertEqual([r['model'] for r in sent], ['up-a-sol'] * 3)
        self.assertEqual(sent[1]['input'], second_inputs)
        self.assertEqual(sent[1]['reasoning'], {'effort': 'high'})
        self.assertTrue(all(r.url.host == 'alpha.example.test' for r in self.calls))

    async def test_short_followup_is_classified_with_user_and_assistant_context(self):
        await self.setup_auto()
        history = [
            {'role': 'system', 'content': 'must not be sent to the classifier'},
            {'role': 'user', 'content': '为现有服务设计权限隔离改造'},
            {'role': 'assistant', 'content': '方案：收紧授权边界，实施改造并运行回归测试。'},
            {'role': 'tool', 'content': 'secret tool output must not be sent'},
            {'role': 'user', 'content': '按方案实施'},
        ]
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            result = await self.send_auto(history)
        self.assertEqual(result.status_code, 200, result.text)
        self.classify.assert_awaited_once()
        classification = self.classify.await_args.args[1]
        task = json.loads(classification.task)
        self.assertEqual(task['current_user_message'], '按方案实施')
        self.assertEqual([item['role'] for item in task['history']], ['user', 'assistant'])
        self.assertIn('权限隔离改造', task['history'][0]['content'])
        self.assertIn('回归测试', task['history'][1]['content'])
        self.assertNotIn('must not be sent', classification.task)
        self.assertNotIn('secret tool output', classification.task)
        sent = json.loads(self.calls[0].content)
        self.assertEqual(sent['input'], history)

    async def test_contextless_continue_returns_machine_readable_error_without_routing(self):
        await self.setup_auto()
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            result = await self.send_auto('继续')
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['error']['code'], 'missing_context')
        self.assertIn('完整任务', result.json()['error']['message'])
        self.classify.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_unknown_other_key_changed_task_and_session_are_rejected_before_classification(self):
        await self.setup_auto()
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            self.assertEqual((await self.send_auto(self.first)).status_code, 200)
            self.classify.reset_mock()
            other = await self.make_key(name='another key', auto=True, policy='policy-alpha')
            body = {'model': '自动优选', 'input': self.first + self.output}
            self.assertEqual((await self.post(other['api_key'], body)).status_code, 409)
            self.assertEqual((await self.send_auto([{'role': 'user', 'content': 'other task'}]+self.output)).status_code, 409)
            unknown = [{'type': 'function_call_output', 'call_id': 'unknown', 'output': 'x'}]
            self.assertEqual((await self.send_auto(self.first+unknown)).status_code, 409)
            response = await self.client.post('/v1/responses', json=body, headers={'Authorization': f'Bearer {self.token}', 'session_id': 'another-session'})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(len(self.calls), 1)
            self.classify.assert_not_awaited()

    async def test_narrowed_candidates_and_connection_changes_never_switch_provider(self):
        await self.setup_auto()
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            await self.send_auto(self.first)
            self.classify.reset_mock()
            denied = await self.send_auto(self.first+self.output, allowed_models=['alpha--luna-a'])
            self.assertEqual(denied.status_code, 403, denied.text)
            self.access.update_provider('alpha', {'api_key': 'synthetic-rotated-key'}, self.access.revision)
            changed = await self.send_auto(self.first+self.output)
            self.assertEqual(changed.status_code, 409, changed.text)
            self.assertEqual(len(self.calls), 1)
            self.classify.assert_not_awaited()

    async def test_custom_tool_and_new_user_task(self):
        await self.setup_auto()
        self.custom = True
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            await self.send_auto(self.first)
            result = await self.send_auto(self.first + [{'type': 'custom_tool_call_output', 'call_id': 'call-1', 'output': 'done'}])
            self.assertEqual(result.status_code, 200, result.text)
            self.classify.assert_awaited_once()
            new_task = await self.send_auto(self.first + self.output + [{'role': 'user', 'content': 'new independent task'}])
            self.assertEqual(new_task.status_code, 200, new_task.text)
            self.assertEqual(self.classify.await_count, 2)

    async def test_public_candidate_ids_keep_original_internal_connection(self):
        await self.setup_auto()
        key = next(k for k in self.access.snapshot()["virtual_keys"] if k["auto_enabled"])
        self.access.update_key(key["id"], {"provider_ids": ["alpha", "beta"]}, self.access.revision)
        with patch.object(self.proxy, "transport", httpx.MockTransport(self.tool_upstream)):
            first = await self.send_auto(self.first, allowed_models=["sol-a"])
            self.assertEqual(first.status_code, 200, first.text)
            self.classify.reset_mock()
            continued = await self.send_auto(self.first + self.output, allowed_models=["sol-a"])
            self.assertEqual(continued.status_code, 200, continued.text)
            self.access.update_provider("alpha", {"enabled": False}, self.access.revision)
            refused = await self.send_auto(self.first + self.output, allowed_models=["sol-a"])
            self.assertEqual(refused.status_code, 403, refused.text)
            self.assertEqual(len(self.calls), 2)
            self.assertTrue(all(call.url.host == "alpha.example.test" for call in self.calls))
            self.classify.assert_not_awaited()

    async def test_parallel_tasks_and_initial_string_input_do_not_cross_routes(self):
        await self.setup_auto()
        second_task = [{'role': 'user', 'content': 'second independent task'}]
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            await self.send_auto('inspect synthetic task')
            await self.send_auto(second_task)
            self.assertEqual(self.classify.await_count, 2)
            self.classify.reset_mock()
            # Out-of-order completion still uses each task's issued call ID.
            response = await self.send_auto(second_task + [{'type': 'function_call_output', 'call_id': 'call-2', 'output': 'done'}])
            self.assertEqual(response.status_code, 200, response.text)
            response = await self.send_auto(self.first + self.output)
            self.assertEqual(response.status_code, 200, response.text)
            mixed = await self.send_auto(self.first + self.output + [{'type': 'function_call_output', 'call_id': 'call-2', 'output': 'done'}])
            self.assertEqual(mixed.status_code, 409)
            self.classify.assert_not_awaited()

    async def test_policy_and_revoked_grants_fail_closed(self):
        await self.setup_auto()
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            await self.send_auto(self.first)
            self.classify.reset_mock()
            config = self.config.model_dump()
            config['policies'][0]['name'] = 'changed policy'
            self.config_store.save(config, expected_revision=self.config_store.revision)
            result = await self.send_auto(self.first+self.output)
            self.assertEqual(result.status_code, 409, result.text)
            self.access.update_provider('alpha', {'enabled': False}, self.access.revision)
            result = await self.send_auto(self.first+self.output)
            self.assertEqual(result.status_code, 403, result.text)
            self.assertEqual(len(self.calls), 1)
            self.classify.assert_not_awaited()

    async def test_failed_stream_does_not_publish_route_and_partial_context_is_rejected(self):
        await self.setup_auto()
        self.stream_failure = True
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)):
            await self.send_auto(self.first, stream=True)
            self.classify.reset_mock()
            result = await self.send_auto(self.first+self.output)
            self.assertEqual(result.status_code, 409)
            partial = await self.send_auto(self.output)
            self.assertEqual(partial.status_code, 409)
            self.assertEqual(len(self.calls), 1)
            self.classify.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
