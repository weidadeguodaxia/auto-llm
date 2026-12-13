"""Isolated quota price and administrative contract; no network calls."""
from decimal import Decimal
from unittest import TestCase

from backend.quota_pricing import QuotaPriceError, charge, model_rate, pricing_document, quote
from backend.test_access_api import AccessApiFixture, main


RATE = {'input': '2.5', 'output': '10', 'cached_input': '0.25', 'cache_write': '3'}
DOC = {'models': {'text-a': {**RATE, 'cache_write_30m': '3', 'cache_write_12h': '6.25'}}}


class QuotaPriceTests(TestCase):
    def test_gemini_effort_alias_matches_known_base_price_only(self):
        from backend.pricing import catalog_name, estimate

        hydrogen = {'input': 2.5, 'output': 10, 'cached_input': 0.25,
                    'cache_write': 3, 'cache_write_30m': 3, 'cache_write_12h': 6.25}
        doc = {
            'version': 'fixture',
            'models': {'gemini-4-hydrogen': hydrogen},
            'image_models': {},
            'contract_rates': {},
        }
        self.assertEqual(catalog_name(doc, 'gemini-4-hydrogen-medium'), 'gemini-4-hydrogen')
        self.assertEqual(model_rate(doc, 'gemini-4-hydrogen-medium')['input'], RATE['input'])
        row = {'upstream_model': 'gemini-4-hydrogen-medium', 'input_tokens': 1000,
               'output_tokens': 100, 'cached_tokens': 0}
        estimate(row, doc)
        self.assertEqual(row['cost_usd'], 0.0035)
        self.assertEqual(catalog_name(doc, 'gemini-4-hydrogen-xl'), 'gemini-4-hydrogen-xl')
        doc['models']['gemini-4-argon'] = hydrogen
        self.assertEqual(catalog_name(doc, 'gemini-4-argon-low'), 'gemini-4-argon')
        tiered = 'gemini-4-hydrogen-tiered'
        with self.assertRaises(QuotaPriceError):
            model_rate(doc, tiered + '-high')  # ordinary Hydrogen is not a tiered settlement rate
        doc['contract_rates'][tiered] = {**RATE, 'input': '7'}
        doc['contract_rates'][tiered + '-xhigh'] = {**RATE, 'input': '11'}
        self.assertEqual(model_rate(doc, tiered + '-high')['input'], '7')
        self.assertEqual(model_rate(doc, tiered + '-xhigh')['input'], '11')

    def test_gemini_effort_contract_rate_overrides_inferred_base_rate(self):
        from backend.pricing import catalog_name

        doc = {
            'models': {'gemini-4-hydrogen': {**RATE, 'cache_write_30m': '3', 'cache_write_12h': '6.25'}},
            'image_models': {},
            'contract_rates': {
                'gemini-4-hydrogen': {**RATE, 'input': '8'},
                'gemini-4-hydrogen-medium': {**RATE, 'input': '9'},
            },
        }
        self.assertEqual(catalog_name(doc, 'gemini-4-hydrogen-medium'), 'gemini-4-hydrogen-medium')
        self.assertEqual(model_rate(doc, 'gemini-4-hydrogen-medium')['input'], '9')

    def test_gemini_effort_alias_can_reuse_an_explicit_base_contract_rate(self):
        self.assertEqual(
            model_rate({'models': {}, 'image_models': {}, 'contract_rates': {
                'gemini-4-hydrogen': RATE,
            }}, 'gemini-4-hydrogen-medium')['input'],
            RATE['input'],
        )

    def test_gemini_images_share_text_token_rates_without_double_counting(self):
        base = 'gemini-4-neon'
        model = base + '-medium'
        body = {'input': [{'type': 'input_image'}]}
        usage = {'input_tokens': 100, 'output_tokens': 50, 'total_tokens': 150,
                 'input_tokens_details': {'text_tokens': 40, 'image_tokens': 60, 'cached_tokens': 20},
                 'output_tokens_details': {'text_tokens': 20, 'image_tokens': 20, 'reasoning_tokens': 10}}
        cost = Decimal('0.000705')  # 80*2.5 + 20*0.25 + 50*10
        for prices in ({'models': {base: RATE}}, {'contract_rates': {base: RATE}},
                       {'contract_rates': {model: RATE}}):
            with self.subTest(prices=prices):
                self.assertEqual(charge(quote(prices, model, body), {'usage': usage}), cost)
                self.assertEqual(charge(quote(prices, model, {}), {'usage': {
                    'input_tokens': 100, 'output_tokens': 50, 'input_tokens_details': {'cached_tokens': 20},
                }}), cost)
        rate = quote({'contract_rates': {base: RATE}}, model, body)
        for detail in ({'image_tokens': 51}, {'image_tokens': False}, {'audio_tokens': 1}):
            with self.subTest(detail=detail), self.assertRaises(QuotaPriceError):
                charge(rate, {'usage': {**usage, 'output_tokens_details': detail}})
        with self.assertRaises(QuotaPriceError):
            charge(rate, {'usage': {**usage, 'input_tokens_details': {'image_tokens': 101, 'cached_tokens': 20}}})
        with self.assertRaises(QuotaPriceError):
            charge(rate, {'usage': {**usage, 'input_tokens_details': {'image_tokens': 60}}})
        other = quote({'contract_rates': {'other-model': RATE}}, 'other-model', body)
        self.assertEqual(charge(other, {'usage': {
            **usage, 'output_tokens_details': {'text_tokens': 40, 'reasoning_tokens': 10},
        }}), cost)
        with self.assertRaises(QuotaPriceError):
            charge(other, {'usage': usage})  # Non-Gemini image output still fails closed.
        with self.assertRaises(QuotaPriceError):
            quote({'contract_rates': {'other-model': RATE}}, 'other-model', {'input': [{'type': 'input_file'}]})
        with self.assertRaises(QuotaPriceError):
            quote({}, 'gemini-unpriced', body)

    def test_explicit_gemini_image_tool_uses_its_own_text_tariff(self):
        from backend.test_quota_image_pricing import USAGE as IMAGE_USAGE
        tool = {'type': 'image_generation', 'model': 'gemini-2.5-flash-image'}
        doc = {**DOC, 'contract_rates': {tool['model']: {'input': '1', 'cached_input': '0.1', 'output': '3'}}}
        rate = quote(doc, 'text-a', {'tools': [tool]})
        response = {'status': 'completed', 'output': [{'type': 'image_generation_call', 'status': 'completed'}],
                    'tools': [tool], 'tool_usage': {'image_gen': IMAGE_USAGE},
                    'usage': {'input_tokens': 100, 'output_tokens': 40, 'input_tokens_details': {'cached_tokens': 0}}}
        # Main 100*2.5 + 40*10, tool 90*1 + 10*0.1 + 40*3.
        self.assertEqual(charge(rate, response), Decimal('0.000861'))
        with self.assertRaises(QuotaPriceError):
            charge(rate, {**response, 'tool_usage': {}})

    def test_signed_fast_tariff_short_long_fallback_and_missing_tier(self):
        from backend.price_feed import bundled_prices
        doc = bundled_prices()
        rate = quote(doc, 'gpt-6.2-astra', {'service_tier':'priority'})
        def response(n, tier):
            return {'service_tier':tier, 'usage':{'input_tokens':n,'output_tokens':0,
                                                  'input_tokens_details':{'cached_tokens':0}}}
        # Compare the selected official rows instead of baking mutable price literals into tests.
        for n, tier, table in ((1000,'priority','fast_models'), (272001,'fast','fast_long_context_models'),
                               (1000,'default','models')):
            self.assertEqual(charge(rate, response(n,tier)),
                             n*Decimal(str(doc[table]['gpt-6.2-astra']['input']))/1_000_000)
        for tier in (None, 'auto', 'ultrafast'):
            with self.assertRaises(QuotaPriceError): charge(rate, response(1000,tier))
        missing = response(1,'fast');del missing['service_tier']
        with self.assertRaises(QuotaPriceError): charge(rate, missing)

    def test_image_price_is_not_a_text_contract(self):
        from backend.pricing import estimate
        image = 'gpt-image-2.6-sunburst'
        doc = {**DOC, 'version': 'test', 'image_models': {image: {}}, 'contract_rates': {image: RATE}}
        for model in (image, image + '-2026-11-18'):
            with self.assertRaisesRegex(QuotaPriceError, '生图'): quote(doc, model, {})
            row = {'upstream_model': model}
            estimate(row, doc)
            self.assertIn('图像', row['cost_note'])
            self.assertNotIn('cost_usd', row)

    def test_disjoint_components_and_pinned_quote(self):
        rate = quote(DOC, 'text-a', {'tools': [{'type': 'function'}]})
        response = {'usage': {'input_tokens': 1000, 'output_tokens': 100, 'input_tokens_details': {
            'cached_tokens': 800, 'cache_write_tokens': 100, 'cache_write_30m_tokens': 100}, 'output_tokens_details': {'reasoning_tokens': 60}}}
        self.assertEqual(charge(rate, response), Decimal('0.00175'))
        self.assertEqual(rate, model_rate({'models': DOC['models'], 'contract_rates': {'text-a': {**RATE,'input': 0}}}, 'text-a'))
        details = response['usage']['input_tokens_details']
        del details['cache_write_30m_tokens']
        with self.assertRaises(QuotaPriceError): charge(rate, response)
        details['cache_write_12h_tokens'] = 100
        self.assertEqual(charge(rate, response), Decimal('0.002075'))
        with self.assertRaises(QuotaPriceError): model_rate(DOC, 'text-a-special')

    def test_boundary_uses_explicit_long_price_and_never_infers_it(self):
        doc = {**DOC, 'max_input_tokens':272000, 'context_boundary':{'metric':'input_tokens','short':'<=','long':'>'},
               'long_context_models':{'text-a':{**RATE, 'input':5}}}
        rate = model_rate(doc, 'text-a')
        def cost(n):
            return charge(rate, {'usage':{'input_tokens':n,'output_tokens':0,'input_tokens_details':{'cached_tokens':0}}})
        self.assertEqual(cost(272000), Decimal('0.68'))
        self.assertEqual(cost(272001), Decimal('1.360005'))

    def test_fail_closed_for_uncertain_price_or_usage(self):
        for changed in ({'service_tier':'priority'}, {'tools':[{'type':'image_generation'}]},
                        {'input':[{'role':'user','content':[{'type':'input_file'}]}]}):
            with self.subTest(changed=changed), self.assertRaises(QuotaPriceError): quote(DOC,'text-a',changed)
        rate = model_rate(DOC, 'text-a')
        for changed in ({'input_tokens':None}, {'input_tokens_details':{}}, {'output_tokens': True},
                        {'input_tokens_details': {'cached_tokens':11}}, {'input_tokens': 300000},
                        {'input_tokens_details':{'cached_tokens':0, 'cache_write_tokens':3}, 'cache_creation_input_tokens':1}):
            body = {'usage': {'input_tokens':10, 'output_tokens':0, 'input_tokens_details':{'cached_tokens':0}, **changed}}
            with self.subTest(changed=changed), self.assertRaises(QuotaPriceError): charge(rate,body)

    def test_background_completion_window_discounts_and_clock_tool(self):
        usage = {'usage': {'input_tokens': 1000, 'output_tokens': 100, 'input_tokens_details': {'cached_tokens': 0}}}
        # Base cost: (1000*2.5 + 100*10) / 1e6 = 0.0035
        soonest = quote(DOC, 'text-a', {'background': True, 'background_options': {'completion_window': 'soonest'},
                                        'tools': [{'type': 'clock'}]})
        self.assertEqual(charge(soonest, usage), Decimal('0.0035'))
        win_2h = quote(DOC, 'text-a', {'background': True, 'background_options': {'completion_window': '2h'}})
        self.assertEqual(charge(win_2h, usage), Decimal('0.00245'))
        win_8h = quote(DOC, 'text-a', {'background': True, 'background_options': {'completion_window': '8h'}})
        self.assertEqual(charge(win_8h, usage), Decimal('0.0021'))
        for bad in (
            {'background': False, 'background_options': {'completion_window': '2h'}},
            {'background': True, 'stream': True, 'background_options': {'completion_window': '8h'}},
            {'background': True, 'service_tier': 'priority', 'background_options': {'completion_window': '2h'}},
            {'background': True, 'background_options': {'completion_window': '24h'}},
        ):
            with self.subTest(bad=bad), self.assertRaises(QuotaPriceError):
                quote(DOC, 'text-a', bad)


class QuotaAdminTests(AccessApiFixture):
    async def test_reset_all_security_scope_and_default_assignment(self):
        first = await self.make_key(name='first')
        second = await self.make_key(name='second')
        first_id, second_id = first['virtual_key']['id'], second['virtual_key']['id']
        store = main._quota_store()
        plan = store.save_plan(None, 'custom', 20, 80)
        store.assign(second_id, plan['id'])
        for key_id in (first_id, second_id):
            store.admit(key_id, key_id + '-request')
            store.settle(key_id + '-request', 3)
        body = {'confirm': True, 'plan_id': 'default'}
        self.assertEqual((await self.client.post('/api/quota/reset-all', json=body)).status_code, 403)
        self.assertEqual((await self.client.post('/api/quota/reset-all', json={'confirm': False, 'plan_id': None},
                                                 headers=self.write_headers)).status_code, 422)
        result = await self.client.post('/api/quota/reset-all', json=body, headers=self.write_headers)
        self.assertEqual((result.status_code, result.json()), (200, {'count': 1}))
        self.assertEqual(store.status(first_id)['windows']['7d']['used_usd'], '0')
        self.assertEqual(store.status(second_id)['windows']['7d']['used_usd'], '3')
        result = await self.client.post(f'/api/quota/keys/{second_id}/reset-all', json={'confirm': True},
                                        headers=self.write_headers)
        self.assertEqual((result.status_code, result.json()), (200, {'count': 1}))
        self.assertEqual(store.status(second_id)['windows']['5h']['used_usd'], '0')
        self.assertTrue(all(event['actor'] == 'managed-admin' for event in store.audit(second_id)[:2]))
        missing = await self.client.post('/api/quota/keys/missing/reset-all', json={'confirm': True},
                                         headers=self.write_headers)
        self.assertEqual(missing.status_code, 404)
        self.client.cookies.clear()
        self.assertEqual((await self.client.post('/api/quota/reset-all', json=body,
                                                 headers={'Authorization': 'Bearer ' + first['api_key']})).status_code, 401)

    async def test_image_only_activation_requires_usable_rates_for_all_candidates(self):
        await self.make_key(auto=True, policy='policy-beta', providers=['beta'])
        await self.login()
        usage = main._usage_store()
        rate = {'text': {'input': 3, 'cached_input': 0, 'output': 4},
                'image': {'input': 6, 'cached_input': 1, 'output': 12}}

        async def activate():
            return await self.client.post('/api/quota/enable', json={'confirm': True}, headers=self.write_headers)

        # Another mapped image model is priced, but the active policy candidate is incomplete.
        usage.save_prices({'models': {}, 'image_models': {'up-a-sol': rate, 'up-b-sol': {'text': rate['text']}}})
        state = (await self.client.get('/api/quota')).json()
        self.assertTrue(state['has_usable_rate'])
        self.assertIn('up-b-sol', state['missing_models'])
        self.assertNotIn('up-a-sol', state['missing_models'])
        self.assertEqual(state['unsupported_billing_models'], [])
        self.assertEqual(state['required_missing_models'], ['up-b-sol'])
        self.assertEqual((await activate()).status_code, 409)

        usage.save_prices({'models': {}, 'image_models': {'up-b-sol': rate}})
        state = (await self.client.get('/api/quota')).json()
        self.assertTrue(state['has_usable_rate'])
        self.assertEqual(state['required_missing_models'], [])
        self.assertFalse(state['enabled'])
        self.assertEqual((await activate()).status_code, 200)

    async def test_without_mapped_targets_only_valid_image_rates_can_enable(self):
        await self.login()
        for model in self.config.models:
            model.enabled = False
        image = {'text': {'input': 3, 'cached_input': 0, 'output': None},
                 'image': {'input': 6, 'cached_input': None, 'output': 12}}
        for row, usable in (({}, False), (image, True)):
            with self.subTest(usable=usable):
                main._usage_store().save_prices({'models': {}, 'image_models': {'raw-image': row}})
                state = (await self.client.get('/api/quota')).json()
                self.assertEqual(state['missing_models'], [])
                self.assertEqual(state['has_usable_rate'], usable)
                result = await self.client.post('/api/quota/enable', json={'confirm': True}, headers=self.write_headers)
                self.assertEqual(result.status_code, 200 if usable else 409)

    async def test_security_pricing_activation_and_plan_lifecycle(self):
        base='/api/quota'
        self.assertEqual((await self.client.get(base)).status_code,401)
        created=await self.make_key(auto=True,policy='policy-alpha')
        key=created['virtual_key']['id']; token=created['api_key']; self.client.cookies.clear()
        self.assertEqual((await self.client.get(base,headers={'Authorization':f'Bearer {token}'})).status_code,401)
        await self.login()
        self.assertEqual((await self.client.post(base+'/enable',json={'confirm':True})).status_code,403)
        async def send(method,path,body):
            return await self.client.request(method,base+path,json=body,headers=self.write_headers)
        first=(await self.client.get(base)).json()
        self.assertFalse(first['enabled']); self.assertEqual(first['plans'][0]['limit_7d_usd'],'100'); self.assertIsNone(first['keys'][0]['plan_id'])
        self.assertNotIn(token,str(first)); self.assertIsNone(first['official_prices']['synced_at'])
        self.assertEqual((await send('POST','/enable',{'confirm':True})).status_code,409)
        self.assertEqual((await send('PUT','/rates/up-a-sol', RATE)).status_code,200)
        self.assertEqual((await send('POST','/enable',{'confirm':True})).status_code,409)
        self.assertEqual((await send('PUT','/rates/up-a-luna',RATE)).status_code,200)
        self.assertEqual((await send('POST','/enable',{'confirm':True})).status_code,200)
        self.assertEqual((await send('PUT','/rates/up-a-sol',{**RATE,'input':-1})).status_code,422)
        new=(await send('POST','/plans',{'name':'加量','limit_5h_usd':'50','limit_7d_usd':'200'})).json()
        key_path=f'/keys/{key}'; self.assertEqual((await send('PUT',key_path+'/plan',{'plan_id':new['id']})).status_code,200)
        self.assertEqual((await send('DELETE','/plans/'+new['id'],{})).status_code,409)
        self.assertEqual((await send('PUT',key_path+'/plan',{'plan_id':None})).status_code,200)
        self.assertEqual((await send('DELETE','/plans/'+new['id'],{})).status_code,200)
        self.assertEqual((await send('DELETE','/plans/default',{})).status_code,409)
        self.assertEqual((await send('POST',key_path+'/reset',{'period':'7d','reason':' '})).status_code,422)
        main._usage_store().save_prices({'models':{'up-a-sol':{**RATE,'output':15}},'synced_at':'2026-11-18T00:00:00Z'})
        second=(await self.client.get(base)).json();self.assertTrue(second['enabled']);self.assertEqual(second['official_prices']['models']['up-a-sol']['output'],15)
        self.assertEqual(model_rate(pricing_document(main._usage_store()),'up-a-sol')['output'],'15')
        ledger=main._quota_store();ledger.admit(key,'synthetic-pending');ledger.pending('synthetic-pending')
        self.assertEqual((await self.client.get(base+key_path+'/pending')).json()['requests'][0]['request_id'],'synthetic-pending')
        self.assertEqual((await send('POST',key_path+'/reconcile',{'request_id':'synthetic-pending','amount_usd':'2.35','reason':'测试凭据核对'})).status_code,200)
        ledger.admit(key,'synthetic-free');ledger.pending('synthetic-free')
        self.assertEqual((await self.client.post(base+key_path+'/reconcile-free',json={'request_ids':['synthetic-free']})).status_code,403)
        free=await send('POST',key_path+'/reconcile-free',{'request_ids':['synthetic-free']})
        self.assertEqual((free.status_code,free.json()),(200,{'count':1}))
        self.assertEqual(ledger.status(key)['pending_count'],0)
        self.assertEqual((await send('POST',key_path+'/reset',{'period':'5h','reason':'测试重置'})).status_code,200)
        audit=(await self.client.get(base+key_path+'/audit')).json()['events'];self.assertEqual(audit[0]['actor'],'managed-admin')
