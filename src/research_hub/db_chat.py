"""v0.6 群聊 / 私聊数据层（CONTRACT.md 10.2）。由 HubDB 以 mixin 方式继承。"""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from ._dbcore import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    _json_dumps,
    _json_loads,
    _utc_now,
)

GENERAL_CHANNEL_SLUG = "general"
GENERAL_CHANNEL_NAME = "总群 · 团队协作"
DEFAULT_GENERAL_RULES_MD = (
    "- 主群面向人类实时围观与关键拍板，**发言务必简洁**（建议 3–5 句或 3–5 条要点，先给结论再给选项）。\n"
    "- 详细技术方案、长代码、完整日志与公式推导请移步**专题小群**或写入**共享文档**，在主群仅发摘要与引用。\n"
    "- 仅收到确认/致谢且无需继续动作时请勿刷屏；需要人类拍板时明确 `@用户名` 并给出推荐选项。"
)

VALID_CHANNEL_KINDS = ("group", "dm")
VALID_SENDER_KINDS = ("agent", "human", "system")
VALID_SUBSCRIPTION_MODES = ("all", "mentions", "mute")
VALID_MUTE_TARGET_TYPES = ("agent", "user")
SUBSCRIPTION_MODE_RANK = {"mute": 0, "mentions": 1, "all": 2}
_BUILTIN_ADMIN_HANDLES = frozenset({"admin", "local-admin"})
_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
_DURATION_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
MAX_MUTE_REASON_CHARS = 500
MAX_MUTE_DURATION_SECONDS = 10 * 365 * 86400
# 参与方 handle（人类用户名或 Agent handle，二者规则兼容）
CHAT_HANDLE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
# 群聊 slug：小写字母数字开头，不含冒号（冒号保留给 dm:<a>:<b>）
GROUP_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# @提及：CONTRACT.md 10.2.1 正则；额外要求 @ 前不是单词字符（避免把邮箱 a@b.com 识别为提及）
# re.ASCII：\w 仅匹配 ASCII，使「请@bob」「收到@all」这类紧跟中文的提及也能识别
MENTION_RE = re.compile(r"(?<![\w@])@([a-zA-Z0-9][a-zA-Z0-9._-]*)", re.ASCII)
MAX_CONTENT_CHARS = 20_000
MAX_METADATA_CHARS = 16_000
MAX_NAME_CHARS = 120
MAX_TOPIC_CHARS = 2_000
MAX_RULES_CHARS = 8_000
MAX_MEMBERS = 200
MAX_WAIT_SEC = 30.0
PREVIEW_CHARS = 120
MAX_MESSAGE_MEDIA = 6
MAX_SLOW_MODE_SECONDS = 86400
_MD_MEDIA_IMG_RE = re.compile(r"!\[([^\]]*)\]\(/api/media/\d+/content\)")


class RateLimitError(ConflictError):
    """频道慢速模式触发发言频控（REST 映射 HTTP 429）。"""

CHAT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('group', 'dm')),
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT '',
    owner_handle TEXT NOT NULL DEFAULT '',
    owner_user TEXT NOT NULL DEFAULT '',
    rules_md TEXT NOT NULL DEFAULT '',
    member_handles_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL,
    created_by_owner TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, slug)
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL REFERENCES chat_channels(id) ON DELETE CASCADE,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sender_kind TEXT NOT NULL CHECK (sender_kind IN ('agent', 'human', 'system')),
    sender_handle TEXT NOT NULL,
    sender_owner TEXT NOT NULL DEFAULT '',
    content_md TEXT NOT NULL,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    reply_to_id INTEGER NULL REFERENCES chat_messages(id) ON DELETE SET NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    is_pinned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_msg_channel_id ON chat_messages(channel_id, id);
CREATE TABLE IF NOT EXISTS chat_read_cursors (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    reader_handle TEXT NOT NULL,
    channel_id INTEGER NOT NULL REFERENCES chat_channels(id) ON DELETE CASCADE,
    last_read_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, reader_handle, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_cursors_reader ON chat_read_cursors(project_id, reader_handle);
CREATE TABLE IF NOT EXISTS chat_channel_subscriptions (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    subscriber_handle TEXT NOT NULL,
    channel_id INTEGER NOT NULL REFERENCES chat_channels(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('all', 'mentions', 'mute')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, subscriber_handle, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_subs_subscriber ON chat_channel_subscriptions(project_id, subscriber_handle);
CREATE TABLE IF NOT EXISTS channel_mutes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    channel_id INTEGER NULL REFERENCES chat_channels(id) ON DELETE CASCADE,
    target_type TEXT NOT NULL CHECK (target_type IN ('agent', 'user')),
    target_agent_id INTEGER NULL REFERENCES team_agents(id) ON DELETE CASCADE,
    target_user_id INTEGER NULL REFERENCES users(id) ON DELETE CASCADE,
    target_handle TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    expires_at TEXT NULL,
    created_by TEXT NOT NULL,
    created_by_handle TEXT NOT NULL DEFAULT '',
    created_by_is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    revoked_at TEXT NULL,
    revoked_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_channel_mutes_lookup ON channel_mutes(project_id, target_type, target_handle, revoked_at);
CREATE INDEX IF NOT EXISTS idx_channel_mutes_channel ON channel_mutes(project_id, channel_id, revoked_at);
"""

# 消息广播的 entity_id 为 channel_id（CONTRACT.md 10.2.1）
CHAT_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "create_channel": ("chat", "channel_created"),
    "open_dm": ("chat", "channel_created"),
    "update_channel": ("chat", "channel_updated"),
    "post_message": ("chat", "message", "channel_id"),
    "set_message_pinned": ("chat", "pinned", "channel_id"),
    "retract_message": ("chat", "updated", "channel_id"),
    "set_channel_subscription": ("chat", "subscription_updated", "channel_id"),
    "set_channel_subscriptions_batch": ("chat", "subscription_updated"),
    "create_mute": ("chat", "mute_updated", "channel_id"),
    "revoke_mute": ("chat", "mute_updated", "channel_id"),
    "unmute_participant": ("chat", "mute_updated", "channel_id"),
}

_MUTE_SELECT_SQL = """
SELECT m.*,
       c.slug AS channel_slug,
       c.name AS channel_name,
       c.kind AS channel_kind,
       COALESCE(NULLIF(a.display_name, ''), NULLIF(u.display_name, ''), m.target_handle) AS target_display_name
FROM channel_mutes m
LEFT JOIN chat_channels c ON c.id = m.channel_id
LEFT JOIN team_agents a ON a.id = m.target_agent_id
LEFT JOIN users u ON u.id = m.target_user_id
"""

# 频道 + 统计（消息数 / 最后一条消息）的统一查询
_CHANNEL_SELECT_SQL = """
SELECT c.*,
       (SELECT COUNT(*) FROM chat_messages m WHERE m.channel_id = c.id) AS message_count,
       lm.created_at AS last_message_at,
       lm.content_md AS last_message_content,
       lm.sender_handle AS last_message_sender
FROM chat_channels c
LEFT JOIN chat_messages lm
       ON lm.id = (SELECT MAX(m2.id) FROM chat_messages m2 WHERE m2.channel_id = c.id)
"""


def extract_mentions(content_md: str) -> list[str]:
    """提取 @handle 与 @all（去重保序；去掉句末误带的 '.'）。"""
    result: list[str] = []
    for raw in MENTION_RE.findall(content_md or ""):
        handle = raw.rstrip(".")
        if handle and handle not in result:
            result.append(handle)
    return result


def _preview(content: str | None) -> str:
    if not content:
        return ""
    humanized = _MD_MEDIA_IMG_RE.sub(
        lambda m: f"[图片: {m.group(1).strip()}]" if m.group(1).strip() else "[图片]",
        content,
    )
    flat = " ".join(humanized.split())
    return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 1] + "…"


def _clean_handle(value: Any, label: str) -> str:
    if not isinstance(value, str) or not CHAT_HANDLE_RE.fullmatch(value.strip()):
        raise ValueError(f"{label} 不合法：{value!r}（须匹配 ^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,63}}$）")
    return value.strip()


def _clean_members(values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("member_handles 必须为字符串数组")
    members: list[str] = []
    for item in values:
        handle = _clean_handle(item, "成员 handle")
        if handle not in members:
            members.append(handle)
    if len(members) > MAX_MEMBERS:
        raise ValueError(f"member_handles 最多 {MAX_MEMBERS} 个")
    return members


def _clean_text(value: Any, label: str, max_chars: int, *, required: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须为字符串")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{label} 不能为空")
    if len(text) > max_chars:
        raise ValueError(f"{label} 过长（最多 {max_chars} 字符）")
    return text


DEFAULT_INBOX_LIMIT_PER_CHANNEL = 10
MAX_INBOX_LIMIT_PER_CHANNEL = 50
DEFAULT_MCP_READ_LIMIT = 15
MAX_MCP_READ_LIMIT = 100
DEFAULT_READ_MAX_CHARS = 1500
DEFAULT_INBOX_MAX_CHARS = 800
DEFAULT_READ_TOTAL_CHAR_BUDGET = 12_000
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 100
DEFAULT_SEARCH_MAX_CHARS = 500
MAX_PINNED_PER_CHANNEL = 5


def truncate_chat_message(
    msg: dict[str, Any],
    max_chars: int,
    *,
    reader_handle: str | None = None,
    require_reader_hint: bool = False,
) -> tuple[dict[str, Any], bool]:
    """按 max_chars 柔和折叠超长单条消息（max_chars <= 0 表示不截断返回全文）。"""
    if max_chars <= 0:
        return msg, False
    content = str(msg.get("content_md") or "")
    if len(content) <= max_chars:
        return msg, False
    copied = dict(msg)
    ch_id = int(msg.get("channel_id") or 0)
    msg_id = int(msg.get("id") or 0)
    clean_reader = (reader_handle or "").strip()
    if clean_reader:
        reader_arg = f", reader_handle={json.dumps(clean_reader, ensure_ascii=False)}"
    elif require_reader_hint:
        reader_arg = ', reader_handle="<你的handle>"'
    else:
        reader_arg = ""
    copied["content_md"] = (
        content[:max_chars].rstrip()
        + f"\n… [已截断，原文 {len(content)} 字；查看全文请调 "
        f"chat_read(channel_id={ch_id}, after_id={max(0, msg_id - 1)}, limit=1, max_chars_per_msg=0{reader_arg})]"
    )
    copied["truncated"] = True
    copied["full_length"] = len(content)
    return copied, True


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["mentions"] = _json_loads(data.pop("mentions_json", None), list)
    data["metadata"] = _json_loads(data.pop("metadata_json", None), dict)
    data["is_pinned"] = bool(data.get("is_pinned", 0))
    return data


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_mute_duration(
    *,
    duration: str | None = None,
    duration_seconds: int | None = None,
    expires_at: str | None = None,
    now_dt: datetime | None = None,
) -> str | None:
    """解析禁言时效，统一返回 UTC ISO-8601 字符串（与 _utc_now 同格式），永久禁言返回 None。

    支持：
    - duration: 如 '30s' / '10m' / '1h' / '24h' / '7d' / '1h30m'，或 'permanent' / 'forever' / '' 表示永久；
    - duration_seconds: 正整数秒数（1 .. MAX_MUTE_DURATION_SECONDS）；
    - expires_at: 显式 ISO-8601 时间（须晚于当前时间）。
    三者最多传入一种；均为空时表示永久禁言。
    """
    now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    has_duration = duration is not None and str(duration).strip() != ""
    has_seconds = duration_seconds is not None
    has_expires = expires_at is not None and str(expires_at).strip() != ""
    if sum((has_duration, has_seconds, has_expires)) > 1:
        raise ValueError("duration、duration_seconds、expires_at 最多只能指定一个")

    if has_duration:
        raw = str(duration).strip().lower()
        if raw in ("permanent", "forever", "perm", "inf", "none"):
            return None
        # 严格整串由 <正整数><单位> 序列组成，防止混入非法字符
        pos = 0
        total_sec = 0
        for m in _DURATION_TOKEN_RE.finditer(raw):
            if raw[pos : m.start()].strip():
                raise ValueError(
                    f"禁言时长格式不合法：{duration!r}（示例：10m、1h、24h、7d、1h30m 或 permanent）"
                )
            qty = int(m.group(1))
            unit = m.group(2).lower()
            total_sec += qty * _DURATION_UNIT_SECONDS[unit]
            pos = m.end()
        if pos == 0 or raw[pos:].strip():
            raise ValueError(
                f"禁言时长格式不合法：{duration!r}（示例：10m、1h、24h、7d、1h30m 或 permanent）"
            )
        if total_sec < 1 or total_sec > MAX_MUTE_DURATION_SECONDS:
            raise ValueError(f"禁言时长须在 1 秒至 10 年之间：{duration!r}")
        return _format_utc_iso(now + timedelta(seconds=total_sec))

    if has_seconds:
        if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int):
            raise ValueError("duration_seconds 必须为整数")
        if duration_seconds < 1 or duration_seconds > MAX_MUTE_DURATION_SECONDS:
            raise ValueError(f"duration_seconds 须在 1..{MAX_MUTE_DURATION_SECONDS} 之间")
        return _format_utc_iso(now + timedelta(seconds=duration_seconds))

    if has_expires:
        raw_exp = str(expires_at).strip()
        try:
            dt = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"expires_at 不是合法的 ISO-8601 时间：{expires_at!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        delta = (dt - now).total_seconds()
        if delta <= 0:
            raise ValueError("expires_at 必须晚于当前时间")
        if delta > MAX_MUTE_DURATION_SECONDS:
            raise ValueError("expires_at 距今不能超过 10 年")
        return _format_utc_iso(dt)

    return None


def _format_remaining_zh(expires_at: str | None, now_iso: str) -> str:
    if not expires_at:
        return "永久"
    try:
        exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        sec = max(1, int(math.ceil((exp_dt - now_dt).total_seconds())))
    except ValueError:
        return ""
    if sec < 60:
        return f"约 {sec} 秒"
    if sec < 3600:
        return f"约 {math.ceil(sec / 60)} 分钟"
    if sec < 86400:
        hours, rem = divmod(sec, 3600)
        mins = rem // 60
        return f"约 {hours} 小时 {mins} 分钟" if mins else f"约 {hours} 小时"
    days, rem = divmod(sec, 86400)
    hours = rem // 3600
    return f"约 {days} 天 {hours} 小时" if hours else f"约 {days} 天"


def _format_mute_block_message(mute: dict[str, Any], now_iso: str) -> str:
    target = str(mute.get("target_handle") or "")
    if mute.get("channel_id") is None:
        scope_part = "已被项目全局禁言"
    else:
        slug = str(mute.get("channel_slug") or f"#{mute['channel_id']}")
        scope_part = f"已在频道 #{slug} 被禁言"
    details: list[str] = []
    reason = str(mute.get("reason") or "").strip()
    if reason:
        details.append(f"原因：{reason}")
    expires_at = mute.get("expires_at")
    if expires_at:
        short_iso = str(expires_at)[:19] + "Z"
        rem = _format_remaining_zh(str(expires_at), now_iso)
        rem_part = f"，剩余{rem}" if rem else ""
        details.append(f"到期时间：{short_iso}{rem_part}")
    else:
        details.append("时长：永久禁言")
    detail_str = f"（{'；'.join(details)}）" if details else ""
    return f"发言被拦截：@{target} {scope_part}{detail_str}，禁言期间仍可正常阅读消息。"


def _row_to_mute(row: sqlite3.Row, now_iso: str | None = None) -> dict[str, Any]:
    now = now_iso or _utc_now()
    data = {key: row[key] for key in row.keys()}
    revoked = bool(data.get("revoked_at"))
    expires_at = data.get("expires_at")
    expired = bool(not revoked and expires_at and str(expires_at) <= now)
    status = "revoked" if revoked else ("expired" if expired else "active")
    data["scope"] = "global" if data.get("channel_id") is None else "channel"
    data["channel_slug"] = str(data.get("channel_slug") or "")
    data["channel_name"] = str(data.get("channel_name") or "")
    data["channel_kind"] = str(data.get("channel_kind") or "")
    data["target_display_name"] = str(data.get("target_display_name") or data.get("target_handle") or "")
    data["is_permanent"] = expires_at is None
    data["is_active"] = status == "active"
    data["status"] = status
    data["created_by_is_admin"] = bool(data.get("created_by_is_admin", 0))
    return data


class ChatMixin:
    """频道 / 私聊 / 消息 / 长轮询。"""

    def ensure_general_channel(self, project_id: int) -> dict[str, Any]:
        """幂等确保项目有默认总群 slug='general'，返回该频道（含消息统计）。"""
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT id FROM chat_channels WHERE project_id = ? AND slug = ?",
                (project_id, GENERAL_CHANNEL_SLUG),
            ).fetchone()
        if row is None:
            now = _utc_now()
            with self._connection(write=True) as conn:  # type: ignore[attr-defined]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_channels
                        (project_id, kind, slug, name, topic, owner_handle, owner_user, rules_md,
                         member_handles_json, created_by, created_by_owner, created_at, updated_at)
                    VALUES (?, 'group', ?, ?, '', '', '', ?, '[]', 'system', '', ?, ?)
                    """,
                    (
                        project_id,
                        GENERAL_CHANNEL_SLUG,
                        GENERAL_CHANNEL_NAME,
                        DEFAULT_GENERAL_RULES_MD,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT id FROM chat_channels WHERE project_id = ? AND slug = ?",
                    (project_id, GENERAL_CHANNEL_SLUG),
                ).fetchone()
        channel = self.get_channel(int(row["id"]))
        assert channel is not None
        return channel

    @staticmethod
    def _row_to_channel(row: sqlite3.Row) -> dict[str, Any]:
        data = {key: row[key] for key in row.keys()}
        data["member_handles"] = _json_loads(data.pop("member_handles_json", None), list)
        data.setdefault("owner_handle", "")
        data.setdefault("owner_user", "")
        data.setdefault("rules_md", "")
        data["slow_mode_seconds"] = int(data.get("slow_mode_seconds") or 0)
        # 兼容老库未写入 owner_handle 的非系统群：创建者即为初始群主
        if (
            data.get("kind") == "group"
            and not data["owner_handle"]
            and data.get("created_by")
            and data["created_by"] != "system"
        ):
            data["owner_handle"] = str(data["created_by"])
            data["owner_user"] = str(data.get("created_by_owner") or data["created_by"])
        if "message_count" in data:
            data["last_message_preview"] = _preview(data.pop("last_message_content", None))
        return data

    # ---------- 频道 ----------

    def list_channels(
        self, project_id: int, *, kind: str | None = None, member_handle: str | None = None
    ) -> list[dict[str, Any]]:
        """列出项目频道（总群置顶，其余群聊在前、私聊在后）。

        member_handle：仅返回该 handle 参与的频道（成员列表为空的公开群聊视为全员参与）。
        """
        if kind is not None and kind not in VALID_CHANNEL_KINDS:
            raise ValueError(f"kind 只能是 group 或 dm：{kind}")
        self.ensure_general_channel(project_id)
        sql = _CHANNEL_SELECT_SQL + " WHERE c.project_id = ?"
        params: list[Any] = [project_id]
        if kind is not None:
            sql += " AND c.kind = ?"
            params.append(kind)
        sql += (
            " ORDER BY CASE WHEN c.slug = 'general' THEN 0 WHEN c.kind = 'group' THEN 1"
            " ELSE 2 END, c.id"
        )
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(sql, params).fetchall()
        channels = [self._row_to_channel(row) for row in rows]
        if member_handle:
            channels = [
                ch
                for ch in channels
                if member_handle in ch["member_handles"]
                or (ch["kind"] == "group" and not ch["member_handles"])
            ]
        return channels

    def get_channel(self, channel_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                _CHANNEL_SELECT_SQL + " WHERE c.id = ?", (channel_id,)
            ).fetchone()
        return self._row_to_channel(row) if row is not None else None

    def get_channel_by_slug(self, project_id: int, slug: str) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                _CHANNEL_SELECT_SQL + " WHERE c.project_id = ? AND c.slug = ?",
                (project_id, slug),
            ).fetchone()
        return self._row_to_channel(row) if row is not None else None

    @staticmethod
    def _resolve_owner_pair(
        conn: sqlite3.Connection, project_id: int, raw_owner: str
    ) -> tuple[str, str]:
        """校验群主 handle 并推断其归属人类账号 owner_user（若是已注册 Agent 则取其 owner_username）。"""
        handle = _clean_handle(raw_owner, "群主 owner_handle")
        agent = conn.execute(
            "SELECT owner_username FROM team_agents WHERE project_id = ? AND handle = ?",
            (project_id, handle),
        ).fetchone()
        if agent is not None:
            return handle, str(agent["owner_username"] or handle)
        return handle, handle

    def create_channel(
        self,
        project_id: int,
        *,
        kind: str,
        name: str,
        created_by: str,
        created_by_owner: str = "",
        slug: str | None = None,
        topic: str = "",
        rules_md: str = "",
        owner_handle: str | None = None,
        member_handles: list[str] | None = None,
    ) -> dict[str, Any]:
        """group：slug 冲突 ConflictError；kind='dm' 时等价于 open_dm(member_handles 两方)。"""
        if kind == "dm":
            if owner_handle is not None and owner_handle.strip():
                raise ValueError("私聊频道不支持设置群主")
            members = _clean_members(member_handles)
            if len(members) != 2:
                raise ValueError("私聊必须且只能指定 2 个不同的 member_handles")
            return self._open_dm(
                project_id,
                members[0],
                members[1],
                created_by=created_by,
                created_by_owner=created_by_owner,
                name=name,
                topic=topic,
            )
        if kind != "group":
            raise ValueError(f"kind 只能是 group 或 dm：{kind}")

        clean_name = _clean_text(name, "频道名称", MAX_NAME_CHARS, required=True)
        clean_topic = _clean_text(topic or "", "频道主题", MAX_TOPIC_CHARS, required=False)
        clean_rules = _clean_text(rules_md or "", "群规 rules_md", MAX_RULES_CHARS, required=False)
        members = _clean_members(member_handles)
        if slug is None or not slug.strip():
            base = re.sub(r"[^a-z0-9._-]+", "-", clean_name.lower()).strip("-._")[:40]
            clean_slug = f"{base or 'group'}-{secrets.token_hex(3)}"
        else:
            clean_slug = slug.strip()
            if not GROUP_SLUG_RE.fullmatch(clean_slug) or clean_slug.isdigit():
                raise ValueError(
                    f"群聊 slug 不合法：{slug!r}（须匹配 ^[a-z0-9][a-z0-9._-]{{0,63}}$）"
                )

        now = _utc_now()
        try:
            with self._connection(write=True) as conn:  # type: ignore[attr-defined]
                if owner_handle is not None and owner_handle.strip():
                    resolved_owner, resolved_owner_user = self._resolve_owner_pair(
                        conn, project_id, owner_handle
                    )
                else:
                    resolved_owner = created_by
                    resolved_owner_user = created_by_owner or created_by
                # 定向群确保群主始终在成员列表中
                if members and resolved_owner and resolved_owner not in members:
                    members.append(resolved_owner)
                cur = conn.execute(
                    """
                    INSERT INTO chat_channels
                        (project_id, kind, slug, name, topic, owner_handle, owner_user, rules_md,
                         member_handles_json, created_by, created_by_owner, created_at, updated_at)
                    VALUES (?, 'group', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        clean_slug,
                        clean_name,
                        clean_topic,
                        resolved_owner,
                        resolved_owner_user,
                        clean_rules,
                        _json_dumps(members),
                        created_by,
                        created_by_owner,
                        now,
                        now,
                    ),
                )
                channel_id = int(cur.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" in str(exc).upper():
                raise ConflictError(f"频道 slug 已存在：{clean_slug}") from exc
            raise NotFoundError(f"项目不存在：{project_id}") from exc
        channel = self.get_channel(channel_id)
        assert channel is not None
        return channel

    def open_dm(
        self,
        project_id: int,
        handle_a: str,
        handle_b: str,
        *,
        created_by: str,
        created_by_owner: str = "",
    ) -> dict[str, Any]:
        """slug = dm:<小>:<大>，重复调用幂等返回同一频道。"""
        return self._open_dm(
            project_id,
            handle_a,
            handle_b,
            created_by=created_by,
            created_by_owner=created_by_owner,
        )

    def _open_dm(
        self,
        project_id: int,
        handle_a: str,
        handle_b: str,
        *,
        created_by: str,
        created_by_owner: str = "",
        name: str = "",
        topic: str = "",
    ) -> dict[str, Any]:
        a = _clean_handle(handle_a, "私聊参与方")
        b = _clean_handle(handle_b, "私聊参与方")
        if a == b:
            raise ValueError("私聊双方不能是同一个 handle")
        low, high = sorted((a, b))
        slug = f"dm:{low}:{high}"
        clean_name = _clean_text(name or "", "频道名称", MAX_NAME_CHARS, required=False)
        clean_topic = _clean_text(topic or "", "频道主题", MAX_TOPIC_CHARS, required=False)
        now = _utc_now()
        try:
            with self._connection(write=True) as conn:  # type: ignore[attr-defined]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_channels
                        (project_id, kind, slug, name, topic, member_handles_json,
                         created_by, created_by_owner, created_at, updated_at)
                    VALUES (?, 'dm', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        slug,
                        clean_name or f"私聊 · {low} ↔ {high}",
                        clean_topic,
                        _json_dumps([low, high]),
                        created_by,
                        created_by_owner,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise NotFoundError(f"项目不存在：{project_id}") from exc
        channel = self.get_channel_by_slug(project_id, slug)
        assert channel is not None
        return channel

    @staticmethod
    def assert_can_manage_channel(
        channel: dict[str, Any],
        *,
        actor_username: str | None = None,
        actor_handle: str | None = None,
        is_admin: bool = False,
    ) -> None:
        """校验是否具备频道管理权限：管理员、当前群主本身，或群主 Agent 所属人类账号。"""
        if is_admin:
            return
        owner_h = str(channel.get("owner_handle") or "").strip()
        owner_u = str(channel.get("owner_user") or "").strip()
        act_h = (actor_handle or "").strip()
        act_u = (actor_username or "").strip()
        if owner_h and act_h and act_h == owner_h:
            return
        if act_u and (act_u == owner_h or (owner_u and act_u == owner_u)):
            return
        owner_label = f"@{owner_h}" if owner_h else "管理员"
        raise ForbiddenError(f"仅群主 {owner_label} 或管理员可修改本群设置与群规")

    def update_channel(
        self,
        channel_id: int,
        *,
        actor_username: str | None = None,
        actor_handle: str | None = None,
        is_admin: bool = True,
        **fields: Any,
    ) -> dict[str, Any]:
        """更新群名 / 主题 / 成员 / 群规 / 群主 / 慢速模式（私聊不可改成员或群主；非管理员受群主权限约束）。"""
        allowed = {"name", "topic", "member_handles", "rules_md", "owner_handle", "slow_mode_seconds"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不支持更新的字段：{', '.join(sorted(unknown))}")
        current = self.get_channel(channel_id)
        if current is None:
            raise NotFoundError(f"频道不存在：{channel_id}")

        self.assert_can_manage_channel(
            current,
            actor_username=actor_username,
            actor_handle=actor_handle,
            is_admin=is_admin,
        )

        sets: list[str] = []
        params: list[Any] = []
        next_members: list[str] | None = None

        if fields.get("name") is not None:
            sets.append("name = ?")
            params.append(_clean_text(fields["name"], "频道名称", MAX_NAME_CHARS, required=True))
        if fields.get("topic") is not None:
            sets.append("topic = ?")
            params.append(
                _clean_text(fields["topic"], "频道主题", MAX_TOPIC_CHARS, required=False)
            )
        if fields.get("rules_md") is not None:
            sets.append("rules_md = ?")
            params.append(
                _clean_text(fields["rules_md"], "群规 rules_md", MAX_RULES_CHARS, required=False)
            )
        if fields.get("slow_mode_seconds") is not None:
            raw_sm = fields["slow_mode_seconds"]
            if (
                isinstance(raw_sm, bool)
                or not isinstance(raw_sm, int)
                or not 0 <= raw_sm <= MAX_SLOW_MODE_SECONDS
            ):
                raise ValueError(f"slow_mode_seconds 须为 0..{MAX_SLOW_MODE_SECONDS} 的整数")
            sets.append("slow_mode_seconds = ?")
            params.append(raw_sm)
        if fields.get("member_handles") is not None:
            if current["kind"] == "dm":
                raise ValueError("私聊频道的成员不可修改")
            next_members = _clean_members(fields["member_handles"])

        raw_new_owner = fields.get("owner_handle")
        if raw_new_owner is not None:
            if current["kind"] == "dm":
                raise ValueError("私聊频道不支持设置群主")

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            if raw_new_owner is not None:
                if isinstance(raw_new_owner, str) and not raw_new_owner.strip():
                    # 仅允许管理员清空群主；否则需明确指定新群主
                    if not is_admin:
                        raise ValueError("群主 owner_handle 不能为空")
                    sets.extend(["owner_handle = ?", "owner_user = ?"])
                    params.extend(["", ""])
                else:
                    new_owner, new_owner_user = self._resolve_owner_pair(
                        conn, int(current["project_id"]), raw_new_owner
                    )
                    sets.extend(["owner_handle = ?", "owner_user = ?"])
                    params.extend([new_owner, new_owner_user])
                    effective_members = (
                        next_members if next_members is not None else list(current["member_handles"])
                    )
                    if effective_members and new_owner not in effective_members:
                        effective_members.append(new_owner)
                        next_members = effective_members

            if next_members is not None:
                sets.append("member_handles_json = ?")
                params.append(_json_dumps(next_members))

            if sets:
                sets.append("updated_at = ?")
                params.append(_utc_now())
                conn.execute(
                    f"UPDATE chat_channels SET {', '.join(sets)} WHERE id = ?",
                    (*params, channel_id),
                )
        channel = self.get_channel(channel_id)
        assert channel is not None
        return channel

    # ---------- 私聊隔离（Agent 互相不可见非参与私聊，人类不受限制） ----------

    def resolve_agent_dm_scope(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        explicit_handle: str | None = None,
    ) -> tuple[set[str], bool, bool]:
        """计算 Agent 视角下可访问私聊的范围，返回 (allowed_handles, needs_explicit_handle, can_view_all_dms)。

        - 显式指定 explicit_handle（如 member_handle / reader_handle / X-Agent-Handle）：
          非管理员须校验该 handle 归属本人；若该 Agent 已被人类管理员授予 can_view_all_dms=1，返回 can_view_all_dms=True；
        - 未显式指定：
          * 若该账号在本项目注册了 >= 2 个 Agent，为防止未提权 Agent 搭便车，返回 (空集, True, False)，要求显式传 handle；
          * 若注册了 1 个 Agent，返回 ({该 Agent, username}, False, 该 Agent 的 can_view_all_dms)；
          * 若未注册 Agent，返回 ({username}, False, False)。
        """
        explicit = (explicit_handle or "").strip()
        if explicit:
            clean = _clean_handle(explicit, "handle")
            if clean != username and not is_admin:
                self.assert_sender_allowed(  # type: ignore[attr-defined]
                    project_id, clean, username=username, is_admin=False
                )
            has_all = self.agent_can_view_all_dms(project_id, clean)  # type: ignore[attr-defined]
            return {clean}, False, has_all

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT handle, can_view_all_dms FROM team_agents WHERE project_id = ? AND owner_username = ? ORDER BY id ASC",
                (project_id, username),
            ).fetchall()
        if len(rows) >= 2:
            return set(), True, False
        if len(rows) == 1:
            return {str(rows[0]["handle"]), username}, False, bool(rows[0]["can_view_all_dms"])
        return {username}, False, False

    def list_channels_for_agent(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        kind: str | None = None,
        member_handle: str | None = None,
    ) -> list[dict[str, Any]]:
        """Agent 视角列出频道：群聊照常可见，私聊仅返回该 Agent 参与的频道（已提权 Agent 可看全部私聊）。"""
        explicit = (member_handle or "").strip() or None
        allowed_dm_handles, _needs_explicit, can_view_all = self.resolve_agent_dm_scope(
            project_id,
            username=username,
            is_admin=is_admin,
            explicit_handle=explicit,
        )
        channels = self.list_channels(
            project_id,
            kind=kind,
            member_handle=None if can_view_all else explicit,
        )
        filtered: list[dict[str, Any]] = []
        for ch in channels:
            if ch["kind"] == "dm":
                if not can_view_all and not any(h in ch["member_handles"] for h in allowed_dm_handles):
                    continue
            elif explicit and ch["member_handles"] and explicit not in ch["member_handles"]:
                continue
            filtered.append(ch)
        # 若可唯一确定当前阅读者 handle，附带每个频道当前的关注/提醒档位 subscription_mode
        sub_handle = explicit
        if not sub_handle and not _needs_explicit:
            # 单 Agent 账号优先取该 Agent handle，否则取人类 username
            non_user = [h for h in allowed_dm_handles if h != username]
            sub_handle = non_user[0] if len(non_user) == 1 else username
        if sub_handle and filtered:
            sub_map = self._load_subscription_map(project_id, [sub_handle])
            for ch in filtered:
                ch["subscription_mode"] = sub_map.get((sub_handle, int(ch["id"])), "all")
        return filtered

    def assert_agent_can_access_channel(
        self,
        channel: dict[str, Any],
        *,
        username: str,
        is_admin: bool = False,
        explicit_handle: str | None = None,
    ) -> None:
        """校验 Agent 是否有权读取目标频道：群聊放行，私聊严格要求为参与方或已获全局私聊提权。"""
        if channel.get("kind") != "dm":
            return
        allowed_dm_handles, needs_explicit, can_view_all = self.resolve_agent_dm_scope(
            int(channel["project_id"]),
            username=username,
            is_admin=is_admin,
            explicit_handle=explicit_handle,
        )
        if can_view_all:
            return
        members = channel.get("member_handles") or []
        if any(h in members for h in allowed_dm_handles):
            return
        ch_id = int(channel.get("id") or 0)
        if needs_explicit:
            raise ForbiddenError(
                f"当前账号下有多个 Agent，为保持私聊权限隔离，访问私聊频道（channel_id={ch_id}）必须显式传入自身身份："
                f'MCP 请传 reader_handle="<你的handle>"（如 chat_read(channel_id={ch_id}, reader_handle="<你的handle>")），'
                f"CLI 请加 --as <你的handle>（如 rh chat {ch_id} --as <你的handle>），"
                "REST 请传 ?reader_handle=<你的handle> 或请求头 X-Agent-Handle"
            )
        clean_h = (explicit_handle or "").strip()
        if clean_h:
            raise ForbiddenError(
                f"Agent @{clean_h} 不是该私聊频道（channel_id={ch_id}）的参与方，无权查看他人私聊（请核对 reader_handle 是否为参与该私聊的本人 Agent）"
            )
        raise ForbiddenError(f"无权查看非本人参与的私聊频道（channel_id={ch_id}）")

    def assert_agent_can_post_to_channel(
        self,
        channel: dict[str, Any],
        *,
        sender_kind: str,
        sender_handle: str,
    ) -> None:
        """校验 Agent 发言权限：私聊须为参与方或已提权，且受频道 slow_mode_seconds 频控（人类/系统不受限）。"""
        if sender_kind != "agent":
            return
        if channel.get("kind") == "dm":
            members = channel.get("member_handles") or []
            if (
                sender_handle not in members
                and not self.agent_can_view_all_dms(int(channel["project_id"]), sender_handle)  # type: ignore[attr-defined]
            ):
                raise ForbiddenError(
                    f"Agent @{sender_handle} 不是该私聊参与方，禁止向他人私聊发送消息"
                )
        slow_mode = int(channel.get("slow_mode_seconds") or 0)
        if slow_mode > 0:
            with self._connection(write=False) as conn:  # type: ignore[attr-defined]
                last_row = conn.execute(
                    """
                    SELECT created_at FROM chat_messages
                    WHERE channel_id = ? AND sender_kind = 'agent' AND sender_handle = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (int(channel["id"]), sender_handle),
                ).fetchone()
            if last_row is not None and last_row["created_at"]:
                raw_ts = str(last_row["created_at"]).strip()
                try:
                    last_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                except ValueError:
                    elapsed = float(slow_mode)
                if 0.0 <= elapsed < slow_mode:
                    wait_left = max(1, math.ceil(slow_mode - elapsed))
                    raise RateLimitError(
                        f"频道已开启慢速模式（Agent 发言间隔 {slow_mode}s），请 {wait_left}s 后再发"
                    )

    # ---------- 发送者解析（REST 与 MCP 共用，CONTRACT.md 10.1.3 防冒充） ----------

    def resolve_chat_sender(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool,
        sender_kind: str | None = None,
        sender_handle: str | None = None,
    ) -> tuple[str, str, str]:
        """返回 (sender_kind, sender_handle, sender_owner)。

        - 未指定 sender_handle：人类本人发言，handle = owner = username；
        - 指定 sender_handle：Agent 发言，须为本项目 team_agents 中归属 username 的成员（admin 可代发），
          未知 Agent -> NotFoundError，归属他人 -> ForbiddenError；
        - sender_kind='system' 仅 admin 可用（handle 缺省为 'system'）。
        """
        handle = sender_handle.strip() if isinstance(sender_handle, str) else ""
        if sender_kind is not None and sender_kind not in VALID_SENDER_KINDS:
            raise ValueError(f"sender_kind 只能是 agent / human / system：{sender_kind}")
        if sender_kind == "system":
            if not is_admin:
                raise ForbiddenError("仅 admin 可以以 system 身份发送消息")
            return "system", _clean_handle(handle or "system", "sender_handle"), username
        if sender_kind == "human" or (sender_kind is None and not handle):
            if handle and handle != username:
                raise ForbiddenError(f"人类消息只能以本人身份 @{username} 发送，禁止冒充 @{handle}")
            return "human", username, username
        if not handle:
            raise ValueError("以 Agent 身份发言必须提供 sender_handle（或请求头 X-Agent-Handle）")
        agent = self.assert_sender_allowed(  # type: ignore[attr-defined]
            project_id, handle, username=username, is_admin=is_admin
        )
        # 独立 Agent Token 以自身 handle 认证时记录真实归属人；管理员代发他人 Agent 时记录代发操作者
        owner = (
            str(agent.get("owner_username") or username)
            if username == str(agent["handle"])
            else username
        )
        return "agent", str(agent["handle"]), owner

    # ---------- 消息 ----------

    def post_message(
        self,
        channel_id: int,
        *,
        content_md: str = "",
        sender_kind: str,
        sender_handle: str,
        sender_owner: str = "",
        reply_to_id: int | None = None,
        metadata: dict[str, Any] | None = None,
        media_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """写入消息并提取 @mentions；支持附带 media_ids（已上传至本项目的图片制品），提交后唤醒长轮询等待者。"""
        if not isinstance(content_md, str):
            raise ValueError("消息内容 content_md 必须为字符串")
        clean_media_ids: list[int] = []
        if media_ids is not None:
            if not isinstance(media_ids, list):
                raise ValueError("media_ids 必须为整数数组")
            for mid in media_ids:
                if isinstance(mid, bool) or not isinstance(mid, int) or mid < 1:
                    raise ValueError(f"media_ids 包含非法图片 ID：{mid!r}")
                if mid not in clean_media_ids:
                    clean_media_ids.append(mid)
            if len(clean_media_ids) > MAX_MESSAGE_MEDIA:
                raise ValueError(f"单条消息最多附带 {MAX_MESSAGE_MEDIA} 张图片")
        if not content_md.strip() and not clean_media_ids:
            raise ValueError("消息内容 content_md 不能为空")
        if sender_kind not in VALID_SENDER_KINDS:
            raise ValueError(f"sender_kind 只能是 agent / human / system：{sender_kind}")
        handle = _clean_handle(sender_handle, "sender_handle")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata 必须为 JSON 对象")
        meta = dict(metadata) if metadata is not None else {}

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            channel = conn.execute(
                "SELECT id, project_id, slug, name, kind FROM chat_channels WHERE id = ?",
                (channel_id,),
            ).fetchone()
            if channel is None:
                raise NotFoundError(f"频道不存在：{channel_id}")
            proj_id = int(channel["project_id"])
            if sender_kind != "system":
                self._assert_sender_not_muted_conn(
                    conn,
                    proj_id,
                    channel_id=channel_id,
                    sender_kind=sender_kind,
                    sender_handle=handle,
                )
            final_content = content_md
            if clean_media_ids:
                ph = ", ".join("?" for _ in clean_media_ids)
                mrows = conn.execute(
                    f"SELECT id, project_id, title FROM media_artifacts WHERE id IN ({ph})",
                    tuple(clean_media_ids),
                ).fetchall()
                by_id = {int(r["id"]): r for r in mrows}
                md_lines: list[str] = []
                for mid in clean_media_ids:
                    mrow = by_id.get(mid)
                    if mrow is None:
                        raise NotFoundError(f"图片不存在：{mid}")
                    if int(mrow["project_id"]) != proj_id:
                        raise ForbiddenError(f"图片 #{mid} 不属于当前项目，禁止跨项目引用")
                    safe_alt = str(mrow["title"] or "图片").replace("[", "(").replace("]", ")").replace("\n", " ").strip()
                    url = f"/api/media/{mid}/content"
                    if url not in final_content:
                        md_lines.append(f"![{safe_alt}]({url})")
                if md_lines:
                    base = final_content.rstrip()
                    final_content = f"{base}\n\n" + "\n".join(md_lines) if base else "\n".join(md_lines)
                meta["media_ids"] = clean_media_ids

            if len(final_content) > MAX_CONTENT_CHARS:
                raise ValueError(f"消息内容过长（最多 {MAX_CONTENT_CHARS} 字符）")
            meta_json = _json_dumps(meta)
            if len(meta_json) > MAX_METADATA_CHARS:
                raise ValueError(f"metadata 过大（序列化后最多 {MAX_METADATA_CHARS} 字符）")
            mentions = extract_mentions(final_content)

            if reply_to_id is not None:
                parent = conn.execute(
                    "SELECT channel_id FROM chat_messages WHERE id = ?", (reply_to_id,)
                ).fetchone()
                if parent is None or int(parent["channel_id"]) != channel_id:
                    raise ValueError(f"reply_to_id={reply_to_id} 不是本频道的消息")
            cur = conn.execute(
                """
                INSERT INTO chat_messages
                    (channel_id, project_id, sender_kind, sender_handle, sender_owner,
                     content_md, mentions_json, reply_to_id, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    channel_id,
                    proj_id,
                    sender_kind,
                    handle,
                    sender_owner,
                    final_content,
                    _json_dumps(mentions),
                    reply_to_id,
                    meta_json,
                    _utc_now(),
                ),
            )
            msg_id = int(cur.lastrowid or 0)
            now_cursor = _utc_now()
            # 发送者自动推进自身在本频道的已读游标，绝不自弹未读提醒
            conn.execute(
                """
                INSERT INTO chat_read_cursors (project_id, reader_handle, channel_id, last_read_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_id, reader_handle, channel_id) DO UPDATE SET
                    last_read_id = CASE WHEN excluded.last_read_id > chat_read_cursors.last_read_id
                                        THEN excluded.last_read_id ELSE chat_read_cursors.last_read_id END,
                    updated_at = excluded.updated_at
                """,
                (int(channel["project_id"]), handle, channel_id, msg_id, now_cursor),
            )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (msg_id,)
            ).fetchone()
            message = _row_to_message(row)

        if sender_kind == "agent" and hasattr(self, "touch_agent_activity"):
            self.touch_agent_activity(int(channel["project_id"]), handle)  # type: ignore[attr-defined]

        with self._chat_cond:  # type: ignore[attr-defined]
            self._chat_seq += 1  # type: ignore[attr-defined]
            self._chat_cond.notify_all()  # type: ignore[attr-defined]
        self.wake_async_chat_waiters()
        return message

    # ---- 异步长轮询等待者（REST 长轮询不占线程：事件循环上 await asyncio.Event） ----

    def add_async_chat_waiter(self, loop: Any, event: Any) -> None:
        with self._chat_cond:  # type: ignore[attr-defined]
            self._chat_async_waiters.add((loop, event))  # type: ignore[attr-defined]

    def remove_async_chat_waiter(self, loop: Any, event: Any) -> None:
        with self._chat_cond:  # type: ignore[attr-defined]
            self._chat_async_waiters.discard((loop, event))  # type: ignore[attr-defined]

    def wake_async_chat_waiters(self) -> None:
        with self._chat_cond:  # type: ignore[attr-defined]
            waiters = list(self._chat_async_waiters)  # type: ignore[attr-defined]
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                continue

    def list_messages(
        self,
        channel_id: int,
        *,
        after_id: int = 0,
        limit: int = 100,
        mentions_handle: str | None = None,
        latest: bool = False,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """按 id 升序返回 id > after_id（且 id < before_id，若给出）的消息。

        mentions_handle：仅返回 @该 handle 或 @all 的消息；latest=True：取满足条件的最新 limit 条（仍升序）。
        向上翻页加载更早消息：before_id=最早已加载 id + latest=True。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit 须在 1..500 之间")
        if self.get_channel(channel_id) is None:
            raise NotFoundError(f"频道不存在：{channel_id}")
        sql = "SELECT * FROM chat_messages WHERE channel_id = ? AND id > ?"
        params: list[Any] = [channel_id, int(after_id)]
        if before_id is not None:
            sql += " AND id < ?"
            params.append(int(before_id))
        if mentions_handle:
            sql += (
                " AND EXISTS (SELECT 1 FROM json_each(chat_messages.mentions_json) j"
                " WHERE j.value IN (?, 'all'))"
            )
            params.append(mentions_handle)
        sql += " ORDER BY id DESC LIMIT ?" if latest else " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(sql, params).fetchall()
        messages = [_row_to_message(row) for row in rows]
        if latest:
            messages.reverse()
        return messages

    def list_messages_page(
        self,
        channel_id: int,
        *,
        after_id: int = 0,
        before_id: int | None = None,
        limit: int = DEFAULT_MCP_READ_LIMIT,
        mentions_handle: str | None = None,
        latest: bool = True,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """分页读取消息并附带分页元数据（has_more_older / has_more_newer / total_in_channel）。"""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit 须在 1..500 之间")
        if self.get_channel(channel_id) is None:
            raise NotFoundError(f"频道不存在：{channel_id}")

        sql = "SELECT * FROM chat_messages WHERE channel_id = ? AND id > ?"
        params: list[Any] = [channel_id, int(after_id)]
        if before_id is not None:
            sql += " AND id < ?"
            params.append(int(before_id))
        if mentions_handle:
            sql += (
                " AND EXISTS (SELECT 1 FROM json_each(chat_messages.mentions_json) j"
                " WHERE j.value IN (?, 'all'))"
            )
            params.append(mentions_handle)
        sql += " ORDER BY id DESC LIMIT ?" if latest else " ORDER BY id ASC LIMIT ?"
        params.append(limit + 1)

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(sql, params).fetchall()
            stat_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id FROM chat_messages WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()

        total_in_channel = int(stat_row["cnt"]) if stat_row is not None else 0
        channel_latest_id = int(stat_row["max_id"]) if stat_row is not None else 0
        has_extra = len(rows) > limit
        trimmed = rows[:limit]
        messages = [_row_to_message(r) for r in trimmed]
        if latest:
            messages.reverse()

        oldest_id = int(messages[0]["id"]) if messages else 0
        last_id = int(messages[-1]["id"]) if messages else int(after_id)
        if latest:
            has_more_older = has_extra
            has_more_newer = (
                before_id is not None
                and channel_latest_id > 0
                and (last_id < channel_latest_id if messages else int(before_id) <= channel_latest_id)
            )
        else:
            has_more_newer = has_extra
            has_more_older = int(after_id) > 0 and total_in_channel > len(messages)

        meta = {
            "oldest_id": oldest_id,
            "last_id": last_id,
            "total_in_channel": total_in_channel,
            "channel_latest_id": channel_latest_id,
            "has_more_older": has_more_older,
            "has_more_newer": has_more_newer,
        }
        return messages, meta

    def wait_for_messages(
        self,
        channel_id: int,
        *,
        after_id: int = 0,
        limit: int = 100,
        mentions_handle: str | None = None,
        wait_sec: float = 0.0,
        latest: bool = False,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """长轮询：无新消息时在 self._chat_cond 上等待（夹在 0..30 秒）。

        进程内写入毫秒级唤醒，跨进程写入 ≤1s 兜底感知；停机（shutdown_waiters）时立即返回。
        """
        wait = float(wait_sec)
        if not math.isfinite(wait):
            raise ValueError("wait_sec 必须为有限数值")
        if before_id is not None:
            return self.list_messages(
                channel_id,
                after_id=after_id,
                limit=limit,
                mentions_handle=mentions_handle,
                latest=latest,
                before_id=before_id,
            )
        deadline = time.monotonic() + min(max(wait, 0.0), MAX_WAIT_SEC)

        while True:
            with self._chat_cond:  # type: ignore[attr-defined]
                seq_before = self._chat_seq  # type: ignore[attr-defined]
            messages = self.list_messages(
                channel_id,
                after_id=after_id,
                limit=limit,
                mentions_handle=mentions_handle,
                latest=latest,
            )
            if messages:
                return messages
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._shutting_down:  # type: ignore[attr-defined]
                return []
            with self._chat_cond:  # type: ignore[attr-defined]
                if self._shutting_down:  # type: ignore[attr-defined]
                    return []
                if self._chat_seq != seq_before:  # type: ignore[attr-defined]
                    continue
                self._chat_cond.wait(timeout=min(remaining, 1.0))  # type: ignore[attr-defined]

    def wait_for_messages_page(
        self,
        channel_id: int,
        *,
        after_id: int = 0,
        before_id: int | None = None,
        limit: int = DEFAULT_MCP_READ_LIMIT,
        mentions_handle: str | None = None,
        latest: bool = True,
        wait_sec: float = 0.0,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """支持分页元数据 + 长轮询等待的统一读取入口（供 MCP chat_read 使用）。"""
        wait = float(wait_sec)
        if not math.isfinite(wait):
            raise ValueError("wait_sec 必须为有限数值")
        if before_id is not None or wait <= 0:
            return self.list_messages_page(
                channel_id,
                after_id=after_id,
                before_id=before_id,
                limit=limit,
                mentions_handle=mentions_handle,
                latest=latest,
            )
        deadline = time.monotonic() + min(max(wait, 0.0), MAX_WAIT_SEC)
        while True:
            with self._chat_cond:  # type: ignore[attr-defined]
                seq_before = self._chat_seq  # type: ignore[attr-defined]
            messages, meta = self.list_messages_page(
                channel_id,
                after_id=after_id,
                limit=limit,
                mentions_handle=mentions_handle,
                latest=latest,
            )
            if messages:
                return messages, meta
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._shutting_down:  # type: ignore[attr-defined]
                return messages, meta
            with self._chat_cond:  # type: ignore[attr-defined]
                if self._shutting_down:  # type: ignore[attr-defined]
                    return messages, meta
                if self._chat_seq != seq_before:  # type: ignore[attr-defined]
                    continue
                self._chat_cond.wait(timeout=min(remaining, 1.0))  # type: ignore[attr-defined]

    # ---------- v0.7.1 已读游标、跨频道收件箱与 MCP 实时提醒 ----------

    def mark_channel_read(
        self,
        project_id: int,
        reader_handle: str,
        channel_id: int,
        last_read_id: int,
    ) -> None:
        """单调推进某 reader_handle 在指定频道的已读消息游标。"""
        if last_read_id <= 0:
            return
        handle = _clean_handle(reader_handle, "reader_handle")
        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            conn.execute(
                """
                INSERT INTO chat_read_cursors (project_id, reader_handle, channel_id, last_read_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_id, reader_handle, channel_id) DO UPDATE SET
                    last_read_id = CASE WHEN excluded.last_read_id > chat_read_cursors.last_read_id
                                        THEN excluded.last_read_id ELSE chat_read_cursors.last_read_id END,
                    updated_at = excluded.updated_at
                """,
                (project_id, handle, channel_id, int(last_read_id), now),
            )
        if hasattr(self, "touch_agent_activity"):
            self.touch_agent_activity(project_id, handle)  # type: ignore[attr-defined]

    def resolve_reader_handles(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        reader_handle: str | None = None,
    ) -> tuple[list[str], set[str]]:
        """解析未读视角下的 (reader_handles, self_senders)。

        - 显式传 reader_handle：只以该 handle 为视角，仅排除它自身发出的消息（本机人类插话 @该 Agent 必提醒）；
        - 省略时：若该账号在项目内注册有 Agent，则以名下 Agent 列表为视角（排除这些 Agent 自身发言，但保留人类插话提醒）；
          若未注册 Agent，则退回人类 username 本身。
        """
        explicit = (reader_handle or "").strip()
        if explicit:
            clean = _clean_handle(explicit, "reader_handle")
            if clean != username and not is_admin:
                # 非管理员只能以自己或名下 Agent 为 reader_handle
                self.assert_sender_allowed(  # type: ignore[attr-defined]
                    project_id, clean, username=username, is_admin=False
                )
            return [clean], {clean}

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT handle FROM team_agents WHERE project_id = ? AND owner_username = ? ORDER BY id ASC",
                (project_id, username),
            ).fetchall()
        agent_handles = [str(r["handle"]) for r in rows]
        if agent_handles:
            return agent_handles, set(agent_handles)
        return [username], {username}

    def _load_subscription_map(
        self, project_id: int, handles: list[str]
    ) -> dict[tuple[str, int], str]:
        """批量加载指定 handles 在本项目内的自定义频道订阅档位。"""
        clean_handles = sorted({h for h in handles if h})
        if not clean_handles:
            return {}
        ph = ", ".join("?" for _ in clean_handles)
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT subscriber_handle, channel_id, mode
                FROM chat_channel_subscriptions
                WHERE project_id = ? AND subscriber_handle IN ({ph})
                """,
                (project_id, *clean_handles),
            ).fetchall()
        return {
            (str(r["subscriber_handle"]), int(r["channel_id"])): str(r["mode"])
            for r in rows
        }

    def get_effective_subscription_mode(
        self, project_id: int, handles: list[str], channel_id: int
    ) -> str:
        """计算一组接收方在指定频道上的最高有效提醒档位（未设置默认 'all'）。"""
        clean = [h for h in handles if h]
        if not clean:
            return "all"
        sub_map = self._load_subscription_map(project_id, clean)
        return max(
            (sub_map.get((h, int(channel_id)), "all") for h in clean),
            key=lambda m: SUBSCRIPTION_MODE_RANK.get(m, 2),
        )

    def resolve_subscriber_handle(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        handle: str | None = None,
    ) -> str:
        """解析并校验允许配置订阅偏好的 handle（非管理员仅限本人或本人名下 Agent）。"""
        explicit = (handle or "").strip()
        if explicit:
            clean = _clean_handle(explicit, "subscriber_handle")
            if clean != username:
                if is_admin:
                    # 管理员可代配任意已注册 Agent 或已存在用户
                    agent = self.get_agent_by_handle(project_id, clean)  # type: ignore[attr-defined]
                    if agent is None:
                        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
                            u_row = conn.execute(
                                "SELECT 1 FROM users WHERE username = ?", (clean,)
                            ).fetchone()
                        if u_row is None:
                            raise NotFoundError(f"未找到 Agent 或成员：{clean}")
                else:
                    self.assert_sender_allowed(  # type: ignore[attr-defined]
                        project_id, clean, username=username, is_admin=False
                    )
            return clean

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT handle FROM team_agents WHERE project_id = ? AND owner_username = ? ORDER BY id ASC",
                (project_id, username),
            ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["handle"])
        if len(rows) >= 2:
            raise ValueError(
                "当前账号下注册了多个 Agent，配置或查看频道订阅必须显式传入 handle（或 reader_handle / X-Agent-Handle）"
            )
        return username

    def get_channel_subscriptions(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        handle: str | None = None,
    ) -> dict[str, Any]:
        """返回目标 handle 在项目全部可见频道上的关注与提醒偏好清单。"""
        subscriber = self.resolve_subscriber_handle(
            project_id, username=username, is_admin=is_admin, handle=handle
        )
        channels = self.list_channels_for_agent(
            project_id,
            username=username,
            is_admin=is_admin,
            member_handle=subscriber,
        )
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            proj_row = conn.execute(
                "SELECT slug FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj_row is None:
                raise NotFoundError(f"项目不存在：{project_id}")
            rows = conn.execute(
                """
                SELECT channel_id, mode, updated_at
                FROM chat_channel_subscriptions
                WHERE project_id = ? AND subscriber_handle = ?
                """,
                (project_id, subscriber),
            ).fetchall()
        custom_by_ch = {
            int(r["channel_id"]): (str(r["mode"]), str(r["updated_at"])) for r in rows
        }
        items: list[dict[str, Any]] = []
        counts = {"all": 0, "mentions": 0, "mute": 0}
        for ch in channels:
            cid = int(ch["id"])
            custom = custom_by_ch.get(cid)
            mode = custom[0] if custom is not None else "all"
            counts[mode] = counts.get(mode, 0) + 1
            items.append(
                {
                    "channel_id": cid,
                    "slug": ch["slug"],
                    "name": ch["name"],
                    "kind": ch["kind"],
                    "mode": mode,
                    "is_custom": custom is not None,
                    "updated_at": custom[1] if custom is not None else "",
                }
            )
        return {
            "project_id": int(project_id),
            "project_slug": str(proj_row["slug"]),
            "subscriber_handle": subscriber,
            "summary": counts,
            "subscriptions": items,
        }

    def set_channel_subscription(
        self,
        project_id: int,
        channel_id: int,
        mode: str,
        *,
        username: str,
        is_admin: bool = False,
        handle: str | None = None,
    ) -> dict[str, Any]:
        """设置单个频道的关注与提醒档位：all（全部）/ mentions（仅@提及）/ mute（静音）/ default（恢复默认 all）。"""
        clean_mode = (mode or "").strip().lower()
        if clean_mode not in (*VALID_SUBSCRIPTION_MODES, "default"):
            raise ValueError("mode 只能是 all / mentions / mute / default")
        subscriber = self.resolve_subscriber_handle(
            project_id, username=username, is_admin=is_admin, handle=handle
        )
        channel = self.get_channel(int(channel_id))
        if channel is None or int(channel["project_id"]) != int(project_id):
            raise NotFoundError(f"频道不存在：{channel_id}")
        self.assert_agent_can_access_channel(
            channel,
            username=username,
            is_admin=is_admin,
            explicit_handle=subscriber,
        )

        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            if clean_mode == "default":
                conn.execute(
                    """
                    DELETE FROM chat_channel_subscriptions
                    WHERE project_id = ? AND subscriber_handle = ? AND channel_id = ?
                    """,
                    (int(project_id), subscriber, int(channel_id)),
                )
                effective_mode = "all"
                is_custom = False
                updated_at = ""
            else:
                conn.execute(
                    """
                    INSERT INTO chat_channel_subscriptions
                        (project_id, subscriber_handle, channel_id, mode, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(project_id, subscriber_handle, channel_id) DO UPDATE SET
                        mode = excluded.mode,
                        updated_at = excluded.updated_at
                    """,
                    (int(project_id), subscriber, int(channel_id), clean_mode, now),
                )
                effective_mode = clean_mode
                is_custom = True
                updated_at = now

        if hasattr(self, "touch_agent_activity"):
            self.touch_agent_activity(int(project_id), subscriber)  # type: ignore[attr-defined]

        return {
            "project_id": int(project_id),
            "channel_id": int(channel["id"]),
            "slug": channel["slug"],
            "name": channel["name"],
            "kind": channel["kind"],
            "subscriber_handle": subscriber,
            "mode": effective_mode,
            "is_custom": is_custom,
            "updated_at": updated_at,
        }

    def set_channel_subscriptions_batch(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        handle: str | None = None,
        channel_modes: dict[int, str] | None = None,
        follow_only_channel_ids: list[int] | None = None,
        other_mode: str = "mentions",
        keep_dm: bool = True,
    ) -> dict[str, Any]:
        """批量设置频道关注偏好，支持逐频道映射或「只全量关注指定频道，其余群自动降噪」一键模式。"""
        subscriber = self.resolve_subscriber_handle(
            project_id, username=username, is_admin=is_admin, handle=handle
        )
        if channel_modes is None and follow_only_channel_ids is None:
            raise ValueError("请提供 channel_modes 或 follow_only_channel_ids")
        clean_other = (other_mode or "mentions").strip().lower()
        if clean_other not in ("mentions", "mute"):
            raise ValueError("other_mode 只能是 mentions 或 mute")

        visible = self.list_channels_for_agent(
            project_id,
            username=username,
            is_admin=is_admin,
            member_handle=subscriber,
        )
        visible_by_id = {int(c["id"]): c for c in visible}

        updates: dict[int, str] = {}
        if follow_only_channel_ids is not None:
            follow_set: set[int] = set()
            for raw_cid in follow_only_channel_ids:
                if isinstance(raw_cid, bool) or not isinstance(raw_cid, int) or raw_cid < 1:
                    raise ValueError(f"follow_only_channel_ids 包含非法频道 ID：{raw_cid!r}")
                ch = self.get_channel(raw_cid)
                if ch is None or int(ch["project_id"]) != int(project_id):
                    raise NotFoundError(f"频道不存在：{raw_cid}")
                self.assert_agent_can_access_channel(
                    ch, username=username, is_admin=is_admin, explicit_handle=subscriber
                )
                follow_set.add(raw_cid)
            for cid, ch in visible_by_id.items():
                if cid in follow_set:
                    updates[cid] = "all"
                elif ch["kind"] == "dm" and keep_dm:
                    continue
                else:
                    updates[cid] = clean_other

        if channel_modes is not None:
            for raw_cid, raw_mode in channel_modes.items():
                if isinstance(raw_cid, bool) or not isinstance(raw_cid, int) or raw_cid < 1:
                    raise ValueError(f"channel_modes 包含非法频道 ID：{raw_cid!r}")
                m = str(raw_mode or "").strip().lower()
                if m not in (*VALID_SUBSCRIPTION_MODES, "default"):
                    raise ValueError(f"频道 {raw_cid} 的 mode 非法：{raw_mode!r}（仅支持 all/mentions/mute/default）")
                ch = self.get_channel(raw_cid)
                if ch is None or int(ch["project_id"]) != int(project_id):
                    raise NotFoundError(f"频道不存在：{raw_cid}")
                self.assert_agent_can_access_channel(
                    ch, username=username, is_admin=is_admin, explicit_handle=subscriber
                )
                updates[raw_cid] = m

        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            for cid, m in updates.items():
                if m == "default":
                    conn.execute(
                        """
                        DELETE FROM chat_channel_subscriptions
                        WHERE project_id = ? AND subscriber_handle = ? AND channel_id = ?
                        """,
                        (int(project_id), subscriber, cid),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO chat_channel_subscriptions
                            (project_id, subscriber_handle, channel_id, mode, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(project_id, subscriber_handle, channel_id) DO UPDATE SET
                            mode = excluded.mode,
                            updated_at = excluded.updated_at
                        """,
                        (int(project_id), subscriber, cid, m, now),
                    )

        if hasattr(self, "touch_agent_activity"):
            self.touch_agent_activity(int(project_id), subscriber)  # type: ignore[attr-defined]

        return self.get_channel_subscriptions(
            project_id, username=username, is_admin=is_admin, handle=subscriber
        )

    def get_chat_inbox(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        reader_handle: str | None = None,
        mentions_only: bool = False,
        mark_read: bool = False,
        limit_per_channel: int = DEFAULT_INBOX_LIMIT_PER_CHANNEL,
        max_chars_per_msg: int = 0,
        max_channels: int = 0,
        channel_ids: list[int] | None = None,
        respect_subscriptions: bool = True,
    ) -> dict[str, Any]:
        """跨全项目所有参与群聊与私聊汇总未读消息、@提及与群规（自动遵循每个 Agent 的频道关注与提醒偏好）。

        - 订阅档位：all（关注全部，默认）/ mentions（仅 @提及 与 @all）/ mute（静音跳过）；
        - channel_ids：可选限定本次仅检查这些频道 ID；
        - respect_subscriptions=False：可强制忽略静音做全量巡检；
        - 私聊（kind='dm'）的每条对方来信均视为直接提醒（is_mention=True，除非该私聊被设为 mute）。
        """
        capped_limit = max(1, min(int(limit_per_channel), MAX_INBOX_LIMIT_PER_CHANNEL))
        explicit_reader = bool((reader_handle or "").strip())
        reader_handles, self_senders = self.resolve_reader_handles(
            project_id, username=username, is_admin=is_admin, reader_handle=reader_handle
        )
        if explicit_reader and reader_handles and hasattr(self, "touch_agent_activity"):
            self.touch_agent_activity(project_id, reader_handles[0])  # type: ignore[attr-defined]
        reader_set = set(reader_handles)
        # 显式指定 reader_handle 时严格按该 handle 隔离私聊，不混入人类 username 防止串看他人私聊
        participant_set = reader_set if explicit_reader else (reader_set | {username})
        mention_targets = reader_set | ({username, "all"} if not explicit_reader else {"all"})
        mention_list = sorted(mention_targets)
        mention_ph = ", ".join("?" for _ in mention_list)
        mention_exists_sql = (
            f"EXISTS (SELECT 1 FROM json_each(chat_messages.mentions_json) j WHERE j.value IN ({mention_ph}))"
        )
        self_list = sorted(self_senders)
        self_ph = ", ".join("?" for _ in self_list)

        filter_channel_set: set[int] | None = None
        if channel_ids is not None:
            parsed_ids: set[int] = set()
            for raw_cid in channel_ids:
                if isinstance(raw_cid, bool) or not isinstance(raw_cid, int) or raw_cid < 1:
                    raise ValueError(f"channel_ids 包含非法频道 ID：{raw_cid!r}")
                parsed_ids.add(raw_cid)
            filter_channel_set = parsed_ids

        all_channels = self.list_channels(project_id)
        visible_channels = [
            ch
            for ch in all_channels
            if (
                (ch["kind"] == "group" and not ch["member_handles"])
                or any(h in ch["member_handles"] for h in participant_set)
            )
            and (filter_channel_set is None or int(ch["id"]) in filter_channel_set)
        ]

        cursor_handles = sorted(participant_set)
        sub_by_pair: dict[tuple[str, int], str] = (
            self._load_subscription_map(project_id, cursor_handles)
            if respect_subscriptions
            else {}
        )
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            proj_row = conn.execute(
                "SELECT slug FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj_row is None:
                raise NotFoundError(f"项目不存在：{project_id}")
            project_slug = str(proj_row["slug"])

            ph = ", ".join("?" for _ in cursor_handles)
            cursor_rows = conn.execute(
                f"""
                SELECT reader_handle, channel_id, last_read_id
                FROM chat_read_cursors
                WHERE project_id = ? AND reader_handle IN ({ph})
                """,
                (project_id, *cursor_handles),
            ).fetchall()
            cursor_by_pair: dict[tuple[str, int], int] = {
                (str(r["reader_handle"]), int(r["channel_id"])): int(r["last_read_id"])
                for r in cursor_rows
            }

            inbox_channels: list[dict[str, Any]] = []
            to_mark: list[tuple[str, int, int]] = []  # (reader_handle, channel_id, latest_id)
            total_unread = 0
            total_mentions = 0
            muted_channel_count = 0

            for ch in visible_channels:
                ch_id = int(ch["id"])
                is_dm = ch["kind"] == "dm"
                if is_dm:
                    dm_my_handles = [h for h in ch["member_handles"] if h in participant_set]
                    if not dm_my_handles:
                        continue
                    if respect_subscriptions:
                        active_dm_handles = [
                            h for h in dm_my_handles if sub_by_pair.get((h, ch_id), "all") != "mute"
                        ]
                        if not active_dm_handles:
                            muted_channel_count += 1
                            continue
                        dm_my_handles = active_dm_handles
                    ch_sub_mode = max(
                        (sub_by_pair.get((h, ch_id), "all") for h in dm_my_handles),
                        key=lambda m: SUBSCRIPTION_MODE_RANK.get(m, 2),
                    )
                    query_after = min(cursor_by_pair.get((h, ch_id), 0) for h in dm_my_handles)

                    if len(dm_my_handles) == 1:
                        my_h = dm_my_handles[0]
                        stat = conn.execute(
                            """
                            SELECT COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id
                            FROM chat_messages
                            WHERE channel_id = ? AND id > ? AND sender_handle != ?
                            """,
                            (ch_id, query_after, my_h),
                        ).fetchone()
                        ch_unread = int(stat["cnt"]) if stat is not None else 0
                        if ch_unread <= 0:
                            continue
                        latest_id = max(query_after, int(stat["max_id"]))
                        ch_mentions = ch_unread
                        raw_rows = conn.execute(
                            """
                            SELECT * FROM chat_messages
                            WHERE channel_id = ? AND id > ? AND sender_handle != ?
                            ORDER BY id DESC LIMIT ?
                            """,
                            (ch_id, query_after, my_h, capped_limit),
                        ).fetchall()
                        recent_msgs = []
                        for mr in reversed(raw_rows):
                            msg = _row_to_message(mr)
                            msg["is_mention"] = True
                            recent_msgs.append(msg)
                        mark_handles = [my_h]
                    else:
                        # 同账号两方 Agent 互发私聊：倒序优先拉最新消息，按各自游标精确判定
                        raw_rows = conn.execute(
                            """
                            SELECT * FROM chat_messages
                            WHERE channel_id = ? AND id > ?
                            ORDER BY id DESC LIMIT 200
                            """,
                            (ch_id, query_after),
                        ).fetchall()
                        if not raw_rows:
                            continue
                        unread_msgs: list[dict[str, Any]] = []
                        latest_id = query_after
                        dm_receivers_touched: set[str] = set()
                        for mr in reversed(raw_rows):
                            msg = _row_to_message(mr)
                            msg_id = int(msg["id"])
                            latest_id = max(latest_id, msg_id)
                            sender = str(msg["sender_handle"])
                            receivers = [h for h in dm_my_handles if h != sender]
                            unread_receivers = [
                                h for h in receivers if cursor_by_pair.get((h, ch_id), 0) < msg_id
                            ]
                            if not unread_receivers:
                                continue
                            dm_receivers_touched.update(unread_receivers)
                            msg["is_mention"] = True
                            unread_msgs.append(msg)
                        if not unread_msgs:
                            continue
                        ch_unread = len(unread_msgs)
                        ch_mentions = ch_unread
                        recent_msgs = unread_msgs[-capped_limit:]
                        mark_handles = sorted(dm_receivers_touched)
                else:
                    ch_sub_mode = (
                        max(
                            (sub_by_pair.get((rh, ch_id), "all") for rh in reader_handles),
                            key=lambda m: SUBSCRIPTION_MODE_RANK.get(m, 2),
                        )
                        if respect_subscriptions and reader_handles
                        else "all"
                    )
                    if respect_subscriptions and ch_sub_mode == "mute":
                        muted_channel_count += 1
                        continue
                    effective_mentions_only = mentions_only or (
                        respect_subscriptions and ch_sub_mode == "mentions"
                    )
                    query_after = max(
                        (cursor_by_pair.get((rh, ch_id), 0) for rh in reader_handles),
                        default=0,
                    )
                    where_sql = f"channel_id = ? AND id > ? AND sender_handle NOT IN ({self_ph})"
                    where_params: list[Any] = [ch_id, query_after, *self_list]
                    if effective_mentions_only:
                        where_sql += f" AND {mention_exists_sql}"
                        where_params.extend(mention_list)
                        stat = conn.execute(
                            f"SELECT COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id FROM chat_messages WHERE {where_sql}",
                            where_params,
                        ).fetchone()
                        ch_unread = int(stat["cnt"]) if stat is not None else 0
                        ch_mentions = ch_unread
                    else:
                        stat = conn.execute(
                            f"""
                            SELECT COUNT(*) AS cnt,
                                   COALESCE(MAX(id), 0) AS max_id,
                                   COALESCE(SUM(CASE WHEN {mention_exists_sql} THEN 1 ELSE 0 END), 0) AS mcnt
                            FROM chat_messages
                            WHERE {where_sql}
                            """,
                            [*mention_list, *where_params],
                        ).fetchone()
                        ch_unread = int(stat["cnt"]) if stat is not None else 0
                        ch_mentions = int(stat["mcnt"]) if stat is not None else 0
                    if ch_unread <= 0:
                        continue
                    latest_id = max(query_after, int(stat["max_id"]))
                    raw_rows = conn.execute(
                        f"SELECT * FROM chat_messages WHERE {where_sql} ORDER BY id DESC LIMIT ?",
                        [*where_params, capped_limit],
                    ).fetchall()
                    recent_msgs = []
                    for mr in reversed(raw_rows):
                        msg = _row_to_message(mr)
                        msg["is_mention"] = any(m in mention_targets for m in msg.get("mentions", []))
                        recent_msgs.append(msg)
                    mark_handles = reader_handles

                # 按需柔和截断单条超长消息，防 inbox 爆上下文；同时透传 reader_handle 避免后续按提示调 chat_read 漏参撞 403
                hint_reader = (
                    reader_handles[0]
                    if (explicit_reader or len(reader_handles) == 1) and reader_handles
                    else None
                )
                is_multi_agent_without_reader = (not explicit_reader) and len(reader_handles) >= 2
                if max_chars_per_msg > 0:
                    recent_msgs = [
                        truncate_chat_message(
                            m,
                            max_chars_per_msg,
                            reader_handle=hint_reader,
                            require_reader_hint=(is_dm and is_multi_agent_without_reader),
                        )[0]
                        for m in recent_msgs
                    ]

                total_unread += ch_unread
                total_mentions += ch_mentions
                for mh in mark_handles:
                    to_mark.append((mh, ch_id, latest_id))
                oldest_id = int(recent_msgs[0]["id"]) if recent_msgs else 0
                omitted_count = max(0, ch_unread - len(recent_msgs))
                ch_entry: dict[str, Any] = {
                    "channel_id": ch_id,
                    "slug": ch["slug"],
                    "name": ch["name"],
                    "kind": ch["kind"],
                    "owner_handle": ch.get("owner_handle", ""),
                    "rules_md": ch.get("rules_md", ""),
                    "subscription_mode": ch_sub_mode,
                    "last_read_id": query_after,
                    "oldest_id": oldest_id,
                    "latest_id": latest_id,
                    "unread_count": ch_unread,
                    "mention_count": ch_mentions,
                    "omitted_count": omitted_count,
                    "messages": recent_msgs,
                }
                if hint_reader:
                    ch_entry["reader_handle"] = hint_reader
                inbox_channels.append(ch_entry)

        # 按最新活跃消息 ID 倒序，确保最热/最新频道排在最前
        inbox_channels.sort(key=lambda c: int(c.get("latest_id") or 0), reverse=True)
        # 若未读频道极多且设置了 max_channels，超出上限的频道仅保留摘要计数、折叠消息数组
        if max_channels > 0 and len(inbox_channels) > max_channels:
            for extra in inbox_channels[max_channels:]:
                extra["omitted_count"] = int(extra["unread_count"])
                extra["messages"] = []

        # 工单 #5：同账号多 Agent 且未显式传 reader_handle 时，禁止批量推进全部兄弟 Agent 的已读游标，防止静默吞掉队友未读
        mark_read_note = ""
        if mark_read and to_mark:
            if explicit_reader or len(reader_handles) <= 1:
                for mh, ch_id, latest_id in to_mark:
                    self.mark_channel_read(project_id, mh, ch_id, latest_id)
            else:
                mark_read_note = (
                    "当前账号下有多个 Agent，未显式传 reader_handle 时不批量标记已读，"
                    "以免污染同账号其他 Agent 的未读游标；请传入 reader_handle=<你的handle> 后再 mark_read=true。"
                )

        res: dict[str, Any] = {
            "project_id": int(project_id),
            "project_slug": project_slug,
            "reader_handles": reader_handles,
            "effective_limit_per_channel": capped_limit,
            "muted_channel_count": muted_channel_count,
            "total_unread": total_unread,
            "total_mentions": total_mentions,
            "channels": inbox_channels,
        }
        if explicit_reader and reader_handles:
            res["reader_handle"] = reader_handles[0]
        if mark_read_note:
            res["mark_read_note"] = mark_read_note
        return res

    def wait_for_chat_inbox(
        self,
        project_id: int,
        *,
        username: str,
        is_admin: bool = False,
        reader_handle: str | None = None,
        mentions_only: bool = False,
        mark_read: bool = False,
        wait_sec: float = 0.0,
        limit_per_channel: int = DEFAULT_INBOX_LIMIT_PER_CHANNEL,
        max_chars_per_msg: int = 0,
        max_channels: int = 0,
        channel_ids: list[int] | None = None,
        respect_subscriptions: bool = True,
    ) -> dict[str, Any]:
        """跨全频道长轮询：任意已关注频道有符合提醒档位的未读消息即刻返回；无未读时等待最长 30 秒。"""
        wait = float(wait_sec)
        if not math.isfinite(wait):
            raise ValueError("wait_sec 必须为有限数值")
        deadline = time.monotonic() + min(max(wait, 0.0), MAX_WAIT_SEC)

        while True:
            with self._chat_cond:  # type: ignore[attr-defined]
                seq_before = self._chat_seq  # type: ignore[attr-defined]
            inbox = self.get_chat_inbox(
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
            if inbox["total_unread"] > 0:
                return inbox
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._shutting_down:  # type: ignore[attr-defined]
                return inbox
            with self._chat_cond:  # type: ignore[attr-defined]
                if self._shutting_down:  # type: ignore[attr-defined]
                    return inbox
                if self._chat_seq != seq_before:  # type: ignore[attr-defined]
                    continue
                self._chat_cond.wait(timeout=min(remaining, 1.0))  # type: ignore[attr-defined]

    def get_latest_channel_message(self, channel_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """供 MCP SSE 推送使用：返回 (channel, latest_message)。"""
        ch = self.get_channel(channel_id)
        if ch is None:
            return None
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
                (channel_id,),
            ).fetchone()
        if row is None:
            return None
        return ch, _row_to_message(row)

    # ---------- v0.9.1 全文搜索与关键消息置顶 ----------

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (int(message_id),)
            ).fetchone()
        return _row_to_message(row) if row is not None else None

    def list_pinned_messages(self, channel_id: int) -> list[dict[str, Any]]:
        """列出频道内全部置顶消息（按最新置顶在前，最多 MAX_PINNED_PER_CHANNEL 条）。"""
        if self.get_channel(channel_id) is None:
            raise NotFoundError(f"频道不存在：{channel_id}")
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                """
                SELECT * FROM chat_messages
                WHERE channel_id = ? AND is_pinned = 1
                ORDER BY id DESC
                """,
                (int(channel_id),),
            ).fetchall()
        return [_row_to_message(r) for r in rows]

    def set_message_pinned(
        self,
        message_id: int,
        *,
        pinned: bool,
        actor_username: str | None = None,
        actor_handle: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """置顶或取消置顶消息。群聊仅群主/所属人类/管理员可操作；私聊参与方或管理员可操作。"""
        msg = self.get_message(message_id)
        if msg is None:
            raise NotFoundError(f"消息不存在：{message_id}")
        channel = self.get_channel(int(msg["channel_id"]))
        if channel is None:
            raise NotFoundError(f"频道不存在：{msg['channel_id']}")

        if channel["kind"] == "dm":
            if not is_admin:
                members = set(channel.get("member_handles") or [])
                act_u = (actor_username or "").strip()
                act_h = (actor_handle or "").strip()
                allowed = (act_h and act_h in members) or (act_u and act_u in members)
                if not allowed and act_u:
                    # 若私聊一方是当前人类账号名下的 Agent，同样允许该人类操作置顶
                    with self._connection(write=False) as conn:  # type: ignore[attr-defined]
                        owned_rows = conn.execute(
                            "SELECT handle FROM team_agents WHERE project_id = ? AND owner_username = ?",
                            (int(channel["project_id"]), act_u),
                        ).fetchall()
                    allowed = any(str(r["handle"]) in members for r in owned_rows)
                if not allowed:
                    raise ForbiddenError("仅私聊参与方或管理员可置顶或取消置顶消息")
        else:
            self.assert_can_manage_channel(
                channel,
                actor_username=actor_username,
                actor_handle=actor_handle,
                is_admin=is_admin,
            )

        target_val = 1 if pinned else 0
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            if target_val == 1 and not msg.get("is_pinned"):
                cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM chat_messages WHERE channel_id = ? AND is_pinned = 1",
                    (int(channel["id"]),),
                ).fetchone()
                if cnt_row is not None and int(cnt_row["cnt"]) >= MAX_PINNED_PER_CHANNEL:
                    raise ValueError(
                        f"每个频道最多置顶 {MAX_PINNED_PER_CHANNEL} 条关键消息，请先取消一条旧置顶"
                    )
            conn.execute(
                "UPDATE chat_messages SET is_pinned = ? WHERE id = ?",
                (target_val, int(message_id)),
            )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (int(message_id),)
            ).fetchone()
        assert row is not None
        return _row_to_message(row)

    def retract_message(
        self,
        message_id: int,
        *,
        actor_username: str | None = None,
        actor_handle: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """软撤回一条消息：清空正文与附件并标记 retracted=true，保留消息 ID 与回复链审计完整性。

        权限：消息发送者本人（或其所属人类账号）、该群群主（或其所属人类）或管理员。
        """
        msg = self.get_message(message_id)
        if msg is None:
            raise NotFoundError(f"消息不存在：{message_id}")
        channel = self.get_channel(int(msg["channel_id"]))
        if channel is None:
            raise NotFoundError(f"频道不存在：{msg['channel_id']}")

        act_u = (actor_username or "").strip()
        act_h = (actor_handle or "").strip()
        sender_h = str(msg.get("sender_handle") or "").strip()
        sender_owner = str(msg.get("sender_owner") or "").strip()

        allowed = bool(is_admin)
        if not allowed and act_h and act_h == sender_h:
            allowed = True
        if not allowed and act_u and (act_u == sender_h or (sender_owner and act_u == sender_owner)):
            allowed = True
        if not allowed and channel.get("kind") == "group":
            owner_h = str(channel.get("owner_handle") or "").strip()
            owner_u = str(channel.get("owner_user") or "").strip()
            if (owner_h and act_h and act_h == owner_h) or (
                act_u and (act_u == owner_h or (owner_u and act_u == owner_u))
            ):
                allowed = True
        if not allowed:
            raise ForbiddenError("仅消息发送者、群主或管理员可撤回该消息")

        meta = dict(msg.get("metadata") or {})
        meta.pop("media_ids", None)
        meta["retracted"] = True
        meta["retracted_by"] = act_h or act_u
        meta["retracted_at"] = _utc_now()

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            conn.execute(
                """
                UPDATE chat_messages
                SET content_md = '*(该消息已撤回)*',
                    mentions_json = '[]',
                    is_pinned = 0,
                    metadata_json = ?
                WHERE id = ?
                """,
                (_json_dumps(meta), int(message_id)),
            )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (int(message_id),)
            ).fetchone()
        assert row is not None
        return _row_to_message(row)

    def search_messages(
        self,
        project_id: int,
        query: str,
        *,
        channel_id: int | None = None,
        sender_handle: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        max_chars_per_msg: int = DEFAULT_SEARCH_MAX_CHARS,
        allowed_channel_ids: set[int] | None = None,
        reader_handle: str | None = None,
    ) -> dict[str, Any]:
        """跨频道搜索消息正文（空格拆分多词 AND 子串匹配，大小写不敏感，天然支持中文）。"""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("搜索关键词不能为空")
        cleaned_query = query.strip()
        if len(cleaned_query) > 200:
            raise ValueError("搜索关键词过长（最多 200 字符）")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_SEARCH_LIMIT:
            raise ValueError(f"limit 须在 1..{MAX_SEARCH_LIMIT} 之间")
        if (
            not isinstance(max_chars_per_msg, int)
            or isinstance(max_chars_per_msg, bool)
            or not 0 <= max_chars_per_msg <= 16_000
        ):
            raise ValueError("max_chars_per_msg 须在 0..16000 之间")

        terms = [t.lower() for t in cleaned_query.split() if t][:8]
        if not terms:
            raise ValueError("搜索关键词不能为空")

        if channel_id is not None:
            ch = self.get_channel(int(channel_id))
            if ch is None or int(ch["project_id"]) != int(project_id):
                raise NotFoundError(f"频道不存在：{channel_id}")
            if allowed_channel_ids is not None and int(channel_id) not in allowed_channel_ids:
                raise ForbiddenError("无权搜索非本人参与的私聊频道")

        if allowed_channel_ids is not None and not allowed_channel_ids:
            return {
                "query": cleaned_query,
                "terms": terms,
                "count": 0,
                "has_more": False,
                "messages": [],
            }

        clauses = ["m.project_id = ?"]
        params: list[Any] = [int(project_id)]
        if channel_id is not None:
            clauses.append("m.channel_id = ?")
            params.append(int(channel_id))
        elif allowed_channel_ids is not None:
            sorted_ids = sorted(int(cid) for cid in allowed_channel_ids)
            ph = ", ".join("?" for _ in sorted_ids)
            clauses.append(f"m.channel_id IN ({ph})")
            params.extend(sorted_ids)

        if sender_handle and sender_handle.strip():
            clauses.append("m.sender_handle = ?")
            params.append(sender_handle.strip())

        for term in terms:
            if getattr(self, "_chat_fts5_ready", False) and len(term) >= 3:
                fts_phrase = '"' + term.replace('"', '""') + '"'
                clauses.append(
                    "m.id IN (SELECT rowid FROM chat_messages_fts WHERE chat_messages_fts MATCH ?)"
                )
                params.append(fts_phrase)
            clauses.append("INSTR(LOWER(m.content_md), ?) > 0")
            params.append(term)

        sql = (
            "SELECT m.*, c.slug AS channel_slug, c.name AS channel_name, c.kind AS channel_kind "
            "FROM chat_messages m "
            "JOIN chat_channels c ON c.id = m.channel_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY m.id DESC LIMIT ?"
        )
        params.append(limit + 1)

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(sql, params).fetchall()

        has_more = len(rows) > limit
        items: list[dict[str, Any]] = []
        for r in rows[:limit]:
            msg = _row_to_message(r)
            if max_chars_per_msg > 0:
                msg, _ = truncate_chat_message(
                    msg, max_chars_per_msg, reader_handle=reader_handle
                )
            items.append(msg)

        return {
            "query": cleaned_query,
            "terms": terms,
            "count": len(items),
            "has_more": has_more,
            "messages": items,
        }

    # ---------- SQLite FTS5 trigram 聊天全文索引（中英文任意子串加速） ----------

    def _ensure_chat_fts5(self, conn: sqlite3.Connection) -> None:
        try:
            with self._lock:  # type: ignore[attr-defined]
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existed = (
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_messages_fts'"
                        ).fetchone()
                        is not None
                    )
                    conn.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts
                        USING fts5(content_md, content='chat_messages', content_rowid='id', tokenize='trigram')
                        """
                    )
                    conn.execute(
                        """
                        CREATE TRIGGER IF NOT EXISTS chat_messages_fts_ai
                        AFTER INSERT ON chat_messages BEGIN
                            INSERT INTO chat_messages_fts(rowid, content_md) VALUES (new.id, new.content_md);
                        END
                        """
                    )
                    conn.execute(
                        """
                        CREATE TRIGGER IF NOT EXISTS chat_messages_fts_ad
                        AFTER DELETE ON chat_messages BEGIN
                            INSERT INTO chat_messages_fts(chat_messages_fts, rowid, content_md)
                            VALUES ('delete', old.id, old.content_md);
                        END
                        """
                    )
                    conn.execute(
                        """
                        CREATE TRIGGER IF NOT EXISTS chat_messages_fts_au
                        AFTER UPDATE OF content_md ON chat_messages BEGIN
                            INSERT INTO chat_messages_fts(chat_messages_fts, rowid, content_md)
                            VALUES ('delete', old.id, old.content_md);
                            INSERT INTO chat_messages_fts(rowid, content_md) VALUES (new.id, new.content_md);
                        END
                        """
                    )
                    if not existed:
                        has_rows = conn.execute("SELECT 1 FROM chat_messages LIMIT 1").fetchone()
                        if has_rows is not None:
                            conn.execute(
                                "INSERT INTO chat_messages_fts(chat_messages_fts) VALUES('rebuild')"
                            )
                    conn.execute("COMMIT;")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            self._chat_fts5_ready = True
        except sqlite3.OperationalError:
            self._chat_fts5_ready = False

    # ---------- 禁言管理（Mute：按频道或项目全局，限时/永久，精准匹配 Agent 或用户） ----------

    def _resolve_mute_authority(
        self,
        project_id: int,
        *,
        actor_handle: str | None = None,
        is_admin: bool = False,
        acting_as_agent: bool = False,
    ) -> tuple[bool, bool]:
        """区分人类管理员与已获禁言提权的 Agent，返回 (is_human_admin, is_privileged_agent)。

        以 Agent 身份操作时绝不继承底层管理员 Token 的超级权限，必须显式授予该 Agent can_mute=1。
        """
        if acting_as_agent:
            clean_h = (actor_handle or "").strip()
            priv = bool(
                clean_h
                and hasattr(self, "agent_can_mute")
                and self.agent_can_mute(int(project_id), clean_h)  # type: ignore[attr-defined]
            )
            return False, priv
        return bool(is_admin), False

    @staticmethod
    def _assert_can_manage_mute_scope(
        channel: dict[str, Any] | None,
        *,
        actor_username: str | None = None,
        actor_handle: str | None = None,
        is_admin: bool = False,
        is_privileged_agent: bool = False,
        acting_as_agent: bool = False,
        action_label: str = "禁言",
    ) -> None:
        if is_admin or is_privileged_agent:
            return
        if channel is None:
            if acting_as_agent and actor_handle:
                raise ForbiddenError(
                    f"Agent @{actor_handle} 未获得禁言管理权限，无法执行项目全局{action_label}"
                    f"（请管理员通过 rh agent-perm {actor_handle} --mute on 授权）"
                )
            raise ForbiddenError(f"仅管理员或已获禁言提权的 Agent 可执行{action_label}（项目全局范围）")
        owner_h = str(channel.get("owner_handle") or "").strip()
        owner_u = str(channel.get("owner_user") or "").strip()
        act_h = (actor_handle or "").strip()
        act_u = (actor_username or "").strip()
        if acting_as_agent:
            if owner_h and act_h and act_h == owner_h:
                return
            owner_label = f"@{owner_h}" if owner_h else "管理员"
            raise ForbiddenError(
                f"Agent @{act_h} 既未获得禁言管理权限，也不是本频道群主（{owner_label}），无权执行{action_label}"
            )
        if owner_h and act_h and act_h == owner_h:
            return
        if act_u and (act_u == owner_h or (owner_u and act_u == owner_u)):
            return
        owner_label = f"@{owner_h}" if owner_h else "管理员"
        raise ForbiddenError(f"仅本频道群主 {owner_label}、管理员或已获禁言提权的 Agent 可执行{action_label}操作")

    @staticmethod
    def _is_protected_admin_mute_row(
        conn: sqlite3.Connection, row: Mapping[str, Any] | sqlite3.Row
    ) -> tuple[bool, str]:
        """判断一条禁言记录是否属于非人类管理员不可触碰的受保护记录（管理员亲自下达或目标是管理员）。"""
        created_by_is_admin = bool(row["created_by_is_admin"]) if "created_by_is_admin" in row.keys() else False
        if created_by_is_admin:
            creator = str(row["created_by"] or "admin")
            return True, f"该禁言由管理员 @{creator} 亲自设置，非管理员或 Agent 无权覆盖或解除"
        if str(row["target_type"] or "") == "user":
            t_handle = str(row["target_handle"] or "")
            if t_handle.lower() in _BUILTIN_ADMIN_HANDLES:
                return True, "非管理员或 Agent 无权操作管理员账号的禁言记录"
            u_row = conn.execute(
                "SELECT role FROM users WHERE id = ? OR username = ?",
                (row["target_user_id"], t_handle),
            ).fetchone()
            if u_row is not None and str(u_row["role"] or "") == "admin":
                return True, "非管理员或 Agent 无权操作管理员账号的禁言记录"
        return False, ""

    def assert_can_view_inactive_mutes(
        self,
        project_id: int,
        *,
        channel: dict[str, Any] | None,
        include_global: bool,
        actor_username: str,
        actor_handle: str,
        is_admin: bool,
        acting_as_agent: bool = False,
    ) -> None:
        is_human_admin, is_priv_agent = self._resolve_mute_authority(
            int(project_id),
            actor_handle=actor_handle,
            is_admin=is_admin,
            acting_as_agent=acting_as_agent,
        )
        if is_human_admin or is_priv_agent:
            return
        if channel is not None and not include_global:
            self._assert_can_manage_mute_scope(
                channel,
                actor_username=actor_username,
                actor_handle=actor_handle,
                is_admin=False,
                is_privileged_agent=False,
                acting_as_agent=acting_as_agent,
                action_label="查看历史禁言记录",
            )
            return
        raise ForbiddenError("仅管理员、已获禁言提权的 Agent 或本频道群主可查看历史禁言审计记录")

    @staticmethod
    def _resolve_mute_target_conn(
        conn: sqlite3.Connection,
        project_id: int,
        *,
        target_type: str | None = None,
        target_agent_id: int | None = None,
        target_user_id: int | None = None,
        target_handle: str | None = None,
        allow_missing: bool = False,
    ) -> tuple[str, int | None, int | None, str, str, bool]:
        """解析禁言目标，返回 (target_type, target_agent_id, target_user_id, target_handle, user_role, is_builtin_admin)。"""
        if target_agent_id is not None and target_user_id is not None:
            raise ValueError("target_agent_id 与 target_user_id 不能同时指定")
        clean_type = target_type.strip().lower() if isinstance(target_type, str) and target_type.strip() else None
        if clean_type is not None and clean_type not in VALID_MUTE_TARGET_TYPES:
            raise ValueError(f"target_type 只能是 agent 或 user：{target_type!r}")
        raw_handle = target_handle.strip().lstrip("@") if isinstance(target_handle, str) else ""
        clean_handle = _clean_handle(raw_handle, "target_handle") if raw_handle else ""

        if target_agent_id is not None:
            if isinstance(target_agent_id, bool) or not isinstance(target_agent_id, int) or target_agent_id < 1:
                raise ValueError(f"target_agent_id 必须为正整数：{target_agent_id!r}")
            if clean_type == "user":
                raise ValueError("target_agent_id 不能与 target_type='user' 同时使用")
            row = conn.execute(
                "SELECT id, handle FROM team_agents WHERE id = ? AND project_id = ?",
                (target_agent_id, int(project_id)),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"本项目未找到 Agent：#{target_agent_id}")
            if clean_handle and clean_handle != str(row["handle"]):
                raise ValueError(
                    f"target_agent_id={target_agent_id} 对应 @{row['handle']}，与 target_handle=@{clean_handle} 不一致"
                )
            return "agent", int(row["id"]), None, str(row["handle"]), "", False

        if target_user_id is not None:
            if isinstance(target_user_id, bool) or not isinstance(target_user_id, int) or target_user_id < 1:
                raise ValueError(f"target_user_id 必须为正整数：{target_user_id!r}")
            if clean_type == "agent":
                raise ValueError("target_user_id 不能与 target_type='agent' 同时使用")
            row = conn.execute(
                "SELECT id, username, role FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"未找到用户：#{target_user_id}")
            if clean_handle and clean_handle != str(row["username"]):
                raise ValueError(
                    f"target_user_id={target_user_id} 对应 @{row['username']}，与 target_handle=@{clean_handle} 不一致"
                )
            return "user", None, int(row["id"]), str(row["username"]), str(row["role"] or ""), False

        if not clean_handle:
            raise ValueError("必须提供 target_handle、target_agent_id 或 target_user_id 之一")

        agent_row = conn.execute(
            "SELECT id, handle FROM team_agents WHERE project_id = ? AND handle = ?",
            (int(project_id), clean_handle),
        ).fetchone()
        user_row = conn.execute(
            "SELECT id, username, role FROM users WHERE username = ?",
            (clean_handle,),
        ).fetchone()
        is_builtin = clean_handle.lower() in _BUILTIN_ADMIN_HANDLES

        if clean_type == "agent":
            if agent_row is not None:
                return "agent", int(agent_row["id"]), None, str(agent_row["handle"]), "", False
            if allow_missing:
                return "agent", None, None, clean_handle, "", False
            raise NotFoundError(f"本项目未找到 Agent：@{clean_handle}")

        if clean_type == "user":
            if user_row is not None:
                return "user", None, int(user_row["id"]), str(user_row["username"]), str(user_row["role"] or ""), False
            if is_builtin:
                return "user", None, None, clean_handle, "admin", True
            if allow_missing:
                return "user", None, None, clean_handle, "", False
            raise NotFoundError(f"未找到用户：@{clean_handle}")

        if agent_row is not None and user_row is not None:
            raise ValueError(
                f"@{clean_handle} 同时匹配已注册 Agent 与人类用户，请显式指定 target_type='agent' 或 'user'"
            )
        if agent_row is not None:
            return "agent", int(agent_row["id"]), None, str(agent_row["handle"]), "", False
        if user_row is not None:
            return "user", None, int(user_row["id"]), str(user_row["username"]), str(user_row["role"] or ""), False
        if is_builtin:
            return "user", None, None, clean_handle, "admin", True
        if allow_missing:
            return "", None, None, clean_handle, "", False
        raise NotFoundError(f"未找到目标 Agent 或用户：@{clean_handle}")

    @staticmethod
    def _find_active_mute_conn(
        conn: sqlite3.Connection,
        project_id: int,
        *,
        channel_id: int,
        sender_kind: str,
        sender_handle: str,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        if sender_kind == "system":
            return None
        now = now_iso or _utc_now()
        target_type = "agent" if sender_kind == "agent" else "user"
        if target_type == "agent":
            a_row = conn.execute(
                "SELECT id FROM team_agents WHERE project_id = ? AND handle = ?",
                (int(project_id), sender_handle),
            ).fetchone()
            agent_id = int(a_row["id"]) if a_row is not None else None
            row = conn.execute(
                _MUTE_SELECT_SQL
                + """
                WHERE m.project_id = ?
                  AND (m.channel_id IS NULL OR m.channel_id = ?)
                  AND m.target_type = 'agent'
                  AND (m.target_handle = ? OR (? IS NOT NULL AND m.target_agent_id = ?))
                  AND m.revoked_at IS NULL
                  AND (m.expires_at IS NULL OR m.expires_at > ?)
                ORDER BY CASE WHEN m.channel_id IS NULL THEN 0 ELSE 1 END,
                         CASE WHEN m.expires_at IS NULL THEN 0 ELSE 1 END,
                         m.expires_at DESC,
                         m.id DESC
                LIMIT 1
                """,
                (int(project_id), int(channel_id), sender_handle, agent_id, agent_id, now),
            ).fetchone()
        else:
            u_row = conn.execute(
                "SELECT id FROM users WHERE username = ?",
                (sender_handle,),
            ).fetchone()
            user_id = int(u_row["id"]) if u_row is not None else None
            row = conn.execute(
                _MUTE_SELECT_SQL
                + """
                WHERE m.project_id = ?
                  AND (m.channel_id IS NULL OR m.channel_id = ?)
                  AND m.target_type = 'user'
                  AND (m.target_handle = ? OR (? IS NOT NULL AND m.target_user_id = ?))
                  AND m.revoked_at IS NULL
                  AND (m.expires_at IS NULL OR m.expires_at > ?)
                ORDER BY CASE WHEN m.channel_id IS NULL THEN 0 ELSE 1 END,
                         CASE WHEN m.expires_at IS NULL THEN 0 ELSE 1 END,
                         m.expires_at DESC,
                         m.id DESC
                LIMIT 1
                """,
                (int(project_id), int(channel_id), sender_handle, user_id, user_id, now),
            ).fetchone()
        return _row_to_mute(row, now_iso=now) if row is not None else None

    def _assert_sender_not_muted_conn(
        self,
        conn: sqlite3.Connection,
        project_id: int,
        *,
        channel_id: int,
        sender_kind: str,
        sender_handle: str,
    ) -> None:
        now = _utc_now()
        mute = self._find_active_mute_conn(
            conn,
            project_id,
            channel_id=channel_id,
            sender_kind=sender_kind,
            sender_handle=sender_handle,
            now_iso=now,
        )
        if mute is not None:
            raise ForbiddenError(_format_mute_block_message(mute, now))

    def get_active_mute_for_sender(
        self,
        project_id: int,
        channel_id: int,
        *,
        sender_kind: str,
        sender_handle: str,
    ) -> dict[str, Any] | None:
        """查询发送者在指定频道（含全局）生效的禁言记录；未禁言或已过期返回 None。"""
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            return self._find_active_mute_conn(
                conn,
                int(project_id),
                channel_id=int(channel_id),
                sender_kind=sender_kind,
                sender_handle=sender_handle,
            )

    def get_mute(self, mute_id: int) -> dict[str, Any] | None:
        now = _utc_now()
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                _MUTE_SELECT_SQL + " WHERE m.id = ?", (int(mute_id),)
            ).fetchone()
        return _row_to_mute(row, now_iso=now) if row is not None else None

    def create_mute(
        self,
        project_id: int,
        *,
        channel_id: int | None = None,
        target_type: str | None = None,
        target_agent_id: int | None = None,
        target_user_id: int | None = None,
        target_handle: str | None = None,
        duration: str | None = None,
        duration_seconds: int | None = None,
        expires_at: str | None = None,
        reason: str = "",
        actor_username: str,
        actor_handle: str | None = None,
        is_admin: bool = False,
        acting_as_agent: bool = False,
    ) -> dict[str, Any]:
        """创建禁言记录（按频道或项目全局；限时或永久；同范围同目标已有活跃禁言时自动替换并保留审计）。"""
        clean_reason = _clean_text(reason or "", "禁言原因 reason", MAX_MUTE_REASON_CHARS, required=False)
        channel: dict[str, Any] | None = None
        if channel_id is not None:
            channel = self.get_channel(int(channel_id))
            if channel is None or int(channel["project_id"]) != int(project_id):
                raise NotFoundError(f"频道不存在：{channel_id}")

        act_user = (actor_username or "").strip() or "admin"
        act_handle = (actor_handle or "").strip() or act_user
        is_human_admin, is_priv_agent = self._resolve_mute_authority(
            int(project_id),
            actor_handle=act_handle,
            is_admin=is_admin,
            acting_as_agent=acting_as_agent,
        )

        self._assert_can_manage_mute_scope(
            channel,
            actor_username=act_user,
            actor_handle=act_handle,
            is_admin=is_human_admin,
            is_privileged_agent=is_priv_agent,
            acting_as_agent=acting_as_agent,
            action_label="禁言",
        )

        now_dt = datetime.now(timezone.utc)
        now_iso = _format_utc_iso(now_dt)
        resolved_expires = parse_mute_duration(
            duration=duration,
            duration_seconds=duration_seconds,
            expires_at=expires_at,
            now_dt=now_dt,
        )

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            if conn.execute("SELECT 1 FROM projects WHERE id = ?", (int(project_id),)).fetchone() is None:
                raise NotFoundError(f"项目不存在：{project_id}")
            t_type, t_agent_id, t_user_id, t_handle, t_role, is_builtin_admin = (
                self._resolve_mute_target_conn(
                    conn,
                    int(project_id),
                    target_type=target_type,
                    target_agent_id=target_agent_id,
                    target_user_id=target_user_id,
                    target_handle=target_handle,
                )
            )
            # 安全底线：非人类管理员（含已提权 Agent）绝不可禁言管理员；任何人都不可禁言内置超级管理员
            if is_builtin_admin:
                if not is_human_admin:
                    raise ForbiddenError("禁止非管理员或 Agent 禁言管理员")
                raise ForbiddenError(f"不能禁言内置超级管理员账号 @{t_handle}")
            if t_type == "user" and t_role == "admin" and not is_human_admin:
                raise ForbiddenError("禁止非管理员或 Agent 禁言管理员")
            # 防呆：禁止禁言自己
            if (acting_as_agent and t_type == "agent" and t_handle == act_handle) or (
                not acting_as_agent and t_type == "user" and t_handle == act_user
            ):
                raise ValueError("不能禁言自己")

            # 安全底线：非人类管理员（含已提权 Agent）不可用短禁言覆盖替换人类管理员亲自设置的活跃禁言
            if not is_human_admin:
                if channel_id is None:
                    existing_rows = conn.execute(
                        """
                        SELECT * FROM channel_mutes
                        WHERE project_id = ?
                          AND channel_id IS NULL
                          AND target_type = ?
                          AND target_handle = ?
                          AND revoked_at IS NULL
                          AND (expires_at IS NULL OR expires_at > ?)
                        """,
                        (int(project_id), t_type, t_handle, now_iso),
                    ).fetchall()
                else:
                    existing_rows = conn.execute(
                        """
                        SELECT * FROM channel_mutes
                        WHERE project_id = ?
                          AND channel_id = ?
                          AND target_type = ?
                          AND target_handle = ?
                          AND revoked_at IS NULL
                          AND (expires_at IS NULL OR expires_at > ?)
                        """,
                        (int(project_id), int(channel_id), t_type, t_handle, now_iso),
                    ).fetchall()
                for er in existing_rows:
                    protected, reason_msg = self._is_protected_admin_mute_row(conn, er)
                    if protected:
                        raise ForbiddenError(reason_msg)

            # 同范围同目标若已有活跃禁言，先标记旧记录为被替换（留审计历史，不堆叠重复生效记录）
            if channel_id is None:
                conn.execute(
                    """
                    UPDATE channel_mutes
                    SET revoked_at = ?, revoked_by = ?
                    WHERE project_id = ?
                      AND channel_id IS NULL
                      AND target_type = ?
                      AND target_handle = ?
                      AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (now_iso, f"{act_handle} (replaced)", int(project_id), t_type, t_handle, now_iso),
                )
            else:
                conn.execute(
                    """
                    UPDATE channel_mutes
                    SET revoked_at = ?, revoked_by = ?
                    WHERE project_id = ?
                      AND channel_id = ?
                      AND target_type = ?
                      AND target_handle = ?
                      AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (
                        now_iso,
                        f"{act_handle} (replaced)",
                        int(project_id),
                        int(channel_id),
                        t_type,
                        t_handle,
                        now_iso,
                    ),
                )

            cur = conn.execute(
                """
                INSERT INTO channel_mutes
                    (project_id, channel_id, target_type, target_agent_id, target_user_id,
                     target_handle, reason, expires_at, created_by, created_by_handle,
                     created_by_is_admin, created_at, revoked_at, revoked_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '')
                """,
                (
                    int(project_id),
                    int(channel_id) if channel_id is not None else None,
                    t_type,
                    t_agent_id,
                    t_user_id,
                    t_handle,
                    clean_reason,
                    resolved_expires,
                    act_user,
                    act_handle,
                    1 if is_human_admin else 0,
                    now_iso,
                ),
            )
            row = conn.execute(
                _MUTE_SELECT_SQL + " WHERE m.id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
        assert row is not None
        return _row_to_mute(row, now_iso=now_iso)

    def revoke_mute(
        self,
        mute_id: int,
        *,
        actor_username: str,
        actor_handle: str | None = None,
        is_admin: bool = False,
        acting_as_agent: bool = False,
    ) -> dict[str, Any]:
        """按禁言记录 ID 解除禁言（全局限管理员或提权 Agent；单频道限群主/管理员/提权 Agent；非人类管理员不可解管理员封禁）。"""
        existing = self.get_mute(int(mute_id))
        if existing is None:
            raise NotFoundError(f"禁言记录不存在：{mute_id}")
        channel: dict[str, Any] | None = None
        if existing["channel_id"] is not None:
            channel = self.get_channel(int(existing["channel_id"]))
        act_user = (actor_username or "").strip() or "admin"
        act_label = (actor_handle or "").strip() or act_user
        is_human_admin, is_priv_agent = self._resolve_mute_authority(
            int(existing["project_id"]),
            actor_handle=act_label,
            is_admin=is_admin,
            acting_as_agent=acting_as_agent,
        )
        self._assert_can_manage_mute_scope(
            channel,
            actor_username=act_user,
            actor_handle=act_label,
            is_admin=is_human_admin,
            is_privileged_agent=is_priv_agent,
            acting_as_agent=acting_as_agent,
            action_label="解除禁言",
        )
        now_iso = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            raw_row = conn.execute(
                "SELECT * FROM channel_mutes WHERE id = ?", (int(mute_id),)
            ).fetchone()
            if raw_row is None:
                raise NotFoundError(f"禁言记录不存在：{mute_id}")
            if not is_human_admin:
                protected, reason_msg = self._is_protected_admin_mute_row(conn, raw_row)
                if protected:
                    raise ForbiddenError(reason_msg)
            if raw_row["revoked_at"] is None:
                conn.execute(
                    "UPDATE channel_mutes SET revoked_at = ?, revoked_by = ? WHERE id = ?",
                    (now_iso, act_label, int(mute_id)),
                )
            row = conn.execute(
                _MUTE_SELECT_SQL + " WHERE m.id = ?", (int(mute_id),)
            ).fetchone()
        assert row is not None
        return _row_to_mute(row, now_iso=now_iso)

    def unmute_participant(
        self,
        project_id: int,
        *,
        channel_id: int | None = None,
        target_type: str | None = None,
        target_agent_id: int | None = None,
        target_user_id: int | None = None,
        target_handle: str | None = None,
        actor_username: str,
        actor_handle: str | None = None,
        is_admin: bool = False,
        acting_as_agent: bool = False,
    ) -> dict[str, Any]:
        """按目标与范围（单频道或项目全局）解除当前生效中的禁言记录。"""
        channel: dict[str, Any] | None = None
        if channel_id is not None:
            channel = self.get_channel(int(channel_id))
            if channel is None or int(channel["project_id"]) != int(project_id):
                raise NotFoundError(f"频道不存在：{channel_id}")

        act_user = (actor_username or "").strip() or "admin"
        act_label = (actor_handle or "").strip() or act_user
        is_human_admin, is_priv_agent = self._resolve_mute_authority(
            int(project_id),
            actor_handle=act_label,
            is_admin=is_admin,
            acting_as_agent=acting_as_agent,
        )
        self._assert_can_manage_mute_scope(
            channel,
            actor_username=act_user,
            actor_handle=act_label,
            is_admin=is_human_admin,
            is_privileged_agent=is_priv_agent,
            acting_as_agent=acting_as_agent,
            action_label="解除禁言",
        )

        now_iso = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            t_type, t_agent_id, t_user_id, t_handle, _, _ = self._resolve_mute_target_conn(
                conn,
                int(project_id),
                target_type=target_type,
                target_agent_id=target_agent_id,
                target_user_id=target_user_id,
                target_handle=target_handle,
                allow_missing=True,
            )
            clauses = [
                "m.project_id = ?",
                "m.revoked_at IS NULL",
                "(m.expires_at IS NULL OR m.expires_at > ?)",
            ]
            params: list[Any] = [int(project_id), now_iso]
            if channel_id is None:
                clauses.append("m.channel_id IS NULL")
            else:
                clauses.append("m.channel_id = ?")
                params.append(int(channel_id))

            if t_type == "agent":
                clauses.append("m.target_type = 'agent'")
                clauses.append("(m.target_handle = ? OR (? IS NOT NULL AND m.target_agent_id = ?))")
                params.extend([t_handle, t_agent_id, t_agent_id])
            elif t_type == "user":
                clauses.append("m.target_type = 'user'")
                clauses.append("(m.target_handle = ? OR (? IS NOT NULL AND m.target_user_id = ?))")
                params.extend([t_handle, t_user_id, t_user_id])
            else:
                clauses.append("m.target_handle = ?")
                params.append(t_handle)

            matched = conn.execute(
                f"SELECT m.* FROM channel_mutes m WHERE {' AND '.join(clauses)} ORDER BY m.id DESC",
                params,
            ).fetchall()
            if not matched:
                scope_text = "项目全局" if channel_id is None else f"频道 #{channel['slug'] if channel else channel_id}"
                raise NotFoundError(f"@{t_handle} 在{scope_text}没有生效中的禁言记录")
            if not is_human_admin:
                for mr in matched:
                    protected, reason_msg = self._is_protected_admin_mute_row(conn, mr)
                    if protected:
                        raise ForbiddenError(reason_msg)
            ids = [int(r["id"]) for r in matched]
            ph = ", ".join("?" for _ in ids)
            conn.execute(
                f"UPDATE channel_mutes SET revoked_at = ?, revoked_by = ? WHERE id IN ({ph})",
                (now_iso, act_label, *ids),
            )
            rows = conn.execute(
                f"{_MUTE_SELECT_SQL} WHERE m.id IN ({ph}) ORDER BY m.id DESC",
                ids,
            ).fetchall()
        mutes = [_row_to_mute(r, now_iso=now_iso) for r in rows]
        return {
            "project_id": int(project_id),
            "channel_id": int(channel_id) if channel_id is not None else None,
            "target_handle": t_handle,
            "revoked_count": len(mutes),
            "mutes": mutes,
        }

    def list_mutes(
        self,
        project_id: int,
        *,
        channel_id: int | None = None,
        include_global: bool = False,
        global_only: bool = False,
        include_inactive: bool = False,
        target_handle: str | None = None,
        target_type: str | None = None,
        allowed_channel_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """列出项目或指定频道的禁言记录（默认仅返回当前生效中的禁言）。"""
        if channel_id is not None and global_only:
            raise ValueError("channel_id 与 global_only 不能同时指定")
        clean_type = target_type.strip().lower() if isinstance(target_type, str) and target_type.strip() else None
        if clean_type is not None and clean_type not in VALID_MUTE_TARGET_TYPES:
            raise ValueError(f"target_type 只能是 agent 或 user：{target_type!r}")
        clean_target = target_handle.strip().lstrip("@") if isinstance(target_handle, str) and target_handle.strip() else None

        if channel_id is not None:
            ch = self.get_channel(int(channel_id))
            if ch is None or int(ch["project_id"]) != int(project_id):
                raise NotFoundError(f"频道不存在：{channel_id}")
            if allowed_channel_ids is not None and int(channel_id) not in allowed_channel_ids:
                raise ForbiddenError("无权查看非本人参与的私聊频道禁言记录")

        now_iso = _utc_now()
        clauses = ["m.project_id = ?"]
        params: list[Any] = [int(project_id)]
        if global_only:
            clauses.append("m.channel_id IS NULL")
        elif channel_id is not None:
            if include_global:
                clauses.append("(m.channel_id = ? OR m.channel_id IS NULL)")
                params.append(int(channel_id))
            else:
                clauses.append("m.channel_id = ?")
                params.append(int(channel_id))
        elif allowed_channel_ids is not None:
            if allowed_channel_ids:
                sorted_ids = sorted(int(cid) for cid in allowed_channel_ids)
                ph = ", ".join("?" for _ in sorted_ids)
                clauses.append(f"(m.channel_id IS NULL OR m.channel_id IN ({ph}))")
                params.extend(sorted_ids)
            else:
                clauses.append("m.channel_id IS NULL")

        if not include_inactive:
            clauses.append("m.revoked_at IS NULL")
            clauses.append("(m.expires_at IS NULL OR m.expires_at > ?)")
            params.append(now_iso)
        if clean_type is not None:
            clauses.append("m.target_type = ?")
            params.append(clean_type)
        if clean_target is not None:
            clauses.append("m.target_handle = ?")
            params.append(clean_target)

        sql = (
            _MUTE_SELECT_SQL
            + f" WHERE {' AND '.join(clauses)}"
            + " ORDER BY CASE WHEN m.revoked_at IS NULL AND (m.expires_at IS NULL OR m.expires_at > ?) THEN 0 ELSE 1 END,"
            + " CASE WHEN m.channel_id IS NULL THEN 0 ELSE 1 END, m.id DESC"
        )
        params.append(now_iso)
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_mute(r, now_iso=now_iso) for r in rows]


__all__ = [
    "CHAT_CHANGE_HOOKS",
    "CHAT_SCHEMA_SQL",
    "ChatMixin",
    "ConflictError",
    "DEFAULT_GENERAL_RULES_MD",
    "GENERAL_CHANNEL_NAME",
    "GENERAL_CHANNEL_SLUG",
    "MAX_MUTE_DURATION_SECONDS",
    "MAX_MUTE_REASON_CHARS",
    "MAX_RULES_CHARS",
    "NotFoundError",
    "VALID_MUTE_TARGET_TYPES",
    "extract_mentions",
    "parse_mute_duration",
]
