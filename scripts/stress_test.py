#!/usr/bin/env python3
"""Isolated real-HTTP load tests. Only loopback connections, synthetic keys and temp DBs.

Run: .venv/bin/python scripts/stress_test.py [--quick]
Uses a copy of .deploy/current by default. Never changes/restarts the live service.
"""
from __future__ import annotations
import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve()


def local_only(event, args):
    if event == 'socket.connect' and isinstance(args[1], tuple):
        if args[1][0] not in ('127.0.0.1', '::1'):
            raise RuntimeError('stress_test_blocks_non_loopback_connections')


def percentiles(values):
    values = sorted(values)
    return {f'p{p}_ms': round(values[max(0, math.ceil(len(values)*p/100)-1)]*1000, 2) if values else None
            for p in (50, 95, 99)}


def process_stats(pid):
    try:
        text = Path(f'/proc/{pid}/status').read_text()
        rss = int(next(line.split()[1] for line in text.splitlines() if line.startswith('VmRSS:')))
        fields = Path(f'/proc/{pid}/stat').read_text().split()
        return {'rss_mib': rss/1024, 'cpu_seconds': (int(fields[13])+int(fields[14]))/os.sysconf('SC_CLK_TCK')}
    except (OSError, StopIteration):
        return {'rss_mib': 0, 'cpu_seconds': 0}


def available_mib():
    return int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                    if line.startswith('MemAvailable:')))/1024


def reserve_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def certificate(directory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Auto LLM isolated stress test')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
            .not_valid_after(now+timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
            .sign(key, hashes.SHA256()))
    (directory/'tls.key').write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (directory/'tls.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def mock_app():
    from fastapi import FastAPI, Request
    from starlette.responses import JSONResponse, StreamingResponse
    # FastAPI resolves postponed annotations in the module globals.
    globals()['Request'] = Request
    app = FastAPI()
    mode = {'business_delay': .05, 'classifier_delay': .02, 'jev_status': 200, 'stream_events': 20}
    counts = Counter()

    @app.get('/health')
    async def health(): return {'status': 'ok'}

    @app.post('/control')
    async def control(request: Request):
        values = await request.json()
        for key in mode:
            if key in values: mode[key] = values[key]
        return dict(mode)

    @app.get('/counts')
    async def count(): return dict(counts)

    @app.post('/v1/systemone')
    async def jev(request: Request):
        await request.json()
        counts['jev'] += 1
        delay, status = mode['classifier_delay'], mode['jev_status']
        await asyncio.sleep(delay)
        if status != 200: return JSONResponse({'error': 'synthetic'}, status_code=status)
        return {'answers': {'route': {'type': 'choice', 'choice': 'COMPLEX', 'confidence': .9}}}

    @app.post('/v1/chat/completions')
    async def luna(request: Request):
        await request.json()
        counts['luna'] += 1
        await asyncio.sleep(.05)
        return {'choices': [{'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': '{"tier":"COMPLEX"}'}}]}

    @app.post('/v1/responses')
    async def respond(request: Request):
        body = await request.json()
        counts['business'] += 1
        counts['request_bytes'] += int(request.headers.get('content-length', 0))
        delay = mode['business_delay']
        identifier = uuid.uuid4().hex
        tool = body.get('metadata', {}).get('synthetic_tool') is True
        output = [{'type': 'function_call', 'call_id': 'call-'+identifier, 'name': 'local_tool', 'arguments': '{}'}] if tool else []
        result = {'id': 'resp-'+identifier, 'object': 'response', 'status': 'completed', 'model': body['model'],
                  'output': output, 'usage': {'input_tokens': 1000, 'output_tokens': 320}}
        if not body.get('stream'):
            await asyncio.sleep(delay)
            return result
        events = int(mode['stream_events'])
        async def stream():
            for i in range(events):
                await asyncio.sleep(delay/events)
                yield 'data: '+json.dumps({'type': 'response.output_text.delta', 'delta': 'synthetic ', 'sequence_number': i})+'\n\n'
            yield 'data: '+json.dumps({'type': 'response.completed', 'sequence_number': events, 'response': result})+'\n\n'
        return StreamingResponse(stream(), media_type='text/event-stream')
    return app


def serve(args):
    import uvicorn
    directory = args.run_dir.resolve()
    sys.path.insert(0, str(directory/'app'))
    if args.serve == 'mock':
        uvicorn.run(mock_app(), host='127.0.0.1', port=args.port, log_level='warning', access_log=False,
                    ssl_keyfile=str(directory/'tls.key'), ssl_certfile=str(directory/'tls.pem'))
    else:
        uvicorn.run('backend.main:app', host='127.0.0.1', port=args.port, log_level='warning', access_log=False,
                    timeout_graceful_shutdown=20)


class Run:
    def __init__(self, args):
        self.args = args
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        self.directory = ROOT/'.demo/stress'/stamp
        self.directory.mkdir(parents=True, mode=0o700)
        self.source = args.code_dir.resolve()
        self.mock_port, self.app_port = reserve_port(), reserve_port()
        self.mock_url, self.url = f'https://127.0.0.1:{self.mock_port}', f'http://127.0.0.1:{self.app_port}'
        self.processes, self.logs, self.tokens = {}, [], []
        self.expected_rows = self.expected_success = 0
        self.report = {'created_at': datetime.now(timezone.utc).isoformat(), 'code_source': str(self.source),
                       'logical_cpus': os.cpu_count(), 'initial_available_mib': round(available_mib()),
                       'synthetic_usage_per_success': {'input_tokens': 1000, 'output_tokens': 320},
                       'load_generator': 'one HTTP connection pool per simulated client; keepalive expiry 1s',
                       'profile': 'long-stream' if args.long_stream else 'quick' if args.quick else 'full',
                       'scenarios': [], 'real_model_requests': 0}

    def setup(self):
        app = self.directory/'app'; app.mkdir()
        for name in ('backend', 'evals'):
            shutil.copytree(self.source/name, app/name, ignore=shutil.ignore_patterns('__pycache__', 'test_*.py'))
        (app/'.env').write_text('')
        self.report['backend_sha256'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((app/'backend').glob('*.py'))}
        self.env = {k: os.environ[k] for k in ('PATH', 'LANG', 'TZ') if k in os.environ}
        self.env.update(PYTHONDONTWRITEBYTECODE='1', SSL_CERT_FILE=str(self.directory/'tls.pem'),
            AUTO_LLM_MODE='managed', AUTO_LLM_COOKIE_SECURE='false', AUTO_LLM_MODEL_SYNC_ENABLED='false',
            AUTO_LLM_USAGE_RETENTION_DAYS='0', AUTO_LLM_SERVICE_ORIGINS=self.url,
            typeai_api_key='', typeai_base_url='', AUTO_LLM_LUNA_API_KEY='')
        data = self.directory/'data'; data.mkdir(mode=0o700)
        for setting, relative in [('CONFIG_DB','config.sqlite3'), ('ACCESS_FILE','access.json'),
                                 ('CLASSIFIER_CONNECTIONS_FILE','classifiers.json'), ('SECRETS_DB','api-keys.sqlite3'),
                                 ('SECRETS_KEY_FILE','.keys/api-keys.master'), ('USAGE_DB','usage.sqlite3'),
                                 ('CONTINUATIONS_DB','continuations.sqlite3'), ('MODEL_CATALOG_FILE','catalog.json')]:
            self.env['AUTO_LLM_'+setting] = str(data/relative)
        sys.path.insert(0, str(app))
        # No live .env or credentials are loaded by the copied runtime.
        for key in list(os.environ):
            if key.startswith(('AUTO_LLM_', 'typeai_')): del os.environ[key]
        os.environ.update(self.env)
        from backend.main import DemoConfig
        from backend.config_store import ConfigStore
        from backend.access_store import AccessStore
        from backend.classifier_store import ClassifierConnectionStore
        from backend.jev import JevSettings
        from backend.luna import LunaSettings
        from backend.security import make_password_hash
        self.password = 'isolated-stress-admin-'+uuid.uuid4().hex
        self.env['AUTO_LLM_ADMIN_PASSWORD_HASH'] = make_password_hash(self.password)
        config = DemoConfig.model_validate({'models': [{'id': 'sol', 'name': 'synthetic-sol', 'provider_type': 'openai',
                    'upstream': 'synthetic-sol', 'description': 'isolated mock'}], 'default_policy': 'synthetic',
            'policies': [{'id': 'synthetic', 'name': '模拟压力策略', 'allowed_models': ['sol'],
                         'tier_models': {tier: 'sol' for tier in ('SIMPLE','MEDIUM','COMPLEX','REASONING')},
                         'final_default': 'sol'}], 'fallback': {'classifier': 'luna'}})
        store = ConfigStore(data/'config.sqlite3'); store.save(config.model_dump(), expected_revision=0); store.close()
        access = AccessStore(data/'access.json')
        access.create_provider({'id': 'local', 'name': 'isolated mock', 'type': 'openai', 'base_url': self.mock_url+'/v1',
                                'api_key': 'synthetic-business-key', 'model_whitelist': ['synthetic-sol'], 'enabled': True}, access.revision)
        for index in range(4):
            _, token = access.create_key({'name': f'模拟客户端 {index}', 'provider_ids': ['local'], 'model_ids': [],
                'auto_enabled': True, 'policy_id': 'synthetic', 'enabled': True}, access.revision)
            self.tokens.append(token)
        classifier = ClassifierConnectionStore(data/'classifiers.json')
        for index, source in enumerate(('jev', 'luna')):
            classifier.save(source, {'base_url': self.mock_url+'/v1', 'api_key': 'synthetic-'+source+'-key',
                            'model': 'synthetic-'+source}, JevSettings(), LunaSettings(), expected_revision=index)
        certificate(self.directory)
        self.persist()

    def persist(self):
        (self.directory/'report.json').write_text(json.dumps(self.report, ensure_ascii=False, indent=2))

    def start(self, kind):
        log = open(self.directory/(kind+'.log'), 'ab'); self.logs.append(log)
        self.processes[kind] = subprocess.Popen([sys.executable, str(SCRIPT), '--serve', kind, '--run-dir', str(self.directory),
            '--port', str(self.mock_port if kind=='mock' else self.app_port)], cwd=self.directory/'app', env=self.env,
            stdout=log, stderr=subprocess.STDOUT)

    async def ready(self, client):
        for _ in range(150):
            try:
                response = await client.get('/health', timeout=1)
                if response.status_code == 200: return
            except Exception: pass
            if any(process.poll() is not None for process in self.processes.values()):
                raise RuntimeError('isolated_child_exited; see local test logs')
            await asyncio.sleep(.1)
        raise RuntimeError('isolated_startup_timeout')

    async def login(self):
        response = await self.admin.post('/api/auth/login', json={'password': self.password})
        assert response.status_code == 200, 'synthetic_admin_login_failed'

    async def runtime(self):
        response = await self.admin.get('/api/observability', timeout=10)
        response.raise_for_status()
        return response.json()['runtime']

    async def control(self, **settings):
        response = await self.mock.post('/control', json=settings)
        response.raise_for_status()

    def body(self, index, *, automatic=False, stream=False, payload_bytes=2048, tool=False):
        return {'model': '自动优选' if automatic else 'synthetic-sol', 'stream': stream,
                'input': [{'role': 'system', 'content': 's'*payload_bytes},
                          {'role': 'user', 'content': f'synthetic task {index} '+uuid.uuid4().hex}],
                'metadata': {'synthetic_tool': tool}}

    async def send(self, client, index, body, *, key_index=None, session=None):
        started = time.perf_counter(); first = None; status = 0; final = None; code = None
        headers = {'Authorization': 'Bearer '+self.tokens[(index if key_index is None else key_index)%len(self.tokens)],
                   'session_id': session or f'isolated-{index}'}
        try:
            async with client.stream('POST', '/v1/responses', json=body, headers=headers) as response:
                status = response.status_code
                if body['stream'] and status == 200:
                    async for line in response.aiter_lines():
                        if not line.startswith('data: '): continue
                        item = json.loads(line[6:])
                        if item.get('type') == 'response.output_text.delta' and first is None: first = time.perf_counter()-started
                        if item.get('type') == 'response.completed': final = item['response']
                        if item.get('type') == 'error': code = item.get('code', 'stream_error')
                else:
                    raw = await response.aread()
                    data = json.loads(raw)
                    if status == 200: final = data
                    else:
                        detail = data.get('error', data.get('detail', {}))
                        code = detail.get('code', f'http_{status}') if isinstance(detail, dict) else f'http_{status}'
        except Exception as error:
            code = type(error).__name__
        success = status == 200 and final is not None and final.get('status') == 'completed' and code is None
        return {'status': status, 'ok': success, 'code': code, 'seconds': time.perf_counter()-started, 'ttft': first,
                'response': final}

    async def stage(self, name, count, concurrency, *, bodies=None, key_shift=0, expected_error=None, **options):
        before = await self.runtime()
        counts_before = (await self.mock.get('/counts')).json()
        pids = {kind: p.pid for kind, p in self.processes.items()}; pids['driver'] = os.getpid()
        initial = {kind: process_stats(pid) for kind,pid in pids.items()}
        peaks = {kind: value['rss_mib'] for kind,value in initial.items()}
        maxima = {name: {'active':0, 'queued':0} for name in ('business','jev','luna')}
        pending = {'usage':0,'continuations':0}; observer_errors = 0; health_ms=[]; stop=asyncio.Event()
        async def sample():
            nonlocal observer_errors
            while not stop.is_set():
                for kind,pid in pids.items(): peaks[kind] = max(peaks[kind], process_stats(pid)['rss_mib'])
                if sum(peaks.values()) > 3072 or available_mib() < 4096 or shutil.disk_usage(self.directory).free < 3*1024**3:
                    raise RuntimeError('isolated_load_resource_guard')
                try:
                    start=time.perf_counter();state=await self.runtime();health_ms.append((time.perf_counter()-start)*1000)
                    for source in maxima:
                        for field in maxima[source]: maxima[source][field]=max(maxima[source][field],state[source][field])
                    for source in pending:pending[source]=max(pending[source],state[source]['pending'])
                except Exception:observer_errors+=1
                try:await asyncio.wait_for(stop.wait(),.5)
                except TimeoutError:pass
        results=[None]*count; next_index=0
        async def worker():
            import httpx
            nonlocal next_index
            # One small pool per simulated client avoids a single load-generator
            # pool becoming the bottleneck or reusing a previous stage's idle sockets.
            async with httpx.AsyncClient(base_url=self.url, trust_env=False, timeout=40,
                    verify=self.client_context, limits=httpx.Limits(max_connections=1,
                        max_keepalive_connections=1, keepalive_expiry=1)) as client:
                while next_index<count:
                    index=next_index;next_index+=1
                    body=bodies[index] if bodies is not None else self.body(index, **options)
                    results[index]=await self.send(client,index,body,key_index=index+key_shift)
        started=time.perf_counter()
        sampler=asyncio.create_task(sample());workers=asyncio.gather(*(worker() for _ in range(min(count,concurrency))))
        try:
            done,_=await asyncio.wait({sampler,workers},return_when=asyncio.FIRST_COMPLETED)
            if sampler in done:await sampler
            await workers
        finally:
            if not workers.done():workers.cancel();await asyncio.gather(workers,return_exceptions=True)
            stop.set();await sampler
        elapsed=time.perf_counter()-started
        self.expected_rows+=count;self.expected_success+=sum(result['ok'] for result in results)
        for _ in range(100):
            after=await self.runtime()
            if after['usage']['pending']==0:
                with closing(sqlite3.connect(self.directory/'data/usage.sqlite3')) as db:
                    actual=db.execute('SELECT count(*) FROM requests').fetchone()[0]
                if actual==self.expected_rows:break
            await asyncio.sleep(.1)
        counts_after=(await self.mock.get('/counts')).json()
        record={'name':name,'requests':count,'concurrency':concurrency,'seconds':round(elapsed,3),
                'rps':round(count/elapsed,2),'successful_rps':round(sum(r['ok'] for r in results)/elapsed,2),
                'success':sum(r['ok'] for r in results),
                'http_statuses':dict(Counter(str(r['status']) for r in results)),
                'errors':dict(Counter(r['code'] or 'missing_terminal' for r in results if not r['ok'])),
                **percentiles([r['seconds'] for r in results]),
                'success_latency':percentiles([r['seconds'] for r in results if r['ok']]),
                'ttft':percentiles([r['ttft'] for r in results if r['ttft'] is not None]),
                'rss_peak_mib':{k:round(v,1) for k,v in peaks.items()},
                'cpu_seconds':{k:round(process_stats(pid)['cpu_seconds']-initial[k]['cpu_seconds'],3) for k,pid in pids.items()},
                'sampled_queue_peaks':maxima,'sampled_pending_writes':pending,
                'admission_rejects':{k:after[k]['rejected']-before[k]['rejected'] for k in maxima},
                'writer_failures':{k:after[k]['failed']-before[k]['failed'] for k in pending},
                'writer_retries':{k:after[k]['retries']-before[k]['retries'] for k in pending},
                'observer_errors':observer_errors,'observer_max_ms':round(max(health_ms,default=0),2),
                'mock_calls':{k:counts_after.get(k,0)-counts_before.get(k,0) for k in ('jev','luna','business')},
                'db_rows_reconciled':actual==self.expected_rows}
        self.report['scenarios'].append(record);self.persist()
        print(json.dumps(record,ensure_ascii=False),flush=True)
        assert actual==self.expected_rows,'usage_rows_lost'
        assert not any(record['writer_failures'].values()),'storage_write_failure'
        assert not any(r['status']==0 for r in results),'client_transport_failure'
        if expected_error is None:assert all(r['ok'] for r in results),'unexpected_request_failure'
        else:assert all(r['ok'] or r['status']==expected_error for r in results),'unexpected_overload_error'
        return results

    async def restart(self):
        self.processes['app'].terminate()
        await asyncio.to_thread(self.processes['app'].wait,20)
        self.start('app');await self.ready(self.admin);await self.login()

    async def run(self):
        import httpx
        self.setup();self.start('mock');self.start('app')
        context=ssl.create_default_context(cafile=str(self.directory/'tls.pem'))
        self.client_context=context
        async with httpx.AsyncClient(base_url=self.url,trust_env=False,timeout=40,
                    limits=httpx.Limits(max_connections=1100,max_keepalive_connections=1100)) as self.client, \
                httpx.AsyncClient(base_url=self.url,trust_env=False,timeout=10) as self.admin, \
                httpx.AsyncClient(base_url=self.mock_url,trust_env=False,verify=context,timeout=10) as self.mock:
            await self.ready(self.mock);await self.ready(self.admin);await self.login()
            self.report['limits']=await self.runtime()
            if self.args.long_stream:
                await self.control(business_delay=30, stream_events=600)
                await self.stage('stream_30s_256',256,256,stream=True)
            else:
                quick=self.args.quick
                await self.stage('warmup',16,4)
                for c,n in ([(8,32)] if quick else [(32,640),(128,1280),(256,1536)]):
                    await self.stage(f'direct_{c}',n,c)
                for c,n in ([(8,32)] if quick else [(32,640),(128,1280)]):
                    await self.stage(f'auto_{c}',n,c,automatic=True)
                await self.control(business_delay=.2 if quick else 1)
                await self.stage('stream_256' if not quick else 'stream_8',32 if quick else 512,8 if quick else 256,
                                 stream=True,automatic=True,expected_error=503 if not quick else None)
                await self.control(business_delay=.05)
                await self.stage('large_context_256k',16 if quick else 256,4 if quick else 64,payload_bytes=256*1024,automatic=True)
                if not quick:
                    await self.control(business_delay=8)
                    await self.stage('business_overload_900',900,900,expected_error=503)
                    await self.control(business_delay=.01,classifier_delay=3)
                    await self.stage('classifier_overload_256',256,256,automatic=True,expected_error=503)
                await self.control(business_delay=.01,classifier_delay=.01,jev_status=402)
                await self.stage('jev_failure_luna_fallback',16 if quick else 128,8 if quick else 64,automatic=True)
                await self.control(jev_status=200,business_delay=.05,classifier_delay=.02)
                n=8 if quick else 128
                first_bodies=[self.body(i,automatic=True,stream=True,tool=True) for i in range(n)]
                first=await self.stage('tools_before_restart',n,8 if quick else 64,bodies=first_bodies)
                resumed=[]
                for body,result in zip(first_bodies,first):
                    item=result['response']['output'][0]
                    resumed.append({**body,'metadata':{},'input':body['input']+[item,{'type':'function_call_output','call_id':item['call_id'],'output':'synthetic result'}]})
                await self.restart()
                await self.stage('tools_after_process_restart',n,8 if quick else 64,bodies=resumed)
                assert self.report['scenarios'][-1]['mock_calls']['jev']==0,'continuation_reclassified'
                await self.stage('cross_key_rejected',min(n,16),min(n,16),bodies=resumed[:min(n,16)],key_shift=1,expected_error=409)
                assert self.report['scenarios'][-1]['success']==0,'cross_key_route_leak'
            self.report['final_runtime']=await self.runtime()
            usage=(await self.admin.get('/api/usage',params={'start':0,'end':time.time()+1})).json()
            assert usage['stats']['total']==self.expected_rows,'final_rows_mismatch'
            assert usage['stats']['input_tokens']==self.expected_success*1000,'input_tokens_mismatch'
            assert usage['stats']['output_tokens']==self.expected_success*320,'output_tokens_mismatch'
            self.report['http_consistency']={'requests':self.expected_rows,'successes':self.expected_success,
                'rows':usage['stats']['total'],'input_tokens':usage['stats']['input_tokens'],'output_tokens':usage['stats']['output_tokens']}
        self.processes['app'].terminate();await asyncio.to_thread(self.processes['app'].wait,20)
        self.processes['mock'].terminate();await asyncio.to_thread(self.processes['mock'].wait,20)
        if not self.args.long_stream:
            self.report['sqlite_stress']=await asyncio.to_thread(self.sqlite_stress)
        self.report['finished_at']=datetime.now(timezone.utc).isoformat();self.report['completed']=True;self.persist()
        self.markdown()
        print('REPORT '+str(self.directory/'report.md'),flush=True)

    def sqlite_stress(self):
        from backend.usage import UsageStore,COLUMNS
        from backend import usage_rollup
        path=self.directory/'sqlite-stress.sqlite3';store=UsageStore(path);store.close()
        history=1000 if self.args.quick else 200000
        base=time.time()-30*86400
        insert='INSERT INTO requests ('+','.join(COLUMNS)+') VALUES ('+','.join('?' for _ in COLUMNS)+')'
        def row(i,live=False):
            return {'id':('live-' if live else 'history-')+str(i),'created_at':time.time() if live else base+i*12,
                    'key_id':f'key-{i%10}','key_name':f'synthetic {i%10}','requested_model':['luna','terra','sol','astra'][i%4],
                    'status':200,'outcome':'completed','endpoint':'/v1/responses','request_type':'stream',
                    'input_tokens':1000,'output_tokens':320,'duration_ms':1000,'ttft_ms':50}
        with sqlite3.connect(path) as db:
            for offset in range(0,history,2000):
                rows=(row(i) for i in range(offset,min(offset+2000,history)))
                db.executemany(insert,([item.get(c) for c in COLUMNS] for item in rows))
            usage_rollup.rebuild(db)
        store=UsageStore(path);writes=500 if self.args.quick else 10000
        latencies=[];queries=[];searches=[];lock=__import__('threading').Lock();stop=__import__('threading').Event()
        def write(i):
            start=time.perf_counter();store.record(row(i,True))
            with lock:latencies.append(time.perf_counter()-start)
        def read():
            while not stop.is_set():
                start=time.perf_counter();store.query(start=0,end=time.time()+1)
                with lock:queries.append(time.perf_counter()-start)
                stop.wait(.1)
        started=time.perf_counter()
        try:
            with ThreadPoolExecutor(max_workers=2) as readers,ThreadPoolExecutor(max_workers=32) as writers:
                reader_jobs=[readers.submit(read) for _ in range(2)]
                try:list(writers.map(write,range(writes)))
                finally:stop.set()
                for job in reader_jobs:job.result()
            elapsed=time.perf_counter()-started
            for _ in range(3):
                start=time.perf_counter();store.query(start=0,end=time.time()+1,search='synthetic')
                searches.append(time.perf_counter()-start)
            result=store.query(start=0,end=time.time()+1)
            assert result['stats']['total']==history+writes,'sqlite_rows_mismatch'
            assert result['stats']['input_tokens']==(history+writes)*1000,'sqlite_tokens_mismatch'
            assert result['storage_health']['failed']==0,'sqlite_write_failure'
            with closing(store.connect()) as db:
                assert db.execute('PRAGMA quick_check').fetchone()[0]=='ok','sqlite_integrity'
                raw=usage_rollup.stats(db,0,time.time()+1,'',[],search=True)
                assert raw['total']==result['stats']['total'],'aggregate_detail_mismatch'
            return {'history_rows':history,'concurrent_writers':32,'concurrent_readers':2,'new_writes':writes,
                    'seconds':round(elapsed,3),'writes_per_second':round(writes/elapsed,2),
                    'write_latency':percentiles(latencies),'aggregate_queries':len(queries),'aggregate_latency':percentiles(queries),
                    'search_latency':percentiles(searches),'storage_health':result['storage_health'],
                    'rows_reconciled':result['stats']['total'],'input_tokens':result['stats']['input_tokens'],
                    'db_mib':round(path.stat().st_size/1024**2,2),
                    'wal_mib':round(Path(str(path)+'-wal').stat().st_size/1024**2,2) if Path(str(path)+'-wal').exists() else 0}
        finally:store.close()

    def markdown(self):
        lines=['# Auto LLM 模拟压力测试','',f"代码：`{self.source}`",'',
            '独立单 worker 实例、真实回环 HTTP/HTTPS、合成 Key 与临时 SQLite；没有调用真实模型。',
            '吞吐量为指定并发下的闭环测量，包含模拟上游延迟；请求/秒包含被拒绝请求，不能当作成功吞吐或真实上游峰值容量。','',
            '| 场景 | 请求 / 并发 | 成功 | 请求/秒 | P95 ms | 应用采样峰值 MiB | 写失败 |',
            '| --- | ---: | ---: | ---: | ---: | ---: | ---: |']
        for r in self.report['scenarios']:
            lines.append(f"| {r['name']} | {r['requests']} / {r['concurrency']} | {r['success']} | {r['rps']} | {r['p95_ms']} | {r['rss_peak_mib']['app']} | {sum(r['writer_failures'].values())} |")
        lines+=['','## 数据一致性','',json.dumps(self.report['http_consistency'],ensure_ascii=False),
                '','## SQLite 历史量与并发读写','', '```json',json.dumps(self.report.get('sqlite_stress',{}),ensure_ascii=False,indent=2),'```',
                '', '完整延迟分位数、拒绝数、采样队列峰值、各进程 CPU 与模型调用计数见同目录 report.json。',
                '每个成功请求的 1000 输入 / 320 输出 Token 是用于核账的合成数值，不代表生成吞吐。']
        (self.directory/'report.md').write_text('\n'.join(lines)+'\n')

    def close(self):
        for process in self.processes.values():
            if process.poll() is None:
                process.terminate()
                try:process.wait(timeout=20)
                except subprocess.TimeoutExpired:process.kill();process.wait()
        for log in self.logs:log.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--quick',action='store_true',help='validate harness with a small run')
    parser.add_argument('--long-stream',action='store_true',help='256 streams, 30 seconds and 600 events each')
    parser.add_argument('--code-dir',type=Path,default=ROOT/'.deploy/current')
    parser.add_argument('--serve',choices=['app','mock'],help=argparse.SUPPRESS)
    parser.add_argument('--run-dir',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--port',type=int,help=argparse.SUPPRESS)
    args=parser.parse_args()
    os.umask(0o077);sys.addaudithook(local_only)
    if args.serve:return serve(args)
    run=Run(args)
    try:asyncio.run(run.run())
    except BaseException as error:
        run.report['failure_type']=type(error).__name__
        run.report['failure']=str(error) if isinstance(error,(AssertionError,RuntimeError)) else type(error).__name__
        run.persist();print('FAILED '+str(run.directory/'report.json'),flush=True);raise
    finally:run.close()

if __name__=='__main__':main()
