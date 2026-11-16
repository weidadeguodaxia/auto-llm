"""Administrator-only online update API; the separate updater executes jobs."""
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from backend.update_state import UpdateState, UpdateError, install_root, disabled_snapshot
from backend.update_source import ReleaseSource


class InstallUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$", max_length=40)
    confirm: Literal["升级且不备份"]


def build_update_router(main):
    router = APIRouter(prefix="/api/updates", dependencies=[Depends(main.require_managed_admin)])

    def state():
        root = install_root()
        if root is None:
            raise UpdateError("updater_not_configured")
        return UpdateState(root)

    def failure(error):
        return HTTPException(409 if error.code in {
            "update_busy", "downgrade_forbidden", "check_required"} else 503,
            detail={"code": error.code, "message": "更新操作未完成，请检查更新器配置或稍后重试"})

    @router.get("")
    def status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            return state().snapshot() if install_root() else disabled_snapshot()
        except UpdateError as error:
            raise failure(error) from None

    @router.post("/check")
    def check():
        try:
            current = state()
            with current.lock("check"):
                manifest, _, _, _ = ReleaseSource(current.root).release()
                current.set_latest(manifest)
            return current.snapshot()
        except UpdateError as error:
            raise failure(error) from None

    @router.post("/install", status_code=202)
    def install(payload: InstallUpdate):
        try:
            current = state()
            snapshot = current.snapshot()
            if not snapshot["configured"] or not snapshot["updater_online"]:
                raise UpdateError("updater_unavailable")
            return current.enqueue(payload.version)
        except UpdateError as error:
            raise failure(error) from None

    return router
