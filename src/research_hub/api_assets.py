"""v0.6 REST 路由（assets 模块，CONTRACT.md 第 10 节）。由 api.create_api_router 挂载于 /api 下，继承同一三轨鉴权。

科研资产库（数据集 / 模型权重 / 代码仓库）：
- GET    /api/projects/{slug}/assets（?kind=&status=）
- POST   /api/projects/{slug}/assets（201）
- PATCH  /api/assets/{asset_id}
- DELETE /api/assets/{asset_id}
写操作的 EventBus("assets") 广播由数据层变更钩子在提交后自动完成。
"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from .api import _get_principal, _get_project_or_404
from .auth import resolve_actor
from .db import HubDB, NotFoundError

# kind / status 用 str 而非 Literal：非法取值由数据层抛 ValueError 统一映射为 400（而非 422）


class AssetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    name: str = Field(..., min_length=1, max_length=256)
    version: str = ""
    status: str = "ready"
    storage_uri: str = ""
    size_human: str = ""
    sha256_or_commit: str = ""
    source_run_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    metadata: dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    created_by: str = ""


class AssetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str | None = None
    name: str | None = Field(default=None, min_length=1, max_length=256)
    version: str | None = None
    status: str | None = None
    storage_uri: str | None = None
    size_human: str | None = None
    sha256_or_commit: str | None = None
    source_run_id: int | None = Field(default=None, ge=1, le=2**63 - 1)  # 显式传 null 即解除与来源 Run 的关联
    metadata: dict[str, Any] | None = None
    description: str | None = None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def create_assets_router(get_db: Callable[[], HubDB]) -> APIRouter:
    router = APIRouter()

    @router.get("/projects/{slug}/assets")
    def list_assets(
        slug: str,
        kind: str | None = Query(default=None),
        asset_status: str | None = Query(default=None, alias="status"),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_assets(project["id"], kind=kind or None, status=asset_status or None)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.post("/projects/{slug}/assets", status_code=status.HTTP_201_CREATED)
    def create_asset(request: Request, slug: str, payload: AssetCreate) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        fields = payload.model_dump()
        fields["created_by"] = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_asset(project["id"], **fields)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.patch("/assets/{asset_id}")
    def update_asset(asset_id: int, payload: AssetUpdate) -> dict[str, Any]:
        try:
            return get_db().update_asset(asset_id, **payload.model_dump(exclude_unset=True))
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.delete("/assets/{asset_id}")
    def delete_asset(request: Request, asset_id: int) -> dict[str, Any]:
        db = get_db()
        existing = db.get_asset(asset_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"资产不存在: {asset_id}"
            )
        principal = _get_principal(request)
        if principal is not None and principal.role != "admin":
            if existing.get("created_by") != principal.username:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅管理员或资产创建者本人可删除该科研资产",
                )
        try:
            return db.delete_asset(asset_id)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    return router
