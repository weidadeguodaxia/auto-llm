"""Real Codex + managed AutoLLM + mock upstream; no real keys, generation or model charges.
Run: PYTHONPATH=. .venv/bin/python examples/codex-auto-selection/check_image_delivery.py
"""
import asyncio
import base64
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile
from urllib.parse import unquote

import httpx
import uvicorn

from backend import codex_image_delivery as delivery
from backend.test_quota_runtime import QuotaRuntimeTests, main
from backend.test_streaming_api import response_event, sse

PNG = 'iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAEElEQVR4nGNgGAWjYBTAAAADEAABPywr7AAAAABJRU5ErkJggg=='


async def run():
    path = os.environ['PATH']
    codex = shutil.which('codex')
    if not codex:
        raise SystemExit('codex executable required')
    QuotaRuntimeTests.setUpClass()
    f = QuotaRuntimeTests(); f.setUp()
    try:
        with tempfile.TemporaryDirectory() as temp:
            home, work = Path(temp) / 'codex', Path(temp) / 'work'
            home.mkdir(); work.mkdir()
            delivery.install(home, 'auto_llm')
            calls = []

            def upstream(request):
                payload = json.loads(request.content)
                assert payload['model'] == 'up-a-sol' and payload.get('stream')
                number = len(calls) + 1
                output = []
                if number == 1:
                    text = 'Mock generation completed.'
                    output.append({'type': 'image_generation_call', 'id': 'ig_fixture', 'status': 'completed',
                                   'revised_prompt': 'synthetic', 'result': PNG})
                elif number == 2:
                    # Echo the hook-provided Markdown from the actual Codex continuation; do not invent a path.
                    texts = [p['text'] for i in payload['input'] if i.get('role') == 'user'
                             for p in i.get('content', []) if p.get('type') == 'input_text']
                    links = re.findall(r'!\[生成的图片\]\([^\n)]+\)', '\n'.join(texts))
                    assert len(links) == 1, 'expected the real hook feedback in the continuation'
                    text = links[0]
                else:
                    raise AssertionError('unexpected repeated model request')
                calls.append(text)
                message = {'type':'message','id':f'msg_{number}','role':'assistant','status':'completed',
                           'content':[{'type':'output_text','text':text,'annotations':[]}]}
                rid = f'resp_fixture_{number}'
                wire = response_event('response.created', response_id=rid)
                for status in ['added', 'done']:
                    wire += sse('response.output_item.' + status, sequence_number=1 if status == 'added' else 2,
                                output_index=len(output), item=message if status == 'done' else {**message, 'content': [], 'status': 'in_progress'})
                wire += response_event(response_id=rid, output=[*output, message], usage={'input_tokens':1,'output_tokens':1,'total_tokens':2})
                return httpx.Response(200, content=wire, headers={'content-type':'text/event-stream'})

            f.proxy.transport = httpx.MockTransport(upstream)
            sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen(16)
            server = uvicorn.Server(uvicorn.Config(main.app, log_level='error', lifespan='off', access_log=False))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    await asyncio.sleep(.02)
                (home/'config.toml').write_text('model_provider="auto_llm"\nmodel="auto-sol"\n[model_providers.auto_llm]\nname="fixture"\nwire_api="responses"\nbase_url="http://127.0.0.1:' + str(sock.getsockname()[1]) + '/v1"\nexperimental_bearer_token=' + json.dumps(f.token) + '\n')
                env = {'HOME':temp, 'CODEX_HOME':str(home), 'PATH':path, 'NO_PROXY':'127.0.0.1',
                       'HTTPS_PROXY':'http://127.0.0.1:1','HTTP_PROXY':'http://127.0.0.1:1','ALL_PROXY':'http://127.0.0.1:1'}
                final = work/'final.txt'
                # Only the throwaway CODEX_HOME contains hooks. Never change the user's trust database.
                p = await asyncio.create_subprocess_exec(codex, 'exec', '--dangerously-bypass-hook-trust',
                    '--skip-git-repo-check', '-s', 'read-only', '-C', str(work), '-o', str(final),
                    'Return the local synthetic image.', cwd=work, env=env,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    _, err = await asyncio.wait_for(p.communicate(), 60)
                finally:
                    if p.returncode is None:
                        p.kill(); await p.wait()
                if p.returncode or len(calls) != 2:
                    raise AssertionError(f'CLI exit={p.returncode}, upstream calls={len(calls)}; '+err.decode()[-1200:].replace(f.token,'[redacted]'))
                link = final.read_text().strip()
                assert link == calls[-1]
                local = Path(unquote(link.split('](',1)[1][:-1]))
                assert local.is_relative_to(home/'visualizations') and local.read_bytes() == base64.b64decode(PNG)
                assert not (local.stat().st_mode & 0o077)
                print('PASS: 1 mock image + 1 text continuation; final Markdown points to the exact private PNG on the Codex host.')
            finally:
                server.should_exit = True; await task; sock.close()
    finally:
        await f.client.aclose(); f.stack.close()


if __name__ == '__main__':
    asyncio.run(run())
