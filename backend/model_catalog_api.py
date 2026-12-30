"""Administrator-only refresh of public model capabilities; no model inference."""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Response

from backend.model_catalog import (
    CATALOG_URL,
    DEFAULT_FALLBACK_CONTEXT_WINDOW,
    DEFAULT_MAX_CONTEXT_WINDOW,
    SYNC_SECONDS,
    CatalogSyncBusy,
)

logger = logging.getLogger(__name__)


def build_model_catalog_router(main):
    router = APIRouter(prefix="/api/model-catalog", dependencies=[Depends(main.require_managed_admin)])

    def status():
        catalog = main._model_catalog()
        return {
            "source": CATALOG_URL,
            "synced_at": catalog.document["synced_at"],
            "model_count": len(catalog.document["models"]),
            "syncing": catalog.syncing,
            "auto_sync_enabled": os.environ.get("AUTO_LLM_MODEL_SYNC_ENABLED", "true").lower() != "false",
            "refresh_interval_seconds": SYNC_SECONDS,
            "default_max_context_window": DEFAULT_MAX_CONTEXT_WINDOW,
            "default_fallback_context_window": DEFAULT_FALLBACK_CONTEXT_WINDOW,
            "context_windows": catalog.context_windows(),
        }

    @router.get("")
    def get_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return status()

    @router.post("/sync")
    async def sync(response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            await main._model_catalog().sync()
        except CatalogSyncBusy:
            raise HTTPException(409, "模型能力正在更新，请稍后查看结果") from None
        except Exception as exc:
            # Preserve the last valid snapshot; never reflect network bodies or paths.
            logger.warning("model_catalog_manual_sync_failed error_type=%s", type(exc).__name__)
            raise HTTPException(502, "更新模型能力失败，已保留上次能力数据；请稍后重试") from None
        return status()

    return router
