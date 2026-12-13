"""Agreed USD rates for exact upstream models. Pin separate text and image prices at admission."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal, InvalidOperation
import json

from backend.vision_inputs import media_types, uses_vision_input_rate
from backend.gemini_efforts import is_gemini_model
from backend.reference_prices import billing_base, billing_rates
from backend.pricing import catalog_name
from backend.sqlite_writer import open_database


class QuotaPriceError(ValueError):
    pass


class UnsupportedMedia(QuotaPriceError):
    """Known input incompatibility; no ledger admission or business call."""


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
    base = validate_rate(rate) if rate is not None else None
    fast = validate_rate(rate['priority']) if rate and rate.get('priority') is not None else None
    def write(db):
        document = None
        if base is not None:
            previous = db.execute('SELECT document FROM quota_rates WHERE model=?', (model,)).fetchone()
            carry = (json.loads(previous[0]).get('priority') if previous else None) if 'priority' not in rate else fast
            document = json.dumps({**base, **({'priority': carry} if carry is not None else {})})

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


def _image_rate(raw, name):
    result = {'kind': 'image', 'model': name}
    for modality in ('text', 'image'):
        row = raw.get(modality) if isinstance(raw, dict) else None
        if not isinstance(row, dict) or set(row) != {'input', 'cached_input', 'output'}:
            raise QuotaPriceError('生图分项费率不完整')
        result[modality] = {k: None if v is None else str(_money(v)) for k, v in row.items()}
    if result['text']['input'] is None or result['image']['output'] is None:
        raise QuotaPriceError('缺少生图基本费率')
    return result


def model_rate(document, model, *, allow_reference=False):
    document = document or {}
    official = document.get('models', {})
    name = catalog_name(document, model)
    if not is_gemini_model(model) and name in document.get('image_models', {}):
        return _image_rate(document['image_models'][name], name)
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
    base = billing_base(model)
    contracts = document.get('contract_rates', {})
    contract = contracts.get(model, contracts.get(base))
    if contract is not None:
        return {**validate_rate(contract), 'contract': True}
    if allow_reference:
        rates = billing_rates()
        reference_model = model if model in rates else base
        if reference := rates.get(reference_model):
            # The reference catalog does not tell us which cache-write duration
            # the upstream used. Pin read/input/output prices only.
            return {**validate_rate(reference), 'contract': True, 'reference_model': reference_model}
    raise QuotaPriceError('上游模型未配置可用美元费率')


_STANDARD = ('default', 'standard', 'auto')
_BACKGROUND_WINDOW_FACTORS = {'soonest': Decimal('1'), '2h': Decimal('0.7'), '8h': Decimal('0.6')}
_HOSTED = {'image_generation', 'web_search', 'web_search_preview', 'file_search', 'code_interpreter', 'computer_use_preview', 'computer', 'container', 'mcp'}


def quote(document, upstream_model, body, *, allow_reference=False):
    rate = model_rate(document, upstream_model, allow_reference=allow_reference)
    gemini = is_gemini_model(upstream_model)
    if gemini:
        rate['gemini_media'] = True
    tier = body.get('service_tier', 'default')
    if tier in ('priority', 'fast'):
        from backend.price_feed import fast_prices
        prices = fast_prices(document)
        fast_doc = {**prices, 'models': prices.get('fast_models', {}),
                    'long_context_models': prices.get('fast_long_context_models', {}), 'image_models': {},
                    'contract_rates': {k: v['priority'] for k, v in document.get('contract_rates', {}).items()
                                       if 'priority' in v}}
        if rate.get('kind') == 'image':
            raise QuotaPriceError('生图模型未配置 Fast 费率')
        try:
            rate['fast'] = model_rate(fast_doc, upstream_model)
        except QuotaPriceError:
            raise QuotaPriceError('该模型未配置 Fast 费率') from None
    elif tier not in _STANDARD:
        raise QuotaPriceError('当前费率不支持此服务等级')
    is_image = rate.get('kind') == 'image'
    media = media_types(body.get('input'))
    vision = uses_vision_input_rate(upstream_model)
    if media & {'input_audio', 'audio'}:
        raise UnsupportedMedia('此 Responses 路由不支持原生音频输入；请先转写为文本')
    if media & {'input_video', 'video_url'}:
        raise UnsupportedMedia('此 Responses 路由不支持原生视频输入；请提交关键帧图片或字幕')
    if 'input_file' in media and not is_image and (
            not vision or rate['contract'] or rate.get('fast', {}).get('contract')):
        raise QuotaPriceError('此模型没有可核实的文件输入费率；请选择支持视觉输入的模型')
    if is_image and 'input_file' in media:
        raise UnsupportedMedia('生图模型不接受文件输入；请提交图片或使用视觉模型读取文档')
    if media and not is_image and not gemini:
        rate['vision_input'] = True
    tools = body.get('tools', [])
    if not isinstance(tools, list):
        raise QuotaPriceError('工具列表无效')
    for item in tools:
        if not isinstance(item, dict) or not isinstance(item.get('type'), str):
            raise QuotaPriceError('工具定义无效')
        kind = item['type']
        if kind == 'image_generation' and not is_image:
            from backend.quota_image_tool import tool_quote
            rate['image_tool'] = tool_quote(document, tools, default_model=upstream_model if gemini else None,
                                            allow_reference=allow_reference)
        elif kind == 'web_search' and not is_image:
            from backend.quota_web_search import quote as search_quote
            rate['web_search'] = search_quote(upstream_model, tools)
        elif kind in _HOSTED or (is_image and kind not in {'function', 'custom'}):
            label = kind if kind in _HOSTED else '未知工具'
            raise QuotaPriceError(f'该模型不支持结算此工具：{label}')
    if is_image and (body.get('output_format') == 'svg' or body.get('partial_images', 0) != 0):
        raise QuotaPriceError('暂不支持 SVG 或部分图像附加费用')
    bg_options = body.get('background_options')
    if bg_options is not None:
        if not isinstance(bg_options, dict):
            raise QuotaPriceError('background_options 格式无效')
        window = bg_options.get('completion_window', 'soonest')
        if window is None:
            window = 'soonest'
        if not isinstance(window, str) or window not in _BACKGROUND_WINDOW_FACTORS:
            raise QuotaPriceError('不支持的后台完成窗口费率')
        if window != 'soonest':
            if not body.get('background'):
                raise QuotaPriceError('仅后台任务支持完成窗口折扣')
            if body.get('stream'):
                raise QuotaPriceError('后台折扣窗口不支持流式响应')
            if is_image or tier not in _STANDARD:
                raise QuotaPriceError('后台折扣窗口仅适用于标准文本费率')
            if rate.get('contract'):
                raise QuotaPriceError('自定义或参考费率未配置后台折扣窗口费率')
            rate['background_discount'] = str(_BACKGROUND_WINDOW_FACTORS[window])
    return rate


def _count(value):
    if type(value) is not int or not 0 <= value <= 10**12:
        raise QuotaPriceError('用量字段不完整或无效')
    return value


def _token_pair(details, total, label):
    if details is None and total == 0:
        return (0, 0)
    if not isinstance(details, dict):
        raise QuotaPriceError(f'缺少{label}的文本与图像用量')
    pair = tuple(_count(details.get(k)) for k in ('text_tokens', 'image_tokens'))
    if sum(pair) != total:
        raise QuotaPriceError(f'{label}的用量分项与总量不一致')
    return pair


def _cache_pair(usage, details, inputs):
    # Official tool_usage.image_gen reports cache fields on usage. Compatible
    # Responses upstreams may report them under input_tokens_details instead.
    totals, splits = set(), set()
    for obj in (usage, details):
        if 'cached_tokens' in obj:
            totals.add(_count(obj['cached_tokens']))
        if 'cached_tokens_details' in obj:
            split = obj['cached_tokens_details']
            if not isinstance(split, dict) or split.keys() - {'cached_text_tokens', 'cached_image_tokens', 'text_tokens', 'image_tokens'}:
                raise QuotaPriceError('图像缓存分项无效')
            for keys in (('cached_text_tokens', 'cached_image_tokens'), ('text_tokens', 'image_tokens')):
                if any(k in split for k in keys):
                    splits.add(tuple(_count(split.get(k)) for k in keys))
            if not any(k in split for k in ('cached_text_tokens', 'cached_image_tokens', 'text_tokens', 'image_tokens')):
                raise QuotaPriceError('图像缓存分项无效')
        if 'cached_text_tokens' in obj or 'cached_image_tokens' in obj:
            splits.add((_count(obj.get('cached_text_tokens')), _count(obj.get('cached_image_tokens'))))
    totals.update(sum(pair) for pair in splits)
    if len(totals) > 1 or len(splits) > 1:
        raise QuotaPriceError('图像缓存用量不一致')
    total = next(iter(totals), None)
    if total is None and sum(inputs):
        raise QuotaPriceError('上游未报告图像缓存命中量')
    if splits:
        pair = splits.pop()
    elif not total:
        pair = (0, 0)
    elif total == sum(inputs):
        pair = inputs
    elif not all(inputs):
        pair = (total, 0) if inputs[0] else (0, total)
    else:
        raise QuotaPriceError('无法区分文本和图像的缓存用量')
    if any(c > n for c, n in zip(pair, inputs)):
        raise QuotaPriceError('缓存超过该模态输入用量')
    return pair


def image_charge(rate, usage):
    if not isinstance(usage, dict):
        raise QuotaPriceError('未返回生图用量')
    inp, out = (_count(usage.get(k)) for k in ('input_tokens', 'output_tokens'))
    if 'total_tokens' in usage and _count(usage['total_tokens']) != inp + out:
        raise QuotaPriceError('生图总用量不一致')
    details = usage.get('input_tokens_details')
    outputs = usage.get('output_tokens_details')
    inputs = _token_pair(details, inp, '输入')
    generated = _token_pair(outputs, out, '输出')
    cache_fields = {'cached_tokens', 'cached_tokens_details', 'cached_text_tokens', 'cached_image_tokens'}
    for obj, known in ((usage, {'input_tokens', 'output_tokens', 'total_tokens', 'input_tokens_details',
                                'output_tokens_details'} | cache_fields),
                       (details or {}, {'text_tokens', 'image_tokens'} | cache_fields),
                       (outputs or {}, {'text_tokens', 'image_tokens'})):
        for k in obj.keys() - known:
            if obj[k] is not None and (type(obj[k]) is not int or obj[k] != 0):
                raise QuotaPriceError('生图用量包含未知计费分项')
    cached = _cache_pair(usage, details or {}, inputs)
    cost = Decimal(0)
    for modality, n, c, o in zip(('text', 'image'), inputs, cached, generated):
        for field, tokens in (('input', n - c), ('cached_input', c), ('output', o)):
            if tokens:
                price = rate[modality][field]
                if price is None:
                    raise QuotaPriceError('缺少该模态实际用量的费率')
                cost += Decimal(price) * tokens
    return cost / 1_000_000


def _empty_tools(families):
    if families is None:
        return True
    if not isinstance(families, dict) or families.keys() - {'web_search', 'image_gen'}:
        return False
    if 'web_search' in families:
        search = families['web_search']
        if not isinstance(search, dict) or set(search) != {'num_requests'} or _count(search['num_requests']) != 0:
            return False
    if 'image_gen' in families:
        # Some compatible upstreams include the official zeroed tool counters on every response.
        from backend.quota_image_tool import validate_tool_usage
        validate_tool_usage(families['image_gen'], called=False)
    return True


def charge(rate, upstream_response_body, *, saw_search=False):
    response = upstream_response_body
    if isinstance(response, dict) and response.get('object') != 'response' and 'response' in response:
        response = response['response']
    vision_input = rate.get('vision_input', False)
    gemini = rate.get('gemini_media', False)
    search_price = rate.get('web_search')
    actual = response.get('service_tier') if isinstance(response, dict) else None
    if actual in ('fast', 'priority') and 'fast' in rate:
        rate = {**rate['fast'], **({'image_tool': rate['image_tool']} if 'image_tool' in rate else {})}
    elif (not isinstance(response, dict) or ('fast' in rate and actual not in ('standard', 'default'))
          or response.get('service_tier', 'default') not in _STANDARD):
        raise QuotaPriceError('实际响应费率无法确定')
    usage = response.get('usage')
    if not isinstance(usage, dict):
        raise QuotaPriceError('未返回可核对用量')
    if rate.get('kind') == 'image':
        # Directly routed image model: only a single image-usage bucket may be billed.
        # A tool_usage block is not interchangeable with the model's own usage.
        if not _empty_tools(response.get('tool_usage')) or response.get('svg_usage') is not None or any(
                isinstance(item, dict) and (item.get('svg_usage') is not None or item.get('output_format') == 'svg')
                for item in (response.get('output') or [])):
            raise QuotaPriceError('生图响应包含不能归属到模型本身的费用')
        return image_charge(rate, usage)
    extra = Decimal(0)
    if search_price is not None:
        from backend.quota_web_search import charge as search_charge
        extra = search_charge(search_price, response, saw_search)
    if 'image_tool' in rate:
        from backend.quota_image_tool import tool_charge
        extra = tool_charge(rate['image_tool'], response)
    elif (gemini or rate.get('reference_model')) and search_price is None and not _empty_tools(response.get('tool_usage')):
        raise QuotaPriceError('响应包含未归属的独立工具用量')
    details = usage.get('input_tokens_details', {})
    out_details = usage.get('output_tokens_details', {})
    if not isinstance(details, dict) or not isinstance(out_details, dict):
        raise QuotaPriceError('用量明细无效')
    inp, out = _count(usage.get('input_tokens')), _count(usage.get('output_tokens'))
    if any(d.get(k) for k in ('audio_tokens', 'video_tokens') for d in (details, out_details)) or (
            not gemini and out_details.get('image_tokens')):
        raise QuotaPriceError('存在未定价的音视频或图像输出用量')
    if not (vision_input or gemini) and details.get('image_tokens'):
        raise QuotaPriceError('未报价的图像输入用量')
    if vision_input or gemini:
        images = _count(details.get('image_tokens', 0))
        text = _count(details.get('text_tokens', 0))
        if (images > inp or text > inp or ('text_tokens' in details and 'image_tokens' in details and text + images != inp)):
            raise QuotaPriceError('图文输入分项与总量不一致')
        if 'total_tokens' in usage and _count(usage['total_tokens']) != inp + out:
            raise QuotaPriceError('总 Token 与输入输出用量不一致')
    if gemini and _count(out_details.get('image_tokens', 0)) + _count(out_details.get('text_tokens', 0)) > out:
        raise QuotaPriceError('图文输出分项超过总输出用量')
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
    if inp > 272000 and (not rate['contract'] or rate.get('reference_model')):
        if 'long' not in rate:
            raise QuotaPriceError('未提供此型号的长上下文费率')
        rate = rate['long']
    tokens = {'input': inp-cached-write, 'cached_input': cached, 'cache_write': write, 'output': out}
    if write and rate.get('reference_model'):
        raise QuotaPriceError('参考价格无法确定缓存写入费率')
    if write and not rate['contract']:
        # Retention-specific official prices cannot be applied to an unlabeled total.
        if not has_split:
            raise QuotaPriceError('缺少缓存写入时长分项，不能确定官方费率')
        del tokens['cache_write']
        tokens.update(cache_write_30m=short, cache_write_12h=long)
    if any(tokens[k] and rate[k] is None for k in tokens):
        raise QuotaPriceError('缺少实际使用的缓存读写费率')
    # Reasoning tokens are already part of output_tokens.
    discount = Decimal(rate['background_discount']) if 'background_discount' in rate else Decimal('1')
    model_cost = sum((Decimal(rate[k]) * n for k, n in tokens.items() if n), Decimal(0)) * discount / 1_000_000
    return extra + model_cost
