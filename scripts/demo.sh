#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import fastapi, uvicorn, httpx, dotenv' >/dev/null 2>&1; then
  .venv/bin/pip install -r backend/requirements.txt
fi
if [[ ! -d web/node_modules ]]; then
  npm ci --prefix web --no-audit --no-fund
fi
npm run build --prefix web
demo_host="${DEMO_HOST:-}"
if [[ -z "$demo_host" ]]; then
  demo_host="$(hostname -I | .venv/bin/python -c 'import ipaddress, sys
for value in sys.stdin.read().split():
    address = ipaddress.ip_address(value)
    if address.version == 4 and address.is_private and not address.is_loopback and not address.is_link_local:
        print(address)
        break')"
fi
if [[ -z "$demo_host" ]]; then
  echo '未发现内网 IPv4 地址，请通过 DEMO_HOST 指定监听地址。' >&2
  exit 1
fi
echo "Demo 地址：http://${demo_host}:${DEMO_PORT:-8000}（无鉴权，请仅在可信内网使用）"
exec .venv/bin/python -m uvicorn backend.main:app --host "$demo_host" --port "${DEMO_PORT:-8000}" --no-access-log
