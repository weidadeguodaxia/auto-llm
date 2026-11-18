"""Maintainer-only: read the two public pricing pages and atomically publish a signed catalog."""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

if __package__ in (None, ''):  # Also support `python scripts/update_price_catalog.py`.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import pricing
from backend.price_catalog_format import content_version, signing_bytes, validate_document, verify_envelope

PUBLIC_KEY_FILE = Path(__file__).resolve().parents[1] / 'backend/price-catalog.pub'
SOURCE = pricing.PRICING_URL
MIN_COUNTS = {'models': 40, 'long_context_models': 18, 'image_models': 8}
FIELDS = ['input', 'output', 'cached_input', 'cache_write_30m', 'cache_write_12h']
COLUMNS = ['input', 'output', 'cached input', '30m write', '12h write']
MODEL = r'[a-z0-9][a-z0-9._-]{0,199}'
CACHE_NOTE = ('Cached input rates for GPT Image 2 and GPT-Image-2.5 only apply to images generated '
              'with the Responses API.')


def between(lines, start, end):
    if lines.count(start) != 1 or lines.count(end) != 1 or lines.index(start) >= lines.index(end):
        raise ValueError(f'missing or ambiguous pricing section: {start} / {end}')
    return lines[lines.index(start) + 1:lines.index(end)]


def expect(lines, *prefix):
    if lines[:len(prefix)] != list(prefix):
        raise ValueError('unexpected pricing section, tier or unit')
    return lines[len(prefix):]


def table(lines, columns):
    def cells(line):
        if not (line.startswith('|') and line.endswith('|')):
            raise ValueError('invalid markdown pricing row')
        return [x.strip() for x in line[1:-1].split('|')]

    if len(lines) < 3 or cells(lines[0]) != columns or cells(lines[1]) != ['---'] * len(columns):
        raise ValueError('unexpected markdown pricing columns')
    rows = []
    i = 2
    while i < len(lines) and lines[i].startswith('|'):
        row = cells(lines[i])
        if row[0] == 'Model':  # Next adjacent table (legacy flagship rows).
            break
        if len(row) != len(columns):
            raise ValueError('incorrect markdown row width')
        rows.append(row)
        i += 1
    if not rows:
        raise ValueError('empty pricing table')
    return rows, lines[i:]


def rate(cell):
    if cell == '-':
        return None
    if not re.fullmatch(r'\$(?:0|[1-9][0-9]*)(?:\.[0-9]+)?', cell):
        raise ValueError('expected USD token price or dash')
    return float(cell[1:])


def image_prices(lines):
    images = between(lines, 'Multimodal models', 'Audio')
    standard = expect(images, 'Prices per 1M tokens unless noted.', 'Images', 'Speed')
    if not standard or standard[0] != 'Standard':
        raise ValueError('unexpected image tier')
    block = expect(between(standard, 'Standard', 'Batch'), '### Grouped Pricing Table data')
    rows, notes = table(block, ['Model', 'Modality', 'Input', 'Output', 'Cached input'])
    # Do not sign a broader claim (or silently discard a new qualification) on source drift.
    if notes not in ([CACHE_NOTE], [CACHE_NOTE + ' [Learn more]('
                     'https://developers.openai.com/api/docs/guides/image-generation#cached-input-pricing).']):
        raise ValueError('unrecognized image cache qualification')
    models = {}
    for name, modality, inp, out, cached in rows:
        if not re.fullmatch(MODEL, name) or modality not in ('Image', 'Text'):
            raise ValueError('unexpected image model or modality')
        modalities = models.setdefault(name, {})
        if modality.lower() in modalities:
            raise ValueError('duplicate model/modality')
        modalities[modality.lower()] = dict(input=rate(inp), output=rate(out), cached_input=rate(cached))
    return models, 'GPT Image 2 和 GPT-Image-2.5 的缓存输入价仅适用于通过 Responses API 生成的图片。'


def flagship_prices(lines, tier='Standard'):
    flagship = between(lines, 'Flagship models', 'Multimodal models')
    tiers = expect(flagship, 'Speed', 'Prices per 1M tokens.')
    if tiers[:1] != ['Standard']:
        raise ValueError('unexpected flagship tier')
    block = expect(between(tiers, tier, 'Batch' if tier == 'Standard' else 'Ultrafast'), f'### {tier} pricing data')
    columns = ['Model'] + [f'{ctx} context {field}' for ctx in ('Short', 'Long') for field in COLUMNS]
    wide, rest = table(block, columns)
    narrow, tail = table(rest, ['Model', 'Input', 'Output', 'Cached input'])
    if tail:
        raise ValueError('unexpected flagship standard table')
    short, long = {}, {}
    for row in wide + narrow:
        name = row[0].removesuffix(' (<272K context length)')
        if not re.fullmatch(MODEL, name) or name in short:
            raise ValueError('invalid or duplicate flagship model')
        values = [rate(cell) for cell in row[1:]]
        if len(values) == 3:
            values.extend([None, None])
        for target, rates in ((short, values[:5]), (long, values[5:])):
            if target is long and all(v is None for v in rates):
                continue
            target[name] = dict(zip(FIELDS, rates, strict=True), cache_write=rates[3])
    return short, long


def document(markdown, html, *, include_fast=False):
    lines = [s.strip() for s in markdown.splitlines() if s.strip()]
    short, long = flagship_prices(lines)
    images, note = image_prices(lines)
    # HTML supplies the context selectors and the *complete* specialized Standard groups,
    # including longContextPrices. Markdown supplies explicit flagship long prices; no JS
    # evaluation, renderer fingerprint bypass, or inferred multiplier for those prices.
    parser = pricing._parse_page(html, require_full_page=True)
    text = pricing._document(parser)
    flagship = parser.tables[pricing._FLAGSHIP]
    names = {(r[0]['label'] if isinstance(r[0], dict) else r[0]).removesuffix(' (<272K context length)')
             for r in flagship}
    if names != short.keys() or any(text['models'][k] != v for k, v in short.items()):
        raise ValueError('official Markdown and HTML disagree on flagship Standard pricing')
    long_prices = text['long_context_models']
    if parser.flagship_long is not None and {k: v for k, v in long_prices.items() if k in short} != long:
        raise ValueError('official long prices disagree')
    doc = {k: text[k] for k in ('source', 'currency', 'unit', 'tier', 'context_length', 'max_input_tokens',
                                 'context_boundary', 'models')}
    doc.update(format=1, collected_at=datetime.now(timezone.utc).isoformat(), long_context_models=long_prices | long,
               image_models=images, image_price_note=note)
    if include_fast:
        doc['fast_models'], doc['fast_long_context_models'] = flagship_prices(lines, 'Fast')
    doc['version'] = content_version(doc)
    validate_document(doc)
    return doc


async def collect(*, transport=None, include_fast=False):
    async with httpx.AsyncClient(verify=pricing.system_ssl_context(), trust_env=False, follow_redirects=False,
                                 headers={'Cache-Control': 'no-cache'}, timeout=20, transport=transport) as client:
        md = await pricing._read(client, SOURCE + '.md', 'text/markdown', {'text/markdown'}, pricing.MAX_PRICE_BYTES)
        client.cookies.clear()
        html = await pricing._read(client, SOURCE, 'text/html', {'text/html'}, pricing.MAX_PRICE_BYTES)
    return document(md.decode('utf8'), html.decode('utf8'), include_fast=include_fast)


def load_key(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('signing key must be a regular non-symlink file with mode 0600')
        raw = f.read(48)
    encoded = raw.removesuffix(b'\n').removesuffix(b'\r')
    if len(encoded) != 44:
        raise ValueError('expected a base64 Ed25519 private seed')
    seed = base64.b64decode(encoded, validate=True)
    if base64.b64encode(seed) != encoded:
        raise ValueError('invalid signing key encoding')
    return Ed25519PrivateKey.from_private_bytes(seed)


def checked_public(key):
    pinned = PUBLIC_KEY_FILE.read_text(encoding='ascii').strip()
    if base64.b64decode(pinned, validate=True) != key.public_key().public_bytes_raw():
        raise ValueError('signing key does not match backend/price-catalog.pub')
    return pinned


def coverage(doc, old):
    issues = []
    for group, floor in (MIN_COUNTS | ({'fast_models': 20, 'fast_long_context_models': 9} if 'fast_models' in doc else {})).items():
        if len(doc[group]) < floor:
            issues.append(f'{group}: {len(doc[group])} < {floor}')
        if old is None:
            continue
        before, after = old.get(group, {}), doc[group]
        missing = before.keys() - after.keys()
        if missing:
            issues.append(f'{group} missing: {", ".join(sorted(missing))}')
        changed = 0
        for model in before.keys() & after.keys():
            if before[model] == after[model]:
                continue
            changed += 1
            for mod in (('image', 'text') if group == 'image_models' else (None,)):
                was, now = before[model], after[model]
                if mod:
                    was, now = was[mod], now[mod]
                for field, v in was.items():
                    w = now[field]
                    if v is not None and (w is None or (v != w and max(v, w) >= 10 * min(v, w))):
                        issues.append(f'{group}.{model}.{mod + "." if mod else ""}{field}: {v} -> {w}')
        if changed * 2 >= len(before) and changed:
            issues.append(f'{group}: {changed}/{len(before)} existing models repriced')
    return issues


def publish(output, key, doc, *, confirm_large_changes=False):
    validate_document(doc)
    public = checked_public(key)
    signature = base64.b64encode(key.sign(signing_bytes(doc))).decode('ascii')
    raw = (json.dumps(dict(document=doc, signature=signature), ensure_ascii=False, sort_keys=True,
                      indent=2, allow_nan=False) + '\n').encode('utf8')
    verify_envelope(raw, public)  # Validate the exact serialized candidate, including consumer size limit.
    # Serialize read/check/replace among maintainers without creating a lockfile. A delayed
    # collector must compare its timestamp against the latest winner, not a stale read.
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        return replace_checked(output, raw, public, doc, confirm_large_changes)
    finally:
        os.close(directory)


def replace_checked(output, raw, public, doc, confirm_large_changes):
    old = None
    try:
        fd = os.open(output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd, 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError('output must be a regular file')
            previous = f.read(2_000_001)
        try:
            old = verify_envelope(previous, public)
        except ValueError as exc:
            raise ValueError('existing output failed validation or signature verification; not replaced') from exc
        if old['version'] == doc['version']:
            return False
        if datetime.fromisoformat(doc['collected_at']) <= datetime.fromisoformat(old['collected_at']):
            raise ValueError('collected_at must advance for changed content')
    loss = coverage(doc, old)
    if loss and not confirm_large_changes:
        raise ValueError('; '.join(loss) + '; review before using --confirm-large-changes')
    tmp = tempfile.NamedTemporaryFile(dir=output.parent, prefix='.' + output.name + '.', delete=False)
    try:
        with tmp:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, output)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--signing-key-file', type=Path, required=True)
    parser.add_argument('--confirm-large-changes', action='store_true', help='allow reviewed removals, large price changes or reduced coverage')
    args = parser.parse_args(argv)
    try:
        if args.output.exists() and (args.output.samefile(args.signing_key_file) or args.output.samefile(PUBLIC_KEY_FILE)):
            raise ValueError('output must not replace a key file')
        key = load_key(args.signing_key_file)
        checked_public(key)  # Reject a wrong maintainer key before either network request.
        doc = asyncio.run(collect(include_fast=args.output.name == 'openai-tiers.json'))
        changed = publish(args.output, key, doc, confirm_large_changes=args.confirm_large_changes)
    except (ValueError, OSError, httpx.HTTPError) as exc:
        parser.exit(1, f'Price catalog not published: {exc}\n')
    print('updated' if changed else 'unchanged', doc['version'], *(f'{g}={len(doc[g])}' for g in MIN_COUNTS))


if __name__ == '__main__':
    main()
