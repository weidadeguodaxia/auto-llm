"""GA web search: admission, counted searches and signals from incomplete streams."""
from decimal import Decimal
import unittest

from backend.quota_pricing import QuotaPriceError, charge, quote

MODEL = 'fixture'
BASE = {'input':1, 'output':2, 'cached_input':0, 'cache_write':None}
DOC = {'models':{MODEL:BASE}, 'fast_models':{MODEL:{**BASE, 'input':3}}, 'fast_long_context_models':{}}
TOOLS = [{'type':'function','name':'exec_command'}, {'type':'namespace'}, {'type':'web_search','external_web_access':False}]
USAGE = {'input_tokens':100, 'output_tokens':10, 'input_tokens_details':{'cached_tokens':0}}


class SearchPricingTests(unittest.TestCase):
    def test_unused_search_and_real_counters_including_nonbillable_action(self):
        rate = quote(DOC, MODEL, {'tools':TOOLS, 'service_tier':'priority'})
        response = {'status':'completed','output':[{'type':'function_call'}],'service_tier':'fast','usage':USAGE}
        self.assertEqual(charge(rate,response), Decimal('0.00032'))
        for n in (0, 1, 5):
            # The number of visible items is not the number of billable requests.
            done = {**response, 'output':[{'type':'web_search_call'}], 'service_tier':'default',
                    'tool_usage':{'web_search':{'num_requests':n}}}
            self.assertEqual(charge(rate,done), Decimal('0.00012') + Decimal('0.01')*n)

    def test_search_cannot_be_assumed_free_without_confirmed_usage(self):
        rate = quote(DOC, MODEL, {'tools':TOOLS})
        result = {'status':'completed','output':[],'usage':USAGE}
        for changed in ({'output':[{'type':'web_search_call'}]}, {'output':None},
                        {'output':[{'type':'code_interpreter_call'}]}, {'status':'incomplete'},
                        *({'tool_usage':v} for v in [None, {'unknown':{}}, {'web_search':{}},
                            {'web_search':{'num_requests':False}}, {'web_search':{'num_requests':-1}},
                            {'web_search':{'num_requests':1,'extra_fee':1}}])):
            with self.subTest(changed=changed), self.assertRaises(QuotaPriceError):
                charge(rate,{**result,**changed})
        with self.assertRaises(QuotaPriceError):
            charge(rate,result,saw_search=True)
        for tool in ('web_search_preview','file_search','code_interpreter','mcp'):
            with self.assertRaisesRegex(QuotaPriceError,tool): quote(DOC,MODEL,{'tools':[{'type':tool}]})
        with self.assertRaisesRegex(QuotaPriceError,'固定搜索'):
            quote({'models':{'gpt-4o-mini':BASE}},'gpt-4o-mini-2024-07-18',{'tools':TOOLS})

    def test_persistent_clock_outputs_allowed_alongside_web_search(self):
        tools = [*TOOLS, {'type': 'clock'}]
        rate = quote(DOC, MODEL, {'tools': tools})
        done = {
            'status': 'completed',
            'output': [
                {'type': 'reasoning_deadline', 'id': 'rd_1', 'deadline': '2026-12-14T00:00:00Z', 'reason': 'activated'},
                {'type': 'current_time_reminder', 'id': 'ctr_1', 'current_time': '2026-12-13T00:00:00Z'},
                {'type': 'clock_call', 'id': 'cc_1', 'call_id': 'call_1'},
                {'type': 'clock_call_output', 'id': 'cco_1', 'call_id': 'call_1', 'output': '2026-12-13T00:05:00Z'},
                {'type': 'web_search_call'},
            ],
            'tool_usage': {'web_search': {'num_requests': 1}},
            'usage': USAGE,
        }
        self.assertEqual(charge(rate, done), Decimal('0.00012') + Decimal('0.01'))
