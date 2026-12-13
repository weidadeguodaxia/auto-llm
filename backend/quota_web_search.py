"""Responses GA web search: model tokens plus the reported billable-request counter."""
from decimal import Decimal
import re

# USD per billable call, as published ($10/1000) on 2026-11-18:
# https://developers.openai.com/api/docs/pricing#tools
USD_PER_REQUEST = Decimal('0.01')


def _reject(reason):
    from backend.quota_pricing import QuotaPriceError
    raise QuotaPriceError(reason)


def quote(model, tools):
    if re.sub(r'-\d{4}-\d{2}-\d{2}$', '', model) in ('gpt-4o-mini', 'gpt-4.1-mini'):
        _reject('此型号的 web_search 固定搜索内容 Token 档暂不支持结算')
    if sum(t.get('type') == 'web_search' for t in tools if isinstance(t, dict)) != 1:
        _reject('重复声明 web_search，无法确认计费组合')
    return USD_PER_REQUEST


def observes_search(body):
    item = body.get('item')
    kind = body.get('type')
    return (isinstance(kind, str) and kind.startswith('response.web_search_call.')
            or isinstance(item, dict) and item.get('type') == 'web_search_call')


def charge(price, response, seen):
    from backend.quota_pricing import _empty_tools
    output = response.get('output')
    if not isinstance(output, list):
        _reject('缺少可核对的搜索终止输出')
    for item in output:
        if not isinstance(item, dict):
            _reject('搜索终止输出无效')
        kind = item.get('type')
        if kind == 'web_search_call':
            seen = True
        elif kind not in ('message', 'reasoning', 'function_call', 'custom_tool_call', 'compaction',
                          'tool_search_call', 'tool_search_output',
                          'reasoning_deadline', 'current_time_reminder', 'clock_call', 'clock_call_output'):
            _reject('搜索响应包含其他未核价的输出类型')
    families = response.get('tool_usage', {})
    if not isinstance(families, dict) or not _empty_tools({k:v for k,v in families.items() if k != 'web_search'}):
        _reject('搜索响应包含无效或额外的托管工具用量')
    if 'web_search' not in families:
        if seen or response.get('status') != 'completed':
            _reject('搜索用量缺少 web_search.num_requests，须核账')
        return Decimal(0)
    usage = families['web_search']
    if not isinstance(usage, dict) or usage.keys() != {'num_requests'}:
        _reject('搜索计费分项不完整或未知')
    count = usage['num_requests']
    if type(count) is not int or not 0 <= count <= 10**12:
        _reject('搜索计费次数无效')
    # Opening a page and discounted actions can be non-billable. Do not count
    # output items or infer calls from their status; only this counter is priced.
    return price * count
