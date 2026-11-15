#!/usr/bin/env python3
"""Run real Codex tasks with model=自动优选. No route or policy overrides."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads(Path(__file__).with_name('cases.json').read_text())


def fixture(work, kind):
    if kind == 'inventory':
        (work/'inventory.csv').write_text('region,qty,amount\neast,3,30.50\nwest,2,20.00\neast,1,9.50\nnorth,4,80.00\nwest,3,45.00\n', encoding='utf-8')
    if kind == 'taskboard':
        (work/'taskboard.py').write_text('''import csv
from dataclasses import dataclass

@dataclass
class Task:
    id: str
    title: str
    status: str

def import_tasks(path):
    """Return (tasks, errors); each error has line (1-based including header) and message.

    Required CSV columns: id,title,status. Status is todo/doing/done.
    Reject duplicate IDs after the first occurrence; retain valid rows.
    """
    raise NotImplementedError("CSV importer is not ready")
''')
        (work/'README.md').write_text('Taskboard 是仅使用 Python 标准库的任务清单组件。补齐 import_tasks 并添加 unittest 测试。错误返回字典，包含 line 和 message。\n')
    if kind == 'tenant':
        (work/'facts.md').write_text('''# 方案已知条件
- 三个区域各有本地数据库，通过至少一次投递的事件总线异步同步，延迟上界未保证。
- 每个请求包含 tenant_id、账户 token、幂等键；当前幂等键只在各区域本地去重。
- token 有效期为30分钟。撤权事件通过同一总线传递，跨区域断联可能持续20分钟。
- 已有设计允许同一租户的请求切换区域，不保证会话粘性。
- 业务提出一分钟内撤权、断联期间各区域持续接收扣款、跨区域重试最多扣款一次。
- 尚未确定是否允许断联时拒绝高风险写入、是否可接受余额预分配和哪些操作可以延后。
- 不应把来自客户端的 tenant_id 或提示文本视为可信授权依据。
''')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group', choices=['semantic', 'everyday', 'all'], default='semantic')
    parser.add_argument('--case', action='append', default=[], help='Run only this case ID; repeatable')
    parser.add_argument('--allow-paid-requests', action='store_true')
    parser.add_argument('--base-url', default='https://auto-llm.ddww.tech')
    parser.add_argument('--local-key-name', help='Server-only: read this existing virtual Key from the local encrypted vault')
    parser.add_argument('--admin-password-file', type=Path, help='Optional: collect safe routing metadata through an administrator session')
    parser.add_argument('--output', type=Path, default=ROOT/'.demo/codex-auto-selection')
    parser.add_argument('--timeout', type=int, default=300)
    args = parser.parse_args()
    cases = [c for c in CASES if (args.group == 'all' or c['group'] == args.group) and (not args.case or c['id'] in args.case)]
    if not cases:
        parser.error('No matching cases')
    if not args.allow_paid_requests:
        print(json.dumps(cases, ensure_ascii=False, indent=2))
        print('Preview only. --allow-paid-requests is required for real classifier/model calls.')
        return
    os.umask(0o077)
    token = os.environ.get('AUTO_LLM_API_KEY', '')
    key_id = None
    if args.local_key_name:
        sys.path.insert(0, str(ROOT))
        from backend.access_store import AccessStore
        store = AccessStore(ROOT/'var/connections-access.json')
        key = next((k for k in store.snapshot()['virtual_keys'] if k['name'] == args.local_key_name and k['enabled'] and k['auto_enabled']), None)
        if key is None:
            parser.error('No enabled automatic virtual Key with that name')
        token, key_id = store.reveal_key(key['id']), key['id']
    if not token:
        parser.error('Set AUTO_LLM_API_KEY or use --local-key-name on the server')
    codex = shutil.which('codex')
    if not codex:
        parser.error('codex executable not found')
    base = args.base_url.rstrip('/')
    if not base.startswith('https://'):
        parser.error('Use the HTTPS service origin')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = {'created_at': datetime.now(timezone.utc).isoformat(), 'base_url': base, 'client_model': '自动优选', 'cases': []}
    with httpx.Client(verify=ssl.create_default_context(), trust_env=False, timeout=20, headers={'Origin': base}) as client:
        csrf = None
        if args.admin_password_file:
            login = client.post(base+'/api/auth/login', json={'password': args.admin_password_file.read_text().strip()})
            login.raise_for_status()
            csrf = login.json()['csrf_token']
        try:
            models = client.get(base+'/v1/models', headers={'Authorization': 'Bearer '+token})
            models.raise_for_status()
            if '自动优选' not in {m['id'] for m in models.json()['data']}:
                parser.error('This Key does not expose 自动优选')
            report['catalog'] = [m['id'] for m in models.json()['data']]
            for case in cases:
                print('START', case['id'], 'expected:', case['expected'], flush=True)
                before = set()
                if csrf:
                    before = {r['request_id'] for r in client.get(base+'/api/observability?limit=200').json()['records']}
                with tempfile.TemporaryDirectory(prefix='auto-llm-codex-home-', dir=output) as home_dir, tempfile.TemporaryDirectory(prefix='auto-llm-case-', dir='/var/tmp') as work_dir:
                    home, work = Path(home_dir), Path(work_dir)
                    fixture(work, case.get('fixture'))
                    config = 'model_provider = "auto_llm"\nmodel = "自动优选"\n\n[model_providers.auto_llm]\nname = "Auto LLM"\nbase_url = '+json.dumps(base+'/v1')+'\nmodel_catalog_url = '+json.dumps(base+'/v1/models')+'\nwire_api = "responses"\nexperimental_bearer_token = '+json.dumps(token)+'\n'
                    (home/'config.toml').write_text(config)
                    env = {**os.environ, 'CODEX_HOME': str(home)}
                    started = time.time()
                    try:
                        result = subprocess.run([codex, 'exec', '--strict-config', '--ephemeral', '--skip-git-repo-check', '--sandbox', 'workspace-write', '-C', str(work), case['prompt']], env=env, text=True, capture_output=True, timeout=args.timeout)
                        stdout, stderr, code = result.stdout, result.stderr, result.returncode
                    except subprocess.TimeoutExpired as error:
                        stdout = (error.stdout or b'').decode() if isinstance(error.stdout, bytes) else error.stdout or ''
                        stderr, code = 'Timed out', 'timeout'
                    entry = {**case, 'exit': code, 'duration_seconds': round(time.time()-started, 2)}
                    target = output/case['id']
                    target.mkdir(exist_ok=True)
                    (target/'stdout.txt').write_text(stdout.replace(token, '[REDACTED]'))
                    (target/'stderr.txt').write_text(stderr.replace(token, '[REDACTED]'))
                    shutil.copytree(work, target/'workspace', dirs_exist_ok=True)
                records = []
                if csrf:
                    records = [r for r in client.get(base+'/api/observability?limit=200').json()['records'] if r['request_id'] not in before and r.get('kind') == 'business' and (key_id is None or r.get('virtual_key_id') == key_id)]
                fields = ('request_id','source','decision_tier','selected_model','upstream_model','provider_id','http_status','outcome','failure_code','classification_attempts')
                entry['routes'] = [{k:r.get(k) for k in fields} for r in records]
                entry['actual_models'] = sorted({r['selected_model'] for r in records if r.get('selected_model')})
                entry['matched_expected'] = case['expected'] in entry['actual_models'] if records else None
                report['cases'].append(entry)
                (output/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
                print('DONE', case['id'], 'exit:', code, 'actual:', entry['actual_models'], 'sources:', sorted({r.get('source') or 'unknown' for r in records}), flush=True)
        finally:
            if csrf:
                client.post(base+'/api/auth/logout', json={}, headers={'X-CSRF-Token': csrf})
    print('Report:', output/'report.json')


if __name__ == '__main__':
    main()
