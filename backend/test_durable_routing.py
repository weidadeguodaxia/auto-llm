"""Durable affinity, lock retries and aggregate correctness; isolated databases only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import httpx

from backend.route_continuations import PersistentContinuationRoutes, RouteBinding, digest
from backend.usage import UsageStore
from backend import usage_rollup
from backend.proxy import ProxyError
from backend.test_route_continuations import AutomaticContinuationTests
from backend.test_access_api import main


def binding(task='synthetic-task'):
    return RouteBinding(digest(task), digest('policy'), 'provider', 'model', 'upstream', digest('private-key'))


def outputs(call='synthetic-call'):
    return [{'type':'function_call_output','call_id':call,'output':'synthetic-private-tool-result'}]


class PersistentRegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'routes.sqlite3'
        self.now=[1000]
        self.store=self.open()

    def open(self):
        store=PersistentContinuationRoutes(self.path,ttl=10,clock=lambda:self.now[0])
        self.addCleanup(store.close)
        return store

    async def test_restart_isolation_expiry_and_no_plaintext(self):
        route=binding()
        await self.store.aremember_many('scope',{'synthetic-call':'function_call'},route)
        self.store.close()
        self.now[0]=1005
        restarted=self.open()
        self.assertEqual(await restarted.aresolve('scope',route.task,outputs()),route)
        for scope,task in [('other-key',route.task),('scope',digest('other-task'))]:
            with self.assertRaises(HTTPException): await restarted.aresolve(scope,task,outputs())
        restarted.close()
        self.now[0]=1016
        with self.assertRaises(HTTPException): await self.open().aresolve('scope',route.task,outputs())
        for path in self.path.parent.iterdir():
            data=path.read_bytes()
            for secret in ('synthetic-task','private-key','synthetic-call','synthetic-private-tool-result'):
                self.assertNotIn(secret.encode(),data)
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)

    async def test_conflicts_remain_ambiguous_after_restart(self):
        await self.store.aremember_many('scope',{'synthetic-call':'function_call'},binding())
        await self.store.aremember_many('scope',{'synthetic-call':'function_call'},binding('other'))
        self.store.close()
        with self.assertRaises(HTTPException):
            await self.open().aresolve('scope',binding().task,outputs())

    async def test_idle_cleanup_drains_multiple_batches_and_preserves_live_routes(self):
        await self.store.aremember_many('scope', {f'expired-{i}':'function_call' for i in range(4100)}, binding())
        self.now[0] = 1009
        await self.store.aremember_many('scope', {'synthetic-call':'function_call'}, binding())
        self.now[0] = 1011
        self.assertEqual(await self.store.aprune(), 4100)
        self.assertEqual(await self.store.aresolve('scope', binding().task, outputs()), binding())
        self.assertEqual(await self.store.aprune(), 0)

    async def test_separate_process_recovers_committed_ownership(self):
        script = '''
import asyncio,sys
from backend.route_continuations import PersistentContinuationRoutes,RouteBinding,digest
async def run():
    store=PersistentContinuationRoutes(sys.argv[1])
    route=RouteBinding(digest('task'),digest('policy'),'provider','model','upstream',digest('key'))
    try:
        if sys.argv[2]=='write':
            await store.aremember_many('scope',{'call':'function_call'},route)
        else:
            assert await store.aresolve('scope',route.task,[{'type':'function_call_output','call_id':'call'}]) == route
    finally:
        await asyncio.to_thread(store.close)
asyncio.run(run())
'''
        for mode in ('write', 'read'):
            process = await asyncio.create_subprocess_exec(sys.executable, '-c', script, str(self.path), mode,
                                                          stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await process.communicate()
            self.assertEqual(process.returncode, 0, stderr.decode())

    async def test_many_calls_commit_together_and_mixed_tasks_rejected(self):
        await self.store.aremember_many('scope',{'first':'function_call','second':'function_call'},binding())
        self.assertEqual(await self.store.aresolve('scope',binding().task,outputs('first')+outputs('second')),binding())
        await self.store.aremember_many('scope',{'third':'function_call'},binding('other'))
        with self.assertRaises(HTTPException):
            await self.store.aresolve('scope',binding().task,outputs('first')+outputs('third'))

    async def test_disk_lock_retry_does_not_block_event_loop(self):
        db=sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.execute('BEGIN IMMEDIATE')
        task=asyncio.create_task(self.store.aremember_many('scope',{'synthetic-call':'function_call'},binding()))
        await asyncio.sleep(.35)
        self.assertFalse(task.done())
        db.rollback()
        await asyncio.wait_for(task,2)
        self.assertGreater(self.store.writer.status()['retries'],0)
        self.assertEqual(await self.store.aresolve('scope',binding().task,outputs()),binding())

    async def test_storage_failure_does_not_become_unknown_route_or_success(self):
        self.store.close()
        with self.assertRaises(ProxyError) as caught:
            await self.store.aremember_many('scope',{'synthetic-call':'function_call'},binding())
        self.assertEqual(caught.exception.code,'continuation_storage')


class DurableBusinessTests(AutomaticContinuationTests):
    """Repeat the real routing/auth/stream tests with persistent ownership."""
    def setUp(self):
        super().setUp()
        self.route_path=self.directory/'routes.sqlite3'
        self.registry=PersistentContinuationRoutes(self.route_path)
        self.stack.callback(self.registry.close)
        self.stack.enter_context(patch.object(main,'CONTINUATIONS',self.registry))

    async def test_restart_preserves_model_without_reclassification(self):
        await self.setup_auto()
        with patch.object(self.proxy,'transport',httpx.MockTransport(self.tool_upstream)):
            first=await self.send_auto(self.first,stream=True)
            self.assertEqual(first.status_code,200)
            await asyncio.to_thread(self.registry.close)
            restarted=PersistentContinuationRoutes(self.route_path)
            self.stack.callback(restarted.close)
            self.classify.reset_mock()
            with patch.object(main,'CONTINUATIONS',restarted):
                resumed=await self.send_auto(self.first+self.output,stream=True)
            self.assertEqual(resumed.status_code,200,resumed.text)
            self.assertIn('response.completed',resumed.text)
            self.classify.assert_not_awaited()

    async def test_write_failure_hides_successful_stream_terminal(self):
        await self.setup_auto()
        with patch.object(self.proxy,'transport',httpx.MockTransport(self.tool_upstream)):
            self.registry.close()
            response=await self.send_auto(self.first,stream=True)
            self.assertIn('continuation_storage',response.text)
            self.assertNotIn('response.completed',response.text)
            self.assertFalse(self.proxy._slots.locked())

    async def test_nonstream_commit_failure_records_failed_outcome(self):
        await self.setup_auto()
        usage = UsageStore(self.directory/'commit-failure-usage.sqlite3')
        self.stack.callback(usage.close)
        with patch.object(self.proxy, 'transport', httpx.MockTransport(self.tool_upstream)), patch.object(main, '_usage_store', return_value=usage):
            await asyncio.to_thread(self.registry.close)
            response = await self.send_auto(self.first)
            self.assertEqual(response.status_code, 503)
            record = usage.query(start=0, end=time.time())['records'][0]
            self.assertEqual(record['status'], 503)
            self.assertEqual(record['outcome'], 'failed')
            self.assertIn('continuation_storage', record['error_summary'])


    async def test_concurrent_tasks_survive_registry_restart_without_lost_usage(self):
        await self.setup_auto()
        calls=0
        async def upstream(request):
            nonlocal calls
            calls += 1
            call_id=f'parallel-{calls}'
            await asyncio.sleep(.005)
            return httpx.Response(200,json={'id':f'resp-{call_id}','object':'response','status':'completed',
                'model':'up-a-sol','output':[{'type':'function_call','call_id':call_id,'name':'tool','arguments':'{}'}],
                'usage':{'input_tokens':100,'output_tokens':10}})
        usage=UsageStore(self.directory/'parallel-usage.sqlite3');self.stack.callback(usage.close)
        with patch.object(self.proxy,'transport',httpx.MockTransport(upstream)),patch.object(main,'_usage_store',return_value=usage):
            tasks=[[{'role':'user','content':f'synthetic independent task {i}'}] for i in range(96)]
            first=await asyncio.gather(*(self.send_auto(task) for task in tasks))
            self.assertTrue(all(response.status_code==200 for response in first))
            await asyncio.to_thread(self.registry.close)
            reopened=PersistentContinuationRoutes(self.route_path);self.stack.callback(reopened.close)
            self.classify.reset_mock()
            with patch.object(main,'CONTINUATIONS',reopened):
                second=await asyncio.gather(*(self.send_auto(task+outputs(response.json()['output'][0]['call_id']))
                                             for task,response in zip(tasks,first)))
            self.assertTrue(all(response.status_code==200 for response in second))
            self.classify.assert_not_awaited()
            summary=usage.query(start=0,end=time.time())
            self.assertEqual(summary['stats']['total'],192)
            self.assertEqual(summary['stats']['input_tokens'],19200)
            self.assertEqual(summary['storage_health']['failed'],0)
            self.assertEqual(reopened.writer.status()['failed'],0)


class UsagePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'usage.sqlite3'
        self.store=UsageStore(self.path); self.addCleanup(self.store.close)

    def row(self,i,at=None):
        return {'id':str(i),'created_at':at if at is not None else 3600+i*1100,'key_id':'a' if i%2 else 'b',
                'key_name':'synthetic','requested_model':'sol' if i%3 else 'luna','endpoint':'/v1/responses',
                'request_type':'stream','status':200 if i%3 else 429,'outcome':'completed' if i%3 else 'failed',
                'input_tokens':i*100 if i%4 else None,'output_tokens':i*5 if i%4 else None,
                'cached_tokens':i*3 if i%2 else None,'duration_ms':i*13,'ttft_ms':i*7 if i%3 else None,
                'cost_usd':i*.001 if i%4 else None}

    def raw_stats(self,start,end,filters='',args=None):
        with closing(self.store.connect()) as db:
            return usage_rollup.stats(db,start,end,filters,args or [],search=True)

    def test_aggregate_matches_details_for_partial_hours_filters_and_nulls(self):
        for i in range(40):self.store.record(self.row(i))
        for start,end in [(0,50000),(3600,40000),(3999,43200),(3600,3600),(4000,5000)]:
            for options,filter_sql,args in [({},'',[]),({'status':'errors'}," AND (status < 200 OR status >= 300 OR outcome != 'completed')",[]),
                    ({'status':'429'},' AND status = ?',[429]),({'key_id':'a'},' AND key_id = ?',['a']),
                    ({'model':'sol'},' AND requested_model = ?',['sol'])]:
                with self.subTest(start=start,end=end,options=options):
                    actual=self.store.query(start=start,end=end,**options)['stats']
                    expected=self.raw_stats(start,end,filter_sql,args)
                    for name,value in expected.items():
                        if isinstance(value,float):self.assertAlmostEqual(actual[name],value)
                        else:self.assertEqual(actual[name],value,name)
        self.assertEqual(self.store.query(start=0,end=50000,search='synthetic')['stats']['total'],40)

    def test_parallel_writes_no_loss_and_duplicate_retry_is_idempotent(self):
        with ThreadPoolExecutor(max_workers=32) as pool:list(pool.map(lambda i:self.store.record(self.row(i)),range(600)))
        self.store.record(self.row(100))
        result=self.store.query(start=0,end=1e9)
        self.assertEqual(result['stats']['total'],600)
        self.assertEqual(result['storage_health']['failed'],0)
        self.assertEqual(result['stats']['input_tokens'],sum(self.row(i)['input_tokens'] or 0 for i in range(600)))
        self.store.close()
        reopened=UsageStore(self.path);self.addCleanup(reopened.close)
        self.assertEqual(reopened.query(start=0,end=1e9)['stats']['total'],600)

    def test_existing_details_backfill_and_delete_reconcile(self):
        from backend.migrations import USAGE_SCHEMA
        # Build an actual details-only historical schema. Dropping selected tables
        # from the current version leaves later objects and tests corruption instead.
        legacy = self.path.with_name('legacy.sqlite3')
        with sqlite3.connect(legacy) as db:
            for ddl in USAGE_SCHEMA:
                db.execute(ddl)
            for i in range(20):
                row = self.row(i)
                db.execute(f"INSERT INTO requests({','.join(row)}) VALUES({','.join('?' for _ in row)})", tuple(row.values()))
        reopened=UsageStore(legacy);self.addCleanup(reopened.close)
        self.assertEqual(reopened.query(start=0,end=1e9)['stats']['total'],20)
        cutoff=self.row(8)['created_at']
        self.assertEqual(reopened.clear(cutoff),9)
        actual=reopened.query(start=0,end=1e9)['stats']
        self.assertEqual(actual['total'],11)
        self.assertEqual(actual['input_tokens'],sum(self.row(i)['input_tokens'] or 0 for i in range(9,20)))

    def test_writer_failure_is_visible_and_does_not_partially_update_aggregate(self):
        self.store.writer.retry_seconds=.01
        db=sqlite3.connect(self.path)
        db.execute('BEGIN IMMEDIATE')
        try:
            with self.assertRaises(sqlite3.OperationalError):self.store.record(self.row(1))
        finally:
            db.rollback();db.close()
        summary=self.store.query(start=0,end=1e9)
        self.assertEqual(summary['stats']['total'],0)
        self.assertEqual(summary['storage_health']['failed'],1)
        self.assertEqual(summary['storage_health']['last_error'],'write_failed')
        self.store.record(self.row(1))
        self.assertEqual(self.store.query(start=0,end=1e9)['stats']['total'],1)

    def test_retention_off_by_default_and_explicit_cleanup(self):
        self.store.record(self.row(1,at=time.time()-3*86400))
        self.store.record(self.row(2,at=time.time()))
        self.assertEqual(self.store.prune(),0)
        self.store.retention_days=2
        self.assertEqual(self.store.prune(),1)
        self.assertEqual(self.store.query(start=0,end=time.time())['stats']['total'],1)

    def test_retention_drains_multiple_batches(self):
        old = time.time()-3*86400
        with ThreadPoolExecutor(max_workers=32) as pool:
            list(pool.map(lambda i:self.store.record(self.row(i, at=old)), range(2100)))
        self.store.record(self.row(2101, at=time.time()))
        self.assertEqual(asyncio.run(self.store.aprune()), 0)
        self.store.retention_days = 2
        self.assertEqual(asyncio.run(self.store.aprune()), 2100)
        summary = self.store.query(start=0, end=time.time())['stats']
        self.assertEqual(summary['total'], 1)
        self.assertEqual(summary['input_tokens'], 210100)
