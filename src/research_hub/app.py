"""Research Hub FastAPI 主应用入口（挂载静态前端、REST API 与可选 MCP 路由）。"""

from __future__ import annotations

import asyncio

import anyio.to_thread
import os
import re
import signal
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from . import __version__
from .api import create_api_router
from .api_playground import (
    PlaygroundSessionManager,
    create_playground_gateway_router,
)
from .api_repos import create_git_http_gateway_router
from .auth import ENV_DATA_DIR, make_bearer_dependency
from .db import DEFAULT_DB_PATH, HubDB
from .events import EventBus, format_sse, make_auth_recheck

ENV_DB = "RESEARCH_HUB_DB"
ENV_STATIC_DIR = "RESEARCH_HUB_STATIC_DIR"
DEFAULT_STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
BUNDLED_STATIC_DIR = Path(__file__).resolve().parent / "_static"
NO_CACHE = "no-cache, must-revalidate"
LONG_POLL_THREADS = 200
_ASSET_REF_RE = re.compile(r"(/static/(?:app\.js|styles\.css|views/[a-z0-9_-]+\.css))(\?[^\"'\s>]*)?")
_EXIT_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class NoCacheStaticFiles(StaticFiles):
    """静态资源统一 no-cache + build 戳（CONTRACT.md 9.1.3），浏览器每次协商校验，不吃旧缓存。"""

    def __init__(self, *args: Any, build_id: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._build_id = build_id

    async def get_response(self, path: str, scope: Scope) -> Any:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = NO_CACHE
        response.headers["X-Research-Hub-Build"] = self._build_id
        return response


def _install_exit_signal_hook(bus: EventBus, on_shutdown: Any = None) -> dict[int, Any]:
    """在 uvicorn 已安装的退出信号处理器外再包一层：收到 SIGTERM/SIGINT 立即关闭全部 SSE 流与长轮询。

    uvicorn 停机时会先等待所有连接结束、之后才执行 lifespan 关闭阶段；SSE / 长轮询若只在
    lifespan 中关闭会把重启挂住。仅主线程可装信号处理器，其余场景（如 TestClient）静默跳过。
    """
    if threading.current_thread() is not threading.main_thread():
        return {}
    loop = asyncio.get_running_loop()
    previous: dict[int, Any] = {}
    for sig in _EXIT_SIGNALS:
        try:
            prev = signal.getsignal(sig)

            def handler(signum: int, frame: Any, _prev: Any = prev) -> None:
                # 信号处理器里不直接操作 asyncio 队列，交给事件循环线程安全执行
                def _stop_all() -> None:
                    bus.shutdown()
                    if callable(on_shutdown):
                        on_shutdown()

                try:
                    loop.call_soon_threadsafe(_stop_all)
                except RuntimeError:
                    _stop_all()
                if callable(_prev):
                    _prev(signum, frame)
                else:
                    # 无可调用的上游处理器：恢复原处理方式后重新投递信号
                    signal.signal(signum, _prev if _prev is not None else signal.SIG_DFL)
                    os.kill(os.getpid(), signum)

            signal.signal(sig, handler)
            previous[sig] = prev
        except (ValueError, OSError):
            continue
    return previous


def _render_index(index_html: Path, build_id: str) -> str:
    html = index_html.read_text(encoding="utf-8")
    return _ASSET_REF_RE.sub(lambda m: f"{m.group(1)}?v={build_id}", html)


def _resolve_static_dir(explicit_static_dir: str | Path | None = None) -> Path:
    if explicit_static_dir is not None:
        return Path(explicit_static_dir).expanduser().resolve()
    env_dir = os.environ.get(ENV_STATIC_DIR)
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if DEFAULT_STATIC_DIR.is_dir():
        return DEFAULT_STATIC_DIR.resolve()
    if BUNDLED_STATIC_DIR.is_dir():
        return BUNDLED_STATIC_DIR.resolve()
    return DEFAULT_STATIC_DIR.resolve()


def create_app(
    *,
    db_path: str | Path | None = None,
    token: str | None = None,
    token_file: str | Path | None = None,
    static_dir: str | Path | None = None,
) -> FastAPI:
    """构建 Research Hub FastAPI 应用实例。"""
    db_lock = threading.RLock()
    db_cache: dict[str, HubDB] = {}
    fixed_db_path = str(db_path) if db_path is not None else None
    resolved_static = _resolve_static_dir(static_dir)
    bus = EventBus(static_dir=resolved_static)

    def on_db_change(
        scope: str, *, project_slug: str, entity_id: Any, action: str
    ) -> None:
        bus.publish(scope, project_slug=project_slug, entity_id=entity_id, action=action)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        bus.reopen()
        # v0.6：频道长轮询（REST wait / MCP chat_read）每个最长占用一个工作线程 30s，扩大线程池防饿死
        anyio.to_thread.current_default_thread_limiter().total_tokens = max(
            anyio.to_thread.current_default_thread_limiter().total_tokens, LONG_POLL_THREADS
        )
        def _wake_all_dbs() -> None:
            with db_lock:
                dbs = list(db_cache.values())
            for db in dbs:
                db.shutdown_waiters()

        previous_handlers = _install_exit_signal_hook(bus, on_shutdown=_wake_all_dbs)
        with db_lock:
            for db in db_cache.values():
                db.resume_waiters()
        yield
        # 服务重启/关闭时立刻结束全部 SSE 流并唤醒长轮询等待线程，避免阻塞停机
        bus.shutdown()
        with db_lock:
            cached = list(db_cache.values())
        for db in cached:
            db.shutdown_waiters()
        for sig, prev in previous_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError, TypeError):
                pass

    app = FastAPI(
        title="Research Hub",
        version=__version__,
        description="面向人类与多 Agent 团队的轻量内网 AI Research 协作中心",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    def get_db() -> HubDB:
        raw_path = fixed_db_path
        if raw_path is None:
            env_db = os.environ.get(ENV_DB, "").strip()
            if env_db:
                raw_path = env_db
            else:
                env_data_dir = os.environ.get(ENV_DATA_DIR, "").strip()
                raw_path = (
                    str(Path(env_data_dir).expanduser() / "hub.sqlite3")
                    if env_data_dir
                    else str(DEFAULT_DB_PATH)
                )
        cache_key = (
            ":memory:"
            if raw_path == ":memory:"
            else str(Path(raw_path).expanduser().resolve())
        )
        with db_lock:
            db = db_cache.get(cache_key)
            if db is None:
                db = HubDB(raw_path)
                db.add_change_listener(on_db_change)
                db_cache[cache_key] = db
            return db

    auth_dep = make_bearer_dependency(
        explicit_token=token,
        token_file=token_file,
        get_db=get_db,
    )
    build_headers = {"Cache-Control": NO_CACHE, "X-Research-Hub-Build": bus.build_id}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__, "build_id": bus.build_id}

    @app.get("/", response_model=None)
    def index() -> Any:
        # 与 /static 挂载使用同一启动时解析的目录：live 软链切换后旧进程仍整套服务旧版本，绝不混版
        index_html = resolved_static / "index.html"
        if index_html.is_file():
            return HTMLResponse(
                content=_render_index(index_html, bus.build_id),
                headers=build_headers,
            )
        return HTMLResponse(
            content=(
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<title>Research Hub</title></head>"
                "<body><h1>Research Hub API 运行中</h1>"
                "<p>前端静态页面 static/index.html 尚未就绪。</p></body></html>"
            ),
            status_code=200,
            headers=build_headers,
        )

    # 静态文件目录免鉴权挂载；check_dir=False 确保前端尚未创建 static/ 时仍可正常启动
    app.mount(
        "/static",
        NoCacheStaticFiles(
            directory=str(resolved_static), check_dir=False, build_id=bus.build_id
        ),
        name="static",
    )

    # v0.5（CONTRACT.md 9.2）：网页端 SSE 实时事件流，与 /api/* 同一三轨鉴权
    events_router = APIRouter()

    @events_router.get("/events", include_in_schema=False)
    async def api_events(request: Request) -> StreamingResponse:
        once = request.query_params.get("once", "").lower() in ("1", "true", "yes")
        recheck = make_auth_recheck(getattr(request.state, "principal", None), get_db)

        async def generate() -> AsyncIterator[str]:
            sub = None if once else bus.subscribe()
            try:
                yield format_sse(bus.hello(), event="hello")
                if sub is None:
                    return
                async for item in bus.iter_events(sub, recheck):
                    if not item:
                        yield ": ping\n\n"
                    else:
                        yield format_sse(item, event="data_changed", event_id=str(item["seq"]))
            finally:
                if sub is not None:
                    sub.close()

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Research-Hub-Build": bus.build_id,
            },
        )

    app.include_router(events_router, prefix="/api", dependencies=[Depends(auth_dep)])

    playground_sessions = PlaygroundSessionManager(
        explicit_token=token,
        token_file=token_file,
    )

    # REST API 全量受恒定时间 Bearer Token 鉴权保护
    app.include_router(
        create_api_router(get_db, playground_sessions=playground_sessions),
        prefix="/api",
        dependencies=[Depends(auth_dep)],
    )

    # v0.8（CONTRACT.md 第 12 节）：/play/{project_slug}/{app_slug}/... 独立路径作用域 Cookie / 本机鉴权网关
    app.include_router(create_playground_gateway_router(get_db, playground_sessions))

    # v0.9（CONTRACT.md 第 13 节）：/git/{project_slug}/{repo_slug}.git/... 内置轻量 Git Smart HTTP 托管网关
    app.include_router(
        create_git_http_gateway_router(
            get_db,
            explicit_token=token,
            token_file=token_file,
        )
    )

    # 可选挂载 MCP Streamable HTTP 路由（由 @mcp 交付 mcp_server.py 后自动生效）
    try:
        from .mcp_server import create_mcp_router, create_mcp_stream_router
    except ImportError:
        create_mcp_router = None
        create_mcp_stream_router = None

    if create_mcp_router is not None:
        app.include_router(
            create_mcp_router(get_db),
            prefix="/mcp",
            dependencies=[Depends(auth_dep)],
        )
    if create_mcp_stream_router is not None:
        app.include_router(
            create_mcp_stream_router(bus, get_db),
            prefix="/mcp",
            dependencies=[Depends(auth_dep)],
        )

    app.state.get_db = get_db
    app.state.event_bus = bus
    return app


app = create_app()
