"""Exercise the exact reader/publisher contract using ephemeral signing keys."""
import base64
import json
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from backend import price_catalog_format as fmt


class PriceFormatTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.pub = base64.b64encode(self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
        self.doc = dict(fmt.FIXED, collected_at='2026-11-18T00:00:00Z', models={
            'text-1': dict.fromkeys(fmt.TEXT, 1)}, long_context_models={}, image_models={
                'image-1': {'text': dict(input=1, cached_input=None, output=None),
                            'image': dict(input=2, cached_input=1, output=3)}}, image_price_note='条件以官方说明为准')

    def envelope(self):
        doc = self.doc
        doc['version'] = fmt.content_version(doc)
        sig = base64.b64encode(self.key.sign(fmt.signing_bytes(doc))).decode()
        return json.dumps(dict(document=doc, signature=sig)).encode()

    def test_integrity_duplicate_and_wrong_domain(self):
        raw = self.envelope()
        self.assertEqual(fmt.verify_envelope(raw, self.pub), self.doc)
        wrong_domain = json.loads(raw)
        wrong_domain['signature'] = base64.b64encode(self.key.sign(fmt._canonical(self.doc))).decode()
        for corrupt in (json.dumps(wrong_domain).encode(), raw.replace(b'11-18', b'11-19'),
                        raw.replace(b'"input": 1', b'"input": 2, "input": 1', 1),
                        raw.replace(b'"output": 3', b'"output": NaN')):
            with self.assertRaises(ValueError): fmt.verify_envelope(corrupt, self.pub)

    def test_invalid_even_when_signed(self):
        for key, val in [('unit', 'per_token'), ('format', True), ('collected_at', '2026-11-18'),
                         ('long_context_models', {'unknown': dict.fromkeys(fmt.TEXT, 1)}), ('image_models', {})]:
            with self.subTest(key=key):
                prev = self.doc[key]
                self.doc[key] = val
                with self.assertRaises(ValueError): fmt.verify_envelope(self.envelope(), self.pub)
                self.doc[key] = prev
        for val in (-2, True, None):
            self.doc['models']['text-1']['output'] = val
            with self.assertRaises(ValueError): fmt.verify_envelope(self.envelope(), self.pub)
