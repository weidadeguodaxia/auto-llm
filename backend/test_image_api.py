"""Native Images API: isolated ASGI, provider transport and SQLite quota ledger."""
import json
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

import httpx

from backend import quota_pricing
from backend.test_access_api import AccessApiFixture, main
from backend.test_quota_image_pricing import COST, RATES, USAGE

PATH = '/v1/images/generations'
PNG = 'iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAK0lEQVR4nGNQ3nyBpohh1IJRC0YtGLVg1IJRC0YtGLVg1IJRC0YtGCoWAAAvt5hbsJtt/gAAAABJRU5ErkJggg=='
CODEX_BODY = {'model': 'gpt-image-2', 'prompt': 'synthetic private prompt', 'size': 'auto',
              'quality': 'auto', 'background': 'opaque'}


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

    async def images(self, body=CODEX_BODY, *, key=None, headers=None):
        return await self.client.post(PATH, json=body, headers={
            'authorization': 'Bearer ' + (self.key if key is None else key), **(headers or {})})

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
