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

    def test_audio_video_and_unknown_model_do_not_get_text_pricing(self):
        for part, label in [('input_audio','音频'),('input_video','视频')]:
            with self.assertRaisesRegex(UnsupportedMedia,label):
                quote(self.doc,self.model,{'input':[{'type':'function_call_output','output':[{'type':part}]}]})
        doc={'contract_rates':{'upstream-private':self.doc['models'][self.model]}}
        with self.assertRaisesRegex(QuotaPriceError,'文件'):
            quote(doc,'upstream-private',{'input':[{'type':'input_file'}]})
        with self.assertRaisesRegex(QuotaPriceError,'图片'):
            quote({'contract_rates':{self.model:self.doc['models'][self.model]}},self.model,{'input':[{'type':'input_image'}]})
        self.assertFalse(media_types([{'type':'function_call_output','output':'{"type":"input_audio"}'}]))
