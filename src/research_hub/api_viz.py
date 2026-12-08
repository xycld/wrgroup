"""v0.7 科研可视化与训练监控 REST 路由（CONTRACT.md 第 11 节）。由 api.create_api_router 挂载于 /api 下。

- POST   /api/runs/{run_id}/metrics                批量或单步上报时序指标（201）
- GET    /api/runs/{run_id}/metrics                查询单 Run 训练曲线
- GET    /api/projects/{slug}/metrics/series       多 Run 训练曲线对比（保极值降采样）
- GET    /api/projects/{slug}/metrics/summary      项目含时序曲线的 Run 与指标键概要
- POST   /api/projects/{slug}/media                上传科研图表制品（JSON base64，201）
- GET    /api/projects/{slug}/media                列出项目/Run 科研图表制品
- GET    /api/media/{media_id}/content             读取原始图片二进制（带 ETag 与安全头）
- DELETE /api/media/{media_id}                     删除图表制品（仅 admin 或本人）
- GET    /api/sdk/tracker.py                       下载零依赖单文件训练上报 SDK
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from .api import _get_principal, _get_project_or_404
from .auth import resolve_actor
from .db import ForbiddenError, HubDB, NotFoundError
from .db_viz import DEFAULT_MAX_SERIES_POINTS

_TRACKER_SDK_PATH = Path(__file__).resolve().with_name("tracker.py")


class RunMetricsBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points: list[dict[str, Any]] | None = None
    step: int | None = Field(default=None, ge=0)
    metrics: dict[str, Any] | None = None
    wall_time: float | None = None
    epoch: float | None = None
    sync_latest_summary: bool = True


class MediaCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=256)
    data_base64: str = Field(..., min_length=1)
    filename: str = ""
    content_type: str = ""
    run_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    kind: str = "plot"
    step: int | None = Field(default=None, ge=0)
    caption: str = ""
    tags: list[str] = Field(default_factory=list)
    created_by: str = ""


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ForbiddenError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _parse_csv_ints(raw: str | None, field_name: str) -> list[int] | None:
    if raw is None or not raw.strip():
        return None
    out: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        if not s.isdigit() or int(s) < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"参数 {field_name} 包含非法正整数: {s!r}",
            )
        val = int(s)
        if val not in out:
            out.append(val)
    return out


def _parse_csv_strings(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts or None


def create_viz_router(get_db: Callable[[], HubDB]) -> APIRouter:
    router = APIRouter()

    # ---------- 训练时序曲线 ----------

    @router.post("/runs/{run_id}/metrics", status_code=status.HTTP_201_CREATED)
    def log_run_metrics(run_id: int, payload: RunMetricsBatchCreate) -> dict[str, Any]:
        points: list[dict[str, Any]]
        if payload.points is not None:
            points = payload.points
        elif payload.step is not None and payload.metrics is not None:
            entry: dict[str, Any] = {"step": payload.step, "metrics": payload.metrics}
            if payload.wall_time is not None:
                entry["wall_time"] = payload.wall_time
            if payload.epoch is not None:
                entry["epoch"] = payload.epoch
            points = [entry]
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请提供 points 列表，或同时提供 step 与 metrics",
            )
        try:
            return get_db().log_run_metrics(
                run_id,
                points,
                sync_latest_summary=payload.sync_latest_summary,
            )
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/runs/{run_id}/metrics")
    def get_single_run_metrics(
        run_id: int,
        keys: str | None = Query(default=None),
        max_points: int = Query(default=DEFAULT_MAX_SERIES_POINTS, ge=2, le=5000),
    ) -> dict[str, Any]:
        db = get_db()
        run = db.get_run(run_id)
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"run not found: {run_id}",
            )
        try:
            return db.get_run_series(
                int(run["project_id"]),
                [run_id],
                keys=_parse_csv_strings(keys),
                max_points=max_points,
            )
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/metrics/summary")
    def get_project_metrics_summary(slug: str) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_project_series_summary(int(project["id"]))
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/metrics/series")
    def get_project_metrics_series(
        slug: str,
        run_ids: str | None = Query(default=None),
        keys: str | None = Query(default=None),
        max_points: int = Query(default=DEFAULT_MAX_SERIES_POINTS, ge=2, le=5000),
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        parsed_runs = _parse_csv_ints(run_ids, "run_ids")
        parsed_keys = _parse_csv_strings(keys)
        try:
            return db.get_run_series(
                int(project["id"]),
                parsed_runs,
                keys=parsed_keys,
                max_points=max_points,
            )
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    # ---------- 科研图表 / 媒体制品 ----------

    @router.post("/projects/{slug}/media", status_code=status.HTTP_201_CREATED)
    def upload_media(request: Request, slug: str, payload: MediaCreate) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        fields = payload.model_dump()
        fields["created_by"] = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_media(int(project["id"]), **fields)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/media")
    def list_media(
        slug: str,
        run_id: int | None = Query(default=None, ge=1),
        kind: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_media(
                int(project["id"]),
                run_id=run_id,
                kind=kind or None,
                tag=tag or None,
                limit=limit,
            )
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/media/{media_id}/content")
    def get_media_content(request: Request, media_id: int) -> Response:
        try:
            meta, content = get_db().get_media_content(media_id)
        except NotFoundError as exc:
            raise _http_error(exc) from exc

        etag = f'"{meta["sha256"]}"'
        headers = {
            "ETag": etag,
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        }
        if meta["mime_type"] == "image/svg+xml":
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"

        if request.headers.get("if-none-match", "").strip() == etag:
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
        return Response(content=content, media_type=meta["mime_type"], headers=headers)

    @router.delete("/media/{media_id}")
    def delete_media(request: Request, media_id: int) -> dict[str, Any]:
        principal = _get_principal(request)
        try:
            return get_db().delete_media(
                media_id,
                actor_username=principal.username,
                is_admin=(principal.role == "admin"),
            )
        except (NotFoundError, ForbiddenError, ValueError) as exc:
            raise _http_error(exc) from exc

    # ---------- 零依赖训练上报 SDK 下载 ----------

    @router.get("/sdk/tracker.py")
    def download_tracker_sdk() -> Response:
        if not _TRACKER_SDK_PATH.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="tracker.py not found"
            )
        return Response(
            content=_TRACKER_SDK_PATH.read_text(encoding="utf-8"),
            media_type="text/x-python; charset=utf-8",
            headers={
                "Content-Disposition": 'inline; filename="tracker.py"',
                "Cache-Control": "no-cache",
            },
        )

    return router
