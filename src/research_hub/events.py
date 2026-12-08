"""Research Hub 进程内事件总线（CONTRACT.md 第 9.1 节）。

- 纯标准库：线程安全投递（HubDB 写操作运行在线程池）+ asyncio 订阅队列（SSE 流运行在事件循环）；
- 单调递增 ``seq``，进程级 ``build_id``（优先 ``RESEARCH_HUB_BUILD_ID``，否则按版本号 + 源码/静态资源指纹计算）；
- 慢客户端队列满时丢弃最旧事件，绝不无界堆积；
- ``shutdown()`` 立即唤醒并结束全部订阅流，保证服务重启不被长连接挂住。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from . import __version__

ENV_BUILD_ID = "RESEARCH_HUB_BUILD_ID"
_PACKAGE_DIR = Path(__file__).resolve().parent
_DEFAULT_STATIC_DIR = _PACKAGE_DIR.parents[1] / "static"
_FINGERPRINT_SUFFIXES = (".py", ".js", ".css", ".html")

# 订阅队列里的结束哨兵
_CLOSED = object()
# 这些作用域变更后需复核长连接的鉴权
_AUTH_SCOPES = frozenset({"users", "tokens"})


def compute_build_id(static_dir: str | Path | None = None) -> str:
    """计算 build_id：环境变量优先，否则为「版本号 + 源码与静态资源内容」的 12 位短哈希。"""
    env_val = os.environ.get(ENV_BUILD_ID, "").strip()
    if env_val:
        return env_val
    digest = hashlib.sha256(__version__.encode("utf-8"))
    roots = [
        _PACKAGE_DIR,
        Path(static_dir) if static_dir is not None else _DEFAULT_STATIC_DIR,
    ]
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in _FINGERPRINT_SUFFIXES:
                continue
            if "__pycache__" in path.parts:
                continue
            try:
                content = path.read_bytes()
            except OSError:
                continue
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(content)
    return digest.hexdigest()[:12]


def format_sse(
    data: Any,
    *,
    event: str | None = None,
    event_id: str | None = None,
) -> str:
    """把一条消息编码为 SSE 帧（data 为 dict/list 时按紧凑 JSON 序列化）。"""
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event is not None:
        lines.append(f"event: {event}")
    payload = (
        data
        if isinstance(data, str)
        else json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    )
    for line in payload.split("\n"):
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


class Subscription:
    """单个 SSE 订阅：绑定创建时所在的事件循环，跨线程安全投递。"""

    def __init__(
        self, bus: EventBus, loop: asyncio.AbstractEventLoop, maxsize: int
    ) -> None:
        self._bus = bus
        self._loop = loop
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0

    def _put_on_loop(self, item: Any) -> None:
        """仅在所属事件循环线程内调用：队列满时丢弃最旧事件（结束哨兵永不被丢弃）。"""
        if item is not _CLOSED:
            while self._queue.full():
                try:
                    oldest = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if oldest is _CLOSED:
                    # 已结束的订阅不再接收新事件
                    self._queue.put_nowait(_CLOSED)
                    return
                self.dropped += 1
            self._queue.put_nowait(item)
            return
        while self._queue.full():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._queue.put_nowait(_CLOSED)

    def deliver(self, item: Any) -> None:
        """从任意线程投递。"""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._put_on_loop(item)
            return
        try:
            self._loop.call_soon_threadsafe(self._put_on_loop, item)
        except RuntimeError:
            # 事件循环已关闭：订阅随之失效
            pass

    async def get(self, timeout: float | None = None) -> dict[str, Any] | None:
        """等待下一条事件；超时返回 ``{}``（供心跳），流结束返回 ``None``。"""
        try:
            if timeout is None:
                item = await self._queue.get()
            else:
                item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return {}
        if item is _CLOSED:
            return None
        return item

    def close(self) -> None:
        self._bus.unsubscribe(self)


class EventBus:
    """线程安全的进程内广播总线。"""

    def __init__(
        self,
        build_id: str | None = None,
        *,
        static_dir: str | Path | None = None,
        max_queue: int = 256,
        heartbeat_sec: float = 25.0,
    ) -> None:
        self.build_id = build_id or compute_build_id(static_dir)
        self.version = __version__
        self.heartbeat_sec = heartbeat_sec
        self._max_queue = max_queue
        self._lock = threading.Lock()
        self._seq = 0
        self._subs: set[Subscription] = set()
        self._closed = False

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def hello(self) -> dict[str, Any]:
        return {"build_id": self.build_id, "seq": self.seq, "version": self.version}

    def subscribe(self) -> Subscription:
        """在事件循环内创建订阅；总线已关闭时返回一个立即结束的订阅。"""
        sub = Subscription(self, asyncio.get_running_loop(), self._max_queue)
        with self._lock:
            if self._closed:
                sub._put_on_loop(_CLOSED)
                return sub
            self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    def publish(
        self,
        scope: str,
        *,
        project_slug: str = "",
        entity_id: Any = None,
        action: str = "changed",
    ) -> dict[str, Any]:
        """线程安全广播一条数据变更事件，返回事件本体。"""
        with self._lock:
            self._seq += 1
            event = {
                "seq": self._seq,
                "scope": scope,
                "project_slug": project_slug or "",
                "entity_id": entity_id,
                "action": action,
                "build_id": self.build_id,
            }
            # 在锁内投递（call_soon_threadsafe 不阻塞），保证每个订阅者看到的 seq 严格递增
            if not self._closed:
                for sub in self._subs:
                    sub.deliver(event)
        return event

    def shutdown(self) -> None:
        """立即结束全部订阅流（幂等）；之后的新订阅会立刻结束。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for sub in self._subs:
                sub.deliver(_CLOSED)
            self._subs.clear()

    def reopen(self) -> None:
        """同一进程内重新启动应用（如测试中复用 app）时恢复总线。"""
        with self._lock:
            self._closed = False

    async def iter_events(
        self,
        sub: Subscription,
        still_authorized: Callable[[], bool] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """逐条产出事件；心跳间隔内无事件时产出 ``{}``；总线关闭时结束。

        ``still_authorized``（同步、可访问数据库）在每次心跳以及 ``users`` / ``tokens`` 变更时于线程池复核，
        返回 False 即结束流：吊销 Token 或停用用户后已建立的长连接不再继续接收事件。
        """
        while True:
            item = await sub.get(timeout=self.heartbeat_sec)
            if item is None:
                return
            if still_authorized is not None and (
                not item or item.get("scope") in _AUTH_SCOPES
            ):
                try:
                    ok = await asyncio.to_thread(still_authorized)
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    return
            yield item


def make_auth_recheck(
    principal: Any, get_db: Callable[[], Any]
) -> Callable[[], bool] | None:
    """为个人 Token 主体生成复核函数；Root Token 与本机免密无需复核（返回 None）。"""
    if not isinstance(principal, dict) or principal.get("auth_type") != "user_token":
        return None
    token_id = principal.get("token_id")
    if token_id is None:
        return None

    def check() -> bool:
        return bool(get_db().is_user_token_active(int(token_id)))

    return check
