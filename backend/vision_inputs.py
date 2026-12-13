"""Responses vision/file inputs are billed inside the model's aggregate input tokens."""
import re

# Verified model families from the OpenAI vision guide and model cards. Exact or
# dated snapshot only: do not infer billing for arbitrary compatible model names.
_VISION = frozenset("""
gpt-6.3-astra gpt-6.2-astra gpt-6.2-sol gpt-6-astra gpt-6-sol gpt-6.1-sol gpt-6.1-terra gpt-6-luna
gpt-5.6-sol gpt-5.6-terra gpt-5.6-luna gpt-5.5 gpt-5.4 gpt-5.4-mini gpt-5.4-nano
gpt-5.2 gpt-5.1 gpt-4.1 gpt-4.1-mini gpt-4o gpt-4o-mini
""".split())
_MEDIA = {'input_image', 'image_url', 'computer_screenshot', 'input_file', 'input_audio', 'audio', 'input_video', 'video_url'}


def uses_vision_input_rate(model):
    return re.sub(r'-\d{4}-\d{2}-\d{2}$', '', model) in _VISION


def media_types(items):
    """Only inspect protocol discriminators. Never walk schemas, URLs or file data."""
    result = set()
    def observe(part):
        if isinstance(part, dict):
            kind = part.get('type')
            if isinstance(kind, str) and kind in _MEDIA:
                result.add(kind)

    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                observe(item)
                for field in ('content', 'output'):
                    parts = item.get(field)
                    if isinstance(parts, list):
                        for part in parts:
                            observe(part)
                    else:
                        observe(parts)
    return result
