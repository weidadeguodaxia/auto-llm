"""Opt-in Codex parser regression over synthetic HTTP/file catalogs, not a desktop UI test."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from backend.model_catalog import ModelCatalog
from backend.test_access_api import AccessApiFixture, main
from scripts.codex_catalog_diagnostics import summarize


@unittest.skipUnless(os.environ.get("AUTO_LLM_TEST_CODEX_BIN"), "Set AUTO_LLM_TEST_CODEX_BIN for isolated Codex protocol tests")
class CodexCatalogProtocolTests(AccessApiFixture):
    async def check_catalog(self, *, local_file, grouped=False, imported=False):
        executable = shutil.which(os.environ["AUTO_LLM_TEST_CODEX_BIN"])
        self.assertIsNotNone(executable, "Configured Codex executable was not found")
        catalog = ModelCatalog(self.directory / "catalog-cache.json")
        self.stack.enter_context(patch.object(main, "_model_catalog", return_value=catalog))
        if imported:
            self.config.models.append(main.DemoModel(id="neon", name="gemini-4-neon", upstream="gemini-4-neon",
                                      upstream_efforts=["medium", "high"], context_window=500_000,
                                      auto_compact_token_limit=240_000, description="fixture"))
            key = await self.make_key(providers=["beta"], models=["neon"])
        elif grouped:
            ids = []
            for level in ("medium", "high"):
                name = f"gemini-4-hydrogen-{level}"
                self.config.models.append(main.DemoModel(id=name, upstream=name, description="fixture"))
                ids.append(name)
            key = await self.make_key(providers=["beta"], models=ids)
        else:
            key = await self.make_key(auto=True, policy="policy-alpha")
        # Known metadata makes effort round trips testable; credentials remain synthetic.
        for model in self.config.models:
            if model.id in {"sol-a", "luna-a"}:
                catalog.document["models"][model.upstream] = catalog.lookup("gpt-6.1-sol")
        response = await self.models(key["api_key"])
        self.assertEqual(response.status_code, 200)
        document = response.json()
        if grouped or imported:
            self.assertEqual([m["slug"] for m in document["models"]],
                             ["gemini-4-neon" if imported else "gemini-4-hydrogen"])
            self.assertEqual(document["data"][0]["api_supported_reasoning_efforts"], ["medium", "high"])
        encoded = json.dumps(document).encode()
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                valid = self.headers.get("Authorization") == "Bearer synthetic-catalog-token"
                requests.append((self.command, urlsplit(self.path).path, valid))
                if urlsplit(self.path).path != "/v1/models" or not valid:
                    self.send_error(401)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self):
                requests.append((self.command, urlsplit(self.path).path, False))
                self.send_error(405)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as home:
                home = Path(home)
                catalog_path = home / "catalog.json"
                catalog_path.write_bytes(encoded)
                base = f"http://127.0.0.1:{server.server_port}/v1"
                config = ['model_provider = "auto_llm"', 'model = "自动优选"']
                if local_file:
                    config.append("model_catalog_json = " + json.dumps(str(catalog_path)))
                config += ['[model_providers.auto_llm]', 'name = "Auto LLM"',
                           "base_url = " + json.dumps(base), 'wire_api = "responses"',
                           'experimental_bearer_token = "synthetic-catalog-token"']
                if not local_file:
                    config.append("model_catalog_url = " + json.dumps(base + "/models"))
                (home / "config.toml").write_text("\n".join(config), encoding="utf-8")
                # Exclude real auth, proxy, MCP, hooks and existing user configuration.
                env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR") if name in os.environ}
                env.update(CODEX_HOME=str(home), HOME=str(home), USERPROFILE=str(home))
                process = await asyncio.create_subprocess_exec(
                    executable, "app-server", "--stdio", "--strict-config", cwd=home, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL)

                async def send(value):
                    process.stdin.write((json.dumps(value) + "\n").encode())
                    await process.stdin.drain()

                async def rpc(identity, method, params):
                    await send({"id": identity, "method": method, "params": params})
                    async with asyncio.timeout(25):
                        while True:
                            line = await process.stdout.readline()
                            self.assertTrue(line, "Codex exited before replying")
                            value = json.loads(line)
                            if value.get("id") == identity:
                                self.assertNotIn("error", value, "Codex returned a protocol error")
                                return value

                try:
                    await rpc(1, "initialize", {"clientInfo": {"name": "auto_llm_catalog_test", "version": "0.1"},
                                                "capabilities": {"experimentalApi": True}})
                    await send({"method": "initialized"})
                    config_read = await rpc(2, "config/read", {"includeLayers": False})
                    model_list = await rpc(3, "model/list", {"limit": 100, "includeHidden": False})
                finally:
                    if process.returncode is None:
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), 5)
                        except asyncio.TimeoutError:
                            process.kill()
                            await process.wait()

                actual = {model["id"]: model for model in model_list["result"]["data"]}
                self.assertIsNone(model_list["result"]["nextCursor"])
                self.assertEqual(set(actual), {entry["slug"] for entry in document["models"]})
                for expected in document["models"]:
                    model = actual[expected["slug"]]
                    self.assertEqual(model["displayName"], expected["display_name"])
                    self.assertFalse(model["hidden"])
                    self.assertEqual(model["defaultReasoningEffort"], expected["default_reasoning_level"])
                    self.assertEqual([item["reasoningEffort"] for item in model["supportedReasoningEfforts"]],
                                     [item["effort"] for item in expected["supported_reasoning_levels"]])
                report = summarize({"source": "isolated_probe", "catalog": document,
                                    "model_list": model_list, "config_read": config_read})
                self.assertTrue(report["config"]["captured"])
                self.assertEqual(report["config"]["model_catalog_json_set"], local_file)
                self.assertEqual(report["config"]["model_catalog_url_set"], not local_file)
                self.assertEqual(report["comparisons"]["catalog_to_model_list"]["removed"], [])
                self.assertIn("affected_window_capture", report["missing_evidence"])
                self.assertIn("picker_after", report["missing_evidence"])
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join(timeout=2)
        self.assertEqual(requests, [] if local_file else [("GET", "/v1/models", True)])
        self.assertEqual(self.calls, [])
        self.classify.assert_not_awaited()

    async def test_url_catalog_round_trip(self):
        await self.check_catalog(local_file=False)

    async def test_grouped_effort_url_catalog_round_trip(self):
        await self.check_catalog(local_file=False, grouped=True)

    async def test_imported_effort_url_catalog_round_trip(self):
        await self.check_catalog(local_file=False, imported=True)

    async def test_local_file_catalog_round_trip(self):
        await self.check_catalog(local_file=True)

    async def test_catalog_enables_async_user_input_prompt(self):
        executable = shutil.which(os.environ["AUTO_LLM_TEST_CODEX_BIN"])
        self.assertIsNotNone(executable, "Configured Codex executable was not found")
        catalog = ModelCatalog(self.directory / "catalog-cache.json")
        self.stack.enter_context(patch.object(main, "_model_catalog", return_value=catalog))
        key = await self.make_key(auto=True, policy="policy-alpha")
        document = (await self.models(key["api_key"])).json()
        encoded = json.dumps(document).encode()
        posts = []
        notifications = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if urlsplit(self.path).path != "/v1/models":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self):
                if urlsplit(self.path).path != "/v1/responses":
                    self.send_error(404)
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
                posts.append(body)
                if len(posts) == 1:
                    args = json.dumps({"questions": [{"title": "您希望怎样派发？",
                                                      "options": ["自动派发（推荐）", "仅限新增"]}]}, ensure_ascii=False)
                    item = {"id": "fc_ask_1", "type": "function_call", "call_id": "call_ask_1",
                            "name": "request_user_input_async", "arguments": args, "status": "completed"}
                    events = [
                        {"type": "response.output_item.done", "sequence_number": 0, "output_index": 0, "item": item},
                        {"type": "response.completed", "sequence_number": 1, "response": {
                            "id": "resp_ask_1", "object": "response", "status": "completed",
                            "model": body["model"], "output": [item]}},
                    ]
                else:
                    msg = {"id": "msg_done", "type": "message", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": "waiting", "annotations": []}]}
                    events = [{"type": "response.completed", "sequence_number": 0, "response": {
                        "id": "resp_ask_2", "object": "response", "status": "completed",
                        "model": body["model"], "output": [msg]}}]
                sse = "".join(f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                              for event in events).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as home:
                home = Path(home)
                base = f"http://127.0.0.1:{server.server_port}/v1"
                config = [
                    'model_provider = "auto_llm"', 'model = "自动优选"',
                    '[model_providers.auto_llm]', 'name = "Auto LLM"',
                    "base_url = " + json.dumps(base), "model_catalog_url = " + json.dumps(base + "/models"),
                    'wire_api = "responses"', 'experimental_bearer_token = "synthetic-catalog-token"',
                ]
                (home / "config.toml").write_text("\n".join(config), encoding="utf-8")
                env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR") if name in os.environ}
                env.update(CODEX_HOME=str(home), HOME=str(home), USERPROFILE=str(home))
                process = await asyncio.create_subprocess_exec(
                    executable, "app-server", "--stdio", "--strict-config", cwd=home, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL)

                async def send(value):
                    process.stdin.write((json.dumps(value) + "\n").encode())
                    await process.stdin.drain()

                async def rpc(identity, method, params):
                    await send({"id": identity, "method": method, "params": params})
                    async with asyncio.timeout(25):
                        while True:
                            line = await process.stdout.readline()
                            self.assertTrue(line, "Codex exited before replying")
                            value = json.loads(line)
                            if value.get("id") == identity and "method" not in value:
                                self.assertNotIn("error", value, "Codex returned a protocol error")
                                return value
                            notifications.append(value)

                try:
                    await rpc(1, "initialize", {"clientInfo": {"name": "auto_llm_catalog_test", "version": "0.1"},
                                                "capabilities": {"experimentalApi": True}})
                    await send({"method": "initialized"})
                    thread = await rpc(2, "thread/start", {"cwd": str(home), "model": "自动优选"})
                    await rpc(3, "turn/start", {"threadId": thread["result"]["thread"]["id"],
                                                "input": [{"type": "text", "text": "hello"}]})
                    async with asyncio.timeout(15):
                        while True:
                            line = await process.stdout.readline()
                            self.assertTrue(line, "Codex exited before completing turn")
                            value = json.loads(line)
                            notifications.append(value)
                            if value.get("method") == "turn/completed":
                                break
                finally:
                    if process.returncode is None:
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), 5)
                        except asyncio.TimeoutError:
                            process.kill()
                            await process.wait()
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join(timeout=2)

        self.assertGreaterEqual(len(posts), 2)
        tool_names = [tool.get("name") for tool in posts[0].get("tools", []) if tool.get("type") == "function"]
        self.assertEqual(tool_names.count("request_user_input_async"), 1)
        self.assertEqual(tool_names.count("send_message_to_user_async"), 1)
        tool_outputs = [item for item in posts[1]["input"] if item.get("type") == "function_call_output"
                        and item.get("call_id") == "call_ask_1"]
        self.assertEqual([item["output"] for item in tool_outputs], ['{"accepted":true}'])
        async_prompts = [
            msg["params"]["item"] for msg in notifications
            if msg.get("method") == "item/completed" and msg.get("params", {}).get("item", {}).get("delivery") == "async"
        ]
        self.assertEqual(len(async_prompts), 1)
        self.assertEqual(async_prompts[0]["questions"], [
            {"title": "您希望怎样派发？", "options": ["自动派发（推荐）", "仅限新增"]},
        ])
