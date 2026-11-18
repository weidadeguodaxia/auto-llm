"""Offline Codex integration: temporary stores, real HTTP gateway, synthetic upstream only.
Run from repository root: PYTHONPATH=. .venv/bin/python examples/codex-auto-selection/check_search_quota.py
"""
import base64,asyncio,json,os,socket,tempfile,shutil
from pathlib import Path
import httpx,uvicorn
from backend.test_quota_runtime import QuotaRuntimeTests,main,USAGE
from backend.test_streaming_api import sse,response_event

async def run():
    caller_path=os.environ['PATH']
    codex=shutil.which('codex')
    if codex is None:
        raise SystemExit('codex executable required')
    QuotaRuntimeTests.setUpClass()
    f=QuotaRuntimeTests();f.setUp()
    try:
        # Real CLI sends an attached image on the first request and in history
        # on the tool continuation. Use a synthetic price for the real model ID.
        model = 'gpt-6.2-astra'
        next(m for m in f.config.models if m.id == 'sol-a').upstream = model
        f.access.update_provider('alpha', {'model_whitelist':[model,'up-a-luna']}, f.access.revision)
        f.usage.save_prices({'version':'fixture','models':{model:{'input':1,'output':2,'cached_input':1}}})
        f.enable(priced=False)
        kinds=[];has_result=[]
        async def fake(req):
            b=json.loads(req.content);tools=b.get('tools',[])
            assert b['model']==model
            assert any(p.get('type') == 'input_image' for i in b['input'] if isinstance(i,dict)
                       and isinstance(i.get('content'),list) for p in i['content'] if isinstance(p,dict))
            kinds.append(sorted(set(t['type'] for t in tools)))
            has_result.append(any(isinstance(i,dict) and i.get('type')=='function_call_output' for i in b['input']))
            second=len(kinds)>1
            if second:
                assert any(i.get('type')=='function_call_output' and isinstance(i.get('output'),list)
                           and any(p.get('type')=='input_image' for p in i['output']) for i in b['input'])
            item=({'type':'message','id':'msg_local','role':'assistant','status':'completed','content':[{'type':'output_text','text':'SUCCESS','annotations':[]}]} if second else
                  {'type':'function_call','id':'fc_123','call_id':'call_local_test','status':'completed','name':'view_image','arguments':json.dumps({'path':str(png)})})
            rid='resp_local'+str(len(kinds))
            # The second round includes an aggregate for two billable searches.
            extra={'tool_usage':{'web_search':{'num_requests':2}}} if second else {}
            msg=response_event('response.created',response_id=rid)+sse('response.output_item.added',sequence_number=1,output_index=0,item=item)+sse('response.output_item.done',sequence_number=2,output_index=0,item=item)+response_event(response_id=rid,usage={**USAGE,'total_tokens':7},output=[item],**extra)
            return httpx.Response(200,content=msg,headers={'content-type':'text/event-stream'})
        f.handler(fake)
        sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(16)
        port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(main.app,log_level='error',lifespan='off',access_log=False))
        task=asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started: await asyncio.sleep(.02)
            with tempfile.TemporaryDirectory() as d:
                h=Path(d)/'codex';h.mkdir();work=Path(d)/'work';work.mkdir()
                (h/'config.toml').write_text('model_provider="local_test"\nmodel="自动优选"\nweb_search="cached"\n[model_providers.local_test]\nname="local fixture"\nbase_url="http://127.0.0.1:'+str(port)+'/v1"\nwire_api="responses"\nexperimental_bearer_token='+json.dumps(f.token)+'\n')
                env={k:v for k,v in os.environ.items() if k in ('PATH','LANG','LC_ALL','TERM','LD_LIBRARY_PATH')}
                env.update(CODEX_HOME=str(h),HOME=d,PATH=caller_path)
                png = work/'test.png'
                png.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAEElEQVR4nGNgGAWjYBTAAAADEAABPywr7AAAAABJRU5ErkJggg=='))
                p=await asyncio.create_subprocess_exec(codex,'exec','--skip-git-repo-check','--sandbox','read-only','-C',str(work),'--image',str(png),'--','Inspect test.png with view_image then reply SUCCESS.',env=env,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
                try:
                    stdout,stderr=await asyncio.wait_for(p.communicate(),60)
                finally:
                    if p.returncode is None:
                        p.kill(); await p.wait()
                print('exit',p.returncode,'turns',kinds,'tool_results',has_result,'ledger',f.rows())
                if p.returncode: print(stderr.decode()[-1600:].replace(f.token,'[redacted]'))
                assert p.returncode==0 and 'SUCCESS' in stdout.decode() and len(kinds)==2 and all('web_search' in k for k in kinds) and has_result==[False,True]
                assert f.rows()==[('settled','0.000009'),('settled','0.020009')]
        finally:
            server.should_exit=True;await task;sock.close()
    finally:
        await f.client.aclose();f.stack.close()
if __name__ == '__main__':
    asyncio.run(run())
