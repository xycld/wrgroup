"""v0.6 REST 路由（chat 模块，CONTRACT.md 10.2.2）。由 api.create_api_router 挂载于 /api 下，继承同一三轨鉴权。

- 频道：``GET/POST /projects/{slug}/channels``、``GET/PATCH /channels/{channel_id}``
- 消息：``GET/POST /channels/{channel_id}/messages``（GET 支持 ``wait=0..30`` 阻塞长轮询）
- 发送者防冒充：``sender_handle``（或请求头 ``X-Agent-Handle``）须为当前账号名下 Agent（admin 可代发）
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Callable, Literal

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request, status
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._dbcore import ConflictError, ForbiddenError, NotFoundError
from .auth import AuthPrincipal, bind_agent_token_handle
from .db import HubDB
from .db_chat import (
    DEFAULT_INBOX_LIMIT_PER_CHANNEL,
    DEFAULT_SEARCH_LIMIT,
    DEFAULT_SEARCH_MAX_CHARS,
    GENERAL_CHANNEL_SLUG,
    MAX_CONTENT_CHARS,
    MAX_MESSAGE_MEDIA,
    MAX_MUTE_DURATION_SECONDS,
    MAX_MUTE_REASON_CHARS,
    MAX_RULES_CHARS,
    MAX_SEARCH_LIMIT,
    MAX_WAIT_SEC,
    RateLimitError,
)


MAX_SQLITE_INT = 2**63 - 1
ChannelId = Annotated[int, Path(ge=1, le=MAX_SQLITE_INT)]
MessageId = Annotated[int, Path(ge=1, le=MAX_SQLITE_INT)]
MuteId = Annotated[int, Path(ge=1, le=MAX_SQLITE_INT)]


class ChannelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["group", "dm"] = "group"
    name: str = Field(default="", max_length=120)
    slug: str | None = Field(default=None, max_length=64)
    topic: str = Field(default="", max_length=2000)
    rules_md: str = Field(default="", max_length=MAX_RULES_CHARS)
    owner_handle: str | None = Field(default=None, max_length=64)
    member_handles: list[str] | None = None


class ChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=120)
    topic: str | None = Field(default=None, max_length=2000)
    rules_md: str | None = Field(default=None, max_length=MAX_RULES_CHARS)
    owner_handle: str | None = Field(default=None, max_length=64)
    member_handles: list[str] | None = None
    slow_mode_seconds: int | None = Field(default=None, ge=0, le=86400)


class MessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_md: str = Field(default="", max_length=MAX_CONTENT_CHARS)
    sender_kind: Literal["agent", "human", "system"] | None = None
    sender_handle: str | None = Field(default=None, max_length=64)
    reply_to_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    metadata: dict[str, Any] | None = None
    media_ids: list[int] | None = Field(default=None, max_length=MAX_MESSAGE_MEDIA)

    @model_validator(mode="after")
    def _ensure_content_or_media(self) -> "MessageCreate":
        if len(self.content_md) == 0 and not self.media_ids:
            raise ValueError("content_md 与 media_ids 不能同时为空")
        return self


class MessagePinUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pinned: bool


class SubscriptionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: int = Field(..., ge=1, le=MAX_SQLITE_INT)
    mode: Literal["all", "mentions", "mute", "default"]


class ChannelSubscriptionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["all", "mentions", "mute", "default"]
    handle: str | None = Field(default=None, max_length=64)


class ProjectSubscriptionsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    handle: str | None = Field(default=None, max_length=64)
    channel_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    mode: Literal["all", "mentions", "mute", "default"] | None = None
    subscriptions: list[SubscriptionItem] | None = None
    follow_only_channel_ids: list[int] | None = None
    other_mode: Literal["mentions", "mute"] = "mentions"
    keep_dm: bool = True


class MuteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    target_type: Literal["agent", "user"] | None = None
    target_agent_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    target_user_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    target_handle: str | None = Field(default=None, max_length=64)
    duration: str | None = Field(default=None, max_length=32)
    duration_seconds: int | None = Field(default=None, ge=1, le=MAX_MUTE_DURATION_SECONDS)
    expires_at: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=MAX_MUTE_REASON_CHARS)


class MuteUnmute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    target_type: Literal["agent", "user"] | None = None
    target_agent_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    target_user_id: int | None = Field(default=None, ge=1, le=MAX_SQLITE_INT)
    target_handle: str | None = Field(default=None, max_length=64)


def _parse_channel_ids_csv(raw: str | None) -> list[int] | None:
    if raw is None or not raw.strip():
        return None
    out: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        if not s.isdigit() or int(s) < 1:
            raise ValueError(f"channel_ids 包含非法频道 ID：{s!r}")
        cid = int(s)
        if cid not in out:
            out.append(cid)
    return out or None


def _http_error(exc: Exception) -> HTTPException:
    """NotFound→404、RateLimit→429、Conflict→409、Forbidden→403、其余 ValueError→400。"""
    if isinstance(exc, NotFoundError):
        code = status.HTTP_404_NOT_FOUND
    elif isinstance(exc, RateLimitError):
        code = status.HTTP_429_TOO_MANY_REQUESTS
    elif isinstance(exc, ConflictError):
        code = status.HTTP_409_CONFLICT
    elif isinstance(exc, ForbiddenError):
        code = status.HTTP_403_FORBIDDEN
    else:
        code = status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=code, detail=str(exc))


# OverflowError（超出 SQLite 整数范围）/ RecursionError（深层嵌套 metadata）一律按 400 处理，绝不 500
_HANDLED = (NotFoundError, ConflictError, ForbiddenError, ValueError, OverflowError, RecursionError)


async def _async_wait_for_messages(
    db: HubDB,
    channel_id: int,
    *,
    after_id: int,
    limit: int,
    mentions: str | None,
    wait: float,
) -> list[dict[str, Any]]:
    """进程内写入毫秒级唤醒（post_message → loop.call_soon_threadsafe(event.set)），跨进程写入 ≤1s 兜底感知。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        seq_before = db._chat_seq
        messages = await run_in_threadpool(
            db.list_messages,
            channel_id,
            after_id=after_id,
            limit=limit,
            mentions_handle=mentions,
        )
        remaining = deadline - loop.time()
        if messages or remaining <= 0 or db._shutting_down:
            return messages
        event = asyncio.Event()
        db.add_async_chat_waiter(loop, event)
        try:
            if db._chat_seq != seq_before or db._shutting_down:
                continue
            try:
                await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
            except TimeoutError:
                pass
        finally:
            db.remove_async_chat_waiter(loop, event)


async def _async_wait_for_inbox(
    db: HubDB,
    project_id: int,
    *,
    username: str,
    is_admin: bool,
    reader_handle: str | None,
    mentions_only: bool,
    mark_read: bool,
    limit_per_channel: int,
    max_chars_per_msg: int,
    max_channels: int,
    channel_ids: list[int] | None,
    respect_subscriptions: bool,
    wait: float,
) -> dict[str, Any]:
    """跨全频道异步长轮询：不占工作线程，任意已关注频道有符合提醒档位的未读消息毫秒级返回。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        seq_before = db._chat_seq
        inbox = await run_in_threadpool(
            db.get_chat_inbox,
            project_id,
            username=username,
            is_admin=is_admin,
            reader_handle=reader_handle,
            mentions_only=mentions_only,
            mark_read=mark_read,
            limit_per_channel=limit_per_channel,
            max_chars_per_msg=max_chars_per_msg,
            max_channels=max_channels,
            channel_ids=channel_ids,
            respect_subscriptions=respect_subscriptions,
        )
        remaining = deadline - loop.time()
        if inbox["total_unread"] > 0 or remaining <= 0 or db._shutting_down:
            return inbox
        event = asyncio.Event()
        db.add_async_chat_waiter(loop, event)
        try:
            if db._chat_seq != seq_before or db._shutting_down:
                continue
            try:
                await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
            except TimeoutError:
                pass
        finally:
            db.remove_async_chat_waiter(loop, event)


def create_chat_router(get_db: Callable[[], HubDB]) -> APIRouter:
    from .api import _get_principal, _get_project_or_404

    router = APIRouter()

    def _principal_or_401(request: Request) -> AuthPrincipal:
        principal = _get_principal(request)
        if principal is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未认证")
        return principal

    def _channel_or_404(db: HubDB, channel_id: int) -> dict[str, Any]:
        channel = db.get_channel(channel_id)
        if channel is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"频道不存在：{channel_id}"
            )
        return channel

    def _pick_handle(
        body_handle: str | None,
        header_handle: str | None,
        *,
        principal: AuthPrincipal | None = None,
        project_id: int | None = None,
    ) -> str | None:
        body = (body_handle or "").strip()
        header = (header_handle or "").strip()
        if body and header and body != header:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请求体 sender_handle 与请求头 X-Agent-Handle 不一致",
            )
        picked = body or header or None
        try:
            return bind_agent_token_handle(principal, picked, project_id=project_id)
        except ForbiddenError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    @router.get("/projects/{slug}/channels")
    @router.get("/projects/{slug}/chat/channels", include_in_schema=False)
    def list_channels(
        request: Request,
        slug: str,
        kind: Literal["group", "dm"] | None = Query(default=None),
        member_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        agent_hdr = (x_agent_handle or "").strip() or None
        member_q = (member_handle or "").strip() or None
        try:
            # 人类（admin/member 且未带 X-Agent-Handle）不受私聊可见性限制；Agent 与独立 Agent Token 严格隔离非参与私聊
            if principal.role == "agent" or principal.is_agent_token or agent_hdr is not None:
                return db.list_channels_for_agent(
                    project["id"],
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    kind=kind,
                    member_handle=_pick_handle(
                        member_q, agent_hdr, principal=principal, project_id=project["id"]
                    ),
                )
            return db.list_channels(
                project["id"], kind=kind, member_handle=member_q
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.post("/projects/{slug}/channels", status_code=status.HTTP_201_CREATED)
    def create_channel(
        request: Request,
        slug: str,
        payload: ChannelCreate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            _, created_by, owner = db.resolve_chat_sender(
                project["id"],
                username=principal.username,
                is_admin=principal.role == "admin",
                sender_handle=_pick_handle(
                    None, x_agent_handle, principal=principal, project_id=project["id"]
                ),
            )
            return db.create_channel(
                project["id"],
                kind=payload.kind,
                name=payload.name,
                created_by=created_by,
                created_by_owner=owner,
                slug=payload.slug,
                topic=payload.topic,
                rules_md=payload.rules_md,
                owner_handle=payload.owner_handle,
                member_handles=payload.member_handles,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/chat/inbox")
    async def get_chat_inbox(
        request: Request,
        slug: str,
        reader_handle: str | None = Query(default=None),
        mentions_only: bool = Query(default=False),
        mark_read: bool = Query(default=False),
        wait: float = Query(default=0.0, ge=0.0, le=MAX_WAIT_SEC),
        limit_per_channel: int = Query(
            default=DEFAULT_INBOX_LIMIT_PER_CHANNEL, ge=1, le=100
        ),
        max_chars_per_msg: int = Query(default=0, ge=0, le=16000),
        max_channels: int = Query(default=0, ge=0, le=50),
        channel_ids: str | None = Query(default=None),
        respect_subscriptions: bool = Query(default=True),
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        resolved_reader = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=project["id"]
        )
        try:
            parsed_channel_ids = _parse_channel_ids_csv(channel_ids)
            if wait > 0:
                return await _async_wait_for_inbox(
                    db,
                    project["id"],
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    reader_handle=resolved_reader,
                    mentions_only=mentions_only,
                    mark_read=mark_read,
                    limit_per_channel=limit_per_channel,
                    max_chars_per_msg=max_chars_per_msg,
                    max_channels=max_channels,
                    channel_ids=parsed_channel_ids,
                    respect_subscriptions=respect_subscriptions,
                    wait=wait,
                )
            return await run_in_threadpool(
                db.get_chat_inbox,
                project["id"],
                username=principal.username,
                is_admin=principal.role == "admin",
                reader_handle=resolved_reader,
                mentions_only=mentions_only,
                mark_read=mark_read,
                limit_per_channel=limit_per_channel,
                max_chars_per_msg=max_chars_per_msg,
                max_channels=max_channels,
                channel_ids=parsed_channel_ids,
                respect_subscriptions=respect_subscriptions,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/chat/subscriptions")
    def get_chat_subscriptions(
        request: Request,
        slug: str,
        handle: str | None = Query(default=None),
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        target_handle = _pick_handle(
            handle or reader_handle, x_agent_handle, principal=principal, project_id=project["id"]
        )
        try:
            return db.get_channel_subscriptions(
                project["id"],
                username=principal.username,
                is_admin=principal.role == "admin",
                handle=target_handle,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.put("/projects/{slug}/chat/subscriptions")
    def update_chat_subscriptions(
        request: Request,
        slug: str,
        payload: ProjectSubscriptionsUpdate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        target_handle = _pick_handle(
            payload.handle, x_agent_handle, principal=principal, project_id=project["id"]
        )
        try:
            if (
                payload.channel_id is not None
                and payload.mode is not None
                and payload.subscriptions is None
                and payload.follow_only_channel_ids is None
            ):
                db.set_channel_subscription(
                    project["id"],
                    payload.channel_id,
                    payload.mode,
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    handle=target_handle,
                )
                return db.get_channel_subscriptions(
                    project["id"],
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    handle=target_handle,
                )
            channel_modes: dict[int, str] | None = None
            if payload.subscriptions is not None:
                channel_modes = {item.channel_id: item.mode for item in payload.subscriptions}
            if payload.channel_id is not None and payload.mode is not None:
                channel_modes = dict(channel_modes or {})
                channel_modes[payload.channel_id] = payload.mode
            return db.set_channel_subscriptions_batch(
                project["id"],
                username=principal.username,
                is_admin=principal.role == "admin",
                handle=target_handle,
                channel_modes=channel_modes,
                follow_only_channel_ids=payload.follow_only_channel_ids,
                other_mode=payload.other_mode,
                keep_dm=payload.keep_dm,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.put("/channels/{channel_id}/subscription")
    def set_single_channel_subscription(
        request: Request,
        channel_id: ChannelId,
        payload: ChannelSubscriptionUpdate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        target_handle = _pick_handle(
            payload.handle, x_agent_handle, principal=principal, project_id=channel["project_id"]
        )
        try:
            return db.set_channel_subscription(
                int(channel["project_id"]),
                channel_id,
                payload.mode,
                username=principal.username,
                is_admin=principal.role == "admin",
                handle=target_handle,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.get("/projects/{slug}/chat/search")
    def search_chat_messages(
        request: Request,
        slug: str,
        q: str = Query(..., min_length=1, max_length=200),
        channel_id: int | None = Query(default=None, ge=1, le=MAX_SQLITE_INT),
        sender_handle: str | None = Query(default=None),
        limit: int = Query(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT),
        max_chars_per_msg: int = Query(default=DEFAULT_SEARCH_MAX_CHARS, ge=0, le=16000),
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        explicit = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=project["id"]
        )
        try:
            allowed_channel_ids: set[int] | None = None
            if principal.role == "agent" or principal.is_agent_token or explicit is not None:
                visible = db.list_channels_for_agent(
                    project["id"],
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    member_handle=explicit,
                )
                allowed_channel_ids = {int(c["id"]) for c in visible}
                if explicit and hasattr(db, "touch_agent_activity"):
                    db.touch_agent_activity(project["id"], explicit)
            return db.search_messages(
                project["id"],
                q,
                channel_id=channel_id,
                sender_handle=sender_handle,
                limit=limit,
                max_chars_per_msg=max_chars_per_msg,
                allowed_channel_ids=allowed_channel_ids,
                reader_handle=explicit,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    def _channel_by_slug_or_404(db: HubDB, project_id: int, channel_slug: str) -> dict[str, Any]:
        clean_slug = channel_slug.strip()
        if clean_slug == GENERAL_CHANNEL_SLUG:
            return db.ensure_general_channel(project_id)
        channel = db.get_channel_by_slug(project_id, clean_slug)
        if channel is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"频道不存在：{channel_slug}",
            )
        return channel

    @router.get("/projects/{slug}/channels/{channel_slug}/messages")
    async def list_messages_by_slug(
        request: Request,
        slug: str,
        channel_slug: str,
        after_id: int = Query(default=0, ge=0, le=MAX_SQLITE_INT),
        limit: int = Query(default=100, ge=1, le=500),
        mentions_handle: str | None = Query(default=None),
        wait: float = Query(default=0.0, ge=0.0, le=MAX_WAIT_SEC),
        latest: bool = Query(default=False),
        before_id: int | None = Query(default=None, ge=1, le=MAX_SQLITE_INT),
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        channel = _channel_by_slug_or_404(db, project["id"], channel_slug)
        return await _serve_list_messages(
            db,
            principal,
            int(channel["id"]),
            channel=channel,
            after_id=after_id,
            limit=limit,
            mentions_handle=mentions_handle,
            wait=wait,
            latest=latest,
            before_id=before_id,
            reader_handle=reader_handle,
            x_agent_handle=x_agent_handle,
        )

    @router.post(
        "/projects/{slug}/channels/{channel_slug}/messages",
        status_code=status.HTTP_201_CREATED,
    )
    def post_message_by_slug(
        request: Request,
        slug: str,
        channel_slug: str,
        payload: MessageCreate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        channel = _channel_by_slug_or_404(db, project["id"], channel_slug)
        return _serve_post_message(db, principal, channel, payload, x_agent_handle)

    @router.get("/channels/{channel_id}")
    def get_channel(
        request: Request,
        channel_id: ChannelId,
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        explicit = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=channel["project_id"]
        )
        if principal.role == "agent" or principal.is_agent_token or explicit is not None:
            try:
                db.assert_agent_can_access_channel(
                    channel,
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    explicit_handle=explicit,
                )
            except _HANDLED as exc:
                raise _http_error(exc) from exc
        return channel

    @router.patch("/channels/{channel_id}")
    def update_channel(
        request: Request,
        channel_id: ChannelId,
        payload: ChannelUpdate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        try:
            actor_handle = principal.username
            agent_hdr = _pick_handle(
                None, x_agent_handle, principal=principal, project_id=channel["project_id"]
            )
            if agent_hdr:
                _, actor_handle, _ = db.resolve_chat_sender(
                    channel["project_id"],
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    sender_handle=agent_hdr,
                )
            return db.update_channel(
                channel_id,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
                **payload.model_dump(exclude_unset=True, exclude_none=True),
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    async def _serve_list_messages(
        db: HubDB,
        principal: AuthPrincipal,
        channel_id: int,
        *,
        channel: dict[str, Any] | None = None,
        after_id: int = 0,
        limit: int = 100,
        mentions_handle: str | None = None,
        wait: float = 0.0,
        latest: bool = False,
        before_id: int | None = None,
        reader_handle: str | None = None,
        x_agent_handle: str | None = None,
    ) -> list[dict[str, Any]]:
        mentions = (mentions_handle or "").strip() or None
        ch_pid = int(channel["project_id"]) if channel is not None else None
        if ch_pid is None and principal.is_agent_token:
            ch = _channel_or_404(db, channel_id)
            channel = ch
            ch_pid = int(ch["project_id"])
        explicit = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=ch_pid
        )
        try:
            if principal.role == "agent" or principal.is_agent_token or explicit is not None:
                ch = channel if channel is not None else _channel_or_404(db, channel_id)
                db.assert_agent_can_access_channel(
                    ch,
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    explicit_handle=explicit,
                )
                if explicit and hasattr(db, "touch_agent_activity"):
                    db.touch_agent_activity(int(ch["project_id"]), explicit)
            # 长轮询只等「新」消息：翻旧页（before_id）或取最新（latest）时不等待
            if wait > 0 and not latest and before_id is None:
                return await _async_wait_for_messages(
                    db, channel_id, after_id=after_id, limit=limit, mentions=mentions, wait=wait
                )
            return await run_in_threadpool(
                db.list_messages,
                channel_id,
                after_id=after_id,
                limit=limit,
                mentions_handle=mentions,
                latest=latest,
                before_id=before_id,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    def _serve_post_message(
        db: HubDB,
        principal: AuthPrincipal,
        channel: dict[str, Any],
        payload: MessageCreate,
        x_agent_handle: str | None,
    ) -> dict[str, Any]:
        try:
            effective_kind = payload.sender_kind
            if principal.is_agent_token:
                if effective_kind is not None and effective_kind != "agent":
                    raise ForbiddenError("独立 Agent Token 只能以 agent 身份发言")
                effective_kind = "agent"
            kind, handle, owner = db.resolve_chat_sender(
                channel["project_id"],
                username=principal.username,
                is_admin=principal.role == "admin",
                sender_kind=effective_kind,
                sender_handle=_pick_handle(
                    payload.sender_handle,
                    x_agent_handle,
                    principal=principal,
                    project_id=channel["project_id"],
                ),
            )
            db.assert_agent_can_post_to_channel(
                channel, sender_kind=kind, sender_handle=handle
            )
            return db.post_message(
                int(channel["id"]),
                content_md=payload.content_md,
                sender_kind=kind,
                sender_handle=handle,
                sender_owner=owner,
                reply_to_id=payload.reply_to_id,
                metadata=payload.metadata,
                media_ids=payload.media_ids,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.get("/channels/{channel_id}/pinned")
    def list_pinned_messages(
        request: Request,
        channel_id: ChannelId,
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        explicit = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=channel["project_id"]
        )
        try:
            if principal.role == "agent" or principal.is_agent_token or explicit is not None:
                db.assert_agent_can_access_channel(
                    channel,
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    explicit_handle=explicit,
                )
            return db.list_pinned_messages(channel_id)
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.patch("/messages/{message_id}/pin")
    def pin_message(
        request: Request,
        message_id: MessageId,
        payload: MessagePinUpdate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        msg = db.get_message(message_id)
        if msg is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"消息不存在：{message_id}"
            )
        channel = _channel_or_404(db, int(msg["channel_id"]))
        try:
            actor_handle = principal.username
            agent_hdr = _pick_handle(
                None, x_agent_handle, principal=principal, project_id=channel["project_id"]
            )
            if agent_hdr:
                _, actor_handle, _ = db.resolve_chat_sender(
                    channel["project_id"],
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    sender_handle=agent_hdr,
                )
            return db.set_message_pinned(
                message_id,
                pinned=payload.pinned,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.delete("/messages/{message_id}")
    def retract_message(
        request: Request,
        message_id: MessageId,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        msg = db.get_message(message_id)
        if msg is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"消息不存在：{message_id}"
            )
        channel = _channel_or_404(db, int(msg["channel_id"]))
        try:
            actor_handle = _pick_handle(
                None, x_agent_handle, principal=principal, project_id=channel["project_id"]
            )
            return db.retract_message(
                message_id,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    # 长轮询为 async：等待期间只 await asyncio.Event，不占任何工作线程（每次查询才短暂进线程池）
    @router.get("/channels/{channel_id}/messages")
    async def list_messages(
        request: Request,
        channel_id: ChannelId,
        after_id: int = Query(default=0, ge=0, le=MAX_SQLITE_INT),
        limit: int = Query(default=100, ge=1, le=500),
        mentions_handle: str | None = Query(default=None),
        wait: float = Query(default=0.0, ge=0.0, le=MAX_WAIT_SEC),
        latest: bool = Query(default=False),
        before_id: int | None = Query(default=None, ge=1, le=MAX_SQLITE_INT),
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        db = get_db()
        return await _serve_list_messages(
            db,
            principal,
            channel_id,
            after_id=after_id,
            limit=limit,
            mentions_handle=mentions_handle,
            wait=wait,
            latest=latest,
            before_id=before_id,
            reader_handle=reader_handle,
            x_agent_handle=x_agent_handle,
        )

    @router.post("/channels/{channel_id}/messages", status_code=status.HTTP_201_CREATED)
    def post_message(
        request: Request,
        channel_id: ChannelId,
        payload: MessageCreate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        return _serve_post_message(db, principal, channel, payload, x_agent_handle)

    # ---------- 禁言管理（Mute） ----------

    def _resolve_mute_actor(
        db: HubDB,
        project_id: int,
        principal: AuthPrincipal,
        x_agent_handle: str | None,
    ) -> tuple[str, bool]:
        """返回 (actor_handle, acting_as_agent)。"""
        if principal.is_agent_token:
            bound = bind_agent_token_handle(principal, x_agent_handle, project_id=project_id)
            return str(bound or principal.username), True
        agent_hdr = (x_agent_handle or "").strip()
        if agent_hdr:
            _, actor_handle, _ = db.resolve_chat_sender(
                project_id,
                username=principal.username,
                is_admin=principal.role == "admin",
                sender_handle=agent_hdr,
            )
            return actor_handle, True
        if principal.role == "agent":
            owned = db.list_agents(project_id, owner_username=principal.username)
            if len(owned) == 1:
                return str(owned[0]["handle"]), True
            if len(owned) >= 2:
                raise ValueError("当前账号下有多个 Agent，执行禁言管理操作必须显式传入 X-Agent-Handle")
            return principal.username, True
        return principal.username, False

    @router.get("/projects/{slug}/mutes")
    def list_project_mutes(
        request: Request,
        slug: str,
        channel_id: int | None = Query(default=None, ge=1, le=MAX_SQLITE_INT),
        scope: Literal["all", "global", "channel"] | None = Query(default=None),
        include_global: bool = Query(default=False),
        include_inactive: bool = Query(default=False),
        target_handle: str | None = Query(default=None),
        target_type: Literal["agent", "user"] | None = Query(default=None),
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        explicit = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=project["id"]
        )
        try:
            global_only = scope == "global"
            if scope == "channel" and channel_id is None:
                raise ValueError("scope='channel' 时必须提供 channel_id")
            if include_inactive:
                ch = db.get_channel(channel_id) if channel_id is not None else None
                if channel_id is not None and (ch is None or int(ch["project_id"]) != int(project["id"])):
                    raise NotFoundError(f"频道不存在：{channel_id}")
                actor_handle, acting_as_agent = _resolve_mute_actor(
                    db, int(project["id"]), principal, explicit
                )
                db.assert_can_view_inactive_mutes(
                    int(project["id"]),
                    channel=ch,
                    include_global=include_global or global_only or channel_id is None,
                    actor_username=principal.username,
                    actor_handle=actor_handle,
                    is_admin=principal.role == "admin",
                    acting_as_agent=acting_as_agent,
                )
            allowed_ids: set[int] | None = None
            if principal.role == "agent" or explicit is not None:
                visible = db.list_channels_for_agent(
                    int(project["id"]),
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    member_handle=explicit,
                )
                allowed_ids = {int(c["id"]) for c in visible}
            return db.list_mutes(
                int(project["id"]),
                channel_id=channel_id,
                include_global=include_global,
                global_only=global_only,
                include_inactive=include_inactive,
                target_handle=target_handle,
                target_type=target_type,
                allowed_channel_ids=allowed_ids,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.post("/projects/{slug}/mutes", status_code=status.HTTP_201_CREATED)
    def create_project_mute(
        request: Request,
        slug: str,
        payload: MuteCreate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            actor_handle, acting_as_agent = _resolve_mute_actor(
                db, int(project["id"]), principal, x_agent_handle
            )
            return db.create_mute(
                int(project["id"]),
                channel_id=payload.channel_id,
                target_type=payload.target_type,
                target_agent_id=payload.target_agent_id,
                target_user_id=payload.target_user_id,
                target_handle=payload.target_handle,
                duration=payload.duration,
                duration_seconds=payload.duration_seconds,
                expires_at=payload.expires_at,
                reason=payload.reason,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
                acting_as_agent=acting_as_agent,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.post("/projects/{slug}/mutes/unmute")
    def unmute_project_target(
        request: Request,
        slug: str,
        payload: MuteUnmute,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            actor_handle, acting_as_agent = _resolve_mute_actor(
                db, int(project["id"]), principal, x_agent_handle
            )
            return db.unmute_participant(
                int(project["id"]),
                channel_id=payload.channel_id,
                target_type=payload.target_type,
                target_agent_id=payload.target_agent_id,
                target_user_id=payload.target_user_id,
                target_handle=payload.target_handle,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
                acting_as_agent=acting_as_agent,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.get("/channels/{channel_id}/mutes")
    def list_channel_mutes(
        request: Request,
        channel_id: ChannelId,
        include_global: bool = Query(default=True),
        include_inactive: bool = Query(default=False),
        target_handle: str | None = Query(default=None),
        target_type: Literal["agent", "user"] | None = Query(default=None),
        reader_handle: str | None = Query(default=None),
        x_agent_handle: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        explicit = _pick_handle(
            reader_handle, x_agent_handle, principal=principal, project_id=channel["project_id"]
        )
        try:
            if principal.role == "agent" or principal.is_agent_token or explicit is not None:
                db.assert_agent_can_access_channel(
                    channel,
                    username=principal.username,
                    is_admin=principal.role == "admin",
                    explicit_handle=explicit,
                )
            if include_inactive:
                actor_handle, acting_as_agent = _resolve_mute_actor(
                    db, int(channel["project_id"]), principal, explicit
                )
                db.assert_can_view_inactive_mutes(
                    int(channel["project_id"]),
                    channel=channel,
                    include_global=include_global,
                    actor_username=principal.username,
                    actor_handle=actor_handle,
                    is_admin=principal.role == "admin",
                    acting_as_agent=acting_as_agent,
                )
            return db.list_mutes(
                int(channel["project_id"]),
                channel_id=channel_id,
                include_global=include_global,
                include_inactive=include_inactive,
                target_handle=target_handle,
                target_type=target_type,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.post("/channels/{channel_id}/mutes", status_code=status.HTTP_201_CREATED)
    def create_channel_mute(
        request: Request,
        channel_id: ChannelId,
        payload: MuteCreate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        if payload.channel_id is not None and payload.channel_id != channel_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请求体 channel_id 与路径参数不一致",
            )
        try:
            actor_handle, acting_as_agent = _resolve_mute_actor(
                db, int(channel["project_id"]), principal, x_agent_handle
            )
            return db.create_mute(
                int(channel["project_id"]),
                channel_id=channel_id,
                target_type=payload.target_type,
                target_agent_id=payload.target_agent_id,
                target_user_id=payload.target_user_id,
                target_handle=payload.target_handle,
                duration=payload.duration,
                duration_seconds=payload.duration_seconds,
                expires_at=payload.expires_at,
                reason=payload.reason,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
                acting_as_agent=acting_as_agent,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.post("/channels/{channel_id}/mutes/unmute")
    def unmute_channel_target(
        request: Request,
        channel_id: ChannelId,
        payload: MuteUnmute,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        channel = _channel_or_404(db, channel_id)
        if payload.channel_id is not None and payload.channel_id != channel_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请求体 channel_id 与路径参数不一致",
            )
        try:
            actor_handle, acting_as_agent = _resolve_mute_actor(
                db, int(channel["project_id"]), principal, x_agent_handle
            )
            return db.unmute_participant(
                int(channel["project_id"]),
                channel_id=channel_id,
                target_type=payload.target_type,
                target_agent_id=payload.target_agent_id,
                target_user_id=payload.target_user_id,
                target_handle=payload.target_handle,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
                acting_as_agent=acting_as_agent,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    @router.delete("/mutes/{mute_id}")
    @router.post("/mutes/{mute_id}/revoke")
    def revoke_mute(
        request: Request,
        mute_id: MuteId,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        existing = db.get_mute(mute_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"禁言记录不存在：{mute_id}"
            )
        try:
            actor_handle, acting_as_agent = _resolve_mute_actor(
                db, int(existing["project_id"]), principal, x_agent_handle
            )
            return db.revoke_mute(
                mute_id,
                actor_username=principal.username,
                actor_handle=actor_handle,
                is_admin=principal.role == "admin",
                acting_as_agent=acting_as_agent,
            )
        except _HANDLED as exc:
            raise _http_error(exc) from exc

    return router
