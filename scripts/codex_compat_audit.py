#!/usr/bin/env python3
"""Audit official Codex models.json changes and probe isolated Codex CLI wire behavior.

Read-only tool: fetches only public official metadata (or reads a local file) and never
uses provider keys, virtual keys, or real upstream APIs.
"""
from __future__ import annotations

import argparse
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.model_catalog import (  # noqa: E402
    CATALOG_URL,
    CODEX_BASE_INSTRUCTIONS,
    CODEX_EXPERIMENTAL_TOOLS,
    SEED_PATH,
)
from backend.tls import system_ssl_context  # noqa: E402

# Fields currently emitted by ModelCatalog.enrich() for each Codex catalog entry.
EMITTED_FIELDS = frozenset({
    "slug",
    "display_name",
    "description",
    "supported_reasoning_levels",
    "default_reasoning_level",
    "shell_type",
    "visibility",
    "supported_in_api",
    "priority",
    "availability_nux",
    "upgrade",
    "base_instructions",
    "support_verbosity",
    "default_verbosity",
    "apply_patch_tool_type",
    "truncation_policy",
    "context_window",
    "experimental_supported_tools",
    "input_modalities",
    "default_reasoning_summary",
})

# Known official Codex models.json fields intentionally NOT mirrored verbatim by AutoLLM.
# Grouped by reason so future audits highlight only genuinely new fields.
REVIEWED_EXCLUDED_FIELDS: dict[str, str] = {
    "tool_mode": "Proprietary code_mode_only moves tools out of standard Responses tools[]",
    "use_responses_lite": "Proprietary Responses Lite wire format incompatible with standard gateways",
    "prefer_websockets": "AutoLLM serves HTTP SSE, not WebSocket upgrades",
    "model_messages": "Remote prompt templates tie to proprietary modes and must not be blindly synced",
    "comp_hash": "Internal OpenAI prompt/model compilation hash",
    "minimal_client_version": "Client-side gating for OpenAI built-in catalog entries",
    "available_in_plans": "OpenAI subscription tier metadata unrelated to AutoLLM virtual keys",
    "available_access_programs": "OpenAI access program metadata unrelated to AutoLLM",
    "service_tiers": "OpenAI direct billing speed tiers",
    "default_service_tier": "OpenAI direct billing default tier",
    "additional_speed_tiers": "OpenAI direct billing speed tiers",
    "multi_agent_version": "Internal Codex multi-agent orchestration selector",
    "multi_agent_reasoning_effort": "Internal Codex multi-agent orchestration effort",
    "guardian": "OpenAI guardian approval config",
    "node_repl_auto_review_required": "Internal Codex code-mode review flag",
    "node_repl_disabled": "Internal Codex code-mode flag",
    "requires_sandboxed_review": "Internal Codex review flag",
    "allow_only_codex_cloud_agent_orchestrator": "OpenAI cloud orchestrator restriction",
    "allow_only_chatgpt_workspace_executor": "OpenAI workspace executor restriction",
    "auto_review_model_override": "Internal Codex review model override",
    "model_specialty": "Display specialty tag",
    "include_skills_usage_instructions": "Prompt assembly toggle tied to model_messages",
    "include_apps_usage_instructions": "Prompt assembly toggle tied to model_messages",
    "include_plugin_usage_instructions": "Prompt assembly toggle tied to model_messages",
    "supports_parallel_tool_calls": "Reviewed capability flag (Codex defaults work without overriding)",
    "supports_image_detail_original": "Reviewed capability flag (standard image input already enabled)",
    "supports_reasoning_summaries": "Reviewed capability flag (AutoLLM preserves client reasoning fields)",
    "supports_reasoning_summary_parameter": "Reviewed capability flag",
    "supports_reasoning_effort_updates": "Reviewed capability flag",
    "supports_search_tool": "Reviewed capability flag",
    "supports_experimental_context": "Reviewed capability flag",
    "web_search_tool_type": "Reviewed capability flag",
    "max_context_window": "Reviewed capability flag (AutoLLM emits conservative context_window)",
    "auto_compact_token_limit": "Reviewed capability flag",
}

# Known official experimental_supported_tools intentionally NOT enabled in AutoLLM.
REVIEWED_EXCLUDED_TOOLS: dict[str, str] = {
    "send_user_message_async": "Legacy alias of request_user_input_async (already enabled directly)",
    "send_message_to_user_async": "Plain async status/message tool without interactive option card",
    "clock": "Adds namespace tool 'clock'; not required for core coding or user-input prompts",
    "literature_search_query": "No standard wire effect outside specialized OpenAI environments",
    "multi_agent_v2_in_code_mode": "Only applies under proprietary code_mode_only",
}


def audit_official_catalog(official_document: dict, seed_document: dict | None = None) -> dict:
    """Compare official Codex models.json against AutoLLM's known schema and seed."""
    rows = official_document.get("models")
    if not isinstance(rows, list):
        raise ValueError("official catalog must contain a 'models' list")

    official_fields: set[str] = set()
    tool_to_models: dict[str, list[str]] = {}
    official_slugs: list[str] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        slug = row.get("slug")
        if isinstance(slug, str):
            official_slugs.append(slug)
        official_fields.update(k for k in row.keys() if isinstance(k, str))
        exp_tools = row.get("experimental_supported_tools")
        if isinstance(exp_tools, list):
            for name in exp_tools:
                if isinstance(name, str):
                    tool_to_models.setdefault(name, []).append(slug or "<unknown>")

    known_fields = EMITTED_FIELDS | set(REVIEWED_EXCLUDED_FIELDS)
    unknown_fields = sorted(official_fields - known_fields)

    enabled_tools = set(CODEX_EXPERIMENTAL_TOOLS)
    known_tools = enabled_tools | set(REVIEWED_EXCLUDED_TOOLS)
    unknown_tools = {
        name: sorted(models)
        for name, models in sorted(tool_to_models.items())
        if name not in known_tools
    }

    seed_diff = None
    if seed_document is not None and isinstance(seed_document.get("models"), dict):
        seed_slugs = set(seed_document["models"].keys())
        official_set = set(official_slugs)
        seed_diff = {
            "missing_from_seed": sorted(official_set - seed_slugs),
            "removed_from_official": sorted(seed_slugs - official_set),
        }

    return {
        "official_model_count": len(official_slugs),
        "emitted_experimental_tools": list(CODEX_EXPERIMENTAL_TOOLS),
        "unknown_model_fields": unknown_fields,
        "unknown_experimental_tools": unknown_tools,
        "all_official_experimental_tools": {k: sorted(v) for k, v in sorted(tool_to_models.items())},
        "seed_diff": seed_diff,
        "has_unknowns": bool(unknown_fields or unknown_tools),
    }


def fetch_official_catalog() -> dict:
    import httpx

    response = httpx.get(CATALOG_URL, verify=system_ssl_context(), trust_env=False, follow_redirects=False, timeout=20)
    response.raise_for_status()
    return response.json()


async def _capture_codex_request(executable: str, model_name: str, *, use_catalog: bool,
                                 experimental_tools: list[str] | None = None) -> dict:
    captured: list[dict] = []
    entry = {
        "slug": model_name,
        "display_name": model_name,
        "description": "Auto LLM",
        "supported_reasoning_levels": [{"effort": "medium", "description": "medium"}],
        "default_reasoning_level": "medium",
        "shell_type": "shell_command",
        "visibility": "list",
        "supported_in_api": True,
        "priority": 0,
        "availability_nux": None,
        "upgrade": None,
        "base_instructions": CODEX_BASE_INSTRUCTIONS,
        "support_verbosity": False,
        "default_verbosity": None,
        "apply_patch_tool_type": "freeform",
        "truncation_policy": {"mode": "tokens", "limit": 10000},
        "context_window": 272000,
        "experimental_supported_tools": list(experimental_tools if experimental_tools is not None else CODEX_EXPERIMENTAL_TOOLS),
        "input_modalities": ["text", "image"],
        "default_reasoning_summary": "none",
    }
    catalog_bytes = json.dumps({
        "object": "list",
        "data": [{"id": model_name, "object": "model", "owned_by": "auto-llm"}],
        "models": [entry],
    }).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).path != "/v1/models":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(catalog_bytes)))
            self.end_headers()
            self.wfile.write(catalog_bytes)

        def do_POST(self):
            if urlsplit(self.path).path != "/v1/responses":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            captured.append(body)
            payload = {
                "type": "response.completed",
                "sequence_number": 0,
                "response": {
                    "id": "resp_probe",
                    "object": "response",
                    "status": "completed",
                    "model": body.get("model", model_name),
                    "output": [{
                        "id": "msg_probe",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                    }],
                },
            }
            sse = f"event: response.completed\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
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
        with tempfile.TemporaryDirectory() as home_str:
            home = Path(home_str)
            base = f"http://127.0.0.1:{server.server_port}/v1"
            config = [
                'model_provider = "auto_llm_probe"',
                f"model = {json.dumps(model_name)}",
                '[model_providers.auto_llm_probe]',
                'name = "Auto LLM Probe"',
                f"base_url = {json.dumps(base)}",
                'wire_api = "responses"',
                'experimental_bearer_token = "synthetic-probe-token"',
            ]
            if use_catalog:
                config.append(f'model_catalog_url = {json.dumps(base + "/models")}')
            (home / "config.toml").write_text("\n".join(config), encoding="utf-8")
            env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
            env.update(CODEX_HOME=str(home), HOME=str(home), USERPROFILE=str(home))
            process = await asyncio.create_subprocess_exec(
                executable, "app-server", "--stdio", "--strict-config", cwd=home, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
            )

            async def send(value):
                process.stdin.write((json.dumps(value) + "\n").encode("utf-8"))
                await process.stdin.drain()

            async def rpc(identity, method, params):
                await send({"id": identity, "method": method, "params": params})
                async with asyncio.timeout(20):
                    while True:
                        line = await process.stdout.readline()
                        if not line:
                            raise RuntimeError("Codex exited before replying")
                        value = json.loads(line)
                        if value.get("id") == identity and "method" not in value:
                            return value

            try:
                await rpc(1, "initialize", {"clientInfo": {"name": "auto_llm_compat_audit", "version": "0.1"},
                                            "capabilities": {"experimentalApi": True}})
                await send({"method": "initialized"})
                thread = await rpc(2, "thread/start", {"cwd": str(home), "model": model_name})
                await rpc(3, "turn/start", {"threadId": thread["result"]["thread"]["id"],
                                            "input": [{"type": "text", "text": "hello"}]})
                for _ in range(50):
                    if captured:
                        break
                    await asyncio.sleep(0.1)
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

    if not captured:
        raise RuntimeError(f"No /v1/responses request captured for model={model_name}")
    body = captured[0]
    tools = [
        {"type": tool.get("type"), "name": tool.get("name")}
        for tool in body.get("tools", [])
        if isinstance(tool, dict)
    ]
    input_types = [
        {"type": item.get("type"), "role": item.get("role")}
        for item in body.get("input", [])
        if isinstance(item, dict)
    ]
    return {"keys": sorted(body.keys()), "tools": tools, "input_types": input_types}


async def probe_codex_tools(codex_bin: str, candidate_tools: list[str], *, compare_direct: str | None = None) -> dict:
    """Measure exact wire effect of candidate experimental_supported_tools in isolated Codex CLI."""
    executable = shutil.which(codex_bin)
    if not executable:
        raise FileNotFoundError(f"Codex executable not found: {codex_bin}")
    version = subprocess.check_output([executable, "--version"], text=True, timeout=10).strip()
    baseline = await _capture_codex_request(executable, "自动优选", use_catalog=True, experimental_tools=[])
    current = await _capture_codex_request(executable, "自动优选", use_catalog=True)
    base_tools = {(t["type"], t["name"]) for t in baseline["tools"]}

    candidates: dict[str, dict] = {}
    for tool_name in candidate_tools:
        probed = await _capture_codex_request(executable, "自动优选", use_catalog=True, experimental_tools=[tool_name])
        added = [t for t in probed["tools"] if (t["type"], t["name"]) not in base_tools]
        if not added:
            classification = "no_wire_effect"
        elif all(t["type"] == "function" for t in added):
            classification = "standard_function"
        else:
            classification = "non_function_tool"
        candidates[tool_name] = {"classification": classification, "added_tools": added}

    result = {
        "codex_version": version,
        "autollm_current_keys": current["keys"],
        "autollm_current_tools": current["tools"],
        "candidate_effects": candidates,
    }
    if compare_direct:
        direct = await _capture_codex_request(executable, compare_direct, use_catalog=False)
        result["direct_comparison"] = {
            "model": compare_direct,
            "direct_keys": direct["keys"],
            "direct_tools": direct["tools"],
            "direct_input_types": direct["input_types"],
            "keys_only_in_direct": sorted(set(direct["keys"]) - set(current["keys"])),
            "keys_only_in_autollm": sorted(set(current["keys"]) - set(direct["keys"])),
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit official Codex models.json and probe Codex CLI compatibility.")
    parser.add_argument("--official-json", type=Path, help="Read official models.json from a local file instead of GitHub.")
    parser.add_argument("--probe-codex", nargs="?", const="codex", metavar="BIN",
                        help="Run isolated Codex CLI app-server wire probe (defaults to 'codex' on PATH).")
    parser.add_argument("--compare-direct", metavar="SLUG",
                        help="When probing Codex, also capture a direct built-in model (e.g. gpt-6.2-sol).")
    parser.add_argument("--fail-on-unknown", action="store_true",
                        help="Exit with code 2 if unknown fields or unknown experimental_supported_tools are found.")
    args = parser.parse_args(argv)

    official = json.loads(args.official_json.read_text(encoding="utf-8")) if args.official_json else fetch_official_catalog()
    seed = json.loads(SEED_PATH.read_text(encoding="utf-8")) if SEED_PATH.exists() else None
    report = audit_official_catalog(official, seed)

    if args.probe_codex:
        candidates = sorted(report["all_official_experimental_tools"].keys())
        report["codex_probe"] = asyncio.run(
            probe_codex_tools(args.probe_codex, candidates, compare_direct=args.compare_direct)
        )

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 2 if args.fail_on_unknown and report["has_unknowns"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
