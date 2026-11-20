"""Offline contract tests for the native Responses image tool, not the pricing engine."""
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from backend.quota_image_tool import tool_charge, tool_quote
from backend.quota_pricing import QuotaPriceError


class ImageToolTests(TestCase):
    def setUp(self):
        self.tool = {'type': 'image_generation', 'model': 'image-a'}
        self.rate = {'kind': 'image', 'model': 'image-a', 'text': {}, 'image': {}}
        self.doc = {'image_models': {'image-a': {}}}
        self.call = {'type': 'image_generation_call', 'status': 'completed'}
        self.usage = {'input_tokens': 20, 'output_tokens': 15, 'total_tokens': 35,
                      'input_tokens_details': {'image_tokens': 14, 'text_tokens': 6},
                      'cached_tokens': 5, 'cached_tokens_details': {'cached_image_tokens': 3, 'cached_text_tokens': 2},
                      'output_tokens_details': {'image_tokens': 12, 'text_tokens': 3}}
        self.response = {'status': 'completed', 'tools': [self.tool], 'model': 'text-main',
                         'output': [{'type': 'reasoning'}, self.call], 'usage': {'input_tokens': 909},
                         'tool_usage': {'image_gen': self.usage, 'web_search': {'num_requests': 0}}}

    def test_quote_requires_exactly_one_explicit_image_model(self):
        with patch('backend.quota_pricing.model_rate', return_value=self.rate) as lookup:
            self.assertEqual(tool_quote(self.doc, [{'type': 'function'}, self.tool]), self.rate)
            lookup.assert_called_once_with(self.doc, 'image-a', allow_reference=False)
            for tools in (None, [], [{}], [False], [{'type': 'image_generation'}],
                          [{**self.tool, 'model': ['image-a']}], [self.tool, self.tool],
                          [self.tool, {'type': 'web_search'}], [{**self.tool, 'svg': {}}],
                          [{**self.tool, 'output_format': 'svg'}], [{**self.tool, 'partial_images': 1}]):
                with self.subTest(tools=tools), self.assertRaises(QuotaPriceError):
                    tool_quote(self.doc, tools)
            lookup.assert_called_once()
            with self.assertRaises(QuotaPriceError):
                tool_quote({}, [self.tool])
            lookup.return_value = {'kind': 'text', 'model': 'image-a'}
            with self.assertRaises(QuotaPriceError):
                tool_quote(self.doc, [self.tool])

    @patch('backend.quota_pricing.image_charge', create=True, return_value=Decimal('0.0137'))
    def test_single_call_uses_only_hosted_usage_and_pinned_model(self, price):
        self.assertEqual(tool_charge(self.rate, self.response), Decimal('0.0137'))
        price.assert_called_once_with(self.rate, self.usage)
        with patch('backend.quota_pricing.model_rate', return_value=self.rate):
            self.tool['model'] = 'image-a-2026-01-01'
            pinned = tool_quote(self.doc, [self.tool])
        self.assertEqual(tool_charge(pinned, self.response), Decimal('0.0137'))
        self.tool['model'] = 'image-a-2026-02-01'
        with self.assertRaises(QuotaPriceError):
            tool_charge(pinned, self.response)

    def test_completed_output_with_no_call_and_no_usage_is_zero(self):
        zero = {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                'input_tokens_details': {'image_tokens': 0, 'text_tokens': 0}}
        body = {'status': 'completed', 'output': [{'type': 'message'}]}
        for report in ({}, {'tool_usage': {}}, {'tool_usage': {'image_gen': zero}}):
            self.assertEqual(tool_charge(self.rate, {**body, **report}), Decimal(0))
        for change in ({'output': None}, {'output': [{}]}, {'status': 'incomplete'},
                       {'tool_usage': {'image_gen': self.usage}}, {'tool_usage': {'image_gen': {}}}):
            with self.subTest(change=change), self.assertRaises(QuotaPriceError):
                tool_charge(self.rate, {**body, **change})

    def test_rejects_unverifiable_calls_even_if_aggregate_is_complete(self):
        for change in ({'output': [self.call, self.call]}, {'tools': []}, {'model': 'image-a', 'tools': None},
                       {'tools': [{**self.tool, 'model': 'another'}]}, {'output': [self.call, {'type': 'file_search_call'}]},
                       *({'output': [{**self.call, **item}]} for item in (
                          {'model': 'another'}, {'status': 'failed'}, {'svg_usage': {}}, {'output_format': 'svg'}))):
            with self.subTest(change=change), self.assertRaises(QuotaPriceError):
                tool_charge(self.rate, {**self.response, **change})
        del self.response['tools']
        self.response['model'] = 'image-a'  # response.model is not tool model evidence.
        with self.assertRaises(QuotaPriceError):
            tool_charge(self.rate, self.response)

    def test_rejects_skipped_unknown_or_extra_usage(self):
        for family in (None, {}, {'image_gen': None}, {'image_gen': {}},
                       *({'image_gen': {k: v for k, v in self.usage.items() if k != omit}}
                         for omit in self.usage),
                       *({'image_gen': {**self.usage, **change}} for change in (
                           {'cached_tokens': False}, {'svg_usage': {}}, {'input_tokens_details': {}},
                           {'output_tokens_details': {'image_tokens': 0, 'text_tokens': 0}})),
                       {'image_gen': self.usage, 'web_search': {'num_requests': 1}},
                       {'image_gen': self.usage, 'web_search': {'num_requests': False}},
                       {'image_gen': self.usage, 'other': {}}):
            with self.subTest(family=family), self.assertRaises(QuotaPriceError):
                tool_charge(self.rate, {**self.response, 'tool_usage': family})
