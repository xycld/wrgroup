"""v0.8 Playground 应用广场 REST API 与受控反代/静态/WebSocket 网关（CONTRACT.md 第 12 节）。

管理路由（由 api.create_api_router 挂载于 /api 下，继承 Bearer 三轨鉴权）：
- GET    /api/projects/{slug}/playgrounds          列出项目 Playground 应用（可选 ?mode=&tag=&probe=true）
- POST   /api/projects/{slug}/playgrounds          注册/上传 Playground 应用（201）
- GET    /api/playgrounds/{playground_id}          查看应用详情
- PATCH  /api/playgrounds/{playground_id}          更新应用配置或覆盖静态包
- DELETE /api/playgrounds/{playground_id}          删除应用并清理静态目录
- GET    /api/playgrounds/{playground_id}/health   单独探活
- POST   /api/playgrounds/{playground_id}/enter    签发 30s 单次消费 ticket

隔离网关（由 app.py 直接挂载于根路径，独立校验路径作用域 HttpOnly Cookie 或本机直连）：
- GET    /play/{project_slug}/{app_slug}/_enter?ticket=...  消费 ticket 下发签名 Cookie 并 302 跳转首页
- ANY    /play/{project_slug}/{app_slug}[/{subpath:path}]   静态托管 / HTTP 全方法流式反代 / 外部重定向
- WS     /play/{project_slug}/{app_slug}[/{subpath:path}]   WebSocket 全双工代理（仅 proxy 模式）
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import mimetypes
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import quote

import httpx
import websockets
from fastapi import APIRouter, HTTPException, Query, Request, Response, WebSocket, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketDisconnect

from .api import _get_principal, _get_project_or_404
from .auth import (
    AuthPrincipal,
    is_trusted_localhost_request,
    load_expected_token,
    localhost_bypass_enabled,
    resolve_actor,
)
from .db import ConflictError, ForbiddenError, HubDB, NotFoundError

PLAY_COOKIE_NAME = "rh_play_sess"
TICKET_TTL_SEC = 30.0
COOKIE_TTL_SEC = 12 * 3600
MAX_PENDING_TICKETS = 4096
PROBE_TIMEOUT_SEC = 0.6
MAX_PROXY_REQUEST_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_STATIC_SANDBOX_CSP = (
    "sandbox allow-scripts allow-forms allow-downloads allow-modals allow-popups"
)


def _request_is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return xfp == "https"


def _static_playground_csp() -> str:
    custom = os.environ.get("RESEARCH_HUB_PLAYGROUND_STATIC_CSP", "").strip()
    return custom or DEFAULT_STATIC_SANDBOX_CSP

_PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_STRIP_REQ_HEADERS = _HOP_BY_HOP_HEADERS | frozenset(
    {
        "authorization",
        "cookie",
        "host",
        "content-length",
        "x-research-hub-user",
        "x-forwarded-prefix",
    }
)


class PlaygroundCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=120)
    mode: str = Field(..., min_length=1, max_length=32)
    description: str = ""
    upstream_port: int | None = None
    upstream_path: str = ""
    external_url: str = ""
    entry_file: str = "index.html"
    health_path: str = "/"
    html_content: str | None = None
    files: dict[str, str] | None = None
    source_run_id: int | None = Field(default=None, ge=1)
    source_asset_id: int | None = Field(default=None, ge=1)
    tags: list[str] = Field(default_factory=list)
    owner_handle: str = ""
    created_by: str = ""


class PlaygroundUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    mode: str | None = None
    upstream_port: int | None = None
    upstream_path: str | None = None
    external_url: str | None = None
    entry_file: str | None = None
    health_path: str | None = None
    html_content: str | None = None
    files: dict[str, str] | None = None
    source_run_id: int | None = Field(default=None, ge=1)
    source_asset_id: int | None = Field(default=None, ge=1)
    tags: list[str] | None = None
    owner_handle: str | None = None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ForbiddenError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    pad = "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode(raw + pad)


class PlaygroundSessionManager:
    """进程内短时 Ticket 与路径作用域 HMAC-SHA256 Cookie 管理器。"""

    def __init__(
        self,
        *,
        explicit_token: str | None = None,
        token_file: str | Path | None = None,
    ) -> None:
        self._explicit_token = explicit_token
        self._token_file = token_file
        self._fallback_secret = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[float, dict[str, Any]]] = {}

    def _signing_key(self) -> bytes:
        # 优先基于服务级 Root Token 单向派生，确保热更新后已登录的 Playground 会话不断线
        root_token = load_expected_token(
            explicit_token=self._explicit_token,
            token_file=self._token_file,
        )
        if root_token:
            return hmac.new(
                root_token.encode("utf-8"),
                b"research-hub:playground-session:v1",
                hashlib.sha256,
            ).digest()
        return self._fallback_secret

    def issue_ticket(
        self,
        *,
        project_slug: str,
        app_slug: str,
        principal: AuthPrincipal,
    ) -> str:
        now = time.monotonic()
        ticket = secrets.token_urlsafe(32)
        payload = {
            "p": project_slug,
            "a": app_slug,
            "u": principal.username,
            "uid": principal.user_id,
            "tid": principal.token_id,
            "at": principal.auth_type,
        }
        with self._lock:
            # 清理过期 ticket
            expired = [k for k, (exp, _) in self._tickets.items() if exp <= now]
            for k in expired:
                self._tickets.pop(k, None)
            if len(self._tickets) >= MAX_PENDING_TICKETS:
                # 淘汰最早过期的项
                oldest_key = min(self._tickets.items(), key=lambda kv: kv[1][0])[0]
                self._tickets.pop(oldest_key, None)
            self._tickets[ticket] = (now + TICKET_TTL_SEC, payload)
        return ticket

    def consume_ticket(
        self, ticket: str, *, project_slug: str, app_slug: str
    ) -> dict[str, Any] | None:
        if not ticket:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._tickets.pop(ticket, None)
        if entry is None:
            return None
        expires_at, payload = entry
        if expires_at <= now:
            return None
        if payload.get("p") != project_slug or payload.get("a") != app_slug:
            return None
        return payload

    def sign_session(self, payload: dict[str, Any]) -> str:
        body = {
            "p": str(payload["p"]),
            "a": str(payload["a"]),
            "u": str(payload["u"]),
            "uid": payload.get("uid"),
            "tid": payload.get("tid"),
            "at": str(payload.get("at") or ""),
            "exp": int(time.time()) + COOKIE_TTL_SEC,
        }
        raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
        encoded = _b64url_encode(raw)
        sig = hmac.new(self._signing_key(), encoded.encode("ascii"), hashlib.sha256).digest()
        return f"{encoded}.{_b64url_encode(sig)}"

    def verify_session(
        self,
        cookie_value: str | None,
        *,
        project_slug: str,
        app_slug: str,
        db: HubDB,
    ) -> tuple[dict[str, Any] | None, bool]:
        """校验签名 Cookie 并实时复核用户/Token 未吊销。

        返回 (payload_or_none, revoked_flag)。
        revoked_flag=True 表示签名正确但 Token 已被吊销或用户已停用（绝不降级放行）。
        """
        if not cookie_value or "." not in cookie_value:
            return None, False
        encoded, sig_b64 = cookie_value.split(".", 1)
        expected_sig = hmac.new(
            self._signing_key(), encoded.encode("ascii"), hashlib.sha256
        ).digest()
        try:
            provided_sig = _b64url_decode(sig_b64)
        except Exception:  # noqa: BLE001
            return None, False
        if not hmac.compare_digest(provided_sig, expected_sig):
            return None, False
        try:
            data = json.loads(_b64url_decode(encoded).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None, False
        if not isinstance(data, dict):
            return None, False
        if data.get("p") != project_slug or data.get("a") != app_slug:
            return None, False
        exp = data.get("exp")
        if not isinstance(exp, int) or exp <= int(time.time()):
            return None, False
        if data.get("at") == "user_token":
            tid = data.get("tid")
            if tid is None or not db.is_user_token_active(int(tid)):
                return None, True
        return data, False


def _authenticate_play_connection(
    conn: HTTPConnection,
    db: HubDB,
    sessions: PlaygroundSessionManager,
    project_slug: str,
    app_slug: str,
) -> dict[str, Any] | None:
    """验证 /play/{project_slug}/{app_slug}/... 的访问身份（支持 HTTP Request 与 WebSocket）。"""
    cookie_val = conn.cookies.get(PLAY_COOKIE_NAME)
    if cookie_val:
        payload, revoked = sessions.verify_session(
            cookie_val,
            project_slug=project_slug,
            app_slug=app_slug,
            db=db,
        )
        if payload is not None:
            return payload
        if revoked:
            return None

    # 无有效 Cookie 时：仅当为受信任的本机直连（且未携带坏 Authorization）放行 local-admin
    if (
        "authorization" not in conn.headers
        and localhost_bypass_enabled()
        and is_trusted_localhost_request(conn)  # type: ignore[arg-type]
    ):
        return {
            "p": project_slug,
            "a": app_slug,
            "u": "local-admin",
            "uid": None,
            "tid": None,
            "at": "localhost_bypass",
        }
    return None


async def _probe_playground(db: HubDB, item: dict[str, Any]) -> dict[str, Any]:
    """轻量探活单个 Playground 应用（external 绝不发起服务端探测）。"""
    mode = item["mode"]
    if mode == "external":
        return {
            "online": None,
            "status": "external",
            "status_code": None,
            "latency_ms": None,
            "detail": "外部链接（由浏览器直连）",
        }
    if mode == "static":
        try:
            db.resolve_static_file(
                int(item["project_id"]),
                str(item["slug"]),
                "",
                entry_file=str(item.get("entry_file") or "index.html"),
            )
            return {
                "online": True,
                "status": "online",
                "status_code": 200,
                "latency_ms": 0,
                "detail": "静态托管就绪",
            }
        except (NotFoundError, ValueError):
            return {
                "online": False,
                "status": "offline",
                "status_code": 404,
                "latency_ms": 0,
                "detail": "静态入口文件缺失",
            }

    port = item.get("upstream_port")
    if not isinstance(port, int):
        return {
            "online": False,
            "status": "offline",
            "status_code": None,
            "latency_ms": None,
            "detail": "未配置上游端口",
        }
    health_path = str(item.get("health_path") or "/")
    url = f"http://127.0.0.1:{port}{health_path}"
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=PROBE_TIMEOUT_SEC,
        ) as client:
            resp = await client.get(url)
        latency_ms = int((time.monotonic() - t0) * 1000)
        is_ok = resp.status_code < 500
        return {
            "online": is_ok,
            "status": "online" if is_ok else "degraded",
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "detail": f"HTTP {resp.status_code}" if is_ok else f"上游返回 {resp.status_code}",
        }
    except httpx.TimeoutException:
        return {
            "online": False,
            "status": "offline",
            "status_code": None,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "detail": "连接超时",
        }
    except httpx.HTTPError:
        return {
            "online": False,
            "status": "offline",
            "status_code": None,
            "latency_ms": None,
            "detail": f"本机端口 {port} 未启动",
        }


def _build_upstream_target_path(upstream_path: str, subpath: str) -> str:
    prefix = (upstream_path or "").rstrip("/")
    sub = (subpath or "").lstrip("/")
    if not sub:
        return f"{prefix}/" if prefix else "/"
    return f"{prefix}/{sub}"


def _scope_set_cookie(raw_cookie: str, play_prefix: str) -> str:
    """将上游 Set-Cookie 的作用域收束到当前应用前缀 /play/{project}/{slug}/，避免串味其他应用。"""
    parts = [p.strip() for p in raw_cookie.split(";") if p.strip()]
    if not parts:
        return raw_cookie
    kept = [parts[0]]
    for attr in parts[1:]:
        low = attr.lower()
        if low.startswith("path=") or low.startswith("domain="):
            continue
        kept.append(attr)
    kept.append(f"Path={play_prefix}/")
    return "; ".join(kept)


def _rewrite_redirect_location(
    location: str,
    *,
    play_prefix: str,
    upstream_path: str,
) -> str:
    """将上游相对根路径 Location（如 /room/1）重写到 /play/{project}/{slug}/room/1。"""
    if not location.startswith("/") or location.startswith("//"):
        return location
    if location == play_prefix or location.startswith(play_prefix + "/"):
        return location
    up_prefix = (upstream_path or "").rstrip("/")
    if up_prefix and (location == up_prefix or location.startswith(up_prefix + "/")):
        tail = location[len(up_prefix) :]
        return f"{play_prefix}{tail or '/'}"
    return f"{play_prefix}{location}"


def _render_gateway_error_page(title: str, heading: str, message: str, status_code: int) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_heading = html.escape(heading)
    safe_msg = html.escape(message)
    body = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title} - Research Hub Playground</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
background:#f6f7f9;color:#1f2430;padding:24px;box-sizing:border-box}}
.card{{max-width:460px;width:100%;background:#ffffff;border-radius:16px;padding:28px 28px 24px;
box-shadow:0 8px 30px rgba(15,23,42,.07)}}
h1{{margin:0 0 10px;font-size:18px;font-weight:600}}
p{{margin:0 0 20px;font-size:14px;line-height:1.6;color:#525d73}}
button{{border:0;border-radius:10px;background:#2563eb;color:#fff;padding:9px 16px;
font-size:13px;font-weight:500;cursor:pointer}}
button:hover{{background:#1d4ed8}}
</style>
</head>
<body>
<div class="card">
  <h1>{safe_heading}</h1>
  <p>{safe_msg}</p>
  <button type="button" onclick="location.reload()">重新连接</button>
</div>
</body>
</html>"""
    return HTMLResponse(content=body, status_code=status_code)


def _guess_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    overrides = {
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".wasm": "application/wasm",
        ".webp": "image/webp",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".ico": "image/x-icon",
        ".woff2": "font/woff2",
        ".woff": "font/woff",
        ".txt": "text/plain; charset=utf-8",
    }
    if ext in overrides:
        return overrides[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def create_playground_api_router(
    get_db: Callable[[], HubDB],
    sessions: PlaygroundSessionManager,
) -> APIRouter:
    """挂载在 /api 下的 Playground 管理路由。"""
    router = APIRouter()

    @router.get("/projects/{slug}/playgrounds")
    async def list_playgrounds(
        slug: str,
        mode: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        probe: bool = Query(default=False),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            items = db.list_playgrounds(
                int(project["id"]),
                mode=mode or None,
                tag=tag or None,
            )
        except ValueError as exc:
            raise _http_error(exc) from exc
        if probe and items:
            health_list = await asyncio.gather(
                *(_probe_playground(db, it) for it in items)
            )
            for item, h in zip(items, health_list, strict=True):
                item["health"] = h
        return items

    @router.post("/projects/{slug}/playgrounds", status_code=status.HTTP_201_CREATED)
    def create_playground(
        request: Request, slug: str, payload: PlaygroundCreate
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        principal = _get_principal(request)
        actor = resolve_actor(principal, payload.created_by)
        actor_username = principal.username if principal is not None else actor
        is_admin = principal is not None and principal.role == "admin"
        try:
            return db.create_playground(
                int(project["id"]),
                slug=payload.slug,
                title=payload.title,
                mode=payload.mode,
                description=payload.description,
                upstream_port=payload.upstream_port,
                upstream_path=payload.upstream_path,
                external_url=payload.external_url,
                entry_file=payload.entry_file,
                health_path=payload.health_path,
                html_content=payload.html_content,
                files=payload.files,
                source_run_id=payload.source_run_id,
                source_asset_id=payload.source_asset_id,
                tags=payload.tags,
                owner_handle=payload.owner_handle,
                created_by=actor,
                actor_username=actor_username,
                is_admin=is_admin,
            )
        except (NotFoundError, ForbiddenError, ConflictError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/playgrounds/{playground_id}")
    def get_playground(playground_id: int) -> dict[str, Any]:
        item = get_db().get_playground(playground_id)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Playground 应用不存在: {playground_id}",
            )
        return item

    @router.patch("/playgrounds/{playground_id}")
    def update_playground(
        request: Request, playground_id: int, payload: PlaygroundUpdate
    ) -> dict[str, Any]:
        principal = _get_principal(request)
        actor_username = principal.username if principal is not None else ""
        is_admin = principal is not None and principal.role == "admin"
        fields = payload.model_dump(exclude_unset=True)
        try:
            return get_db().update_playground(
                playground_id,
                actor_username=actor_username,
                is_admin=is_admin,
                **fields,
            )
        except (NotFoundError, ForbiddenError, ConflictError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.delete("/playgrounds/{playground_id}")
    def delete_playground(request: Request, playground_id: int) -> dict[str, Any]:
        principal = _get_principal(request)
        actor_username = principal.username if principal is not None else ""
        is_admin = principal is not None and principal.role == "admin"
        try:
            return get_db().delete_playground(
                playground_id,
                actor_username=actor_username,
                is_admin=is_admin,
            )
        except (NotFoundError, ForbiddenError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/playgrounds/{playground_id}/health")
    async def playground_health(playground_id: int) -> dict[str, Any]:
        db = get_db()
        item = db.get_playground(playground_id)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Playground 应用不存在: {playground_id}",
            )
        health = await _probe_playground(db, item)
        return {"id": item["id"], "slug": item["slug"], "mode": item["mode"], **health}

    @router.post("/playgrounds/{playground_id}/enter")
    def enter_playground(request: Request, playground_id: int) -> dict[str, Any]:
        db = get_db()
        item = db.get_playground(playground_id)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Playground 应用不存在: {playground_id}",
            )
        if item["mode"] == "external":
            return {
                "mode": "external",
                "enter_url": item["external_url"],
                "play_url": item["external_url"],
            }
        principal = _get_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )
        ticket = sessions.issue_ticket(
            project_slug=item["project_slug"],
            app_slug=item["slug"],
            principal=principal,
        )
        enter_url = (
            f"/play/{quote(item['project_slug'], safe='')}"
            f"/{quote(item['slug'], safe='')}/_enter?ticket={quote(ticket, safe='')}"
        )
        return {
            "mode": item["mode"],
            "enter_url": enter_url,
            "play_url": item["play_url"],
            "expires_in": int(TICKET_TTL_SEC),
        }

    return router


def create_playground_gateway_router(
    get_db: Callable[[], HubDB],
    sessions: PlaygroundSessionManager,
) -> APIRouter:
    """挂载在根路径下的 /play/{project_slug}/{app_slug}/... 隔离网关。"""
    gateway = APIRouter()
    proxy_client_holder: dict[str, httpx.AsyncClient | None] = {"client": None}

    def _get_proxy_client() -> httpx.AsyncClient:
        client = proxy_client_holder["client"]
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(connect=5.0, read=None, write=60.0, pool=10.0),
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            )
            proxy_client_holder["client"] = client
        return client

    @gateway.get("/play/{project_slug}/{app_slug}/_enter", include_in_schema=False)
    def consume_enter_ticket(
        request: Request,
        project_slug: str,
        app_slug: str,
        ticket: str = Query(default=""),
    ) -> Response:
        db = get_db()
        item = db.get_playground_by_slug(project_slug, app_slug)
        if item is None:
            return _render_gateway_error_page(
                "应用不存在", "未找到该 Playground 应用", f"应用 {project_slug}/{app_slug} 不存在或已被删除。", 404
            )
        payload = sessions.consume_ticket(
            ticket, project_slug=item["project_slug"], app_slug=item["slug"]
        )
        target_prefix = f"/play/{item['project_slug']}/{item['slug']}/"
        if payload is None:
            # 若 ticket 已被消费或过期（如浏览器刷新/恢复标签页重放 _enter），但当前连接已有合法会话或为本机直连，直接放行跳转首页防误杀 401
            existing_auth = _authenticate_play_connection(
                request, db, sessions, item["project_slug"], item["slug"]
            )
            if existing_auth is not None:
                resp = RedirectResponse(url=target_prefix, status_code=status.HTTP_302_FOUND)
                resp.headers["Cache-Control"] = "no-store"
                return resp
            return _render_gateway_error_page(
                "访问凭证已过期",
                "应用会话凭证无效或已过期",
                "请回到 Research Hub 的 Playground 页面重新点击「打开运行」。",
                401,
            )
        cookie_token = sessions.sign_session(payload)
        resp = RedirectResponse(url=target_prefix, status_code=status.HTTP_302_FOUND)
        resp.set_cookie(
            key=PLAY_COOKIE_NAME,
            value=cookie_token,
            max_age=COOKIE_TTL_SEC,
            path=target_prefix,
            httponly=True,
            samesite="lax",
            secure=_request_is_https(request),
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @gateway.api_route(
        "/play/{project_slug}/{app_slug}",
        methods=_PROXY_METHODS,
        include_in_schema=False,
    )
    def redirect_trailing_slash(
        request: Request, project_slug: str, app_slug: str
    ) -> Response:
        db = get_db()
        auth = _authenticate_play_connection(
            request, db, sessions, project_slug, app_slug.lower()
        )
        if auth is None:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        item = db.get_playground_by_slug(project_slug, app_slug)
        if item is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": f"Playground not found: {project_slug}/{app_slug}"},
            )
        target = f"/play/{item['project_slug']}/{item['slug']}/"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(url=target, status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    @gateway.api_route(
        "/play/{project_slug}/{app_slug}/{subpath:path}",
        methods=_PROXY_METHODS,
        include_in_schema=False,
    )
    async def serve_playground_http(
        request: Request,
        project_slug: str,
        app_slug: str,
        subpath: str = "",
    ) -> Response:
        db = get_db()
        normalized_slug = app_slug.lower()
        auth = _authenticate_play_connection(
            request, db, sessions, project_slug, normalized_slug
        )
        if auth is None:
            if "text/html" in (request.headers.get("accept") or "").lower():
                return _render_gateway_error_page(
                    "需要登录",
                    "请先通过 Research Hub 打开该应用",
                    "当前请求未携带有效的 Playground 会话，请从 Research Hub 左侧「Playground」入口进入。",
                    401,
                )
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )

        item = db.get_playground_by_slug(project_slug, normalized_slug)
        if item is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": f"Playground not found: {project_slug}/{normalized_slug}"},
            )

        mode = item["mode"]
        if mode == "external":
            return RedirectResponse(
                url=item["external_url"],
                status_code=status.HTTP_302_FOUND,
            )

        if mode == "static":
            try:
                file_path, _rel = db.resolve_static_file(
                    int(item["project_id"]),
                    str(item["slug"]),
                    subpath,
                    entry_file=str(item.get("entry_file") or "index.html"),
                )
            except NotFoundError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"detail": "Static file not found"},
                )
            except ValueError as exc:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"detail": str(exc)},
                )
            content = await asyncio.to_thread(file_path.read_bytes)
            media_type = _guess_mime_type(file_path)
            headers = {
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
            # 强制不透明沙箱源（无 allow-same-origin）：彻底隔离同源 Static Playground，防窃取主站 Token 或免密提权
            if (
                media_type.startswith("text/html")
                or media_type.startswith("image/svg+xml")
                or media_type.endswith("+xml")
            ):
                headers["Content-Security-Policy"] = _static_playground_csp()
            return Response(
                content=content,
                media_type=media_type,
                headers=headers,
            )

        # mode == "proxy"：受控反代到 127.0.0.1:<upstream_port>
        port = item.get("upstream_port")
        if not isinstance(port, int):
            return JSONResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content={"detail": "Playground upstream port not configured"},
            )

        target_path = _build_upstream_target_path(item.get("upstream_path", ""), subpath)
        target_url = f"http://127.0.0.1:{port}{target_path}"
        if request.url.query:
            target_url = f"{target_url}?{request.url.query}"

        # 构造剥离敏感头后的转发请求头
        conn_tokens = {
            tok.strip().lower()
            for tok in (request.headers.get("connection") or "").split(",")
            if tok.strip()
        }
        fwd_headers: list[tuple[str, str]] = []
        for k, v in request.headers.raw:
            kl = k.decode("latin-1").lower()
            if kl in _STRIP_REQ_HEADERS or kl in conn_tokens:
                continue
            fwd_headers.append((k.decode("latin-1"), v.decode("latin-1")))
        play_prefix = f"/play/{item['project_slug']}/{item['slug']}"
        fwd_headers.append(("X-Research-Hub-User", str(auth.get("u") or "")))
        fwd_headers.append(("X-Forwarded-Prefix", play_prefix))
        fwd_headers.append(("X-Forwarded-Proto", request.url.scheme))
        if request.headers.get("host"):
            fwd_headers.append(("X-Forwarded-Host", request.headers["host"]))

        # 分块流式读取请求体并限制上限，防超大 POST 耗尽内存
        body_chunks: list[bytes] = []
        body_total = 0
        async for chunk in request.stream():
            body_total += len(chunk)
            if body_total > MAX_PROXY_REQUEST_BYTES:
                return JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content={"detail": "Playground 代理请求体超过 50 MiB 上限"},
                )
            body_chunks.append(chunk)
        body = b"".join(body_chunks)

        client = _get_proxy_client()
        try:
            upstream_req = client.build_request(
                method=request.method,
                url=target_url,
                headers=fwd_headers,
                content=body if body else None,
            )
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.HTTPError:
            if "text/html" in (request.headers.get("accept") or "").lower():
                return _render_gateway_error_page(
                    item["title"],
                    f"「{item['title']}」当前未运行",
                    f"本机端口 127.0.0.1:{port} 暂时无法连接。请确认对应 Agent 或成员已启动该服务，然后点击重试。",
                    502,
                )
            return JSONResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content={"detail": f"上游本地服务 127.0.0.1:{port} 未启动或不可达"},
            )

        resp_conn_tokens = {
            tok.strip().lower()
            for tok in (upstream_resp.headers.get("connection") or "").split(",")
            if tok.strip()
        }
        has_chunked = "transfer-encoding" in upstream_resp.headers
        resp_headers: list[tuple[str, str]] = []
        for raw_k, raw_v in upstream_resp.headers.raw:
            k_str = raw_k.decode("latin-1")
            v_str = raw_v.decode("latin-1")
            kl = k_str.lower()
            if kl in _HOP_BY_HOP_HEADERS or kl in resp_conn_tokens:
                continue
            if has_chunked and kl == "content-length":
                continue
            if kl == "location":
                v_str = _rewrite_redirect_location(
                    v_str,
                    play_prefix=play_prefix,
                    upstream_path=str(item.get("upstream_path") or ""),
                )
            elif kl == "set-cookie":
                v_str = _scope_set_cookie(v_str, play_prefix)
            resp_headers.append((k_str, v_str))

        async def _stream_body() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            finally:
                await upstream_resp.aclose()

        response = StreamingResponse(
            _stream_body(),
            status_code=upstream_resp.status_code,
        )
        for k_str, v_str in resp_headers:
            response.headers.append(k_str, v_str)
        return response

    async def _handle_websocket_proxy(
        websocket: WebSocket,
        project_slug: str,
        app_slug: str,
        subpath: str = "",
    ) -> None:
        db = get_db()
        normalized_slug = app_slug.lower()
        auth = _authenticate_play_connection(
            websocket, db, sessions, project_slug, normalized_slug
        )
        if auth is None:
            await websocket.close(code=1008)
            return

        item = db.get_playground_by_slug(project_slug, normalized_slug)
        if item is None or item["mode"] != "proxy" or not isinstance(item.get("upstream_port"), int):
            await websocket.close(code=1008)
            return

        port = int(item["upstream_port"])
        target_path = _build_upstream_target_path(item.get("upstream_path", ""), subpath)
        ws_url = f"ws://127.0.0.1:{port}{target_path}"
        if websocket.url.query:
            ws_url = f"{ws_url}?{websocket.url.query}"

        play_prefix = f"/play/{item['project_slug']}/{item['slug']}"
        extra_headers = [
            ("X-Research-Hub-User", str(auth.get("u") or "")),
            ("X-Forwarded-Prefix", play_prefix),
        ]
        if websocket.headers.get("host"):
            extra_headers.append(("X-Forwarded-Host", websocket.headers["host"]))

        raw_subprotos = websocket.headers.get("sec-websocket-protocol") or ""
        subprotocols = [
            websockets.Subprotocol(p.strip())
            for p in raw_subprotos.split(",")
            if p.strip()
        ] or None

        try:
            upstream = await websockets.connect(
                ws_url,
                additional_headers=extra_headers,
                subprotocols=subprotocols,
                proxy=None,
                open_timeout=5.0,
                max_size=16 * 1024 * 1024,
            )
        except Exception:  # noqa: BLE001
            await websocket.close(code=1011)
            return

        try:
            await websocket.accept(subprotocol=upstream.subprotocol)

            async def _client_to_upstream() -> None:
                try:
                    while True:
                        msg = await websocket.receive()
                        msg_type = msg.get("type")
                        if msg_type == "websocket.disconnect":
                            break
                        if msg.get("text") is not None:
                            await upstream.send(msg["text"])
                        elif msg.get("bytes") is not None:
                            await upstream.send(msg["bytes"])
                except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
                    pass

            async def _upstream_to_client() -> None:
                try:
                    async for data in upstream:
                        if isinstance(data, str):
                            await websocket.send_text(data)
                        else:
                            await websocket.send_bytes(data)
                except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
                    pass

            task_c2u = asyncio.create_task(_client_to_upstream())
            task_u2c = asyncio.create_task(_upstream_to_client())
            done, pending = await asyncio.wait(
                {task_c2u, task_u2c},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, *done, return_exceptions=True)
        finally:
            try:
                await upstream.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass

    @gateway.websocket("/play/{project_slug}/{app_slug}")
    async def ws_playground_root(
        websocket: WebSocket, project_slug: str, app_slug: str
    ) -> None:
        await _handle_websocket_proxy(websocket, project_slug, app_slug, "")

    @gateway.websocket("/play/{project_slug}/{app_slug}/{subpath:path}")
    async def ws_playground_subpath(
        websocket: WebSocket, project_slug: str, app_slug: str, subpath: str = ""
    ) -> None:
        await _handle_websocket_proxy(websocket, project_slug, app_slug, subpath)

    return gateway
