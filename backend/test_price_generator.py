"""Offline maintainer tests: fabricated official pages, temporary keys, no production state."""
import base64
from contextlib import redirect_stderr, redirect_stdout
import copy
import hashlib
import html
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts import update_price_catalog as gen


def md_table(header, rows):
    return '\n'.join('| ' + ' | '.join(row) + ' |' for row in [header, ['---'] * len(header), *rows])


def markdown():
    fields = ('input', 'output', 'cached input', '30m write', '12h write')
    wide = md_table(['Model'] + [f'{c} context {k}' for c in ('Short', 'Long') for k in fields],
                    [[f'f-{i}', '$2', '$9', '$0.1', '$4', '$5', '$3', '$11', '-', '$6', '$7.25']
                     for i in range(14)])
    narrow = md_table(['Model', 'Input', 'Output', 'Cached input'], [[f'n-{i}', '$2', '$7', '-'] for i in range(15)])
    image = md_table(['Model', 'Modality', 'Input', 'Output', 'Cached input'],
                     [[f'art-{i}', 'Text', '$5', '-' if i % 2 else '$10', '$1.25'] for i in range(8)] +
                     [[f'art-{i}', 'Image', '$8', '$30', '-' if i % 2 else '$2'] for i in reversed(range(8))])
    return '\n\n'.join(['Flagship models', 'Speed', 'Prices per 1M tokens.', 'Standard', '### Standard pricing data',
                        wide, narrow, 'Batch', 'unrelated flagship prices', 'Multimodal models',
                        'Prices per 1M tokens unless noted.', 'Images', 'Speed', 'Standard',
                        '### Grouped Pricing Table data', image, gen.CACHE_NOTE, 'Batch',
                        '### Grouped Pricing Table data', image.replace('$30', '$15'), 'Audio'])


def astro(component, **props):
    def encode(v):
        if isinstance(v, list):
            return [1, [encode(item) for item in v]]
        if isinstance(v, dict):
            return [0, {k: encode(item) for k, item in v.items()}]
        return [0, v]
    props = html.escape(json.dumps({k: encode(v) for k, v in props.items()}))
    return f'<astro-island component-export="{component}" props="{props}"></astro-island>'


def html_page():
    def pane(section, body):
        return (f'<div data-content-switcher-id="{section}"><div data-content-switcher-pane data-value="standard">'
                f'{body}</div></div>')
    selectors = ''.join('<astro-island component-url="/_astro/PricingContextSelector.react.mock.js" '
                        f'''props='{{"queryParam":[0,"{param}"]}}'>'''
                        '<button role="radio" aria-label="Short: ≤272K input tokens" aria-checked="true"></button>'
                        '<button role="radio" aria-label="Long: &gt;272K input tokens" aria-checked="false"></button>'
                        '</astro-island>' for param in ('context-length', 'specialized-context-length'))
    flagship = astro('TextTokenPricingTables', tier='standard', rows=(
        [[f'f-{i}', 2, 0.1, 4, 9] for i in range(14)] + [[f'n-{i}', 2, '-', 7] for i in range(15)]))
    special = astro('GroupedPricingTable', headings=['Category', 'Model', 'Input', 'Output', 'Cached input',
                                                     '30m write', '12h write'], groups=[{
        'model': 'Special', 'rows': [[f's-{i}', 1, 8, '-', 3, 13] for i in range(11)],
        'contextQueryParam': 'specialized-context-length',
        'longContextPrices': {f's-{i}': [2, 12, 4, 5, 16] for i in range(4)}}])
    return '<html>' + selectors + pane('latest-pricing', flagship) + pane('specialized-pricing', special) + '</html>'


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_anonymous_fixed_sources_complete_tables(self):
        calls = []
        def serve(req):
            calls.append(str(req.url))
            self.assertTrue({'authorization', 'proxy-authorization', 'cookie'}.isdisjoint(req.headers))
            self.assertEqual(req.method, 'GET')
            self.assertEqual(req.headers['cache-control'], 'no-cache')
            if req.url.path.endswith('.md'):
                return httpx.Response(200, text=markdown(), headers={'content-type': 'text/markdown; charset=utf-8',
                                                                     'set-cookie': 'tracking=fixture; Path=/'})
            return httpx.Response(200, text=html_page(), headers={'content-type': 'text/html'})
        doc = await gen.collect(transport=httpx.MockTransport(serve))
        self.assertEqual(calls, [gen.SOURCE + '.md', gen.SOURCE])
        self.assertEqual([len(doc[k]) for k in ('models', 'long_context_models', 'image_models')], [40, 18, 8])
        self.assertEqual(doc['long_context_models']['f-0']['cache_write_12h'], 7.25)
        self.assertEqual(doc['models']['s-10']['cache_write_12h'], 13)
        self.assertEqual(doc['long_context_models']['s-3']['output'], 12)
        self.assertEqual(doc['image_models']['art-1'], dict(text=dict(input=5, output=None, cached_input=1.25),
                                                            image=dict(input=8, output=30, cached_input=None)))
        self.assertEqual(doc['image_models']['art-2']['text']['output'], 10)
        for term in ('GPT Image 2', 'GPT-Image-2.5', 'Responses API'):
            self.assertIn(term, doc['image_price_note'])

    async def test_wrong_mime_size_and_redirect_rejected(self):
        for response in (httpx.Response(302, headers={'location': 'https://other.invalid'}),
                         httpx.Response(200, text=markdown(), headers={'content-type': 'text/html'}),
                         httpx.Response(200, headers={'content-type': 'text/markdown', 'content-length': '99999999'})):
            with self.subTest(status=response.status_code), self.assertRaises((ValueError, httpx.HTTPStatusError)):
                await gen.collect(transport=httpx.MockTransport(lambda _: response))

    def test_schema_drift_partial_or_ambiguous_pages_rejected(self):
        md, page = markdown(), html_page()
        for before, after in [('Prices per 1M tokens unless noted.', 'Prices per image.'), ('Images', 'Audio'),
                              ('Prices per 1M tokens.', 'Prices per 1K tokens.'), ('Standard', 'Fast'),
                              ('Modality | Input | Output', 'Modality | Output | Input'), ('| Image |', '| Audio |'),
                              ('art-1 | Text', 'art-2 | Text'), ('art-1 | Text', 'art-8 | Text'),
                              ('$30', '30 USD'), ('$7.25', '$NaN'), ('| - | $1.25', '| N/A | $1.25'),
                              (gen.CACHE_NOTE, ''), (gen.CACHE_NOTE, gen.CACHE_NOTE + '\nextra restriction'),
                              ('n-12', 'n-77'), ('$0.1', '$0.9'), ('Long context input', 'Fast context input')]:
            with self.subTest(before=before, after=after), self.assertRaises(ValueError):
                gen.document(md.replace(before, after), page)
        for damaged in (page.replace('specialized-pricing', 'audio-pricing'), page.replace('≤272K', '<272K')):
            with self.assertRaises(ValueError):
                gen.document(md, damaged)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.key = Ed25519PrivateKey.generate()
        self.seed = self.dir / 'test.key'
        self.seed.write_bytes(base64.b64encode(self.key.private_bytes_raw()) + b'\n')
        self.seed.chmod(0o600)
        pub = self.dir / 'test.pub'
        pub.write_bytes(base64.b64encode(self.key.public_key().public_bytes_raw()) + b'\n')
        self.enterContext(patch.object(gen, 'PUBLIC_KEY_FILE', pub))
        self.output = self.dir / 'catalog.json'
        self.doc = gen.document(markdown(), html_page())
        self.doc['collected_at'] = '2026-01-01T12:00:00Z'

    def changed(self):
        doc = copy.deepcopy(self.doc)
        doc['collected_at'] = '2026-01-01T12:00:00.001+00:00'
        doc['models']['s-8']['output'] = 9
        doc['version'] = gen.content_version(doc)
        return doc

    def publish(self, doc, **kwargs):
        return gen.publish(self.output, self.key, doc, **kwargs)

    def test_cli_contract_and_exact_noop(self):
        args = ['--signing-key-file', str(self.seed), '--output', str(self.output)]
        with patch.object(gen, 'collect', return_value=self.doc), redirect_stdout(io.StringIO()):
            gen.main(args)
        raw = self.output.read_bytes()
        self.assertEqual(self.output.stat().st_nlink, 1)
        obj = json.loads(raw)
        self.assertEqual(set(obj), {'document', 'signature'})
        d = obj['document']
        def canonical(o):
            return json.dumps(o, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
        self.key.public_key().verify(base64.b64decode(obj['signature']), b'AutoLLM price catalog v1\0' + canonical(d))
        content = {k: d[k] for k in ('models', 'long_context_models', 'image_models', 'image_price_note')}
        self.assertEqual(d['version'], hashlib.sha256(canonical(content)).hexdigest())
        # A newer collection with identical content must not write or change mtime.
        with patch.object(os, 'replace', side_effect=AssertionError):
            self.assertFalse(self.publish(dict(self.doc, collected_at='2026-01-02T12:00:00Z')))
        self.assertEqual(self.output.read_bytes(), raw)
        self.assertTrue(self.publish(self.changed()))

    def test_wrong_key_existing_file_or_stale_timestamp_never_overridden(self):
        self.publish(self.doc)
        raw = self.output.read_bytes()
        other = Ed25519PrivateKey.generate()
        for data in (b'{', raw.replace(b'art-1', b'art-x'), json.dumps(dict(document=self.doc, signature=
                     base64.b64encode(other.sign(gen.signing_bytes(self.doc))).decode())).encode()):
            self.output.write_bytes(data)
            for candidate in (self.doc, self.changed()):
                with self.assertRaisesRegex(ValueError, 'existing output'):
                    self.publish(candidate, confirm_large_changes=True)
                self.assertEqual(self.output.read_bytes(), data)
        self.output.write_bytes(raw)
        for t in ('2026-01-01T12:00:00+00:00', '2026-01-01T11:59:59.999999Z'):
            with self.assertRaisesRegex(ValueError, 'collected_at'):
                self.publish(dict(self.changed(), collected_at=t), confirm_large_changes=True)
            self.assertEqual(self.output.read_bytes(), raw)
        self.seed.write_bytes(base64.b64encode(other.private_bytes_raw()))
        with patch.object(gen, 'collect') as collect, redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            gen.main(['--signing-key-file', str(self.seed), '--output', str(self.output)])
        collect.assert_not_called()
        self.assertIn('does not match', err.getvalue())
        self.assertNotIn(self.seed.read_text(), err.getvalue())
        self.assertEqual(self.output.read_bytes(), raw)

    def test_file_type_exact_permissions_base64_and_length(self):
        for mode in (0o400, 0o640, 0o700, 0o644, 0o660):
            self.seed.chmod(mode)
            with self.assertRaisesRegex(ValueError, '0600'):
                gen.load_key(self.seed)
        self.seed.chmod(0o600)
        link = self.dir / 'link'
        link.symlink_to(self.seed)
        with self.assertRaises(OSError):
            gen.load_key(link)
        fifo = self.dir / 'pipe'
        os.mkfifo(fifo, 0o600)
        with self.assertRaises(ValueError):
            gen.load_key(fifo)
        for bad in (b'x', b'!' * 44, base64.b64encode(b'x' * 33), self.seed.read_bytes() + b'junk'):
            self.seed.write_bytes(bad)
            with self.assertRaises(ValueError):
                gen.load_key(self.seed)

    def test_explicit_review_guard_and_initial_coverage_floors(self):
        for group, model in [('models', 'n-5'), ('long_context_models', 'f-0'), ('image_models', 'art-1')]:
            doc = self.changed()
            del doc[group][model]
            doc['version'] = gen.content_version(doc)
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, '--confirm-large-changes'):
                self.publish(doc)
        self.assertFalse(self.output.exists())
        self.publish(self.doc)
        raw = self.output.read_bytes()
        doc = self.changed()
        doc['image_models']['new-art'] = doc['image_models'].pop('art-1')  # Counts alone would miss it.
        doc['version'] = gen.content_version(doc)
        with self.assertRaisesRegex(ValueError, 'missing: art-1'):
            self.publish(doc)
        self.assertEqual(self.output.read_bytes(), raw)
        for new_rate in (0, 3000, None):
            large = self.changed()
            large['image_models']['art-0']['text']['cached_input'] = new_rate
            large['version'] = gen.content_version(large)
            with self.assertRaisesRegex(ValueError, 'cached_input'):
                self.publish(large)
        self.assertTrue(self.publish(doc, confirm_large_changes=True))

    def test_invalid_candidate_and_failed_replace_leave_old_bytes_and_no_temp(self):
        self.publish(self.doc)
        original = self.output.read_bytes()
        names = sorted(self.dir.iterdir())
        doc = self.changed()
        del doc['models']['s-4']['cache_write']
        doc['version'] = gen.content_version(doc)
        with self.assertRaises(ValueError):
            self.publish(doc, confirm_large_changes=True)
        with patch.object(os, 'replace', side_effect=OSError('injected')), self.assertRaises(OSError):
            self.publish(self.changed())
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(sorted(self.dir.iterdir()), names)


if __name__ == '__main__':
    unittest.main()
