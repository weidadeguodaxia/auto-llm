"""Drain admission and track complete ASGI lifetimes, including streamed responses."""
from __future__ import annotations

import asyncio
import os
import time

from fastapi.responses import JSONResponse

from backend.update_state import UpdateState, UpdateError, atomic_json, install_root, read_json


class UpdateGate:
    def __init__(self):
        self.active = 0

    def directory(self):
        root = install_root()
        return UpdateState(root).directory if root else None

    def request(self):
        directory = self.directory()
        if not directory:
            return {}
        return (read_json(directory / "drain.json", {})
                or read_json(directory / "boundary.json", {}))

    async def report(self):
        while True:
            directory = self.directory()
            if directory:
                try:
                    request = self.request()
                    if request:
                        atomic_json(directory / "drained.json", {
                            "id": request["id"], "pid": os.getpid(),
                            "active": self.active, "at": time.time(),
                        })
                except (OSError, UpdateError, KeyError):
                    # Missing acknowledgment prevents the updater from stopping service.
                    pass
            await asyncio.sleep(0.5)


class UpdateGateMiddleware:
    def __init__(self, app, gate):
        self.app, self.gate = app, gate

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        exempt = (path in {"/health", "/health/version", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
                  or path == "/api/updates" or path.startswith("/api/updates/"))
        tracked = scope["type"] == "http" and (path.startswith("/v1/") or path.startswith("/api/")) and not exempt
        if not tracked:
            return await self.app(scope, receive, send)
        try:
            draining = bool(self.gate.request())
        except UpdateError:
            draining = True
        if draining:
            # Fixed anonymous, read-only authorization probes can be verified
            # without reopening business admission during final acceptance.
            headers = {key.lower(): value for key, value in scope.get("headers", [])}
            if (scope.get("method") == "GET" and path in {"/api/config", "/v1/models"}
                    and b"authorization" not in headers and b"cookie" not in headers):
                return await self.app(scope, receive, send)
            response = JSONResponse({"error": {"code": "update_maintenance",
                                               "message": "服务正在升级，请稍后重试"}},
                                    status_code=503, headers={"Retry-After": "15", "Cache-Control": "no-store"})
            return await response(scope, receive, send)
        self.gate.active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.gate.active -= 1
