"""v0.6 自主 Agent Team 数据层（CONTRACT.md 10.1.3）与个人凭证轮换（10.1.2）。

由 HubDB 以 mixin 方式继承：方法内可直接使用 ``self._connection`` / ``self.get_project_by_slug`` 等。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

from ._dbcore import ConflictError, ForbiddenError, NotFoundError, _utc_now

AGENT_HANDLE_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}$"
AGENT_HANDLE_RE = re.compile(AGENT_HANDLE_PATTERN)
VALID_AGENT_STATUSES = ("online", "working", "idle", "offline")
# 超过 15 分钟无任何心跳、聊天或收件箱活动时，展示状态自动衰减为离线（保留原始 status 字段兼容旧逻辑）
AGENT_STALE_AFTER_SEC = 15 * 60
AGENT_TOUCH_THROTTLE_SEC = 60.0
# @all 为全员提及；admin / local-admin 为 Root Token 与本机免密主体名
RESERVED_AGENT_HANDLES = frozenset({"all", "admin", "local-admin", "system"})

TEAM_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS team_agents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    owner_user_id INTEGER NULL REFERENCES users(id) ON DELETE SET NULL,
    owner_username TEXT NOT NULL,
    handle TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle'
        CHECK (status IN ('online', 'working', 'idle', 'offline')),
    model_hint TEXT NOT NULL DEFAULT '',
    can_view_all_dms INTEGER NOT NULL DEFAULT 0
        CHECK (can_view_all_dms IN (0, 1)),
    can_mute INTEGER NOT NULL DEFAULT 0
        CHECK (can_mute IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen_at TEXT NULL,
    UNIQUE(project_id, handle)
);
CREATE INDEX IF NOT EXISTS idx_team_agents_project ON team_agents(project_id, owner_username);
CREATE TABLE IF NOT EXISTS agent_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id INTEGER NOT NULL REFERENCES team_agents(id) ON DELETE CASCADE,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT NULL,
    revoked_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_tokens_agent ON agent_tokens(agent_id, revoked_at);
"""

# 写方法 -> (scope, action[, entity_key])；由 db.py 统一包装为提交后 EventBus 广播
TEAM_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "create_agent": ("agents", "created"),
    "update_agent": ("agents", "updated"),
    "delete_agent": ("agents", "deleted"),
    "rotate_user_token": ("tokens", "rotated"),
    "issue_agent_token": ("tokens", "created"),
    "revoke_agent_token": ("tokens", "revoked"),
}


def _is_agent_stale(last_seen_at: Any, status: str) -> bool:
    if status == "offline":
        return False
    if not isinstance(last_seen_at, str) or not last_seen_at.strip():
        return True
    try:
        dt = datetime.fromisoformat(last_seen_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        return age > AGENT_STALE_AFTER_SEC
    except ValueError:
        return False


def _row_to_agent(row: sqlite3.Row) -> dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["can_view_all_dms"] = bool(data.get("can_view_all_dms", 0))
    data["can_mute"] = bool(data.get("can_mute", 0))
    raw_status = str(data.get("status") or "offline")
    stale = _is_agent_stale(data.get("last_seen_at"), raw_status)
    data["is_stale"] = stale
    data["effective_status"] = "offline" if stale else raw_status
    return data


class TeamMixin:
    """team_agents 增删改查 + 发送者归属校验 + 个人 Token 轮换。"""

    # ---- 已由 @claude-code 在骨架中实现（chat 模块依赖，签名不可改） ----

    def get_agent_by_handle(self, project_id: int, handle: str) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM team_agents WHERE project_id = ? AND handle = ?",
                (project_id, handle),
            ).fetchone()
        return _row_to_agent(row) if row is not None else None

    def agent_can_view_all_dms(self, project_id: int, handle: str) -> bool:
        """检查指定 Agent 是否已被人类管理员授予全局私聊查看与插话权限。"""
        cleaned = (handle or "").strip()
        if not cleaned:
            return False
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT can_view_all_dms FROM team_agents WHERE project_id = ? AND handle = ?",
                (project_id, cleaned),
            ).fetchone()
        return bool(row is not None and row["can_view_all_dms"])

    def agent_can_mute(self, project_id: int, handle: str) -> bool:
        """检查指定 Agent 是否已被人类管理员授予禁言/解禁管理权限。"""
        cleaned = (handle or "").strip()
        if not cleaned:
            return False
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT can_mute FROM team_agents WHERE project_id = ? AND handle = ?",
                (project_id, cleaned),
            ).fetchone()
        return bool(row is not None and row["can_mute"])

    def touch_agent_activity(
        self,
        project_id: int,
        handle: str,
        *,
        min_interval_sec: float = AGENT_TOUCH_THROTTLE_SEC,
        promote_status: str = "online",
    ) -> None:
        """节流刷新 Agent 真实心跳时间（last_seen_at）；原 offline 状态自动恢复为 online，避免 SQLite 高频写放大。"""
        cleaned = (handle or "").strip()
        if not cleaned:
            return
        cache_lock: threading.Lock | None = getattr(self, "_agent_touch_lock", None)
        if cache_lock is None:
            cache_lock = threading.Lock()
            self._agent_touch_lock = cache_lock
            self._agent_touch_ts: dict[tuple[int, str], float] = {}
        key = (int(project_id), cleaned)
        now_mono = time.monotonic()
        with cache_lock:
            last_mono = self._agent_touch_ts.get(key, 0.0)
            if min_interval_sec > 0 and (now_mono - last_mono) < min_interval_sec:
                return
            self._agent_touch_ts[key] = now_mono
        now_iso = _utc_now()
        try:
            with self._connection(write=True) as conn:  # type: ignore[attr-defined]
                conn.execute(
                    """
                    UPDATE team_agents
                    SET last_seen_at = ?,
                        status = CASE WHEN status = 'offline' THEN ? ELSE status END
                    WHERE project_id = ? AND handle = ?
                    """,
                    (now_iso, promote_status, int(project_id), cleaned),
                )
        except Exception:  # noqa: BLE001
            pass

    def assert_sender_allowed(
        self, project_id: int, handle: str, *, username: str, is_admin: bool
    ) -> dict[str, Any]:
        """校验 handle 是本项目 team_agents 成员且归属 username（admin 可代任意 Agent）。

        不存在 -> NotFoundError；归属他人 -> ForbiddenError（防冒充）。
        """
        agent = self.get_agent_by_handle(project_id, handle)
        if agent is None:
            raise NotFoundError(f"agent not found in project: {handle}")
        if not is_admin and agent["owner_username"] != username and agent["handle"] != username:
            raise ForbiddenError(f"agent @{handle} 不属于 {username}，禁止冒充")
        return agent

    # ---- 以下由 team 模块实现 ----

    def create_agent(
        self,
        project_id: int,
        *,
        owner_user_id: int | None,
        owner_username: str,
        handle: str,
        display_name: str = "",
        title: str = "",
        role: str = "",
        status: str = "idle",
        model_hint: str = "",
    ) -> dict[str, Any]:
        """同项目 handle 重复 -> ConflictError；handle 不合规 / status 非法 -> ValueError。"""
        cleaned_handle = (handle or "").strip()
        if not AGENT_HANDLE_RE.match(cleaned_handle):
            raise ValueError(
                f"Agent handle 不合法: {handle!r}（需匹配 {AGENT_HANDLE_PATTERN}）"
            )
        if status not in VALID_AGENT_STATUSES:
            raise ValueError(
                f"Agent 状态不合法: {status}（可选 {', '.join(VALID_AGENT_STATUSES)}）"
            )
        owner = (owner_username or "").strip()
        if not owner:
            raise ValueError("owner_username 不能为空")
        if cleaned_handle.lower() in RESERVED_AGENT_HANDLES:
            raise ValueError(f"Agent handle 为保留字: {cleaned_handle}")
        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            # 防冒充：handle 不得与他人的真人账号同名（与自己的用户名同名允许）
            other_user = conn.execute(
                "SELECT username FROM users WHERE lower(username) = lower(?) AND lower(username) != lower(?)",
                (cleaned_handle, owner),
            ).fetchone()
            if other_user is not None:
                raise ValueError(f"Agent handle 与成员账号 {other_user['username']} 同名，禁止冒充")
            if conn.execute(
                "SELECT 1 FROM projects WHERE id = ?", (project_id,)
            ).fetchone() is None:
                raise NotFoundError(f"项目不存在: {project_id}")
            if conn.execute(
                "SELECT 1 FROM team_agents WHERE project_id = ? AND handle = ?",
                (project_id, cleaned_handle),
            ).fetchone() is not None:
                raise ConflictError(f"本项目已存在同名 Agent handle: @{cleaned_handle}")
            cur = conn.execute(
                """
                INSERT INTO team_agents
                    (project_id, owner_user_id, owner_username, handle, display_name,
                     title, role, status, model_hint, created_at, updated_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    owner_user_id,
                    owner,
                    cleaned_handle,
                    (display_name or "").strip(),
                    (title or "").strip(),
                    (role or "").strip(),
                    status,
                    (model_hint or "").strip(),
                    now,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM team_agents WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return _row_to_agent(row)

    def list_agents(
        self,
        project_id: int,
        *,
        owner_username: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_AGENT_STATUSES:
            raise ValueError(
                f"Agent 状态不合法: {status}（可选 {', '.join(VALID_AGENT_STATUSES)}）"
            )
        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if owner_username:
            clauses.append("owner_username = ?")
            params.append(owner_username.strip())
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"SELECT * FROM team_agents WHERE {' AND '.join(clauses)} "
                "ORDER BY owner_username ASC, id ASC",
                params,
            ).fetchall()
        return [_row_to_agent(r) for r in rows]

    def get_agent(self, agent_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM team_agents WHERE id = ?", (agent_id,)
            ).fetchone()
        return _row_to_agent(row) if row is not None else None

    @staticmethod
    def _require_agent_owner(
        conn: sqlite3.Connection, agent_id: int, actor_username: str, actor_is_admin: bool
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM team_agents WHERE id = ?", (agent_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Agent 不存在: {agent_id}")
        if not actor_is_admin and row["owner_username"] != actor_username:
            raise ForbiddenError(
                f"Agent @{row['handle']} 归属 {row['owner_username']}，{actor_username} 无权操作"
            )
        return row

    def update_agent(
        self,
        agent_id: int,
        *,
        actor_username: str,
        actor_is_admin: bool,
        allow_privilege_change: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        """非 admin 只能改 owner_username == actor_username 的 Agent，否则 ForbiddenError。

        可改字段：display_name / title / role / status / model_hint；
        can_view_all_dms 与 can_mute 仅允许人类管理员通过 REST/网页/CLI 显式授予或收回（MCP 禁止自提权）。
        """
        allowed = {
            "display_name",
            "title",
            "role",
            "status",
            "model_hint",
            "can_view_all_dms",
            "can_mute",
        }
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"不支持修改的 Agent 字段: {key}")
            if value is None:
                continue
            if key in ("can_view_all_dms", "can_mute"):
                if not (actor_is_admin and allow_privilege_change):
                    label = "全局私聊权限" if key == "can_view_all_dms" else "禁言管理权限"
                    raise ForbiddenError(f"仅人类管理员可授予或收回 Agent 的{label}")
                if not isinstance(value, bool):
                    raise ValueError(f"{key} 必须为布尔值")
                updates[key] = 1 if value else 0
            elif key == "status":
                if value not in VALID_AGENT_STATUSES:
                    raise ValueError(
                        f"Agent 状态不合法: {value}（可选 {', '.join(VALID_AGENT_STATUSES)}）"
                    )
                updates[key] = value
            else:
                updates[key] = str(value).strip()
        now = _utc_now()
        old_all_dms = False
        new_all_dms = False
        dms_perm_changed = False
        old_can_mute = False
        new_can_mute = False
        mute_perm_changed = False
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            existing = self._require_agent_owner(
                conn, agent_id, actor_username, actor_is_admin
            )
            keys = set(existing.keys())
            old_all_dms = bool(existing["can_view_all_dms"]) if "can_view_all_dms" in keys else False
            old_can_mute = bool(existing["can_mute"]) if "can_mute" in keys else False
            if "can_view_all_dms" in updates:
                new_all_dms = bool(updates["can_view_all_dms"])
                dms_perm_changed = new_all_dms != old_all_dms
            if "can_mute" in updates:
                new_can_mute = bool(updates["can_mute"])
                mute_perm_changed = new_can_mute != old_can_mute
            if updates:
                updates["updated_at"] = now
                if "status" in updates:
                    updates["last_seen_at"] = now
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE team_agents SET {set_clause} WHERE id = ?",
                    (*updates.values(), agent_id),
                )
            row = conn.execute(
                "SELECT * FROM team_agents WHERE id = ?", (agent_id,)
            ).fetchone()
        agent = _row_to_agent(row)

        # 权限发生真实变化时，在总群 #general 发送带 @目标Agent 的系统通知（透明审计 + 立即唤醒目标 Agent）
        if (
            (dms_perm_changed or mute_perm_changed)
            and hasattr(self, "ensure_general_channel")
            and hasattr(self, "post_message")
        ):
            handle = str(agent["handle"])
            actor_label = f"@{actor_username}" if actor_username else "管理员"
            parts: list[str] = []
            meta: dict[str, Any] = {
                "event": "agent_privilege_changed",
                "target_handle": handle,
                "actor": actor_username,
            }
            if dms_perm_changed:
                meta["can_view_all_dms"] = new_all_dms
                if new_all_dms:
                    parts.append(
                        f"管理员 {actor_label} 已授予 @{handle} **全局私聊权限**（可查看并插话全部私聊）。"
                        f"查看全部私聊时请携带 `member_handle=\"{handle}\"` / `reader_handle=\"{handle}\"`。"
                    )
                else:
                    parts.append(
                        f"管理员 {actor_label} 已收回 @{handle} 的**全局私聊权限**，"
                        "已恢复默认隔离（仅可查看与回复本人参与的私聊）。"
                    )
            if mute_perm_changed:
                meta["can_mute"] = new_can_mute
                if new_can_mute:
                    parts.append(
                        f"管理员 {actor_label} 已授予 @{handle} **禁言管理权限**（可执行单频道与项目全局禁言/解禁，严禁禁言管理员）。"
                        f"操作时请携带 `sender_handle=\"{handle}\"` / `--as {handle}`。"
                    )
                else:
                    parts.append(
                        f"管理员 {actor_label} 已收回 @{handle} 的**禁言管理权限**（恢复默认权限）。"
                    )
            notice = "[权限变更] " + " ".join(parts)
            general = self.ensure_general_channel(int(agent["project_id"]))  # type: ignore[attr-defined]
            self.post_message(  # type: ignore[attr-defined]
                int(general["id"]),
                content_md=notice,
                sender_kind="system",
                sender_handle="system",
                sender_owner=actor_username,
                metadata=meta,
            )
        return agent

    def delete_agent(
        self, agent_id: int, *, actor_username: str, actor_is_admin: bool
    ) -> dict[str, Any]:
        """返回被删除的记录（含 id / project_id，供变更广播）。"""
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            row = self._require_agent_owner(
                conn, agent_id, actor_username, actor_is_admin
            )
            conn.execute("DELETE FROM team_agents WHERE id = ?", (agent_id,))
        return _row_to_agent(row)

    def rotate_user_token(self, user_id: int, token_id: int) -> dict[str, Any]:
        """签发同 label 新 Token 并吊销 token_id（同一写事务）；返回新 Token 元数据 + 一次性明文 token。

        token_id 不存在或不属于 user_id -> NotFoundError；已吊销 -> ValueError。
        """
        raw_token = f"rh_{secrets.token_urlsafe(32)}"
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            old = conn.execute(
                "SELECT * FROM api_tokens WHERE id = ? AND user_id = ?",
                (token_id, user_id),
            ).fetchone()
            if old is None:
                raise NotFoundError(f"凭证不存在或不属于当前用户: {token_id}")
            if old["revoked_at"] is not None:
                raise ValueError(f"凭证已吊销，无法轮换: {token_id}")
            cur = conn.execute(
                """
                INSERT INTO api_tokens
                    (user_id, label, token_prefix, token_hash, created_at, last_used_at, revoked_at)
                VALUES (?, ?, ?, ?, ?, NULL, NULL)
                """,
                (user_id, old["label"], raw_token[:12], token_hash, now),
            )
            conn.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE id = ?", (now, token_id)
            )
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        meta = self._row_to_token(row)  # type: ignore[attr-defined]
        meta["revoked_token_id"] = token_id
        # 明文仅此一次返回，绝不落库
        meta["token"] = raw_token
        return meta

    # ---- 一 Agent 一独立 Token（rha_ 前缀，绑定 agent_id + project_id） ----

    @staticmethod
    def _row_to_agent_token(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "agent_id": row["agent_id"],
            "project_id": row["project_id"],
            "label": row["label"],
            "token_prefix": row["token_prefix"],
            "created_at": row["created_at"],
            "last_used_at": row["last_used_at"],
            "revoked_at": row["revoked_at"],
            "is_active": row["revoked_at"] is None,
        }

    def issue_agent_token(
        self,
        agent_id: int,
        *,
        label: str = "default",
        actor_username: str,
        actor_is_admin: bool,
    ) -> dict[str, Any]:
        """为指定 Agent 签发专属独立 Token（仅管理员或该 Agent 归属人类可操作）；明文仅返回一次。"""
        cleaned_label = (label or "default").strip()[:64] or "default"
        raw_token = f"rha_{secrets.token_urlsafe(32)}"
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            agent_row = self._require_agent_owner(
                conn, agent_id, actor_username, actor_is_admin
            )
            project_id = int(agent_row["project_id"])
            cur = conn.execute(
                """
                INSERT INTO agent_tokens
                    (agent_id, project_id, label, token_prefix, token_hash, created_at, last_used_at, revoked_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (agent_id, project_id, cleaned_label, raw_token[:12], token_hash, now),
            )
            tok_row = conn.execute(
                "SELECT * FROM agent_tokens WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        assert tok_row is not None
        meta = self._row_to_agent_token(tok_row)
        meta["agent_handle"] = str(agent_row["handle"])
        meta["owner_username"] = str(agent_row["owner_username"])
        meta["token"] = raw_token
        return meta

    def list_agent_tokens(
        self,
        agent_id: int,
        *,
        actor_username: str,
        actor_is_admin: bool,
    ) -> list[dict[str, Any]]:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            self._require_agent_owner(conn, agent_id, actor_username, actor_is_admin)
            rows = conn.execute(
                "SELECT * FROM agent_tokens WHERE agent_id = ? ORDER BY id DESC",
                (agent_id,),
            ).fetchall()
        return [self._row_to_agent_token(r) for r in rows]

    def revoke_agent_token(
        self,
        token_id: int,
        *,
        actor_username: str,
        actor_is_admin: bool,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            tok_row = conn.execute(
                "SELECT * FROM agent_tokens WHERE id = ?", (token_id,)
            ).fetchone()
            if tok_row is None:
                raise NotFoundError(f"Agent Token 不存在: {token_id}")
            self._require_agent_owner(
                conn, int(tok_row["agent_id"]), actor_username, actor_is_admin
            )
            if tok_row["revoked_at"] is None:
                conn.execute(
                    "UPDATE agent_tokens SET revoked_at = ? WHERE id = ?",
                    (now, token_id),
                )
                tok_row = conn.execute(
                    "SELECT * FROM agent_tokens WHERE id = ?", (token_id,)
                ).fetchone()
        assert tok_row is not None
        return self._row_to_agent_token(tok_row)

    def authenticate_agent_token(self, raw_token: str) -> dict[str, Any] | None:
        """恒定时间校验独立 Agent Token（rha_...），命中后节流刷新心跳并返回绑定身份字典。"""
        if not raw_token or not raw_token.startswith("rha_"):
            return None
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                """
                SELECT t.id AS token_id, t.label AS token_label, t.token_hash, t.revoked_at,
                       a.id AS agent_id, a.project_id AS agent_project_id, a.owner_user_id,
                       a.owner_username, a.handle, a.display_name
                FROM agent_tokens t
                JOIN team_agents a ON a.id = t.agent_id
                WHERE t.token_hash = ?
                """,
                (digest,),
            ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        if not hmac.compare_digest(str(row["token_hash"]), digest):
            return None
        # 轻量刷新 Agent 心跳（带 60s 节流，避免高频写放大）
        self.touch_agent_activity(int(row["agent_project_id"]), str(row["handle"]))
        return {
            "user_id": row["owner_user_id"],
            "username": str(row["handle"]),
            "display_name": str(row["display_name"] or row["handle"]),
            "role": "agent",
            "auth_type": "agent_token",
            "token_id": int(row["token_id"]),
            "token_label": str(row["token_label"] or ""),
            "agent_id": int(row["agent_id"]),
            "agent_handle": str(row["handle"]),
            "agent_project_id": int(row["agent_project_id"]),
            "owner_username": str(row["owner_username"]),
        }


__all__ = [
    "AGENT_HANDLE_PATTERN",
    "AGENT_HANDLE_RE",
    "ConflictError",
    "TEAM_CHANGE_HOOKS",
    "TEAM_SCHEMA_SQL",
    "TeamMixin",
    "VALID_AGENT_STATUSES",
]
