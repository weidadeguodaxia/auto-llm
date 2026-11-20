"""Price only the hosted image tool; Responses base-model usage belongs to the caller."""
from decimal import Decimal

from backend.gemini_efforts import is_gemini_model


def _reject(reason):
    from backend.quota_pricing import QuotaPriceError
    raise QuotaPriceError(reason)


def _check_options(item):
    partial = item.get('partial_images', 0)
    if (item.get('output_format') not in (None, 'png', 'jpeg', 'webp', 'gif') or
            item.get('svg') is not None or item.get('svg_usage') is not None or
            type(partial) is not int or partial != 0):
        _reject('图像工具存在未计价的输出格式或附加费用')


def _declared_model(tools, *, default_model=None):
    if not isinstance(tools, list):
        _reject('缺少图像工具声明')
    model = None
    for item in tools:
        if not isinstance(item, dict):
            _reject('工具声明无效')
        if item.get('type') in ('function', 'custom'):
            continue  # Client-executed, not another hosted tool.
        if item.get('type') != 'image_generation' or model is not None:
            _reject('只支持唯一的原生图像工具，不支持其他托管工具')
        _check_options(item)
        if 'model' not in item and default_model is None:
            _reject('图像工具须显式指定模型')
        model = item.get('model', default_model)
        if not isinstance(model, str) or not model or model.strip() != model:
            _reject('图像工具的 model 必须为非空且首尾无空白的字符串')
    if model is None:
        _reject('缺少图像工具声明')
    return model


def tool_quote(document, tools, *, default_model=None, allow_reference=False):
    from backend.quota_pricing import QuotaPriceError, model_rate

    model = _declared_model(tools, default_model=default_model)
    implicit = default_model is not None and any(t.get('type') == 'image_generation' and 'model' not in t for t in tools)
    if implicit:
        return {'kind': 'image', 'model': model, 'gemini_media': True, 'embedded': True}
    try:
        rate = model_rate(document, model, allow_reference=allow_reference and is_gemini_model(model))
    except QuotaPriceError as error:
        raise QuotaPriceError(f'图像工具模型没有可用图像费率：{error}') from None
    if is_gemini_model(model):
        text = {k: rate[k] for k in ('input', 'cached_input', 'output')}
        return {'kind': 'image', 'model': model, 'gemini_media': True, 'text': text, 'image': dict(text)}
    if rate.get('kind') != 'image' or rate.get('model') not in document.get('image_models', {}):
        _reject('工具模型没有独立的图像费率')
    # A dated snapshot may inherit its base rate. Pin the actual declaration too:
    # a different snapshot must not be accepted merely because it shares a rate.
    return rate if model == rate['model'] else {**rate, 'tool_model': model}


# Official tool_usage.image_gen counter names. Reject new billing dimensions;
# image_charge separately validates arithmetic and applies per-modality rates.
_DETAILS = {
    'input_tokens_details': {'image_tokens', 'text_tokens'},
    'output_tokens_details': {'image_tokens', 'text_tokens'},
    'cached_tokens_details': {'cached_image_tokens', 'cached_text_tokens'},
}
_COUNTS = {'input_tokens', 'output_tokens', 'total_tokens', 'cached_tokens'}


def validate_tool_usage(usage, called):
    if not isinstance(usage, dict) or usage.keys() - _COUNTS - _DETAILS.keys():
        _reject('图像工具用量缺失或含未知分项')
    required = {'input_tokens', 'output_tokens', 'total_tokens', 'input_tokens_details'}
    if called:
        required.update(('cached_tokens', 'output_tokens_details'))
        if usage.get('cached_tokens') != 0:
            required.add('cached_tokens_details')
    if required - usage.keys():
        _reject('图像工具用量不完整，不能推断缓存或输出分项')
    counts = [usage[k] for k in usage.keys() & _COUNTS]
    for k in usage.keys() & _DETAILS.keys():
        detail = usage[k]
        if not isinstance(detail, dict) or detail.keys() != _DETAILS[k]:
            _reject('图像工具用量分项无效')
        counts.extend(detail.values())
    if any(type(n) is not int or n < 0 for n in counts):
        _reject('图像工具用量不是非负整数')
    if (not called and any(counts)) or (called and not usage['output_tokens_details']['image_tokens']):
        _reject('图像工具调用与用量不一致')


def tool_charge(image_rate, response) -> Decimal:
    if (not isinstance(response, dict) or response.get('svg_usage') is not None or response.get('status') != 'completed' or
            not isinstance(response.get('output'), list)):
        _reject('缺少可核对的最终输出')
    model = image_rate.get('tool_model', image_rate.get('model'))
    if image_rate.get('kind') != 'image' or not isinstance(model, str) or not model:
        _reject('缺少工具模型的独立报价')
    embedded = image_rate.get('embedded', False)
    echoed = 'tools' in response
    if echoed and _declared_model(response['tools'], default_model=model if embedded else None) != model:
        _reject('响应声明的图像工具与报价不一致')
    called = False
    for item in response['output']:
        kind = item.get('type') if isinstance(item, dict) else None
        if kind in ('message', 'reasoning', 'function_call', 'custom_tool_call'):
            continue
        if kind != 'image_generation_call' or called:
            # The aggregate may skip incomplete calls; it cannot prove coverage of two.
            _reject('不能核对多次图像调用或其他工具输出')
        _check_options(item)
        if item.get('status') != 'completed' or item.get('error') is not None:
            _reject('图像工具调用未成功完成')
        # Official call items have no model field. Use the echoed tool (never
        # response.model, which identifies the text model); reject conflicting evidence.
        if item.get('model', model if echoed or embedded else None) != model:
            _reject('不能确认实际图像工具模型')
        called = True

    families = response.get('tool_usage', {})
    if not isinstance(families, dict) or families.keys() - {'image_gen', 'web_search'}:
        _reject('工具用量含未知计费项')
    if embedded:
        from backend.quota_pricing import _count, _empty_tools
        usage = response.get('usage')
        if not _empty_tools(families) or (called and (
                not isinstance(usage, dict) or not _count(usage.get('output_tokens')))):
            _reject('未指定工具模型的 Gemini 生图只能按主模型总用量结算')
        return Decimal(0)  # Already billed in the model's input/output totals.
    if 'web_search' in families:
        search = families['web_search']
        if (not isinstance(search, dict) or search.keys() != {'num_requests'} or
                type(search['num_requests']) is not int or search['num_requests'] != 0):
            _reject('存在额外搜索费用或用量无效')
    if called or 'image_gen' in families:
        validate_tool_usage(families.get('image_gen'), called)
    if not called:
        return Decimal(0)
    from backend.quota_pricing import image_charge
    return image_charge(image_rate, families['image_gen'])
