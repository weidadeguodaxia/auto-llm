"""Native Images API: isolated ASGI, provider transport and SQLite quota ledger."""
import base64
import json
import os
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import httpx

from backend import image_api, quota_pricing
from backend.test_access_api import AccessApiFixture, main
from backend.test_quota_image_pricing import COST, RATES, USAGE

PATH = '/v1/images/generations'
EDIT_PATH = '/v1/images/edits'
PNG = 'iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAK0lEQVR4nGNQ3nyBpohh1IJRC0YtGLVg1IJRC0YtGLVg1IJRC0YtGCoWAAAvt5hbsJtt/gAAAABJRU5ErkJggg=='
PNG_BYTES = base64.b64decode(PNG)
WEBP_BYTES = b'RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00syntheticimg'
CODEX_BODY = {'model': 'gpt-image-2', 'prompt': 'synthetic private prompt', 'size': 'auto',
              'quality': 'auto', 'background': 'opaque'}
CODEX_EDIT_BODY = {
    **CODEX_BODY,
    'images': [{'image_url': 'data:image/png;base64,' + PNG}],
}


class NativeImagesTests(AccessApiFixture):
    def setUp(self):
        super().setUp()
        self.usage = main._usage_store()
        self.stack.callback(self.usage.close)
        self.key = self.token_for('alpha', 'beta')
        self.upstream_body = {'created': 1, 'data': [{'b64_json': PNG}], 'usage': USAGE}
        self.upstream_status = 200

        def generate(request):
            self.calls.append(request)
            return httpx.Response(self.upstream_status, json=self.upstream_body)
        self.proxy.transport = httpx.MockTransport(generate)

    def token_for(self, *providers):
        return self.access.create_key({'name': 'synthetic ' + '-'.join(providers), 'provider_ids': list(providers),
            'model_ids': [], 'auto_enabled': False, 'policy_id': None, 'enabled': True}, self.access.revision)[1]

    async def images(self, body=CODEX_BODY, *, key=None, headers=None, path=PATH):
        return await self.client.post(path, json=body, headers={
            'authorization': 'Bearer ' + (self.key if key is None else key), **(headers or {})})

    async def edit_multipart(self, data=None, files=None, *, key=None, headers=None):
        return await self.client.post(
            EDIT_PATH,
            data={'model': 'gpt-image-2', 'prompt': 'synthetic edit prompt'} if data is None else data,
            files=[('image', ('input.png', PNG_BYTES, 'image/png'))] if files is None else files,
            headers={'authorization': 'Bearer ' + (self.key if key is None else key), **(headers or {})},
        )

    def rows(self, columns, table='requests'):
        with closing(self.usage.connect()) as db:
            return [tuple(r) for r in db.execute(f'SELECT {columns} FROM {table} ORDER BY rowid')]

    def enable(self, image_model='gpt-image-2'):
        self.usage.save_prices({'version': 'fixture', 'image_models': {image_model: RATES}, 'models': {}})
        self.usage.writer.run(lambda db: db.execute('INSERT INTO quota_settings VALUES(1,1)').rowcount)

    async def test_codex_body_credentials_and_image_usage(self):
        self.enable()
        r = await self.images(headers={'x-openai-actor-authorization': 'local-image-extension',
                                       'x-codex-turn-metadata': 'private', 'cookie': 'private=secret'})
        self.assertEqual((r.status_code, r.json()), (200, self.upstream_body))
        self.assertIn('x-codex-primary-used-percent', r.headers)
        self.assertEqual(len(self.calls), 1)
        sent = self.calls[0]
        self.assertEqual(str(sent.url), 'https://beta.example.test' + PATH)
        self.assertEqual(sent.headers['authorization'], 'Bearer synthetic-provider-beta-secret')
        self.assertEqual(sent.headers['x-openai-actor-authorization'], 'local-image-extension')
        self.assertNotIn('x-codex-turn-metadata', sent.headers)
        self.assertNotIn('cookie', sent.headers)
        self.assertEqual(json.loads(sent.content), CODEX_BODY)
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [('settled', str(COST))])
        row, = self.rows('endpoint,status,outcome,input_tokens,output_tokens,cost_usd')
        self.assertEqual(row[:5], (PATH, 200, 'completed', 100, 40))
        self.assertEqual(Decimal(str(row[5])), COST)
        self.assertNotIn(PNG, str(self.rows('*')))
        self.assertNotIn(CODEX_BODY['prompt'], str(self.rows('*')))
        self.classify.assert_not_awaited()

    async def test_alias_unlisted_model_first_authorized_provider(self):
        r = await self.images({**CODEX_BODY, 'model': 'auto-sol'}, headers={'x-openai-actor-authorization': 'secret'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.calls[0].url.host, 'alpha.example.test')
        self.assertEqual(json.loads(self.calls[0].content)['model'], 'up-a-sol')
        self.assertNotIn('x-openai-actor-authorization', self.calls[0].headers)

    async def test_rejections_never_go_outbound(self):
        self.assertEqual((await self.images(key='invalid')).status_code, 401)
        self.assertEqual((await self.images(key=self.token_for('alpha'))).status_code, 403)
        for changes, status in (({'stream': True}, 501), ({'partial_images': 1}, 501),
                                ({'model': '自动优选'}, 422), ({'base_url': 'https://example.test'}, 422)):
            self.assertEqual((await self.images({**CODEX_BODY, **changes})).status_code, status)
        self.enable(image_model='other-image')
        quota_pricing.set_rate(self.usage, 'gpt-image-2', {'input': '1', 'output': '2'})
        r = await self.images()
        self.assertEqual((r.status_code, r.json()['error']['code']), (422, 'quota_price_unavailable'))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows('state', 'quota_requests'), [])

    async def test_incomplete_usage_is_not_a_free_generation(self):
        self.enable()
        del self.upstream_body['usage']
        r = await self.images()
        self.assertEqual((r.status_code, r.json()['data']), (200, self.upstream_body['data']))
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [('pending', None)])
        self.assertEqual(self.rows('outcome,cost_usd'), [('completed', None)])

    async def test_error_sanitized_invalid_and_oversize_responses_not_replayed(self):
        self.enable()
        self.upstream_status, self.upstream_body = 429, {'error': {'message': 'synthetic-sensitive-upstream'}}
        r = await self.images()
        self.assertEqual(r.status_code, 429)
        self.assertNotIn('synthetic-sensitive-upstream', r.text)
        self.upstream_status, self.upstream_body = 200, {'data': []}
        self.assertEqual((await self.images()).status_code, 502)
        self.upstream_body = {'data': [{'b64_json': PNG}]}
        self.proxy.settings = replace(self.proxy.settings, stream_max_event_bytes=32)
        self.assertEqual((await self.images()).status_code, 502)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [('settled', '0')]*3)

    async def test_codex_json_edit_credentials_and_image_usage(self):
        self.enable()
        body = {**CODEX_EDIT_BODY, 'mask': {'file_id': 'file_mask_01'}, 'input_fidelity': 'high'}
        r = await self.images(body, path=EDIT_PATH, headers={
            'x-openai-actor-authorization': 'local-image-extension',
            'x-codex-turn-metadata': 'private', 'cookie': 'private=secret'})
        self.assertEqual((r.status_code, r.json()), (200, self.upstream_body))
        self.assertIn('x-codex-primary-used-percent', r.headers)
        self.assertEqual(len(self.calls), 1)
        sent = self.calls[0]
        self.assertEqual(str(sent.url), 'https://beta.example.test' + EDIT_PATH)
        self.assertEqual(sent.headers['authorization'], 'Bearer synthetic-provider-beta-secret')
        self.assertEqual(sent.headers['x-openai-actor-authorization'], 'local-image-extension')
        self.assertNotIn('x-codex-turn-metadata', sent.headers)
        self.assertNotIn('cookie', sent.headers)
        self.assertEqual(json.loads(sent.content), body)
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [('settled', str(COST))])
        row, = self.rows('endpoint,status,outcome,input_tokens,output_tokens,cost_usd')
        self.assertEqual(row[:5], (EDIT_PATH, 200, 'completed', 100, 40))
        self.assertEqual(Decimal(str(row[5])), COST)
        self.assertNotIn(PNG, str(self.rows('*')))
        self.assertNotIn(CODEX_EDIT_BODY['prompt'], str(self.rows('*')))
        self.classify.assert_not_awaited()

    async def test_edit_json_alias_rewrites_request_and_response_model(self):
        self.upstream_body = {**self.upstream_body, 'model': 'up-a-sol'}
        r = await self.images({**CODEX_EDIT_BODY, 'model': 'auto-sol'}, path=EDIT_PATH,
                              headers={'x-openai-actor-authorization': 'secret'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['model'], 'auto-sol')
        self.assertEqual(self.calls[0].url.host, 'alpha.example.test')
        self.assertEqual(json.loads(self.calls[0].content)['model'], 'up-a-sol')
        self.assertNotIn('x-openai-actor-authorization', self.calls[0].headers)

    async def test_edit_multipart_multiple_images_mask_alias_and_quota(self):
        self.enable(image_model='up-a-sol')
        r = await self.edit_multipart(
            data={'model': 'auto-sol', 'prompt': 'synthetic multipart edit', 'size': '1024x1024',
                  'quality': 'medium', 'background': 'transparent', 'n': '2', 'input_fidelity': 'high',
                  'output_format': 'webp', 'output_compression': '80'},
            files=[
                ('image[]', ('../../dir/first.png', PNG_BYTES, 'image/png')),
                ('image[]', ('second.webp', WEBP_BYTES, 'image/webp')),
                ('mask', ('../dir/mask.png', PNG_BYTES, 'image/png')),
            ],
            headers={'x-openai-actor-authorization': 'local-image-extension', 'cookie': 'private=secret'},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), self.upstream_body)
        self.assertIn('x-codex-primary-used-percent', r.headers)
        self.assertEqual(len(self.calls), 1)
        sent = self.calls[0]
        self.assertEqual(str(sent.url), 'https://alpha.example.test' + EDIT_PATH)
        self.assertEqual(sent.headers['authorization'], 'Bearer synthetic-provider-alpha-secret')
        self.assertEqual(sent.headers['x-openai-actor-authorization'], 'local-image-extension')
        self.assertNotIn('cookie', sent.headers)
        self.assertTrue(sent.headers['content-type'].startswith('multipart/form-data; boundary='))
        fields, form_data, forwarded_files = image_api._parse_multipart_edit(
            sent.headers['content-type'], sent.content)
        self.assertEqual(fields.model, 'up-a-sol')
        self.assertEqual(form_data['model'], 'up-a-sol')
        self.assertEqual(form_data['prompt'], 'synthetic multipart edit')
        self.assertEqual(form_data['n'], '2')
        self.assertEqual(form_data['output_compression'], '80')
        self.assertEqual([(name, fn, ct, len(blob)) for name, (fn, blob, ct) in forwarded_files], [
            ('image[]', 'first.png', 'image/png', len(PNG_BYTES)),
            ('image[]', 'second.webp', 'image/webp', len(WEBP_BYTES)),
            ('mask', 'mask.png', 'image/png', len(PNG_BYTES)),
        ])
        self.assertEqual(image_api._safe_filename('../../evil"name;\r\n.png', 'image.png'), 'evilname.png')
        self.assertEqual(forwarded_files[0][1][1], PNG_BYTES)
        self.assertEqual(forwarded_files[1][1][1], WEBP_BYTES)
        self.assertEqual(forwarded_files[2][1][1], PNG_BYTES)
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [('settled', str(COST))])
        row, = self.rows('endpoint,status,outcome,input_tokens,output_tokens,cost_usd')
        self.assertEqual(row[:5], (EDIT_PATH, 200, 'completed', 100, 40))
        self.assertNotIn('synthetic multipart edit', str(self.rows('*')))
        self.classify.assert_not_awaited()

    async def test_edit_multipart_single_image_field_preserved(self):
        r = await self.edit_multipart()
        self.assertEqual(r.status_code, 200, r.text)
        sent = self.calls[0]
        _, _, forwarded_files = image_api._parse_multipart_edit(sent.headers['content-type'], sent.content)
        self.assertEqual(forwarded_files, [('image', ('input.png', PNG_BYTES, 'image/png'))])

    async def test_edit_rejections_never_go_outbound(self):
        self.assertEqual((await self.images(CODEX_EDIT_BODY, key='invalid', path=EDIT_PATH)).status_code, 401)
        self.assertEqual((await self.edit_multipart(key='invalid')).status_code, 401)
        self.assertEqual((await self.images(CODEX_EDIT_BODY, key=self.token_for('alpha'), path=EDIT_PATH)).status_code, 403)
        self.assertEqual((await self.edit_multipart(key=self.token_for('alpha'))).status_code, 403)
        wrong_ct = await self.client.post(EDIT_PATH, content=b'hello',
                                          headers={'authorization': 'Bearer ' + self.key, 'content-type': 'text/plain'})
        self.assertEqual(wrong_ct.status_code, 415)
        for body, status in (
            ({**CODEX_EDIT_BODY, 'stream': True}, 501),
            ({**CODEX_EDIT_BODY, 'partial_images': 1}, 501),
            ({**CODEX_EDIT_BODY, 'model': '自动优选'}, 422),
            ({**CODEX_EDIT_BODY, 'base_url': 'https://example.test'}, 422),
            ({**CODEX_BODY, 'images': []}, 422),
            ({**CODEX_BODY, 'images': [{}]}, 422),
            ({**CODEX_BODY, 'images': [{'image_url': 'data:image/png;base64,' + PNG, 'file_id': 'file_1'}]}, 422),
            ({**CODEX_BODY, 'images': [{'file_id': 'file_1'}] * 17}, 422),
        ):
            self.assertEqual((await self.images(body, path=EDIT_PATH)).status_code, status, body)
        for data, files, status in (
            ({'model': 'gpt-image-2', 'prompt': 'p', 'stream': 'true'}, None, 501),
            ({'model': 'gpt-image-2', 'prompt': 'p', 'partial_images': '2'}, None, 501),
            ({'model': '自动优选', 'prompt': 'p'}, None, 422),
            ({'model': 'gpt-image-2', 'prompt': 'p', 'extra': '1'}, None, 422),
            ({'model': 'gpt-image-2', 'prompt': 'p', 'n': 'abc'}, None, 422),
            ({'model': 'gpt-image-2', 'prompt': 'p'}, [('image', ('empty.png', b'', 'image/png'))], 422),
            ({'model': 'gpt-image-2', 'prompt': 'p'},
             [('image[]', ('a.png', PNG_BYTES, 'image/png'))] * 17, 422),
            ({'model': 'gpt-image-2', 'prompt': 'p'}, [
                ('image', ('a.png', PNG_BYTES, 'image/png')),
                ('mask', ('m1.png', PNG_BYTES, 'image/png')),
                ('mask', ('m2.png', PNG_BYTES, 'image/png')),
            ], 422),
        ):
            self.assertEqual((await self.edit_multipart(data=data, files=files)).status_code, status, data)
        bad_mp = await self.client.post(
            EDIT_PATH, content=b'not-a-multipart-body',
            headers={'authorization': 'Bearer ' + self.key, 'content-type': 'multipart/form-data; boundary=abc'})
        self.assertEqual(bad_mp.status_code, 422)
        with patch.dict(os.environ, {'AUTO_LLM_IMAGE_MAX_REQUEST_BYTES': '32'}):
            self.assertEqual((await self.images(CODEX_EDIT_BODY, path=EDIT_PATH)).status_code, 413)
            self.assertEqual((await self.edit_multipart()).status_code, 413)
        self.enable(image_model='other-image')
        quota_pricing.set_rate(self.usage, 'gpt-image-2', {'input': '1', 'output': '2'})
        r = await self.images(CODEX_EDIT_BODY, path=EDIT_PATH)
        self.assertEqual((r.status_code, r.json()['error']['code']), (422, 'quota_price_unavailable'))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows('state', 'quota_requests'), [])

    async def test_edit_incomplete_usage_and_error_sanitization(self):
        self.enable()
        del self.upstream_body['usage']
        r = await self.images(CODEX_EDIT_BODY, path=EDIT_PATH)
        self.assertEqual((r.status_code, r.json()['data']), (200, self.upstream_body['data']))
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [('pending', None)])
        self.upstream_status, self.upstream_body = 429, {'error': {'message': 'synthetic-sensitive-edit'}}
        r2 = await self.edit_multipart()
        self.assertEqual(r2.status_code, 429)
        self.assertNotIn('synthetic-sensitive-edit', r2.text)
        self.upstream_status, self.upstream_body = 200, {'data': [{'b64_json': PNG}]}
        self.proxy.settings = replace(self.proxy.settings, stream_max_event_bytes=32)
        self.assertEqual((await self.images(CODEX_EDIT_BODY, path=EDIT_PATH)).status_code, 502)
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [
            ('pending', None), ('settled', '0'), ('settled', '0')])

    async def test_gpt_image_2_6_alias_uses_official_2_6_image_rate(self):
        self.enable(image_model='gpt-image-2.6-sunburst')
        gen_body = {**CODEX_BODY, 'model': 'gpt-image-2.6'}
        r1 = await self.images(gen_body)
        self.assertEqual((r1.status_code, r1.json()), (200, self.upstream_body))
        self.assertEqual(json.loads(self.calls[0].content)['model'], 'gpt-image-2.6')
        edit_body = {**CODEX_EDIT_BODY, 'model': 'gpt-image-2.6'}
        r2 = await self.images(edit_body, path=EDIT_PATH)
        self.assertEqual((r2.status_code, r2.json()), (200, self.upstream_body))
        self.assertEqual(json.loads(self.calls[1].content)['model'], 'gpt-image-2.6')
        self.assertEqual(self.rows('state,amount_usd', 'quota_requests'), [
            ('settled', str(COST)), ('settled', str(COST))])
        rows = self.rows('endpoint,upstream_model,status,cost_usd')
        self.assertEqual([(ep, m, st, Decimal(str(c))) for ep, m, st, c in rows], [
            (PATH, 'gpt-image-2.6', 200, COST),
            (EDIT_PATH, 'gpt-image-2.6', 200, COST),
        ])
