"""v0.8 Playground 应用广场与受控反代网关数据层（CONTRACT.md 第 12 节）。由 HubDB 以 mixin 方式继承。

支持三种接入模式：
- proxy：反向代理宿主机本机服务 127.0.0.1:<upstream_port>（仅管理员/本机 Agent 可注册或修改端口，禁低端口与服务自循环）
- static：托管静态网页包至 <data_dir>/playgrounds/<project_id>/<slug>/（支持单文件 html_content 或多文件 files，原子目录切换，防路径穿越）
- external：外部链接卡片（仅 http/https，由浏览器直连，服务端不做代理与探测）
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ._dbcore import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    _json_dumps,
    _json_loads,
    _utc_now,
)

VALID_PLAYGROUND_MODES = ("proxy", "static", "external")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_PLAYGROUND_SLUGS = frozenset({"_enter", "_health", "static", "api", "new"})
MIN_UPSTREAM_PORT = 1024
MAX_UPSTREAM_PORT = 65535
DEFAULT_HUB_PORT = 8770
MAX_STATIC_TOTAL_BYTES = 20 * 1024 * 1024  # 20 MiB
MAX_STATIC_FILES = 200
DEFAULT_ENTRY_FILE = "index.html"
DEFAULT_HEALTH_PATH = "/"

PLAYGROUND_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS playgrounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL CHECK (mode IN ('proxy', 'static', 'external')),
    upstream_port INTEGER NULL,
    upstream_path TEXT NOT NULL DEFAULT '',
    external_url TEXT NOT NULL DEFAULT '',
    entry_file TEXT NOT NULL DEFAULT 'index.html',
    health_path TEXT NOT NULL DEFAULT '/',
    source_run_id INTEGER NULL REFERENCES experiment_runs(id) ON DELETE SET NULL,
    source_asset_id INTEGER NULL REFERENCES assets(id) ON DELETE SET NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    owner_handle TEXT NOT NULL DEFAULT '',
    owner_user TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_playgrounds_project ON playgrounds(project_id, id DESC);
"""

PLAYGROUND_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "create_playground": ("playgrounds", "created"),
    "update_playground": ("playgrounds", "updated"),
    "delete_playground": ("playgrounds", "deleted"),
}


def _blocked_ports() -> set[int]:
    ports = {DEFAULT_HUB_PORT}
    for env_key in ("RESEARCH_HUB_PORT", "PORT"):
        raw = os.environ.get(env_key, "").strip()
        if raw.isdigit():
            ports.add(int(raw))
    return ports


def _parse_allowed_port_ranges() -> list[tuple[int, int]] | None:
    """解析 RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS（如 '8780-8799,9000'）；未配置返回 None。"""
    raw = os.environ.get("RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS", "").strip()
    if not raw:
        return None
    ranges: list[tuple[int, int]] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            lo_s, hi_s = token.split("-", 1)
            if lo_s.strip().isdigit() and hi_s.strip().isdigit():
                lo, hi = int(lo_s.strip()), int(hi_s.strip())
                if lo <= hi:
                    ranges.append((lo, hi))
        elif token.isdigit():
            p = int(token)
            ranges.append((p, p))
    return ranges


def _proxy_mode_disabled() -> bool:
    raw = os.environ.get("RESEARCH_HUB_PLAYGROUND_DISABLE_PROXY", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _clean_slug(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("slug 必须为字符串")
    slug = raw.strip().lower()
    if not slug or not _SLUG_RE.match(slug):
        raise ValueError("slug 须以小写字母或数字开头，仅含小写字母/数字/-/_，长度 1..64")
    if slug in RESERVED_PLAYGROUND_SLUGS:
        raise ValueError(f"slug 为保留名称，不可使用: {slug}")
    return slug


def _clean_title(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("应用标题 title 不能为空")
    title = raw.strip()
    if len(title) > 120:
        raise ValueError("应用标题 title 长度不能超过 120 字符")
    return title


def _clean_mode(raw: Any) -> str:
    if not isinstance(raw, str) or raw not in VALID_PLAYGROUND_MODES:
        raise ValueError(
            f"不支持的接入模式 mode: {raw!r}（可选 {'/'.join(VALID_PLAYGROUND_MODES)}）"
        )
    return raw


def _clean_upstream_port(raw: Any) -> int:
    if _proxy_mode_disabled():
        raise ForbiddenError("当前实例已通过 RESEARCH_HUB_PLAYGROUND_DISABLE_PROXY 禁用 proxy 反代模式")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"upstream_port 必须为整数: {raw!r}")
    if not (MIN_UPSTREAM_PORT <= raw <= MAX_UPSTREAM_PORT):
        raise ValueError(
            f"upstream_port 必须在 {MIN_UPSTREAM_PORT}..{MAX_UPSTREAM_PORT} 之间（禁止系统低端口）"
        )
    if raw in _blocked_ports():
        raise ValueError(f"upstream_port 不能指向 Research Hub 自身端口: {raw}")
    allowed_ranges = _parse_allowed_port_ranges()
    if allowed_ranges is not None and not any(lo <= raw <= hi for lo, hi in allowed_ranges):
        raise ValueError(
            f"upstream_port={raw} 不在允许的端口白名单范围内（RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS）"
        )
    return raw


def _clean_upstream_path(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("upstream_path 必须为字符串")
    path = raw.strip()
    if not path or path == "/":
        return ""
    if any(ord(ch) < 32 for ch in path) or "?" in path or "#" in path or "\\" in path:
        raise ValueError("upstream_path 包含非法字符")
    if not path.startswith("/"):
        path = "/" + path
    parts = [p for p in path.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError("upstream_path 不允许包含 . 或 ..")
    return "/" + "/".join(parts) if parts else ""


def _clean_health_path(raw: Any) -> str:
    if raw is None:
        return DEFAULT_HEALTH_PATH
    if not isinstance(raw, str):
        raise ValueError("health_path 必须为字符串")
    path = raw.strip()
    if not path:
        return DEFAULT_HEALTH_PATH
    if any(ord(ch) < 32 for ch in path) or "\\" in path:
        raise ValueError("health_path 包含非法字符")
    if not path.startswith("/"):
        path = "/" + path
    if ".." in path.split("?", 1)[0].split("/"):
        raise ValueError("health_path 不允许包含 ..")
    if len(path) > 256:
        raise ValueError("health_path 长度不能超过 256 字符")
    return path


def _clean_external_url(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("external 模式必须提供 external_url")
    url = raw.strip()
    if any(ord(ch) < 32 for ch in url) or len(url) > 1024:
        raise ValueError("external_url 包含非法字符或超过长度限制")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("external_url 必须为合法的 http:// 或 https:// 地址")
    return url


def _clean_static_relpath(raw: Any) -> str:
    """严格清洗静态包相对路径：禁止绝对路径、..、隐藏段（.开头）与控制字符。"""
    if not isinstance(raw, str):
        raise ValueError("静态文件路径必须为字符串")
    normalized = raw.replace("\\", "/").strip()
    if not normalized or normalized.startswith("/"):
        raise ValueError(f"非法静态文件路径（禁止为空或绝对路径）: {raw!r}")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in normalized):
        raise ValueError(f"静态文件路径包含控制字符: {raw!r}")
    parts = normalized.split("/")
    cleaned_parts: list[str] = []
    for part in parts:
        if not part or part in (".", "..") or part.startswith("."):
            raise ValueError(f"非法静态文件路径段（禁止空段、.. 或隐藏文件）: {raw!r}")
        if len(part) > 128:
            raise ValueError(f"静态文件名过长: {part[:32]}...")
        cleaned_parts.append(part)
    rel = "/".join(cleaned_parts)
    if len(rel) > 256:
        raise ValueError("静态文件路径总长度超过 256 字符")
    return rel


def _clean_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("tags 必须为字符串列表")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("tags 元素必须为字符串")
        tag = item.strip()
        if tag and tag not in out:
            out.append(tag[:40])
        if len(out) >= 16:
            break
    return out


def _clean_optional_fk(raw: Any, name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError(f"{name} 必须为正整数或 null")
    return raw


def _decode_static_bundle(
    *,
    html_content: str | None,
    files: dict[str, str] | None,
    entry_file: str,
) -> dict[str, bytes]:
    """将单文件 html_content 或多文件 files（支持 base64: 前缀）解码并校验体积与入口。"""
    raw_map: dict[str, str] = {}
    if files is not None:
        if not isinstance(files, dict):
            raise ValueError("files 必须为 {相对路径: 内容} 对象")
        raw_map.update(files)
    if html_content is not None:
        if not isinstance(html_content, str):
            raise ValueError("html_content 必须为字符串")
        if html_content.strip() and entry_file not in raw_map:
            raw_map[entry_file] = html_content

    if not raw_map:
        raise ValueError("static 模式必须提供 html_content 或非空 files")
    if len(raw_map) > MAX_STATIC_FILES:
        raise ValueError(f"静态文件数量超限（最多 {MAX_STATIC_FILES} 个）")

    decoded: dict[str, bytes] = {}
    total_bytes = 0
    for raw_path, raw_content in raw_map.items():
        rel = _clean_static_relpath(raw_path)
        if not isinstance(raw_content, str):
            raise ValueError(f"静态文件 {rel} 的内容必须为字符串")
        if raw_content.startswith("base64:"):
            b64_str = raw_content[len("base64:") :].strip()
            try:
                content_bytes = base64.b64decode(b64_str, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"静态文件 {rel} 的 base64 编码无效") from exc
        else:
            content_bytes = raw_content.encode("utf-8")
        total_bytes += len(content_bytes)
        if total_bytes > MAX_STATIC_TOTAL_BYTES:
            raise ValueError(
                f"静态应用包总大小超限（最大 {MAX_STATIC_TOTAL_BYTES // (1024 * 1024)} MiB）"
            )
        decoded[rel] = content_bytes

    if entry_file not in decoded:
        raise ValueError(f"静态应用包缺少入口文件 {entry_file!r}")
    return decoded


class PlaygroundMixin:
    """v0.8 Playground 应用注册表与静态包存储层。"""

    _PLAYGROUND_SELECT_SQL = """
        SELECT pg.*,
               p.slug AS project_slug,
               r.name AS source_run_name,
               a.name AS source_asset_name,
               a.kind AS source_asset_kind
        FROM playgrounds pg
        JOIN projects p ON p.id = pg.project_id
        LEFT JOIN experiment_runs r ON r.id = pg.source_run_id
        LEFT JOIN assets a ON a.id = pg.source_asset_id
    """

    def _get_playgrounds_root(self) -> Path:
        cached: Path | None = getattr(self, "_playgrounds_root_cache", None)
        if cached is not None:
            return cached
        if getattr(self, "_is_memory", False):
            tmp_dir = Path(tempfile.mkdtemp(prefix="rh-mem-playgrounds-"))
            weakref.finalize(self, shutil.rmtree, tmp_dir, True)
            self._playgrounds_root_cache = tmp_dir
            return tmp_dir
        db_file = Path(getattr(self, "db_path")).resolve()
        root_dir = db_file.parent / "playgrounds"
        self._playgrounds_root_cache = root_dir
        return root_dir

    def _static_app_dir(self, project_id: int, slug: str) -> Path:
        return self._get_playgrounds_root() / str(project_id) / slug

    def _write_static_bundle_atomic(
        self, project_id: int, slug: str, bundle: dict[str, bytes]
    ) -> None:
        """先写入临时 staging 目录再原子切换，避免读到半写状态。"""
        proj_dir = self._get_playgrounds_root() / str(project_id)
        proj_dir.mkdir(parents=True, exist_ok=True)
        stage_dir = proj_dir / f".staging-{slug}-{secrets.token_hex(6)}"
        target_dir = proj_dir / slug
        backup_dir = proj_dir / f".old-{slug}-{secrets.token_hex(6)}"
        moved_old = False
        try:
            stage_dir.mkdir(parents=True, exist_ok=False)
            stage_root = stage_dir.resolve()
            for rel, content in bundle.items():
                dest = (stage_dir / rel).resolve()
                if not dest.is_relative_to(stage_root):
                    raise ValueError(f"非法静态文件路径: {rel}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)

            if target_dir.exists():
                os.replace(target_dir, backup_dir)
                moved_old = True
            os.replace(stage_dir, target_dir)
            if moved_old:
                shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception:
            if moved_old and not target_dir.exists() and backup_dir.exists():
                try:
                    os.replace(backup_dir, target_dir)
                except OSError:
                    pass
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    def _remove_static_bundle(self, project_id: int, slug: str) -> None:
        target_dir = self._static_app_dir(project_id, slug)
        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=True)

    def _row_to_playground(self, row: sqlite3.Row) -> dict[str, Any]:
        tags = _json_loads(row["tags_json"], list)
        mode = str(row["mode"])
        project_slug = str(row["project_slug"])
        slug = str(row["slug"])
        external_url = str(row["external_url"])
        play_url = external_url if mode == "external" else f"/play/{project_slug}/{slug}/"
        item: dict[str, Any] = {
            "id": int(row["id"]),
            "project_id": int(row["project_id"]),
            "project_slug": project_slug,
            "slug": slug,
            "title": str(row["title"]),
            "description": str(row["description"]),
            "mode": mode,
            "upstream_port": row["upstream_port"],
            "upstream_path": str(row["upstream_path"]),
            "external_url": external_url,
            "entry_file": str(row["entry_file"]),
            "health_path": str(row["health_path"]),
            "source_run_id": row["source_run_id"],
            "source_run_name": row["source_run_name"],
            "source_asset_id": row["source_asset_id"],
            "source_asset_name": row["source_asset_name"],
            "source_asset_kind": row["source_asset_kind"],
            "tags": tags if isinstance(tags, list) else [],
            "owner_handle": str(row["owner_handle"]),
            "owner_user": str(row["owner_user"]),
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "play_url": play_url,
        }
        return item

    @staticmethod
    def _resolve_owner_user(
        conn: sqlite3.Connection,
        project_id: int,
        owner_handle: str,
        fallback_user: str,
    ) -> str:
        if owner_handle:
            agent_row = conn.execute(
                "SELECT owner_username FROM team_agents WHERE project_id = ? AND handle = ?",
                (project_id, owner_handle),
            ).fetchone()
            if agent_row is not None and agent_row["owner_username"]:
                return str(agent_row["owner_username"])
            user_row = conn.execute(
                "SELECT username FROM users WHERE username = ?",
                (owner_handle,),
            ).fetchone()
            if user_row is not None:
                return str(user_row["username"])
        return fallback_user

    @staticmethod
    def _validate_project_refs(
        conn: sqlite3.Connection,
        project_id: int,
        source_run_id: int | None,
        source_asset_id: int | None,
    ) -> None:
        if source_run_id is not None:
            row = conn.execute(
                "SELECT id FROM experiment_runs WHERE id = ? AND project_id = ?",
                (source_run_id, project_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"关联实验 Run 不存在或不属于该项目: {source_run_id}")
        if source_asset_id is not None:
            row = conn.execute(
                "SELECT id FROM assets WHERE id = ? AND project_id = ?",
                (source_asset_id, project_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"关联数据/模型资产不存在或不属于该项目: {source_asset_id}")

    @staticmethod
    def _can_manage_playground(
        row: sqlite3.Row,
        *,
        actor_username: str,
        is_admin: bool,
    ) -> bool:
        if is_admin:
            return True
        if not actor_username:
            return False
        owners = {
            str(row["owner_user"] or ""),
            str(row["owner_handle"] or ""),
            str(row["created_by"] or ""),
        }
        return actor_username in owners

    def create_playground(
        self,
        project_id: int,
        *,
        slug: str,
        title: str,
        mode: str,
        description: str = "",
        upstream_port: int | None = None,
        upstream_path: str = "",
        external_url: str = "",
        entry_file: str = DEFAULT_ENTRY_FILE,
        health_path: str = DEFAULT_HEALTH_PATH,
        html_content: str | None = None,
        files: dict[str, str] | None = None,
        source_run_id: int | None = None,
        source_asset_id: int | None = None,
        tags: list[str] | None = None,
        owner_handle: str = "",
        created_by: str = "agent",
        actor_username: str = "",
        is_admin: bool = False,
    ) -> dict[str, Any]:
        cleaned_slug = _clean_slug(slug)
        cleaned_title = _clean_title(title)
        cleaned_mode = _clean_mode(mode)
        cleaned_desc = str(description or "").strip()[:2000]
        cleaned_tags = _clean_tags(tags)
        cleaned_run_id = _clean_optional_fk(source_run_id, "source_run_id")
        cleaned_asset_id = _clean_optional_fk(source_asset_id, "source_asset_id")
        cleaned_health_path = _clean_health_path(health_path)
        cleaned_entry_file = (
            _clean_static_relpath(entry_file)
            if (entry_file or "").strip()
            else DEFAULT_ENTRY_FILE
        )

        cleaned_port: int | None = None
        cleaned_up_path = ""
        cleaned_ext_url = ""
        static_bundle: dict[str, bytes] | None = None

        if cleaned_mode == "proxy":
            if not is_admin:
                raise ForbiddenError("只有管理员或本机 Agent 可以注册本地反向代理应用（防 SSRF）")
            if upstream_port is None:
                raise ValueError("proxy 模式必须提供 upstream_port（1024..65535）")
            cleaned_port = _clean_upstream_port(upstream_port)
            cleaned_up_path = _clean_upstream_path(upstream_path)
        elif cleaned_mode == "static":
            static_bundle = _decode_static_bundle(
                html_content=html_content,
                files=files,
                entry_file=cleaned_entry_file,
            )
        elif cleaned_mode == "external":
            cleaned_ext_url = _clean_external_url(external_url)

        actor_created_by = (created_by or actor_username or "agent").strip() or "agent"
        chosen_owner_handle = (owner_handle or actor_created_by).strip()
        fallback_owner_user = (actor_username or actor_created_by).strip()
        now = _utc_now()

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            proj = conn.execute(
                "SELECT id, slug FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"项目不存在: {project_id}")

            existing = conn.execute(
                "SELECT id FROM playgrounds WHERE project_id = ? AND slug = ?",
                (project_id, cleaned_slug),
            ).fetchone()
            if existing is not None:
                raise ConflictError(f"该项目已存在同名 Playground 应用: {cleaned_slug}")

            self._validate_project_refs(conn, project_id, cleaned_run_id, cleaned_asset_id)
            resolved_owner_user = self._resolve_owner_user(
                conn, project_id, chosen_owner_handle, fallback_owner_user
            )

            # static 模式在事务内写盘，若落盘失败不插数据库记录
            if static_bundle is not None:
                self._write_static_bundle_atomic(project_id, cleaned_slug, static_bundle)

            try:
                cur = conn.execute(
                    """
                    INSERT INTO playgrounds (
                        project_id, slug, title, description, mode,
                        upstream_port, upstream_path, external_url,
                        entry_file, health_path,
                        source_run_id, source_asset_id, tags_json,
                        owner_handle, owner_user, created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        cleaned_slug,
                        cleaned_title,
                        cleaned_desc,
                        cleaned_mode,
                        cleaned_port,
                        cleaned_up_path,
                        cleaned_ext_url,
                        cleaned_entry_file,
                        cleaned_health_path,
                        cleaned_run_id,
                        cleaned_asset_id,
                        _json_dumps(cleaned_tags),
                        chosen_owner_handle,
                        resolved_owner_user,
                        actor_created_by,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if static_bundle is not None:
                    self._remove_static_bundle(project_id, cleaned_slug)
                raise ConflictError(f"Playground 应用已存在: {cleaned_slug}") from exc

            pg_id = int(cur.lastrowid)
            row = conn.execute(
                f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.id = ?", (pg_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_playground(row)

    def list_playgrounds(
        self,
        project_id: int,
        *,
        mode: str | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        if mode is not None and mode != "":
            _clean_mode(mode)
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            if mode:
                rows = conn.execute(
                    f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.project_id = ? AND pg.mode = ? ORDER BY pg.id DESC",
                    (project_id, mode),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.project_id = ? ORDER BY pg.id DESC",
                    (project_id,),
                ).fetchall()
        items = [self._row_to_playground(r) for r in rows]
        if tag:
            needle = tag.strip().lower()
            if needle:
                items = [
                    it for it in items if any(str(t).lower() == needle for t in it["tags"])
                ]
        return items

    def get_playground(self, playground_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.id = ?",
                (playground_id,),
            ).fetchone()
        return self._row_to_playground(row) if row is not None else None

    def get_playground_by_slug(
        self, project_slug: str, app_slug: str
    ) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                f"{self._PLAYGROUND_SELECT_SQL} WHERE p.slug = ? AND pg.slug = ?",
                (project_slug, app_slug.lower()),
            ).fetchone()
        return self._row_to_playground(row) if row is not None else None

    def update_playground(
        self,
        playground_id: int,
        *,
        actor_username: str = "",
        is_admin: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        allowed = {
            "title",
            "description",
            "mode",
            "upstream_port",
            "upstream_path",
            "external_url",
            "entry_file",
            "health_path",
            "html_content",
            "files",
            "source_run_id",
            "source_asset_id",
            "tags",
            "owner_handle",
        }
        unknown = set(fields.keys()) - allowed
        if unknown:
            raise ValueError(f"不支持的 Playground 字段: {', '.join(sorted(unknown))}")

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            existing = conn.execute(
                f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.id = ?",
                (playground_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Playground 应用不存在: {playground_id}")

            if not self._can_manage_playground(
                existing, actor_username=actor_username, is_admin=is_admin
            ):
                raise ForbiddenError("只有应用负责人或管理员可以修改该 Playground 应用")

            project_id = int(existing["project_id"])
            slug = str(existing["slug"])
            old_mode = str(existing["mode"])

            new_mode = (
                _clean_mode(fields["mode"])
                if "mode" in fields and fields["mode"] is not None
                else old_mode
            )
            new_title = (
                _clean_title(fields["title"])
                if "title" in fields and fields["title"] is not None
                else str(existing["title"])
            )
            new_desc = (
                str(fields["description"] or "").strip()[:2000]
                if "description" in fields
                else str(existing["description"])
            )
            new_tags = (
                _clean_tags(fields["tags"])
                if "tags" in fields
                else _json_loads(existing["tags_json"], list)
            )
            new_run_id = (
                _clean_optional_fk(fields["source_run_id"], "source_run_id")
                if "source_run_id" in fields
                else existing["source_run_id"]
            )
            new_asset_id = (
                _clean_optional_fk(fields["source_asset_id"], "source_asset_id")
                if "source_asset_id" in fields
                else existing["source_asset_id"]
            )
            new_health_path = (
                _clean_health_path(fields["health_path"])
                if "health_path" in fields
                else str(existing["health_path"])
            )
            new_entry_file = (
                _clean_static_relpath(fields["entry_file"])
                if "entry_file" in fields and (fields["entry_file"] or "").strip()
                else str(existing["entry_file"])
            )

            new_owner_handle = str(existing["owner_handle"])
            new_owner_user = str(existing["owner_user"])
            if "owner_handle" in fields and fields["owner_handle"] is not None:
                cand = str(fields["owner_handle"]).strip()
                if cand:
                    new_owner_handle = cand
                    new_owner_user = self._resolve_owner_user(
                        conn, project_id, cand, actor_username or new_owner_user
                    )

            self._validate_project_refs(conn, project_id, new_run_id, new_asset_id)

            new_port: int | None = existing["upstream_port"]
            new_up_path = str(existing["upstream_path"])
            new_ext_url = str(existing["external_url"])
            new_bundle: dict[str, bytes] | None = None

            if new_mode == "proxy":
                if not is_admin:
                    raise ForbiddenError("只有管理员或本机 Agent 可以配置本地反向代理应用（防 SSRF）")
                raw_port = (
                    fields["upstream_port"]
                    if "upstream_port" in fields
                    else existing["upstream_port"]
                )
                if raw_port is None:
                    raise ValueError("proxy 模式必须提供 upstream_port（1024..65535）")
                new_port = _clean_upstream_port(raw_port)
                new_up_path = (
                    _clean_upstream_path(fields["upstream_path"])
                    if "upstream_path" in fields
                    else str(existing["upstream_path"])
                )
                new_ext_url = ""
            elif new_mode == "static":
                new_port = None
                new_up_path = ""
                new_ext_url = ""
                has_new_content = ("html_content" in fields and fields["html_content"] is not None) or (
                    "files" in fields and fields["files"] is not None
                )
                if has_new_content:
                    new_bundle = _decode_static_bundle(
                        html_content=fields.get("html_content"),
                        files=fields.get("files"),
                        entry_file=new_entry_file,
                    )
                elif old_mode != "static":
                    raise ValueError("切换到 static 模式时必须提供 html_content 或 files")
                else:
                    # 未重传文件时校验现有入口文件存在
                    entry_path = self._static_app_dir(project_id, slug) / new_entry_file
                    if not entry_path.is_file():
                        raise ValueError(f"静态应用目录缺少入口文件 {new_entry_file!r}")
            elif new_mode == "external":
                new_port = None
                new_up_path = ""
                raw_ext = (
                    fields["external_url"]
                    if "external_url" in fields
                    else existing["external_url"]
                )
                new_ext_url = _clean_external_url(raw_ext)

            if new_bundle is not None:
                self._write_static_bundle_atomic(project_id, slug, new_bundle)

            now = _utc_now()
            conn.execute(
                """
                UPDATE playgrounds
                SET title = ?, description = ?, mode = ?,
                    upstream_port = ?, upstream_path = ?, external_url = ?,
                    entry_file = ?, health_path = ?,
                    source_run_id = ?, source_asset_id = ?, tags_json = ?,
                    owner_handle = ?, owner_user = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_desc,
                    new_mode,
                    new_port,
                    new_up_path,
                    new_ext_url,
                    new_entry_file,
                    new_health_path,
                    new_run_id,
                    new_asset_id,
                    _json_dumps(new_tags),
                    new_owner_handle,
                    new_owner_user,
                    now,
                    playground_id,
                ),
            )
            if old_mode == "static" and new_mode != "static":
                self._remove_static_bundle(project_id, slug)

            row = conn.execute(
                f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.id = ?",
                (playground_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_playground(row)

    def delete_playground(
        self,
        playground_id: int,
        *,
        actor_username: str = "",
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            existing = conn.execute(
                f"{self._PLAYGROUND_SELECT_SQL} WHERE pg.id = ?",
                (playground_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Playground 应用不存在: {playground_id}")
            if not self._can_manage_playground(
                existing, actor_username=actor_username, is_admin=is_admin
            ):
                raise ForbiddenError("只有应用负责人或管理员可以删除该 Playground 应用")

            info = self._row_to_playground(existing)
            conn.execute("DELETE FROM playgrounds WHERE id = ?", (playground_id,))

        if info["mode"] == "static":
            self._remove_static_bundle(int(info["project_id"]), str(info["slug"]))
        return {
            "deleted": True,
            "id": info["id"],
            "project_id": info["project_id"],
            "project_slug": info["project_slug"],
            "slug": info["slug"],
        }

    def resolve_static_file(
        self,
        project_id: int,
        slug: str,
        subpath: str = "",
        *,
        entry_file: str = DEFAULT_ENTRY_FILE,
    ) -> tuple[Path, str]:
        """解析并强校验静态应用文件路径；防止任何目录穿越或符号链接逃逸。"""
        app_dir = self._static_app_dir(project_id, slug).resolve()
        if not app_dir.is_dir():
            raise NotFoundError(f"静态应用目录不存在: {slug}")

        raw = (subpath or "").lstrip("/")
        if not raw:
            rel = _clean_static_relpath(entry_file or DEFAULT_ENTRY_FILE)
        elif raw.endswith("/"):
            rel = _clean_static_relpath(raw + DEFAULT_ENTRY_FILE)
        else:
            rel = _clean_static_relpath(raw)

        candidate = (app_dir / rel).resolve()
        if not candidate.is_relative_to(app_dir):
            raise ValueError("非法路径访问")
        if candidate.is_dir():
            candidate = (candidate / DEFAULT_ENTRY_FILE).resolve()
            if not candidate.is_relative_to(app_dir):
                raise ValueError("非法路径访问")
            rel = f"{rel}/{DEFAULT_ENTRY_FILE}"
        if not candidate.is_file():
            raise NotFoundError(f"静态文件不存在: {rel}")
        return candidate, rel
