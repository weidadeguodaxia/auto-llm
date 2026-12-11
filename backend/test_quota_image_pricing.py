"""Synthetic mixed-modality usage, with no production prices/keys/network dependency."""
from copy import deepcopy
from decimal import Decimal
from unittest import TestCase

from backend.quota_pricing import QuotaPriceError, charge, quote

MODEL = 'gpt-image-2.6-sunburst'
RATES = {'text': {'input': 5, 'cached_input': 1.25, 'output': None},
         'image': {'input': 8, 'cached_input': 2, 'output': 30}}
USAGE = {'input_tokens': 100, 'output_tokens': 40, 'total_tokens': 140,
         'input_tokens_details': {'text_tokens': 20, 'image_tokens': 80},
         'cached_tokens': 10, 'cached_tokens_details': {'cached_text_tokens': 4, 'cached_image_tokens': 6},
         'output_tokens_details': {'text_tokens': 0, 'image_tokens': 40}}
# 16*5 + 4*1.25 + 74*8 + 6*2 + 40*30 = 1889 microdollars
COST = Decimal('0.001889')


class ImagePricingTests(TestCase):
    def setUp(self):
        self.doc = {'image_models': {MODEL: deepcopy(RATES)}, 'contract_rates': {MODEL: {'input': 0, 'output': 0}}}
        self.rate = quote(self.doc, MODEL, {'input': [{'content': [{'type': 'input_image'}]}]})

    def test_pinned_snapshot_including_date_suffix_and_zero_tool_usage(self):
        self.assertEqual(self.rate, quote(self.doc, MODEL + '-2026-11-18', {}))
        self.doc['image_models'][MODEL]['image']['output'] = 1000
        self.assertEqual(charge(self.rate, {'usage': USAGE}), COST)
        blank = {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                 'input_tokens_details': {'image_tokens': 0, 'text_tokens': 0}}
        self.assertEqual(charge(self.rate, {'usage': USAGE, 'tool_usage': {'image_gen': blank}}), COST)
        counters = deepcopy(USAGE)
        for f in ('cached_tokens', 'cached_tokens_details'):
            counters['input_tokens_details'][f] = counters.pop(f)
        self.assertEqual(charge(self.rate, {'usage': counters}), COST)
        with self.assertRaises(QuotaPriceError): quote(self.doc, MODEL+'-unknown', {})

    def test_ambiguous_or_contradictory_usage_cannot_be_free(self):
        for changes in ({'cached_tokens_details': None}, {'cached_tokens': 11}, {'output_tokens': False},
                        {'input_tokens': 99}, {'total_tokens': 141}, {'output_tokens_details': None},
                        {'output_tokens_details': {'text_tokens': 1,'image_tokens': 39}},
                        {'input_tokens_details': {'text_tokens': 20, 'image_tokens': 80, 'audio_tokens': 1}},
                        {'cached_tokens': 90, 'cached_tokens_details': {'cached_text_tokens': 25,'cached_image_tokens': 65}}):
            with self.subTest(changes=changes), self.assertRaises(QuotaPriceError):
                charge(self.rate, {'usage': {**USAGE, **changes}})
        for remove in (('cached_tokens_details',), ('cached_tokens', 'cached_tokens_details')):
            with self.assertRaises(QuotaPriceError):
                charge(self.rate, {'usage': {k:v for k,v in USAGE.items() if k not in remove}})
        for extra in ({'tool_usage': {'web_search': {'num_requests': 1}}}, {'svg_usage': {}},
                      {'output': [{'type': 'image_generation_call', 'svg_usage': {}}]}):
            with self.assertRaises(QuotaPriceError): charge(self.rate, {'usage': USAGE, **extra})

    def test_explicit_text_output_and_no_deduction_for_zero_cached(self):
        self.doc['image_models'][MODEL]['text']['output'] = 10
        rate = quote(self.doc, MODEL, {})
        usage = {k:v for k,v in USAGE.items() if k != 'cached_tokens_details'}
        usage.update(cached_tokens=0, output_tokens_details={'text_tokens': 10, 'image_tokens': 30})
        self.assertEqual(charge(rate, {'usage': usage}), Decimal('0.00174'))

    def test_known_unsupported_input_and_tool_rejected_before_admission(self):
        for b in ({'input':[{'type':'input_audio'}]}, {'service_tier':'priority'}, {'output_format':'svg'},
                  {'tools':[{'type':'image_generation','model':MODEL}]}, {'tools':[{'type':'web_search'}]}):
            with self.assertRaises(QuotaPriceError): quote(self.doc, MODEL, b)

    def test_gpt_image_2_6_alias_maps_to_official_2_6_image_rates(self):
        from backend.quota_image_tool import tool_charge, tool_quote

        for name in ('gpt-image-2.6', 'gpt-image-2.6-2026-11-18'):
            rate = quote(self.doc, name, {})
            self.assertEqual(rate, self.rate)
            self.assertEqual(charge(rate, {'usage': USAGE}), COST)

        flare_only = {'image_models': {'gpt-image-2.6-flare': deepcopy(RATES)}}
        flare_rate = quote(flare_only, 'gpt-image-2.6', {})
        self.assertEqual(flare_rate['model'], 'gpt-image-2.6-flare')
        self.assertEqual(charge(flare_rate, {'usage': USAGE}), COST)

        exact_rates = deepcopy(RATES)
        exact_rates['image']['output'] = 40
        exact_doc = {'image_models': {MODEL: deepcopy(RATES), 'gpt-image-2.6': exact_rates}}
        self.assertEqual(quote(exact_doc, 'gpt-image-2.6', {})['model'], 'gpt-image-2.6')
        self.assertEqual(quote(exact_doc, 'gpt-image-2.6', {})['image']['output'], '40')

        for missing_doc, missing_name in (
            ({'image_models': {'gpt-image-2': deepcopy(RATES)}}, 'gpt-image-2.6'),
            (self.doc, 'gpt-image-2.6-unknown'),
            (self.doc, 'gpt-image-2.6-4k'),
        ):
            with self.subTest(name=missing_name), self.assertRaises(QuotaPriceError):
                quote(missing_doc, missing_name, {})

        tool = {'type': 'image_generation', 'model': 'gpt-image-2.6'}
        pinned = tool_quote(self.doc, [tool])
        self.assertEqual(pinned['model'], MODEL)
        self.assertEqual(pinned['tool_model'], 'gpt-image-2.6')
        response = {
            'status': 'completed',
            'tools': [tool],
            'output': [{'type': 'image_generation_call', 'status': 'completed'}],
            'tool_usage': {'image_gen': USAGE},
        }
        self.assertEqual(tool_charge(pinned, response), COST)
