import unittest
from decimal import Decimal

from backend.price_feed import bundled_prices
from backend.quota_pricing import charge, quote, QuotaPriceError, UnsupportedMedia
from backend.vision_inputs import media_types


class VisionQuotaTests(unittest.TestCase):
    def setUp(self):
        self.doc = bundled_prices()
        self.model = 'gpt-6.2-astra'
        self.result = {'usage': {'input_tokens': 100, 'output_tokens': 5, 'total_tokens': 105,
                                 'input_tokens_details': {'cached_tokens': 20, 'image_tokens': 70, 'text_tokens': 30}}}

    def test_image_document_and_tool_result_use_aggregate_price_once(self):
        for part in ('input_image', 'image_url', 'input_file', 'computer_screenshot'):
            for item in ({'role':'user','content':[{'type':part}]},
                         {'type':'function_call_output','output':[{'type':part}]},
                         {'type':'computer_call_output','output':{'type':part}}):
                rate = quote(self.doc,self.model,{'input':[item], 'service_tier':'priority'})
                for tier, factor in [('default',1), ('priority',2)]:
                    self.assertEqual(charge(rate,{**self.result,'service_tier':tier}), factor * Decimal('0.000848'))
                # Responses usually reports only aggregate input and cached tokens.
                usage = {**self.result['usage'], 'input_tokens_details': {'cached_tokens':20}}
                self.assertEqual(charge(rate,{'usage':usage,'service_tier':'default'}),Decimal('0.000848'))

    def test_inconsistent_or_separately_priced_usage_never_settles(self):
        rate=quote(self.doc,self.model,{'input':[{'type':'input_image'}]})
        for patch in ({'input_tokens_details':{'cached_tokens':0,'image_tokens':101}},
                      {'input_tokens_details':{'cached_tokens':0,'text_tokens':5,'image_tokens':70}},
                      {'input_tokens_details':{'cached_tokens':0,'image_tokens':True}},
                      {'output_tokens_details':{'image_tokens':1}}, {'output_tokens_details':{'audio_tokens':1}},
                      {'input_tokens_details':{'cached_tokens':0,'video_tokens':1}}, {'total_tokens':104}):
            with self.subTest(patch=patch), self.assertRaises(QuotaPriceError):
                charge(rate,{'usage':{**self.result['usage'],**patch}})

    def test_non_vision_and_contract_models_bill_image_inputs_at_text_rate(self):
        image = {'role': 'user', 'content': [{'type': 'input_image'}]}
        for doc, model, kwargs in (
            (self.doc, 'gpt-5.3-codex', {}),
            ({'contract_rates': {'upstream-private': self.doc['models'][self.model]}}, 'upstream-private', {}),
            ({'contract_rates': {self.model: self.doc['models'][self.model]}}, self.model, {}),
            ({}, 'claude-opus-5-5-high', {'allow_reference': True}),
        ):
            with self.subTest(model=model):
                rate = quote(doc, model, {'input': [image]}, **kwargs)
                self.assertTrue(rate['vision_input'])
                expected = (80 * Decimal(rate['input']) + 20 * Decimal(rate['cached_input']) +
                            5 * Decimal(rate['output'])) / 1_000_000
                self.assertEqual(charge(rate, self.result), expected)
                usage = {**self.result['usage'], 'input_tokens_details': {'cached_tokens': 20}}
                self.assertEqual(charge(rate, {'usage': usage}), expected)
                with self.assertRaises(QuotaPriceError):
                    charge(rate, {'usage': {**self.result['usage'], 'output_tokens_details': {'image_tokens': 1}}})
        priority = {'contract_rates': {'upstream-private': {
            **self.doc['models'][self.model],
            'priority': {**self.doc['models'][self.model], 'input': 10, 'output': 20},
        }}}
        fast_rate = quote(priority, 'upstream-private', {'input': [image], 'service_tier': 'priority'})
        self.assertEqual(charge(fast_rate, {**self.result, 'service_tier': 'priority'}), Decimal('0.000908'))

    def test_audio_video_and_unknown_model_do_not_get_text_pricing(self):
        for part, label in [('input_audio','音频'),('input_video','视频')]:
            with self.assertRaisesRegex(UnsupportedMedia,label):
                quote(self.doc,self.model,{'input':[{'type':'function_call_output','output':[{'type':part}]}]})
        doc={'contract_rates':{'upstream-private':self.doc['models'][self.model]}}
        for payload in ([{'type':'input_file'}], [{'type':'input_image'}, {'type':'input_file'}]):
            with self.assertRaisesRegex(QuotaPriceError,'文件'):
                quote(doc,'upstream-private',{'input':payload})
        with self.assertRaisesRegex(QuotaPriceError,'文件'):
            quote({'contract_rates':{self.model:self.doc['models'][self.model]}},self.model,{'input':[{'type':'input_file'}]})
        with self.assertRaisesRegex(QuotaPriceError,'美元费率'):
            quote({},'upstream-unpriced',{'input':[{'type':'input_image'}]})
        self.assertFalse(media_types([{'type':'function_call_output','output':'{"type":"input_audio"}'}]))

    def test_gpt_6_3_astra_is_verified_vision_model(self):
        from backend.vision_inputs import uses_vision_input_rate
        self.assertTrue(uses_vision_input_rate('gpt-6.3-astra'))
        self.assertTrue(uses_vision_input_rate('gpt-6.3-astra-2026-12-10'))
        doc = {**self.doc, 'models': {**self.doc['models'], 'gpt-6.3-astra': {'input': 8, 'cached_input': 0.4, 'cache_write': None, 'output': 40}}}
        rate = quote(doc, 'gpt-6.3-astra', {'input': [{'role': 'user', 'content': [{'type': 'input_file'}]}]})
        self.assertTrue(rate['vision_input'])
