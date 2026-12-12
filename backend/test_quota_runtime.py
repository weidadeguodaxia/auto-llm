"""Quota acceptance through managed ASGI + mock transport + per-test SQLite."""
import asyncio
from contextlib import closing
from decimal import Decimal
import json
import os
from threading import Event
from unittest.mock import patch

import httpx

from backend import quota_pricing
from backend.jev import JevSettings
from backend.proxy import ProxyError
from backend.test_access_api import AccessApiFixture, main
from backend.test_streaming_api import AsgiExchange, SyntheticStream, response_event


USAGE = {'input_tokens': 5, 'output_tokens': 2, 'input_tokens_details': {'cached_tokens': 0}}
RATE = {'input': '1', 'output': '2', 'cached_input': None, 'cache_write': None}
AMOUNT = '0.000009'


class QuotaRuntimeTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.dict(os.environ, {
            'AUTO_LLM_USAGE_DB': str(self.directory / 'usage.sqlite3'),
            'AUTO_LLM_MODEL_SYNC_ENABLED': 'false',
        }, clear=True))
        self.usage = main._usage_store()
        self.stack.callback(self.usage.close)
        self.ledger = main._quota_store()
        self.assertIs(self.ledger, main._quota_store())
        self.assertEqual(self.ledger.path, self.usage.path)
        key, self.token = self.access.create_key({
            'name': 'synthetic', 'provider_ids': ['alpha'], 'model_ids': ['sol-a'],
            'auto_enabled': True, 'policy_id': 'policy-alpha', 'enabled': True,
        }, self.access.revision)
        self.key_id = key['id']
        self.body = {'model': 'auto-sol', 'input': 'local test'}

    def enable(self, priced=True):
        if priced:
            quota_pricing.set_rate(self.usage, 'up-a-sol', RATE)
        self.usage.writer.run(lambda db: db.execute('INSERT INTO quota_settings VALUES(1,1)').rowcount)

    def rows(self):
        with closing(self.usage.connect()) as db:
            return [tuple(r) for r in db.execute('SELECT state,amount_usd FROM quota_requests ORDER BY rowid')]

    def handler(self, responder):
        async def handle(request):
            self.calls.append(request)
            self.assertEqual(self.rows()[-1], ('inflight', None))
            return await responder(request)
        self.proxy.transport = httpx.MockTransport(handle)

    async def request(self, **changes):
        return await self.post(self.token, {**self.body, **changes})

    async def test_imported_efforts_use_exact_variant_price_then_base_price(self):
        base = 'gemini-4-neon'
        self.config.models.append(main.DemoModel(id='neon', name=base, upstream=base,
                                  upstream_efforts=['low', 'high'], description='fixture'))
        self.access.update_provider('alpha', {'model_whitelist': ['up-a-sol', 'up-a-luna', base + '-low', base + '-high']},
                                    self.access.revision)
        self.enable()
        quota_pricing.set_rate(self.usage, base + '-high', RATE)
        await self.login()
        summary = (await self.client.get('/api/quota')).json()
        self.assertNotIn(base + '-low', summary['missing_models'])
        self.assertNotIn(base + '-high', summary['missing_models'])
        self.assertNotIn(base, summary['missing_models'])
        self.assertIn(base, summary['reference_priced_models'])
        quota_pricing.set_rate(self.usage, base, {**RATE, 'input': str(Decimal(RATE['input']) * 2)})
        updated = (await self.client.get('/api/quota')).json()
        self.assertNotIn(base + '-low', updated['missing_models'])
        self.assertNotIn(base, updated['reference_priced_models'])

        async def respond(request):
            return httpx.Response(200, json={'object': 'response', 'id': 'test', 'status': 'completed',
                                             'model': json.loads(request.content)['model'], 'output': [], 'usage': USAGE})

        self.handler(respond)
        for level in ('high', 'low'):
            result = await self.request(model=base, reasoning={'effort': level})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(json.loads(self.calls[-1].content)['model'], base + '-' + level)
        high, low = self.rows()
        self.assertEqual((high[0], low[0]), ('settled', 'settled'))
        self.assertGreater(Decimal(low[1]), Decimal(high[1]))

    async def test_claude_variant_auto_matches_in_coverage_enable_and_ledger(self):
        base = 'claude-opus-5-5'
        self.config.models.append(main.DemoModel(id='opus', name=base, upstream=base,
                                  upstream_efforts=['none', 'low', 'medium', 'high'], upstream_bare_none=True, description='fixture'))
        self.access.update_provider('alpha', {'model_whitelist': ['up-a-sol', 'up-a-luna', base,
                                    *(f'{base}-{level}' for level in ('low', 'medium', 'high'))]}, self.access.revision)
        self.config.policies[0].allowed_models.append('opus')
        self.config_store.save(self.config.model_dump(), expected_revision=1)
        for model in ('up-a-sol', 'up-a-luna'):
            quota_pricing.set_rate(self.usage, model, RATE)
        await self.login()
        summary = (await self.client.get('/api/quota')).json()
        self.assertEqual(summary['reference_priced_models'], [base])
        self.assertFalse(summary['required_missing_models'])
        self.assertNotIn(base, [r['model'] for r in summary['rates']])
        response = await self.client.post('/api/quota/enable', headers=self.write_headers, json={'confirm': True})
        self.assertEqual(response.status_code, 200, response.text)

        async def respond(request):
            self.assertEqual(json.loads(request.content)['model'], base + '-high')
            return httpx.Response(200, json={'object': 'response', 'id': 'test', 'status': 'completed',
                                             'model': base + '-high', 'output': [], 'usage': USAGE})

        self.handler(respond)
        result = await self.request(model=base, reasoning={'effort': 'high'})
        self.assertEqual(result.status_code, 200, result.text)
        image = [{'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'data:image/png;base64,AA=='}]}]
        img_result = await self.request(model=base, reasoning={'effort': 'high'}, input=image)
        self.assertEqual(img_result.status_code, 200, img_result.text)
        file_result = await self.request(model=base, reasoning={'effort': 'high'},
                                         input=[{'role': 'user', 'content': [{'type': 'input_file', 'file_id': 'file-1'}]}])
        self.assertEqual(file_result.status_code, 422, file_result.text)
        self.assertEqual(file_result.json()['error']['code'], 'quota_price_unavailable')
        self.assertEqual(self.rows(), [('settled', '0.00006'), ('settled', '0.00006')])

    async def test_real_ledger_image_direct_and_tool_costs_via_mock_responses(self):
        from backend.test_quota_image_pricing import MODEL, RATES, COST, USAGE as IMAGE_USAGE
        # The alias routes to up-a-sol, but only the upstream model name has an image rate.
        self.usage.save_prices({'version': 'fixture', 'models': {}, 'image_models': {'up-a-sol': RATES}})
        self.enable(priced=False)
        image_usage = dict(IMAGE_USAGE)
        tools = [{'type':'image_generation', 'model':MODEL}]
        async def respond(request):
            payload = json.loads(request.content)
            extra = ({'usage': USAGE, 'tools':tools, 'output':[{'type':'image_generation_call','status':'completed'}],
                      'tool_usage':{'image_gen': image_usage}} if payload.get('tools') else {'usage': image_usage})
            if payload.get('stream'):
                return httpx.Response(200, content=response_event(**extra), headers={'content-type':'text/event-stream'})
            return httpx.Response(200, json={'object':'response','id':'test','status':'completed',
                                              'model':'up-a-sol','output':[], **extra})
        self.handler(respond)
        for stream in (False, True):
            self.assertEqual((await self.request(stream=stream)).status_code, 200)
        self.usage.save_prices({'version':'new', 'models':{'up-a-sol':RATE}, 'image_models':{MODEL:RATES}})
        for stream in (False, True):
            self.assertEqual((await self.request(stream=stream, tools=tools)).status_code, 200)
        expected = [('settled', str(COST))]*2 + [('settled', str(COST+Decimal(AMOUNT)))]*2
        self.assertEqual(self.rows(), expected)
        for period in ('5h','7d'):
            self.assertEqual(Decimal(self.ledger.status(self.key_id)['windows'][period]['used_usd']),
                             COST*4 + Decimal(AMOUNT)*2)
        del image_usage['cached_tokens_details']
        self.assertEqual((await self.request(tools=tools)).status_code, 200)
        self.assertEqual(self.rows()[-1], ('pending', None))
        self.assertEqual((await self.request(tools=tools)).status_code, 200)
        self.assertEqual(len(self.calls), 6)

    async def test_gemini_image_input_and_implicit_image_output_settle_at_text_rate(self):
        from backend.test_quota_image_pricing import USAGE as IMAGE_TOOL_USAGE

        model = 'gemini-4-neon-medium'
        self.enable(priced=False)
        self.access.update_provider('alpha', {'model_whitelist': ['up-a-sol', 'up-a-luna', model]}, self.access.revision)
        quota_pricing.set_rate(self.usage, 'gemini-4-neon', RATE)
        media = [{'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'data:image/png;base64,eA=='}]}]
        tool = {'type': 'image_generation'}
        separate_usage = {}

        async def respond(request):
            body = json.loads(request.content)
            self.assertEqual(body['model'], model)
            self.assertEqual(body['input'], media)
            self.assertEqual(body['tools'], [tool])  # No upstream tool-model injection.
            result = {'usage': {**USAGE, 'input_tokens_details': {'cached_tokens': 0, 'image_tokens': 4},
                                'output_tokens_details': {'image_tokens': 2}},
                      'output': [{'type': 'image_generation_call', 'status': 'completed'}],
                      'tool_usage': separate_usage}
            if body.get('stream'):
                return httpx.Response(200, content=response_event(model=model, **result),
                                      headers={'content-type': 'text/event-stream'})
            return httpx.Response(200, json={'object': 'response', 'id': 'test', 'status': 'completed',
                                              'model': model, **result})

        self.handler(respond)
        for stream in (False, True):
            response = await self.request(model=model, input=media, stream=stream, tools=[tool])
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.rows(), [('settled', AMOUNT)] * 2)
        with closing(self.usage.connect()) as db:
            records = db.execute('SELECT cost_usd,cost_note FROM requests ORDER BY rowid').fetchall()
            self.assertEqual([r['cost_usd'] for r in records], [float(AMOUNT)] * 2)
            self.assertTrue(all('Gemini' in r['cost_note'] for r in records))
        separate_usage['image_gen'] = IMAGE_TOOL_USAGE
        self.assertEqual((await self.request(model=model, input=media, tools=[tool])).status_code, 200)
        self.assertEqual(self.rows()[-1], ('pending', None))  # Never double charge an unattributed bucket.

    async def test_default_image_model_is_forwarded_and_priced_without_changing_route(self):
        from backend.test_quota_image_pricing import MODEL, RATES, COST, USAGE as IMAGE_USAGE

        explicit = 'synthetic-explicit-image'
        self.usage.save_prices({'version': 'fixture', 'models': {'up-a-sol': RATE}, 'image_models': {
            MODEL: RATES, explicit: {**RATES, 'image': {**RATES['image'], 'output': 60}},
        }})
        self.enable(priced=False)
        missing = {'type': 'image_generation', 'size': '1024x1024'}
        function = {'type': 'function', 'name': 'synthetic', 'model': 'untouched'}
        expected_tool = MODEL
        async def respond(request):
            sent = json.loads(request.content)
            self.assertEqual(sent['model'], 'up-a-sol')
            self.assertEqual(sent['tools'], [function, {**missing, 'model': expected_tool}])
            result = {'usage': USAGE, 'tools': sent['tools'], 'tool_usage': {'image_gen': IMAGE_USAGE},
                      'output': [{'type': 'image_generation_call', 'status': 'completed'}]}
            if sent.get('stream'):
                return httpx.Response(200, content=response_event(**result), headers={'content-type': 'text/event-stream'})
            return httpx.Response(200, json={'id': 'test', 'object': 'response', 'model': sent['model'],
                                             'status': 'completed', **result})
        self.handler(respond)
        with patch.dict(os.environ, {'AUTO_LLM_DEFAULT_IMAGE_MODEL': MODEL}):
            self.assertEqual((await self.request(tools=[function, missing])).json()['model'], 'auto-sol')
            self.classify.assert_not_awaited()
            response = await self.request(model='自动优选', stream=True, tools=[function, missing])
            self.assertEqual(response.status_code, 200, response.text)
            self.classify.assert_awaited_once()
            expected_tool = explicit
            response = await self.request(tools=[function, {**missing, 'model': explicit}])
            self.assertEqual(response.status_code, 200, response.text)
        billed = COST + Decimal(AMOUNT)
        self.assertEqual(self.rows(), [('settled', str(billed))] * 2 +
                         [('settled', str(billed + Decimal('0.0012')))])
        with closing(self.usage.connect()) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT cost_usd FROM requests ORDER BY rowid')],
                             [float(billed), float(billed), float(billed + Decimal('0.0012'))])

    async def test_image_model_default_errors_do_not_send_or_admit(self):
        from backend.test_quota_image_pricing import MODEL, RATES

        self.usage.save_prices({'version': 'fixture', 'models': {'up-a-sol': RATE},
                                'image_models': {MODEL: RATES}})
        self.enable(priced=False)
        tool = {'type': 'image_generation'}
        for default, declaration, reason in (
            ('', tool, '未配置默认生图模型'),
            ('unpriced-image', tool, '图像工具模型没有可用图像费率'),
            (MODEL, {**tool, 'model': 'unpriced-image'}, '图像工具模型没有可用图像费率'),
            *((MODEL, {**tool, 'model': value}, 'model 必须为非空') for value in (None, '', '  ', [])),
        ):
            for stream in (False, True):
                with self.subTest(default=default, tool=declaration, stream=stream), \
                        patch.dict(os.environ, {'AUTO_LLM_DEFAULT_IMAGE_MODEL': default}):
                    response = await self.request(stream=stream, tools=[declaration])
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json()['error']['code'], 'quota_price_unavailable')
                    self.assertIn(reason, response.json()['error']['message'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows(), [])

    async def test_default_is_forwarded_without_enabling_quota(self):
        tool = {'type': 'image_generation'}
        for default in ('', 'synthetic-unpriced-image'):
            with patch.dict(os.environ, {'AUTO_LLM_DEFAULT_IMAGE_MODEL': default}):
                self.assertEqual((await self.request(tools=[tool])).status_code, 200)
            body = json.loads(self.calls[-1].content)
            self.assertEqual(body['tools'], [{**tool, 'model': default} if default else tool])
        self.assertEqual(self.rows(), [])

    async def test_fast_contract_actual_tier_self_quota_and_isolation(self):
        self.enable()
        quota_pricing.set_rate(self.usage, 'up-a-sol', {**RATE, 'priority': {**RATE, 'output': '12'}})
        async def respond(req):
            payload = json.loads(req.content)
            self.assertIn(payload['service_tier'], ('priority', 'fast'))
            if payload.get('stream'):
                return httpx.Response(200, content=response_event(usage=USAGE, service_tier='default'),
                                      headers={'content-type':'text/event-stream'})
            return httpx.Response(200, json={'object':'response','id':'test','status':'completed','output':[],
                                              'usage':USAGE,'service_tier':'fast','model':'up-a-sol'})
        self.handler(respond)
        first = await self.request(service_tier='priority')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers['x-codex-primary-window-minutes'], '300')
        streamed = await self.request(stream=True, service_tier='fast')
        self.assertEqual(streamed.status_code, 200)
        self.assertEqual(streamed.headers['x-codex-secondary-window-minutes'], '10080')
        self.assertEqual(self.rows(), [('settled', '0.000029'), ('settled', AMOUNT)])
        second = await self.make_key()
        for token, total in ((self.token, Decimal('0.000038')), (second['api_key'], Decimal(0))):
            r = await self.client.get('/v1/quota', headers={'Authorization':'Bearer '+token})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.headers['cache-control'], 'no-store')
            self.assertEqual(Decimal(r.json()['windows']['5h']['remaining_usd']), Decimal(25)-total)
            self.assertEqual(r.json()['inflight_count'], 0)
        self.assertEqual((await self.client.get('/v1/quota')).status_code, 401)
        self.ledger.admit(self.key_id, 'in-progress')
        mine = {'Authorization':'Bearer '+self.token}
        self.assertEqual((await self.client.get('/v1/quota', headers=mine)).json()['inflight_count'], 1)
        self.ledger.settle('in-progress', 0)
        self.ledger.admit(self.key_id, 'unknown')
        self.ledger.pending('unknown')
        status = (await self.client.get('/v1/quota', headers={'Authorization':'Bearer '+self.token})).json()
        self.assertFalse(status['blocked'])
        self.assertEqual(status['pending_count'], 1)

    async def test_vision_file_passthrough_and_modality_error_before_admission(self):
        model = 'gpt-6.2-astra'
        next(m for m in self.config.models if m.id == 'sol-a').upstream = model
        self.access.update_provider('alpha', {'model_whitelist':[model, 'up-a-luna']}, self.access.revision)
        self.usage.save_prices({'version':'fixture','models':{model:RATE}})
        self.enable(priced=False)
        file = {'type':'input_file', 'file_id':'file-synthetic', 'detail':'high'}
        image = {'type':'input_image','image_url':'data:image/png;base64,AA=='}
        for kind in ('input_audio', 'input_video'):
            res = await self.request(input=[{'role':'user','content':[{'type':kind}]}])
            self.assertEqual((res.status_code,res.json()['error']['code']),(400,'unsupported_input_modality'))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.calls, [])
        async def respond(req):
            self.assertEqual(json.loads(req.content)['input'], payload)
            return httpx.Response(200,json={'object':'response','id':'resp_test','model':model,'status':'completed',
                'output':[], 'usage':{**USAGE,'input_tokens_details':{'cached_tokens':0,'image_tokens':3}}})
        self.handler(respond)
        for payload in ([{'role':'user','content':[file]}],
                        [{'type':'function_call_output','call_id':'call_1','output':[image]}]):
            res = await self.request(input=payload)
            self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.rows(), [('settled', AMOUNT)] * 2)
        with self.usage.connect() as db:
            costs = [r[0] for r in db.execute('SELECT cost_usd FROM requests WHERE status=200')]
            self.assertEqual(costs, [float(AMOUNT)] * 2)

    async def test_stream_search_without_final_counter_remains_pending(self):
        from backend.test_streaming_api import sse
        rate = {'input':1,'output':2,'cached_input':0,'cache_write':None}
        self.usage.save_prices({'version':'fixture','models':{'up-a-sol':rate}})
        self.enable(priced=False)
        omit = False
        async def respond(req):
            self.assertIn({'type':'web_search'}, json.loads(req.content)['tools'])
            if omit:
                # Some gateways omit intermediate items from the terminal output.
                wire = sse('response.web_search_call.searching',sequence_number=1) + response_event(usage=USAGE)
            else:
                wire = response_event(usage=USAGE, tool_usage={'web_search':{'num_requests':2}})
            return httpx.Response(200,content=wire,headers={'content-type':'text/event-stream'})
        self.handler(respond)
        options = {'tools':[{'type':'web_search'}],'stream':True}
        self.assertEqual((await self.request(**options)).status_code, 200)
        self.assertEqual(self.rows(), [('settled','0.020009')])
        with self.usage.connect() as db:
            usd = db.execute('SELECT cost_usd FROM requests ORDER BY rowid DESC LIMIT 1').fetchone()[0]
            self.assertAlmostEqual(usd, 0.020009)
        omit = True
        self.assertEqual((await self.request(**options)).status_code, 200)
        self.assertEqual(self.rows()[-1], ('pending', None))
        with self.usage.connect() as db:
            self.assertIsNone(db.execute('SELECT cost_usd FROM requests ORDER BY rowid DESC LIMIT 1').fetchone()[0])
        omit = False
        self.assertEqual((await self.request(**options)).status_code, 200)
        self.assertEqual(self.rows()[-1], ('settled','0.020009'))

    async def test_disabled_has_no_pricing_or_ledger_dependency_on_requests(self):
        with patch.object(main, '_quota_store', side_effect=AssertionError), patch.object(
                quota_pricing, 'pricing_document', side_effect=AssertionError):
            response = await self.request()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.rows(), [])

    async def test_unreadable_switch_fails_closed_only_after_authentication(self):
        with patch.object(quota_pricing, 'enabled', side_effect=OSError('private data')) as enabled:
            self.assertEqual((await self.post('invalid', self.body)).status_code, 401)
            enabled.assert_not_called()
            response = await self.request(model='自动优选')
            enabled.assert_called_once_with(self.usage.path)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private data', response.text)
        self.classify.assert_not_called()
        self.assertEqual(self.calls, [])

    async def test_limit_and_pending_checked_before_classifier(self):
        self.enable()
        self.ledger.admit(self.key_id, 'earlier')
        self.ledger.pending('earlier')
        self.assertEqual(self.ledger.check(self.key_id)['pending_count'], 1)
        self.ledger.reconcile('earlier', '1', 'local test', 'test')
        self.ledger.save_plan('default', 'Synthetic', '1', '2')
        response = await self.request(model='自动优选')
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()['error']['code'], 'quota_exceeded')
        self.classify.assert_not_called()
        self.assertEqual(self.calls, [])

    async def test_unpriced_or_unreadable_prices_no_admission_no_send(self):
        self.enable(priced=False)
        # UsageMiddleware has a valid statistics snapshot, which may never be a fallback.
        with patch.object(self.usage, 'prices', return_value={'version': 'test', 'models': {'up-a-sol': RATE}}):
            response = await self.request()
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()['error']['code'], 'quota_price_unavailable')
            with self.usage.connect() as db:
                summary = db.execute('select error_summary from requests order by rowid desc limit 1').fetchone()[0]
            self.assertIn('quota_price_unavailable', summary)
            with patch.object(quota_pricing, 'pricing_document', side_effect=OSError):
                self.assertEqual((await self.request(stream=True)).status_code, 503)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.calls, [])

    async def test_budget_changed_after_check_rejected_at_admission(self):
        self.enable()
        original = quota_pricing.quote
        def limit_changed(document, model, body, **options):
            self.ledger.admit(self.key_id, 'competing')
            self.ledger.settle('competing', 25)
            return original(document, model, body, **options)
        with patch.object(quota_pricing, 'quote', side_effect=limit_changed):
            response = await self.request()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.rows(), [('settled', '25')])
        self.assertEqual(self.calls, [])

    async def test_sync_and_sse_use_admitted_rate_and_statistic_request_id(self):
        self.enable()
        async def respond(request):
            # Admin changes prices after send. This cannot change the amount owed.
            quota_pricing.set_rate(self.usage, 'up-a-sol', {**RATE, 'input': '50'})
            if json.loads(request.content).get('stream'):
                frame = response_event('response.incomplete', usage=USAGE)
                return httpx.Response(200, content=frame + frame, headers={'content-type': 'text/event-stream'})
            return httpx.Response(200, json={'object': 'response', 'id': 'example', 'status': 'completed',
                'model': 'up-a-sol', 'output': [], 'usage': USAGE})
        self.handler(respond)
        for stream in (False, True):
            quota_pricing.set_rate(self.usage, 'up-a-sol', RATE)
            response = await self.request(stream=stream)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn('auto-sol', response.text)
        self.assertEqual(self.rows(), [('settled', AMOUNT)] * 2)
        with closing(self.usage.connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM quota_requests q JOIN requests r '
                'ON r.id=q.request_id AND r.key_id=q.key_id').fetchone()[0], 2)
        self.assertEqual(self.ledger.status(self.key_id)['windows']['5h']['used_usd'], '0.000018')

    async def test_definite_upstream_rejections_settle_zero_key_stays_open(self):
        self.enable()
        for status in (401, 429):
            async def reject(request):
                return httpx.Response(status, json={'error': {'message': 'refused'}})
            self.handler(reject)
            for stream in (False, True):
                self.assertEqual((await self.request(stream=stream)).status_code, status)
                self.ledger.check(self.key_id)
        self.assertEqual(self.rows(), [('settled', '0')] * 4)

    async def test_queue_rejection_not_bound_connect_failure_zero_and_read_timeout_zero(self):
        self.enable()
        with patch('backend.proxy.BusinessProxy._admit', side_effect=ProxyError(503, 'busy')):
            self.assertEqual((await self.request()).status_code, 503)
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.calls)
        for exception, status, state in [(httpx.ConnectError, 502, ('settled', '0')),
                                         (httpx.ReadTimeout, 504, ('settled', '0'))]:
            async def fail(request):
                raise exception('test')
            self.handler(fail)
            self.assertEqual((await self.request()).status_code, status)
            self.assertEqual(self.rows()[-1], state)
        self.ledger.check(self.key_id)
        self.assertEqual(len(self.calls), 2)

    async def test_unknown_success_stays_pending_but_upstream_failures_cost_zero(self):
        self.enable()
        from backend.test_streaming_api import sse
        failed = {'object':'response','status':'failed','id':'failed','output':[],'model':'up-a-sol','usage':USAGE}
        for stream, status, result, pending in (
                (False, 200, None, True), (True, 429, {'error': {'usage': USAGE}}, False),
                (True, 200, response_event('response.created', usage=USAGE), False),
                (True, 200, response_event(), True), (False, 500, {}, False),
                (False, 200, failed, False), (True, 200, response_event('response.failed', usage=USAGE), False),
                (True, 200, sse('error',code='upstream_error'), False)):
            async def respond(request):
                if isinstance(result, bytes):
                    return httpx.Response(status, content=result, headers={'content-type': 'text/event-stream'})
                return httpx.Response(status, json=result if result is not None else {'object': 'response',
                    'status': 'completed', 'id': 'test', 'output': [], 'model': 'up-a-sol'})
            self.handler(respond)
            self.assertEqual((await self.request(stream=stream)).status_code, status)
            self.assertEqual(self.rows()[-1], ('pending', None) if pending else ('settled','0'))
            if isinstance(result, bytes) and b'response.created' in result:
                with self.usage.connect() as db:
                    row = db.execute('SELECT status,outcome,error_summary FROM requests ORDER BY rowid DESC LIMIT 1').fetchone()
                    self.assertEqual(tuple(row[:2]), (200,'failed'))
                    self.assertIn('stream_incomplete', row[2])
        self.assertEqual(self.ledger.status(self.key_id)['windows']['5h']['used_usd'], '0')

    async def test_disconnect_while_streaming_and_cancelled_nonstream_send(self):
        self.enable()
        for stream in (True, False):
            started = asyncio.Event()
            async def respond(request):
                if not stream:
                    started.set()
                    await asyncio.Future()
                async def chunks():
                    yield response_event('response.created', usage=USAGE)
                    started.set()
                    await asyncio.Future()
                return httpx.Response(200, stream=SyntheticStream(chunks), headers={'content-type': 'text/event-stream'})
            self.handler(respond)
            exchange = AsgiExchange(main.app, {**self.body, 'stream': stream}, key=self.token)
            self.addAsyncCleanup(exchange.close)
            await asyncio.wait_for(started.wait(), 2)
            exchange.disconnected.set()
            await exchange.finish()
            self.assertEqual(self.rows()[-1], ('pending', None))

        async def healthy(request):
            return httpx.Response(200, content=response_event(usage=USAGE), headers={'content-type':'text/event-stream'})
        self.handler(healthy)
        self.assertEqual((await self.request(stream=True)).status_code, 200)
        self.assertEqual(self.rows(), [('pending', None), ('pending', None), ('settled', AMOUNT)])

    async def test_cancel_during_atomic_admission_cannot_orphan_or_send(self):
        self.enable()
        entered, release = Event(), Event()
        admit = self.ledger.admit
        def slow_admit(*args):
            admit(*args)
            entered.set()
            assert release.wait(3)
        with patch.object(self.ledger, 'admit', side_effect=slow_admit):
            exchange = AsgiExchange(main.app, self.body, key=self.token)
            self.addAsyncCleanup(exchange.close)
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                exchange.task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await exchange.finish()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows(), [('settled', '0')])

    async def test_cancel_during_stream_settlement_keeps_one_charge_before_delivery(self):
        self.enable()
        async def respond(request):
            return httpx.Response(200, content=response_event(usage=USAGE),
                                  headers={'content-type': 'text/event-stream'})
        self.handler(respond)
        entered, release = Event(), Event()
        settle = self.ledger.settle
        def slow_settle(*args):
            entered.set()
            assert release.wait(3)
            settle(*args)
        with patch.object(self.ledger, 'settle', side_effect=slow_settle) as write:
            exchange = AsgiExchange(main.app, {**self.body, 'stream': True}, key=self.token)
            self.addAsyncCleanup(exchange.close)
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.assertNotIn(b'response.completed', exchange.content)
                exchange.task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await exchange.finish()
            write.assert_called_once()
        self.assertEqual(self.rows(), [('settled', AMOUNT)])

    async def test_failed_settlement_never_acknowledges_success(self):
        self.enable()
        async def respond(request):
            return httpx.Response(200, content=response_event(usage=USAGE),
                                  headers={'content-type': 'text/event-stream'})
        self.handler(respond)
        with patch.object(self.ledger, 'settle', side_effect=OSError('private failure')):
            response = await self.request(stream=True)
        self.assertNotIn('private failure', response.text)
        self.assertNotIn('response.completed', response.text)
        self.assertIn('quota_unavailable', response.text)
        self.assertEqual(self.rows(), [('pending', None)])

    async def test_recovery_is_before_lifespan_yield_and_idempotent(self):
        self.enable()
        self.ledger.admit(self.key_id, 'known')
        self.ledger.settle('known', Decimal('0.2'))
        self.ledger.admit(self.key_id, 'orphan')
        with patch.object(main, 'JEV_SETTINGS', JevSettings()), patch.object(main, 'CLASSIFIER_STORE', object()):
            for _ in range(2):
                async with main.lifespan(main.app):
                    self.assertEqual(self.rows(), [('settled', '0.2'), ('pending', None)])
                    self.assertEqual(self.ledger.check(self.key_id)['pending_count'], 1)
        recovered = [r for r in self.ledger.audit(self.key_id) if r['action'] == 'recover']
        self.assertEqual(len(recovered), 1)
        self.classify.assert_not_called()
        self.assertEqual(self.calls, [])
