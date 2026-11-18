"""Wire format shared by the offline publisher and the read-only managed consumer."""
import base64
from datetime import datetime, timedelta
import hashlib
import json
import math
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

SOURCE = 'https://developers.openai.com/api/docs/pricing'
BOUNDARY = {'metric': 'input_tokens', 'short': '<=', 'long': '>'}
CONTENT = ('models', 'long_context_models', 'image_models', 'image_price_note')
FIXED = {'format': 1, 'source': SOURCE, 'currency': 'USD', 'unit': 'per_million_tokens',
         'tier': 'standard', 'context_length': 'short', 'max_input_tokens': 272000,
         'context_boundary': BOUNDARY}
TEXT = {'input', 'output', 'cached_input', 'cache_write', 'cache_write_30m', 'cache_write_12h'}
IMAGE = {'input', 'cached_input', 'output'}


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf8')


def sections(doc):
    return CONTENT + (('fast_models', 'fast_long_context_models') if 'fast_models' in doc else ())


def content_version(doc):
    return hashlib.sha256(_canonical({k: doc[k] for k in sections(doc)})).hexdigest()


def signing_bytes(doc):
    return b'AutoLLM price catalog v1\x00' + _canonical(doc)


def _require(ok):
    if not ok:
        raise ValueError('invalid price catalog')


def _keys(obj, keys):
    _require(type(obj) is dict and set(obj) == set(keys))


def _rates(row, fields, required):
    _keys(row, fields)
    for k, n in row.items():
        if n is None and k not in required:
            continue
        _require(type(n) in (int, float) and 0 <= n <= 1_000_000 and math.isfinite(n))


def validate_document(doc):
    _keys(doc, set(FIXED) | set(sections(doc)) | {'version', 'collected_at'})
    _require(all(type(doc[k]) is type(v) and doc[k] == v for k, v in FIXED.items()))
    t = doc['collected_at']
    _require(isinstance(t, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)', t))
    _require(datetime.fromisoformat(t.replace('Z', '+00:00')).utcoffset() == timedelta(0))
    note = doc['image_price_note']
    _require(isinstance(note, str) and 0 < len(note.strip()) <= 1000)
    for group in (k for k in sections(doc) if k != 'image_price_note'):
        rows = doc[group]
        _require(type(rows) is dict and len(rows) <= 5000 and (rows or group.endswith('long_context_models')))
        for model, row in rows.items():
            _require(isinstance(model, str) and re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,199}', model))
            if group == 'image_models':
                _keys(row, {'text', 'image'})
                _rates(row['text'], IMAGE, {'input'})
                _rates(row['image'], IMAGE, {'output'})
            else:
                _rates(row, TEXT, {'input', 'output'})
                _require(row['cache_write'] == row['cache_write_30m'])
    if 'fast_models' in doc:
        _require(doc['fast_long_context_models'].keys() <= doc['fast_models'].keys() <= doc['models'].keys())
    short = doc['models'].keys()
    _require(doc['long_context_models'].keys() <= short and short.isdisjoint(doc['image_models']))
    _require(doc['version'] == content_version(doc))
    return doc


def _unique(pairs):
    obj = dict(pairs)
    _require(len(pairs) == len(obj))
    return obj


def verify_envelope(raw: bytes, public_key_b64: str):
    _require(isinstance(raw, bytes) and 0 < len(raw) <= 2_000_000)
    try:
        envelope = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _keys(envelope, {'document', 'signature'})
        doc = validate_document(envelope['document'])
        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64, validate=True))
        public.verify(base64.b64decode(envelope['signature'], validate=True), signing_bytes(doc))
        return doc
    except (InvalidSignature, ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError('invalid price catalog or signature') from None
