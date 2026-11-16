#!/bin/sh
# Stable launcher; the selected release owns its runtime. No shell environment sourcing.
set -eu
ROOT="${AUTO_LLM_INSTALL_ROOT:?AUTO_LLM_INSTALL_ROOT is required}"
RELEASE="$(readlink -f "$ROOT/.deploy/current")"
case "$RELEASE" in "$ROOT"/.deploy/releases/*) ;; *) echo invalid_release >&2; exit 1;; esac
cd "$RELEASE"
PYTHON="$RELEASE/.venv/bin/python"
test -x "$PYTHON" || { echo release_runtime_missing >&2; exit 1; }
exec "$PYTHON" -m uvicorn backend.main:app \
  --host "${AUTO_LLM_LISTEN_HOST:-10.188.0.98}" --port "${AUTO_LLM_LISTEN_PORT:-8000}" \
  --no-access-log --proxy-headers \
  --forwarded-allow-ips="${AUTO_LLM_TRUSTED_PROXY:-10.188.0.97}"
