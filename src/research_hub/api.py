"""Research Hub REST API 路由定义（挂载于 /api 前缀下）。"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from .auth import AuthPrincipal, resolve_actor
from .db import (
    ConflictError,
    HubDB,
    NotFoundError,
    TaskBlockedError,
    VersionConflictError,
)
from .models import (
    AdminTokenIssue,
    AdminUserCreate,
    AdminUserUpdate,
    CheckpointCreate,
    CheckpointSignoff,
    CheckpointUpdate,
    DocCommentCreate,
    DocCommentUpdate,
    DocUpsert,
    FeedbackCreate,
    FeedbackUpdate,
    FindingCreate,
    FindingUpdate,
    HypothesisCreate,
    HypothesisUpdate,
    ProjectCreate,
    RQCreate,
    RQUpdate,
    RunCreate,
    RunUpdate,
    TaskClaimRequest,
    TaskCreate,
    TaskUpdate,
)


def _get_principal(request: Request) -> AuthPrincipal | None:
    principal = getattr(request.state, "principal", None)
    if isinstance(principal, AuthPrincipal):
        return principal
    if isinstance(principal, dict):
        return AuthPrincipal(**principal)
    return None


def _require_admin(request: Request) -> AuthPrincipal:
    principal = _get_principal(request)
    if principal is None or principal.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="admin role required",
        )
    return principal


def _get_project_or_404(db: HubDB, slug: str) -> dict[str, Any]:
    project = db.get_project_by_slug(slug)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"project not found: {slug}",
        )
    return project


def _parse_run_ids(raw: str | None) -> list[int] | None:
    if raw is None or not raw.strip():
        return None
    result: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            result.append(int(token))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"invalid run_ids parameter: {raw}",
            ) from exc
    return result


def create_api_router(
    get_db: Callable[[], HubDB],
    *,
    playground_sessions: Any = None,
) -> APIRouter:
    """构造全部 /api/* REST 路由。"""
    router = APIRouter()

    # ---------- Identity & Admin User/Token Management ----------

    @router.get("/me")
    @router.get("/whoami")
    def get_me(request: Request) -> dict[str, Any]:
        principal = _get_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return dict(principal)

    def _iter_app_routes(routes: Any, prefix: str = "") -> Any:
        """递归展开 FastAPI 路由树（兼容扁平 APIRoute 与新版 _IncludedRouter 嵌套节点）。"""
        for route in routes:
            inc_ctx = getattr(route, "include_context", None)
            orig = getattr(route, "original_router", None)
            if inc_ctx is not None and orig is not None:
                sub_prefix = prefix + str(getattr(inc_ctx, "prefix", "") or "")
                yield from _iter_app_routes(getattr(orig, "routes", ()), sub_prefix)
                continue
            path = getattr(route, "path", None)
            if path is not None:
                yield prefix + str(path), route

    @router.get("/routes")
    def list_api_routes(request: Request) -> dict[str, Any]:
        """返回平台可用路由清单（需鉴权），帮助脚本与 Agent 快速定位接口，避免盲猜 404。"""
        principal = _get_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        seen: set[tuple[str, str]] = set()
        items: list[dict[str, str]] = []
        for path, route in _iter_app_routes(request.app.routes):
            methods = getattr(route, "methods", None)
            if not path or not methods:
                continue
            if not (
                path == "/health"
                or path.startswith("/api/")
                or path == "/mcp"
                or path.startswith("/git/")
                or path.startswith("/play/")
            ):
                continue
            if getattr(route, "include_in_schema", True) is False:
                continue
            summary = str(getattr(route, "summary", None) or getattr(route, "name", "") or "")
            for m in sorted(methods):
                if m in ("HEAD", "OPTIONS"):
                    continue
                key = (m, path)
                if key in seen:
                    continue
                seen.add(key)
                items.append({"method": m, "path": path, "name": summary})
        items.sort(key=lambda r: (r["path"], r["method"]))
        return {
            "count": len(items),
            "hint": "优先使用 MCP（POST /mcp）；REST 接口均挂载于 /api/* 下，需携带 Authorization: Bearer <token>。",
            "routes": items,
        }

    @router.get("/admin/mcp-stats")
    def admin_mcp_stats(
        request: Request,
        window_sec: int = Query(default=300, ge=10, le=3600),
    ) -> dict[str, Any]:
        """查看最近窗口内 MCP 调用频次、错误率与疑似空转告警（仅管理员）。"""
        _require_admin(request)
        from .mcp_server import get_mcp_stats

        return get_mcp_stats(window_sec=window_sec)

    @router.get("/admin/users")
    def admin_list_users(request: Request) -> list[dict[str, Any]]:
        _require_admin(request)
        return get_db().list_users()

    @router.post("/admin/users", status_code=status.HTTP_201_CREATED)
    def admin_create_user(
        request: Request, payload: AdminUserCreate
    ) -> dict[str, Any]:
        _require_admin(request)
        db = get_db()
        try:
            user = db.create_user(
                username=payload.username,
                display_name=payload.display_name,
                role=payload.role,
            )
        except ConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        token_obj: dict[str, Any] | None = None
        if payload.issue_token:
            token_obj = db.issue_user_token(user["id"], label=payload.token_label)
            refreshed = db.get_user(user["id"])
            if refreshed is not None:
                user = refreshed
        return {"user": user, "token": token_obj}

    @router.patch("/admin/users/{user_id}")
    def admin_update_user(
        request: Request, user_id: int, payload: AdminUserUpdate
    ) -> dict[str, Any]:
        _require_admin(request)
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_user(user_id, **fields)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post(
        "/admin/users/{user_id}/tokens", status_code=status.HTTP_201_CREATED
    )
    def admin_issue_token(
        request: Request,
        user_id: int,
        payload: AdminTokenIssue = Body(default_factory=AdminTokenIssue),
    ) -> dict[str, Any]:
        _require_admin(request)
        try:
            return get_db().issue_user_token(user_id, label=payload.label)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    @router.delete("/admin/tokens/{token_id}")
    def admin_revoke_token(request: Request, token_id: int) -> dict[str, Any]:
        _require_admin(request)
        try:
            return get_db().revoke_user_token(token_id)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    # ---------- Projects & Lab Brief ----------

    @router.get("/projects")
    def list_projects() -> list[dict[str, Any]]:
        return get_db().list_projects()

    @router.post("/projects", status_code=status.HTTP_201_CREATED)
    def create_project(payload: ProjectCreate) -> dict[str, Any]:
        try:
            return get_db().create_project(
                slug=payload.slug,
                name=payload.name,
                description=payload.description,
                repo_path=payload.repo_path,
            )
        except ConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    @router.get("/projects/{slug}/brief")
    def get_project_brief(
        slug: str,
        compact: bool = Query(default=False),
        max_best_metrics: int = Query(default=12, ge=1, le=200),
    ) -> dict[str, Any]:
        try:
            return get_db().get_lab_brief(
                slug,
                compact=compact,
                max_best_metrics=max_best_metrics,
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

    # ---------- Research Questions & Hypotheses ----------

    @router.get("/projects/{slug}/rqs")
    def list_rqs(slug: str) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        return db.list_rqs(project["id"])

    @router.post("/projects/{slug}/rqs", status_code=status.HTTP_201_CREATED)
    def create_rq(request: Request, slug: str, payload: RQCreate) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_rq(
                project_id=project["id"],
                code=payload.code,
                title=payload.title,
                description=payload.description,
                status=payload.status,
                created_by=actor,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.patch("/rqs/{rq_id}")
    def update_rq(rq_id: int, payload: RQUpdate) -> dict[str, Any]:
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_rq(rq_id, **fields)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/projects/{slug}/hypotheses", status_code=status.HTTP_201_CREATED)
    def create_hypothesis(
        request: Request, slug: str, payload: HypothesisCreate
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.updated_by)
        try:
            return db.create_hypothesis(
                project_id=project["id"],
                rq_id=payload.rq_id,
                code=payload.code,
                statement=payload.statement,
                prediction=payload.prediction,
                status=payload.status,
                updated_by=actor,
                evidence_summary=payload.evidence_summary,
                evidence_run_ids=payload.evidence_run_ids,
                falsification_criteria=payload.falsification_criteria,
                confidence=payload.confidence,
                critique=payload.critique,
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.patch("/hypotheses/{hyp_id}")
    def update_hypothesis(
        request: Request, hyp_id: int, payload: HypothesisUpdate
    ) -> dict[str, Any]:
        fields = payload.model_dump(exclude_unset=True)
        fields["updated_by"] = resolve_actor(
            _get_principal(request), fields.get("updated_by")
        )
        try:
            return get_db().update_hypothesis(hyp_id, **fields)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ---------- Experiment Runs ----------

    @router.get("/projects/{slug}/runs")
    def list_runs(
        slug: str,
        hypothesis_id: int | None = Query(default=None),
        exp_group: str | None = Query(default=None),
        run_status: str | None = Query(default=None, alias="status"),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_runs(
                project["id"],
                hypothesis_id=hypothesis_id,
                exp_group=exp_group,
                status=run_status,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/projects/{slug}/runs", status_code=status.HTTP_201_CREATED)
    def create_run(request: Request, slug: str, payload: RunCreate) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_run(
                project_id=project["id"],
                name=payload.name,
                exp_group=payload.exp_group,
                hypothesis_id=payload.hypothesis_id,
                config=payload.config,
                git_commit=payload.git_commit,
                gpuhub_job_id=(
                    payload.external_job_id
                    if payload.external_job_id is not None
                    else payload.gpuhub_job_id
                ),
                status=payload.status,
                metrics=payload.metrics,
                artifact_paths=payload.artifact_paths,
                notes=payload.notes,
                created_by=actor,
                parent_run_id=payload.parent_run_id,
                delta_summary=payload.delta_summary,
                seed=payload.seed,
                verdict=payload.verdict,
                verdict_reason=payload.verdict_reason,
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.get("/projects/{slug}/runs/compare")
    def compare_runs(
        slug: str,
        hypothesis_id: int | None = Query(default=None),
        run_ids: str | None = Query(default=None),
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        parsed_ids = _parse_run_ids(run_ids)
        return db.compare_runs(
            project["id"],
            hypothesis_id=hypothesis_id,
            run_ids=parsed_ids,
        )

    @router.patch("/runs/{run_id}")
    def update_run(run_id: int, payload: RunUpdate) -> dict[str, Any]:
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_run(run_id, **fields)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ---------- Tasks ----------

    @router.get("/projects/{slug}/tasks")
    def list_tasks(
        slug: str,
        task_status: str | None = Query(default=None, alias="status"),
        ready_only: bool = Query(default=False),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_tasks(
                project["id"],
                status=task_status,
                ready_only=ready_only,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/projects/{slug}/tasks", status_code=status.HTTP_201_CREATED)
    def create_task(request: Request, slug: str, payload: TaskCreate) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_task(
                project_id=project["id"],
                title=payload.title,
                description=payload.description,
                rq_id=payload.rq_id,
                priority=payload.priority,
                assignee=payload.assignee,
                reviewer=payload.reviewer,
                files=payload.files,
                depends_on=payload.depends_on,
                created_by=actor,
                status=payload.status,
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/tasks/{task_id}/claim")
    def claim_task(
        request: Request,
        task_id: int,
        payload: TaskClaimRequest = Body(default_factory=TaskClaimRequest),
    ) -> Any:
        assignee = resolve_actor(_get_principal(request), payload.assignee)
        try:
            return get_db().claim_task(task_id, assignee)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except TaskBlockedError as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": "task_blocked",
                    "unmet_deps": exc.unmet_deps,
                },
            )
        except ValueError as exc:
            msg = str(exc)
            if msg == "task_blocked" or msg.startswith("task_not_claimable"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=msg
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=msg
            ) from exc

    @router.patch("/tasks/{task_id}")
    def update_task(task_id: int, payload: TaskUpdate) -> dict[str, Any]:
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_task(task_id, **fields)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ---------- Docs & Comments ----------

    @router.get("/projects/{slug}/docs")
    def list_docs(slug: str) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        return db.list_docs(project["id"])

    @router.get("/projects/{slug}/docs/{slug_doc}")
    def get_doc(slug: str, slug_doc: str) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        doc = db.get_doc(project["id"], slug_doc)
        if doc is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"doc not found: {slug_doc}",
            )
        return doc

    @router.put("/projects/{slug}/docs/{slug_doc}")
    def upsert_doc(
        request: Request, slug: str, slug_doc: str, payload: DocUpsert
    ) -> Any:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.updated_by)
        try:
            return db.upsert_doc(
                project_id=project["id"],
                slug=slug_doc,
                title=payload.title,
                content_md=payload.content_md,
                expected_version=payload.expected_version,
                updated_by=actor,
            )
        except VersionConflictError as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": "version_conflict",
                    "current_version": exc.current_version,
                },
            )

    @router.post("/docs/{doc_id}/comments", status_code=status.HTTP_201_CREATED)
    def add_doc_comment(
        request: Request, doc_id: int, payload: DocCommentCreate
    ) -> dict[str, Any]:
        actor = resolve_actor(_get_principal(request), payload.author)
        try:
            return get_db().add_doc_comment(
                doc_id=doc_id,
                body=payload.body,
                author=actor,
                anchor_quote=payload.anchor_quote,
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    @router.patch("/comments/{comment_id}")
    def resolve_doc_comment(
        comment_id: int, payload: DocCommentUpdate
    ) -> dict[str, Any]:
        try:
            return get_db().resolve_doc_comment(comment_id, status=payload.status)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ---------- Findings ----------

    @router.get("/projects/{slug}/findings")
    def list_findings(
        slug: str,
        rq_id: int | None = Query(default=None),
        kind: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_findings(project["id"], rq_id=rq_id, kind=kind or None)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/projects/{slug}/findings", status_code=status.HTTP_201_CREATED)
    def create_finding(
        request: Request, slug: str, payload: FindingCreate
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.author)
        try:
            return db.create_finding(
                project_id=project["id"],
                title=payload.title,
                summary_md=payload.summary_md,
                author=actor,
                rq_id=payload.rq_id,
                source_ref=payload.source_ref,
                tags=payload.tags,
                kind=payload.kind,
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.patch("/findings/{finding_id}")
    def update_finding(
        request: Request, finding_id: int, payload: FindingUpdate
    ) -> dict[str, Any]:
        db = get_db()
        existing = db.get_finding(finding_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"finding not found: {finding_id}",
            )
        principal = _get_principal(request)
        if principal is not None and principal.role != "admin":
            if existing.get("author") != principal.username:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="仅管理员或发现原作者可勘正编辑该记录",
                )
        try:
            return db.update_finding(
                finding_id, **payload.model_dump(exclude_unset=True)
            )
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ---------- Checkpoints（科研阶段闸门，CONTRACT.md 8.3） ----------

    def _checkpoint_errors(exc: Exception) -> HTTPException:
        if isinstance(exc, NotFoundError):
            return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
        if isinstance(exc, ConflictError):
            return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    @router.get("/projects/{slug}/checkpoints")
    def list_checkpoints(
        slug: str,
        cp_status: str | None = Query(default=None, alias="status"),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_checkpoints(project["id"], status=cp_status or None)
        except ValueError as exc:
            raise _checkpoint_errors(exc) from exc

    @router.post("/projects/{slug}/checkpoints", status_code=status.HTTP_201_CREATED)
    def create_checkpoint(
        request: Request, slug: str, payload: CheckpointCreate
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_checkpoint(
                project_id=project["id"],
                code=payload.code,
                title=payload.title,
                stage=payload.stage,
                description=payload.description,
                gate_criteria=[c.model_dump() for c in payload.gate_criteria],
                status=payload.status,
                linked_rq_ids=payload.linked_rq_ids,
                linked_run_ids=payload.linked_run_ids,
                created_by=actor,
            )
        except (NotFoundError, ValueError) as exc:
            raise _checkpoint_errors(exc) from exc

    @router.patch("/checkpoints/{cp_id}")
    def update_checkpoint(cp_id: int, payload: CheckpointUpdate) -> dict[str, Any]:
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_checkpoint(cp_id, **fields)
        except (NotFoundError, ValueError) as exc:
            raise _checkpoint_errors(exc) from exc

    @router.post("/checkpoints/{cp_id}/signoff")
    def signoff_checkpoint(
        request: Request, cp_id: int, payload: CheckpointSignoff
    ) -> dict[str, Any]:
        principal = _get_principal(request)
        if principal is not None and (
            principal.role == "agent" or principal.auth_type == "agent_token"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="阶段闸门（Checkpoint）签核仅允许人类成员或管理员执行，Agent 不可自行放行",
            )
        actor = resolve_actor(principal, payload.signed_off_by)
        try:
            return get_db().signoff_checkpoint(
                cp_id,
                status=payload.status,
                decision_note=payload.decision_note,
                signed_off_by=actor,
            )
        except (NotFoundError, ValueError) as exc:
            raise _checkpoint_errors(exc) from exc

    # ---------- Tool Feedback & Long-Poll Wakeup ----------

    @router.get("/feedback")
    def list_feedback(
        feedback_status: str | None = Query(default=None, alias="status"),
        severity: str | None = Query(default=None),
        project_slug: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        try:
            return get_db().list_feedback(
                status=feedback_status or None,
                severity=severity or None,
                project_slug=project_slug or None,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/feedback", status_code=status.HTTP_201_CREATED)
    def create_feedback(
        request: Request, payload: FeedbackCreate
    ) -> dict[str, Any]:
        actor = resolve_actor(_get_principal(request), payload.reporter)
        try:
            return get_db().create_feedback(
                title=payload.title,
                tool_name=payload.tool_name,
                description=payload.description,
                severity=payload.severity,
                repro_payload=payload.repro_payload,
                reporter=actor,
                project_slug=payload.project_slug,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # 同步 def 由 FastAPI 放入线程池执行，避免阻塞事件循环；路由顺序必须位于 /feedback/{feedback_id} 之前
    @router.get("/feedback/next")
    def next_open_feedback(
        timeout: float = Query(default=30.0),
    ) -> dict[str, Any]:
        try:
            item = get_db().wait_for_open_feedback(timeout_sec=timeout)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return {"feedback": item}

    @router.get("/feedback/{feedback_id}")
    def get_feedback(feedback_id: int) -> dict[str, Any]:
        item = get_db().get_feedback(feedback_id)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"feedback not found: {feedback_id}",
            )
        return item

    @router.patch("/feedback/{feedback_id}")
    def update_feedback(
        feedback_id: int, payload: FeedbackUpdate
    ) -> dict[str, Any]:
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_feedback(feedback_id, **fields)
        except NotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ---------- v0.6 / v0.7 / v0.8 / v0.9（CONTRACT.md 第 10–13 节）功能模块路由 ----------
    from .api_assets import create_assets_router
    from .api_chat import create_chat_router
    from .api_playground import PlaygroundSessionManager, create_playground_api_router
    from .api_repos import create_repos_api_router
    from .api_team import create_team_router
    from .api_viz import create_viz_router

    router.include_router(create_team_router(get_db))
    router.include_router(create_chat_router(get_db))
    router.include_router(create_assets_router(get_db))
    router.include_router(create_viz_router(get_db))
    router.include_router(
        create_playground_api_router(
            get_db,
            playground_sessions
            if playground_sessions is not None
            else PlaygroundSessionManager(),
        )
    )
    router.include_router(create_repos_api_router(get_db))

    return router
