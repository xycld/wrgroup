"""v0.9 内置轻量 Git 仓库托管 REST 管理/浏览 API 与 Git Smart HTTP 网关（CONTRACT.md 第 13 节）。

管理与只读浏览路由（由 api.create_api_router 挂载于 /api 下，继承 Bearer 三轨鉴权）：
- GET    /api/projects/{slug}/repos
- POST   /api/projects/{slug}/repos
- GET    /api/projects/{slug}/repos/{repo_slug}
- DELETE /api/projects/{slug}/repos/{repo_slug}
- GET    /api/projects/{slug}/repos/{repo_slug}/branches
- GET    /api/projects/{slug}/repos/{repo_slug}/commits
- GET    /api/projects/{slug}/repos/{repo_slug}/commits/{commit_hash}
- GET    /api/projects/{slug}/repos/{repo_slug}/tree
- GET    /api/projects/{slug}/repos/{repo_slug}/blob

Git Smart HTTP 网关（由 app.py 挂载于根路径 /git 下，支持本机免密 + Bearer + HTTP Basic Auth）：
- GET/POST /git/{project_slug}/{repo_slug}.git/{subpath:path}
- GET/POST /git/{project_slug}/{repo_slug}/{subpath:path}
"""

from __future__ import annotations

import base64
import binascii
import functools
import hmac
import logging
import os
import subprocess
import zlib
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .api import _get_principal, _get_project_or_404
from .auth import (
    AuthPrincipal,
    extract_bearer_token,
    is_trusted_localhost_request,
    load_expected_token,
    localhost_bypass_enabled,
    make_localhost_principal,
    make_root_principal,
    resolve_actor,
)
from .db import ConflictError, ForbiddenError, HubDB, NotFoundError

MAX_GIT_PUSH_BYTES = 200 * 1024 * 1024  # 200 MiB
MAX_GIT_DECOMPRESSED_BYTES = 256 * 1024 * 1024  # 256 MiB
GIT_CGI_TIMEOUT_SEC = 120.0
_BASIC_PLACEHOLDER_USERS = frozenset({"", "token", "x-access-token", "git", "oauth2"})
_LOG = logging.getLogger(__name__)
_GZIP_CHUNK_BYTES = 64 * 1024


class _DecompressedTooLargeError(Exception):
    """流式解压超出上限，防止 gzip 炸弹引发 OOM。"""


def _decompress_gzip_limited(raw: bytes, max_bytes: int) -> bytes:
    """分块限流解压 gzip 请求体，任一步骤超 max_bytes 立即中止。"""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    mv = memoryview(raw)
    pos = 0
    total_in = len(raw)
    while pos < total_in:
        chunk = mv[pos : pos + _GZIP_CHUNK_BYTES]
        pos += len(chunk)
        remaining = max_bytes - len(out) + 1
        piece = decomp.decompress(chunk, remaining)
        out.extend(piece)
        if len(out) > max_bytes:
            raise _DecompressedTooLargeError()
        while decomp.unconsumed_tail:
            remaining = max_bytes - len(out) + 1
            piece = decomp.decompress(decomp.unconsumed_tail, remaining)
            out.extend(piece)
            if len(out) > max_bytes:
                raise _DecompressedTooLargeError()
            if not piece:
                break
    tail = decomp.flush(max_bytes - len(out) + 1)
    out.extend(tail)
    if len(out) > max_bytes or not decomp.eof:
        if len(out) > max_bytes:
            raise _DecompressedTooLargeError()
        raise zlib.error("truncated gzip stream")
    return bytes(out)


def _run_git_http_backend(
    backend_bin: str,
    cgi_env: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, bytes, bytes]:
    """在同步线程池执行 git-http-backend CGI。

    彻底规避 uvloop 下 asyncio.subprocess.Process.communicate(b"") 在子进程极速退出后
    向已关闭的 WriteUnixTransport 写入触发 RuntimeError（HTTP 500）的竞态缺陷：
    - 无请求体（GET info/refs、HEAD 等）直接传 stdin=subprocess.DEVNULL，零管道开销；
    - 有请求体（POST upload-pack / receive-pack）走标准库 subprocess.run(..., input=body)。
    """
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": cgi_env,
        "timeout": timeout,
        "check": False,
    }
    if body:
        kwargs["input"] = body
    else:
        kwargs["stdin"] = subprocess.DEVNULL
    completed = subprocess.run([backend_bin], **kwargs)
    return int(completed.returncode), completed.stdout or b"", completed.stderr or b""


class GitRepoCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(..., min_length=1, max_length=68)
    title: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2000)
    default_branch: str = Field(default="main", max_length=128)
    created_by: str = ""


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ForbiddenError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@functools.lru_cache(maxsize=1)
def _find_git_http_backend() -> str:
    try:
        proc = subprocess.run(
            ["git", "--exec-path"],
            capture_output=True,
            check=True,
            timeout=5.0,
            text=True,
        )
        exec_dir = Path(proc.stdout.strip())
        for name in ("git-http-backend", "git-http-backend.exe"):
            candidate = exec_dir / name
            if candidate.is_file():
                return str(candidate)
    except Exception:  # noqa: BLE001
        pass
    for fallback in (
        "/usr/lib/git-core/git-http-backend",
        "/usr/libexec/git-core/git-http-backend",
    ):
        if Path(fallback).is_file():
            return fallback
    raise RuntimeError("系统未找到 git-http-backend，请确认已安装 git")


def _verify_token_string(
    raw_token: str,
    *,
    db: HubDB,
    explicit_token: str | None,
    token_file: str | Path | None,
) -> AuthPrincipal | None:
    if not raw_token:
        return None
    expected = load_expected_token(explicit_token=explicit_token, token_file=token_file)
    if expected and hmac.compare_digest(raw_token.encode("utf-8"), expected.encode("utf-8")):
        return make_root_principal()
    raw_principal = db.authenticate_user_token(raw_token)
    if raw_principal is None and hasattr(db, "authenticate_agent_token"):
        raw_principal = db.authenticate_agent_token(raw_token)
    if raw_principal is not None:
        return (
            raw_principal
            if isinstance(raw_principal, AuthPrincipal)
            else AuthPrincipal(**raw_principal)
        )
    return None


def _authenticate_git_request(
    request: Request,
    *,
    db: HubDB,
    explicit_token: str | None,
    token_file: str | Path | None,
) -> AuthPrincipal | None:
    """Git Smart HTTP 三轨鉴权：本机直连免密 + Bearer Token + 标准 HTTP Basic Auth。"""
    auth_header = request.headers.get("authorization")
    if (
        auth_header is None
        and localhost_bypass_enabled()
        and is_trusted_localhost_request(request)
    ):
        return make_localhost_principal()

    if not auth_header:
        return None

    # 轨道 A：Bearer <token>
    bearer = extract_bearer_token(auth_header)
    if bearer is not None:
        return _verify_token_string(
            bearer, db=db, explicit_token=explicit_token, token_file=token_file
        )

    # 轨道 B：Basic base64(username:token) 或 base64(token:)
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    if ":" not in decoded:
        return None
    basic_user, basic_pass = decoded.split(":", 1)
    user_clean = basic_user.strip()
    pass_clean = basic_pass.strip()

    if pass_clean:
        principal = _verify_token_string(
            pass_clean, db=db, explicit_token=explicit_token, token_file=token_file
        )
        if principal is None:
            return None
        # 若使用个人 Token 且用户填写了非占位用户名，要求与 Token 归属用户名一致
        if (
            principal.auth_type == "user_token"
            and user_clean.lower() not in _BASIC_PLACEHOLDER_USERS
            and user_clean != principal.username
        ):
            return None
        return principal

    if user_clean:
        return _verify_token_string(
            user_clean, db=db, explicit_token=explicit_token, token_file=token_file
        )
    return None


def _parse_cgi_output(raw: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
    """解析 git-http-backend CGI 输出：分离头部、提取 Status 状态码与二进制响应体。"""
    sep = b"\r\n\r\n"
    idx = raw.find(sep)
    if idx < 0:
        sep = b"\n\n"
        idx = raw.find(sep)
    if idx < 0:
        return 500, [("Content-Type", "text/plain; charset=utf-8")], b"Invalid CGI response from git-http-backend"

    header_bytes = raw[:idx]
    body = raw[idx + len(sep) :]
    status_code = 200
    headers: list[tuple[str, str]] = []
    for line in header_bytes.decode("latin-1").splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip()
        v = val.strip()
        kl = k.lower()
        if kl == "status":
            code_tok = v.split(None, 1)[0]
            if code_tok.isdigit():
                status_code = int(code_tok)
            continue
        if kl in ("connection", "transfer-encoding", "keep-alive", "content-length"):
            continue
        headers.append((k, v))
    return status_code, headers, body


def create_repos_api_router(get_db: Callable[[], HubDB]) -> APIRouter:
    """挂载于 /api 下的托管 Git 仓库管理与只读代码/提交浏览路由。"""
    router = APIRouter()

    @router.get("/projects/{slug}/repos")
    def list_repos(slug: str) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        return db.list_git_repos(int(project["id"]))

    @router.post("/projects/{slug}/repos", status_code=status.HTTP_201_CREATED)
    def create_repo(
        request: Request, slug: str, payload: GitRepoCreate
    ) -> dict[str, Any]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        actor = resolve_actor(_get_principal(request), payload.created_by)
        try:
            return db.create_git_repo(
                int(project["id"]),
                slug=payload.slug,
                title=payload.title,
                description=payload.description,
                default_branch=payload.default_branch,
                created_by=actor,
            )
        except (NotFoundError, ConflictError, ForbiddenError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/repos/{repo_slug}")
    def get_repo(slug: str, repo_slug: str) -> dict[str, Any]:
        db = get_db()
        _get_project_or_404(db, slug)
        item = db.get_git_repo_by_slug(slug, repo_slug)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"托管仓库不存在: {slug}/{repo_slug}",
            )
        item["branches"] = db.git_list_branches(slug, item["slug"])
        return item

    @router.delete("/projects/{slug}/repos/{repo_slug}")
    def delete_repo(request: Request, slug: str, repo_slug: str) -> dict[str, Any]:
        db = get_db()
        _get_project_or_404(db, slug)
        principal = _get_principal(request)
        actor_username = principal.username if principal is not None else ""
        is_admin = principal is not None and principal.role == "admin"
        try:
            return db.delete_git_repo(
                slug,
                repo_slug,
                actor_username=actor_username,
                is_admin=is_admin,
            )
        except (NotFoundError, ForbiddenError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/repos/{repo_slug}/branches")
    def list_branches(slug: str, repo_slug: str) -> list[dict[str, Any]]:
        db = get_db()
        _get_project_or_404(db, slug)
        try:
            return db.git_list_branches(slug, repo_slug)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/repos/{repo_slug}/commits")
    def list_commits(
        slug: str,
        repo_slug: str,
        ref: str | None = Query(default=None),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, Any]:
        db = get_db()
        _get_project_or_404(db, slug)
        try:
            return db.git_list_commits(slug, repo_slug, ref=ref, limit=limit)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/repos/{repo_slug}/commits/{commit_hash}")
    def get_commit_detail(slug: str, repo_slug: str, commit_hash: str) -> dict[str, Any]:
        db = get_db()
        _get_project_or_404(db, slug)
        try:
            return db.git_get_commit_detail(slug, repo_slug, commit_hash)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/repos/{repo_slug}/tree")
    def list_tree(
        slug: str,
        repo_slug: str,
        ref: str | None = Query(default=None),
        path: str = Query(default=""),
    ) -> dict[str, Any]:
        db = get_db()
        _get_project_or_404(db, slug)
        try:
            return db.git_list_tree(slug, repo_slug, ref=ref, path=path)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/repos/{repo_slug}/blob")
    def get_blob(
        slug: str,
        repo_slug: str,
        path: str = Query(..., min_length=1),
        ref: str | None = Query(default=None),
    ) -> dict[str, Any]:
        db = get_db()
        _get_project_or_404(db, slug)
        try:
            return db.git_get_blob(slug, repo_slug, path=path, ref=ref)
        except (NotFoundError, ValueError) as exc:
            raise _http_error(exc) from exc

    return router


def create_git_http_gateway_router(
    get_db: Callable[[], HubDB],
    *,
    explicit_token: str | None = None,
    token_file: str | Path | None = None,
) -> APIRouter:
    """挂载在根路径 /git 下的标准 Git Smart HTTP 服务端。"""
    gateway = APIRouter()

    @gateway.api_route(
        "/git/{project_slug}/{repo_segment}/{subpath:path}",
        methods=["GET", "POST"],
        include_in_schema=False,
    )
    async def handle_git_smart_http(
        request: Request,
        project_slug: str,
        repo_segment: str,
        subpath: str,
    ) -> Response:
        db = get_db()
        principal = await run_in_threadpool(
            _authenticate_git_request,
            request,
            db=db,
            explicit_token=explicit_token,
            token_file=token_file,
        )
        if principal is None:
            return Response(
                content="Authentication required for Research Hub Git\n",
                status_code=status.HTTP_401_UNAUTHORIZED,
                media_type="text/plain; charset=utf-8",
                headers={"WWW-Authenticate": 'Basic realm="Research Hub Git"'},
            )

        # 仅放行标准 Git Smart HTTP 端点白名单
        method = request.method.upper()
        sub = subpath.lstrip("/")
        allowed = (
            (method == "GET" and sub in ("info/refs", "HEAD"))
            or (method == "POST" and sub in ("git-upload-pack", "git-receive-pack"))
        )
        if not allowed:
            return Response(
                content="Forbidden Git endpoint\n",
                status_code=status.HTTP_403_FORBIDDEN,
                media_type="text/plain; charset=utf-8",
            )
        if method == "GET" and sub == "info/refs":
            svc = request.query_params.get("service", "")
            if svc and svc not in ("git-upload-pack", "git-receive-pack"):
                return Response(
                    content="Unsupported Git service\n",
                    status_code=status.HTTP_403_FORBIDDEN,
                    media_type="text/plain; charset=utf-8",
                )

        repo_slug = repo_segment[:-4] if repo_segment.endswith(".git") else repo_segment
        repo = await run_in_threadpool(db.get_git_repo_by_slug, project_slug, repo_slug)
        if repo is None:
            return Response(
                content=f"Repository not found: {project_slug}/{repo_slug}\n",
                status_code=status.HTTP_404_NOT_FOUND,
                media_type="text/plain; charset=utf-8",
            )

        repo_dir = db.get_bare_repo_dir(int(repo["project_id"]), repo["slug"])
        if not repo_dir.is_dir():
            return Response(
                content="Bare repository directory missing\n",
                status_code=status.HTTP_404_NOT_FOUND,
                media_type="text/plain; charset=utf-8",
            )

        # 分块读取请求体，防超大推送撑爆内存
        chunks: list[bytes] = []
        total_len = 0
        async for chunk in request.stream():
            total_len += len(chunk)
            if total_len > MAX_GIT_PUSH_BYTES:
                return Response(
                    content="单次 Git 推送超过 200 MiB 上限；大数据集或模型权重请勿提交到代码仓库\n",
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    media_type="text/plain; charset=utf-8",
                )
            chunks.append(chunk)
        body = b"".join(chunks)

        if body and (request.headers.get("content-encoding") or "").strip().lower() == "gzip":
            try:
                body = _decompress_gzip_limited(body, MAX_GIT_DECOMPRESSED_BYTES)
            except _DecompressedTooLargeError:
                return Response(
                    content="解压后推送体积超过上限\n",
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    media_type="text/plain; charset=utf-8",
                )
            except Exception:  # noqa: BLE001
                return Response(
                    content="Invalid gzip request body\n",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    media_type="text/plain; charset=utf-8",
                )

        backend_bin = _find_git_http_backend()
        cgi_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_PROJECT_ROOT": str(repo_dir.parent),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": f"/{repo['slug']}.git/{sub}",
            "REQUEST_METHOD": method,
            "QUERY_STRING": request.url.query,
            "CONTENT_TYPE": request.headers.get("content-type", ""),
            "REMOTE_USER": principal.username,
            "REMOTE_ADDR": request.client.host if request.client else "127.0.0.1",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "LC_ALL": "C",
        }
        if body:
            cgi_env["CONTENT_LENGTH"] = str(len(body))
        git_proto = request.headers.get("git-protocol")
        if git_proto:
            cgi_env["HTTP_GIT_PROTOCOL"] = git_proto

        try:
            returncode, stdout, stderr = await run_in_threadpool(
                _run_git_http_backend,
                backend_bin,
                cgi_env,
                body,
                GIT_CGI_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired:
            return Response(
                content="Git operation timed out\n",
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                media_type="text/plain; charset=utf-8",
            )

        status_code, resp_headers, resp_body = _parse_cgi_output(stdout)
        if status_code >= 500:
            err_preview = stderr.decode("utf-8", errors="replace").strip()[:300]
            _LOG.warning(
                "git-http-backend returned %s (rc=%s, method=%s, sub=%s): %s",
                status_code,
                returncode,
                method,
                sub,
                err_preview,
            )

        # git push 成功完成后同步裸仓库 HEAD/分支元数据并联动数据与模型卡片 + SSE 实时刷新
        if method == "POST" and sub == "git-receive-pack" and status_code == 200 and returncode == 0:
            try:
                await run_in_threadpool(
                    db.sync_git_repo_after_push,
                    int(repo["id"]),
                    pushed_by=principal.username,
                )
            except Exception:  # noqa: BLE001
                pass

        response = Response(content=resp_body, status_code=status_code)
        for k, v in resp_headers:
            response.headers.append(k, v)
        return response

    return gateway
