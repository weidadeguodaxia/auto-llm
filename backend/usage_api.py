"""Usage administration, isolated from virtual-key authorization."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import sqlite3
from backend.price_feed import display_prices
import time
from typing import Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from backend.price_feed import fetch_prices
from backend.usage import PriceReplayError


class ClearUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["清空请求记录"]
    before: float


def build_usage_router(main):
    router = APIRouter(prefix="/api/usage", dependencies=[Depends(main.require_managed_admin)])
    sync_lock = asyncio.Lock()

    @router.get("")
    def usage(start: float | None = Query(default=None, ge=0, le=253402300799, allow_inf_nan=False),
              end: float | None = Query(default=None, ge=0, le=253402300799, allow_inf_nan=False),
              status: str = Query(default="all", pattern=r"^(all|success|errors|4xx|5xx|[1-5][0-9]{2})$"),
              search: str = Query(default="", max_length=200), model: str = Query(default="", max_length=512),
              key_id: str = Query(default="", max_length=120), endpoint: str = Query(default="", max_length=256),
              request_type: Literal["", "stream", "sync"] = "", page: int = Query(default=1, ge=1, le=10000000),
              page_size: int = Query(default=50, ge=1, le=500)):
        now = time.time()
        start = now - 86400 if start is None else start
        end = now if end is None else end
        if start > end:
            raise HTTPException(422, "开始时间不能晚于结束时间")
        try:
            return main._usage_store().query(start=start, end=end, status=status, search=search, model=model,
                key_id=key_id, endpoint=endpoint, request_type=request_type, page=page, page_size=page_size)
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "使用统计存储暂不可用") from None

    @router.get("/prices")
    def prices():
        try:
            return {"prices": display_prices(main._usage_store().prices())}
        except (OSError, sqlite3.Error, ValueError):
            raise HTTPException(503, "价格存储暂不可用") from None

    @router.post("/prices/sync")
    async def sync_prices():
        if sync_lock.locked():
            raise HTTPException(409, "价格同步正在进行")
        async with sync_lock:
            try:
                async with asyncio.timeout(25):
                    document = await fetch_prices()
            except Exception:
                # A network/schema failure never reaches the snapshot transaction.
                raise HTTPException(502, "同步官方价格失败，已保留上次价格；请稍后重试") from None
            try:
                snapshot = await anyio.to_thread.run_sync(lambda: main._usage_store().save_prices(document))
                return {"prices": display_prices(snapshot)}
            except PriceReplayError:
                raise HTTPException(409, "价格目录过旧或版本冲突，已保留上次价格") from None
            except (OSError, sqlite3.Error, ValueError, TypeError):
                raise HTTPException(503, "价格存储暂不可用") from None

    @router.delete("")
    def clear_usage(payload: ClearUsage):
        import math
        if not math.isfinite(payload.before) or not 0 <= payload.before <= time.time():
            raise HTTPException(422, "清空截止时间无效")
        try:
            removed = main._usage_store().clear(payload.before)
            return {"removed": removed, "cleared_at": datetime.now(timezone.utc).isoformat()}
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "清空失败，统计存储暂不可用") from None

    return router
