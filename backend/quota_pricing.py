"""Agreed USD rates for exact upstream models. Only aggregate text-token usage is billable."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal, InvalidOperation
import json

from backend.pricing import catalog_name
from backend.sqlite_writer import open_database


class QuotaPriceError(ValueError):
    pass


def _money(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise QuotaPriceError('费率无效') from None
    if not number.is_finite() or not 0 <= number <= 1_000_000 or number.as_tuple().exponent < -6:
        raise QuotaPriceError('费率须为非负数，最多六位小数')
    return number


def validate_rate(rate):
    result = {}
    for field in ('input', 'cached_input', 'cache_write', 'output'):
        value = rate.get(field)
        if field in ('cached_input', 'cache_write') and value is None:
            result[field] = None
        else:
            result[field] = str(_money(value))
    return result


def enabled(path):
    with closing(open_database(path, readonly=True)) as db:
        row = db.execute('SELECT enabled FROM quota_settings WHERE id=1').fetchone()
        return bool(row and row[0])


def rates(usage):
    with closing(usage.connect()) as db:
        return [{**json.loads(row[1]), 'model': row[0]} for row in db.execute(
            'SELECT model,document FROM quota_rates ORDER BY model')]


def set_rate(usage, model, rate):
    if not model or model.strip() != model or len(model) > 200 or not model.isprintable():
        raise QuotaPriceError('上游模型名称无效')
    document = json.dumps(validate_rate(rate)) if rate is not None else None
    def write(db):
        if document is None:
            db.execute('DELETE FROM quota_rates WHERE model=?', (model,))
        else:
            db.execute('INSERT INTO quota_rates(model,document) VALUES(?,?) ON CONFLICT(model) DO UPDATE SET document=excluded.document', (model, document))
    usage.writer.run(write)


def pricing_document(usage):
    # Read both tables from one SQLite snapshot; never change the reporting price feed.
    with closing(usage.connect()) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT document FROM prices WHERE singleton=1').fetchone()
        doc = json.loads(row[0]) if row else {}
        doc['contract_rates'] = {r[0]: json.loads(r[1]) for r in db.execute('SELECT model,document FROM quota_rates')}
        return doc


class UnsupportedBillingModel(QuotaPriceError):
    pass


def model_rate(document, model):
    document = document or {}
    official = document.get('models', {})
    name = catalog_name(document, model)
    if name in document.get('image_models', {}):
        raise UnsupportedBillingModel('已收录生图报价，暂不支持自动结算')
    if name in official:
        def normalize(raw):
            result = {**validate_rate(raw), 'contract': False}
            for field in ('cache_write_30m', 'cache_write_12h'):
                result[field] = str(_money(raw[field])) if raw.get(field) is not None else None
            return result
        rate = normalize(official[name])
        long = document.get('long_context_models', {}).get(name)
        if (long is not None and document.get('max_input_tokens') == 272000 and
                document.get('context_boundary') == {'metric': 'input_tokens', 'short': '<=', 'long': '>'}):
            rate['long'] = normalize(long)
        return rate
    contract = document.get('contract_rates', {}).get(model)
    if contract is not None:
        return {**validate_rate(contract), 'contract': True}
    raise QuotaPriceError('上游模型未配置可用美元费率')


_STANDARD = ('default', 'standard', 'auto')
_MEDIA = {'input_image', 'image_url', 'input_audio', 'audio', 'input_file', 'input_video'}
_HOSTED = {'image_generation', 'web_search', 'web_search_preview', 'file_search', 'code_interpreter', 'computer_use_preview', 'computer', 'container', 'mcp'}


def quote(document, upstream_model, body):
    rate = model_rate(document, upstream_model)
    if body.get('service_tier', 'default') not in _STANDARD:
        raise QuotaPriceError('当前费率不支持此服务等级')
    for item in body.get('tools') or ():
        if isinstance(item, dict) and item.get('type') in _HOSTED:
            raise QuotaPriceError('当前额度只支持文本 Token 和客户端执行的工具，不含托管工具费用')
    items = body.get('input')
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            for field in ('content', 'output'):
                parts = item.get(field)
                if isinstance(parts, list) and any(isinstance(p, dict) and p.get('type') in _MEDIA for p in parts):
                    raise QuotaPriceError('当前额度不支持多模态计费')
            if item.get('type') in _MEDIA:
                raise QuotaPriceError('当前额度不支持多模态计费')
    return rate


def _count(value):
    if type(value) is not int or not 0 <= value <= 10**12:
        raise QuotaPriceError('用量字段不完整或无效')
    return value


def charge(rate, upstream_response_body):
    response = upstream_response_body.get('response', upstream_response_body) if isinstance(upstream_response_body, dict) else {}
    if not isinstance(response, dict) or response.get('service_tier', 'default') not in _STANDARD:
        raise QuotaPriceError('实际响应费率无法确定')
    usage = response.get('usage')
    if not isinstance(usage, dict):
        raise QuotaPriceError('未返回可核对用量')
    details = usage.get('input_tokens_details', {})
    out_details = usage.get('output_tokens_details', {})
    if not isinstance(details, dict) or not isinstance(out_details, dict):
        raise QuotaPriceError('用量明细无效')
    if any(d.get(k) for k in ('image_tokens', 'audio_tokens') for d in (details, out_details)):
        raise QuotaPriceError('多模态费用不能按文本费率核算')
    inp, out = _count(usage.get('input_tokens')), _count(usage.get('output_tokens'))
    # cached and write tokens are disjoint subsets of total input under this contract.
    cached = _count(details.get('cached_tokens'))
    write = _count(details.get('cache_write_tokens', usage.get('cache_creation_input_tokens', 0)))
    if ('cache_write_tokens' in details and 'cache_creation_input_tokens' in usage and
            _count(usage['cache_creation_input_tokens']) != write):
        raise QuotaPriceError('缓存写入用量不一致')
    split = ('cache_write_30m_tokens', 'cache_write_12h_tokens')
    has_split = any(k in details for k in split)
    if has_split:
        short, long = (_count(details.get(k, 0)) for k in split)
        if ('cache_write_tokens' in details or 'cache_creation_input_tokens' in usage) and write != short + long:
            raise QuotaPriceError('缓存写入分项不等于总量')
        write = short + long
    if cached+write > inp:
        raise QuotaPriceError('缓存用量超过输入总量')
    if inp > 272000 and not rate['contract']:
        if 'long' not in rate:
            raise QuotaPriceError('未提供此型号的长上下文费率')
        rate = rate['long']
    tokens = {'input': inp-cached-write, 'cached_input': cached, 'cache_write': write, 'output': out}
    if write and not rate['contract']:
        # Retention-specific official prices cannot be applied to an unlabeled total.
        if not has_split:
            raise QuotaPriceError('缺少缓存写入时长分项，不能确定官方费率')
        del tokens['cache_write']
        tokens.update(cache_write_30m=short, cache_write_12h=long)
    if any(tokens[k] and rate[k] is None for k in tokens):
        raise QuotaPriceError('缺少实际使用的缓存读写费率')
    # Reasoning tokens are already part of output_tokens.
    return sum((Decimal(rate[k]) * n for k, n in tokens.items() if n), Decimal(0)) / 1_000_000
