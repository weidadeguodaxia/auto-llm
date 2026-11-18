#!/usr/bin/env python3
"""Read-only stdio MCP bridge. Pass the same virtual key as the Codex provider via env."""
import json
import os
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def quota():
    base = os.environ.get('AUTO_LLM_BASE_URL', 'https://auto-llm.ddww.tech/v1').rstrip('/')
    url = urlsplit(base)
    token = os.environ.get('AUTO_LLM_VIRTUAL_KEY')
    if not token or url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError
    req = Request(base + '/quota', headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=5) as response:
        data = json.loads(response.read(32768))
    return data


TOOL = {'name': 'autollm_quota', 'description': '查询当前 AutoLLM 虚拟 Key 的 5 小时和 7 天剩余额度、重置时间及待核账状态。',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        'annotations': {'readOnlyHint': True, 'destructiveHint': False}}


def handle(msg):
    method, params = msg.get('method'), msg.get('params', {})
    if 'id' not in msg:
        return None
    reply = {'jsonrpc': '2.0', 'id': msg['id']}
    if method == 'initialize':
        result = {'protocolVersion': params.get('protocolVersion') if params.get('protocolVersion') in
                  ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25') else '2025-11-25',
                  'capabilities': {'tools': {}}, 'serverInfo': {'name': 'autollm-quota', 'version': '1.0'}}
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        result = {'tools': [TOOL]}
    elif method == 'tools/call' and params.get('name') == TOOL['name'] and not params.get('arguments'):
        try:
            content, failed = json.dumps(quota(), ensure_ascii=False), False
        except (ValueError, OSError) as exc:
            content, failed = (f'额度查询失败（HTTP {exc.code}）' if isinstance(exc, HTTPError)
                               else '额度查询失败，请检查虚拟 Key、服务地址和网络。'), True
        result = {'content': [{'type': 'text', 'text': content}], 'isError': failed}
    else:
        return {**reply, 'error': {'code': -32602 if method == 'tools/call' else -32601, 'message': 'Unsupported request'}}
    return {**reply, 'result': result}


if __name__ == '__main__':
    for line in sys.stdin:
        try:
            response = handle(json.loads(line))
        except (ValueError, TypeError, AttributeError):
            response = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid request'}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)
