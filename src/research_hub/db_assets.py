"""v0.6 科研资产库数据层（CONTRACT.md 10.3）。由 HubDB 以 mixin 方式继承。"""

from __future__ import annotations

import sqlite3
from typing import Any

from ._dbcore import NotFoundError, _json_dumps, _json_loads, _utc_now

VALID_ASSET_KINDS = ("dataset", "weight", "repo")
VALID_ASSET_STATUSES = (
    "planned", "downloading", "staged", "ready", "candidate", "best", "released", "archived",
)

ASSETS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('dataset', 'weight', 'repo')),
    name TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ready'
        CHECK (status IN ('planned', 'downloading', 'staged', 'ready', 'candidate', 'best', 'released', 'archived')),
    storage_uri TEXT NOT NULL DEFAULT '',
    size_human TEXT NOT NULL DEFAULT '',
    sha256_or_commit TEXT NOT NULL DEFAULT '',
    source_run_id INTEGER NULL REFERENCES experiment_runs(id) ON DELETE SET NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_project_kind ON assets(project_id, kind);
"""

_ASSET_TEXT_FIELDS = (
    "kind", "name", "version", "status", "storage_uri", "size_human",
    "sha256_or_commit", "description", "created_by",
)

ASSET_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "create_asset": ("assets", "created"),
    "update_asset": ("assets", "updated"),
    "delete_asset": ("assets", "deleted"),
}


class AssetMixin:
    """assets 增删改查（由 assets 模块实现）。序列化时 metadata_json -> metadata(dict)。"""

    # 读取时附带来源 Run 名称（便于前端/CLI 直接展示与跳转）
    _ASSET_SELECT_SQL = """
        SELECT a.*, r.name AS source_run_name
        FROM assets a
        LEFT JOIN experiment_runs r ON r.id = a.source_run_id
    """

    @staticmethod
    def _row_to_asset(row: sqlite3.Row) -> dict[str, Any]:
        metadata = _json_loads(row["metadata_json"], dict)
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "kind": row["kind"],
            "name": row["name"],
            "version": row["version"],
            "status": row["status"],
            "storage_uri": row["storage_uri"],
            "size_human": row["size_human"],
            "sha256_or_commit": row["sha256_or_commit"],
            "source_run_id": row["source_run_id"],
            "source_run_name": row["source_run_name"],
            "metadata": metadata if isinstance(metadata, dict) else {},
            "description": row["description"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _clean_asset_fields(fields: dict[str, Any], *, for_update: bool) -> dict[str, Any]:
        """校验并转换为列值；未知字段、非法 kind/status、类型错误一律 ValueError。"""
        allowed = set(_ASSET_TEXT_FIELDS) | {"source_run_id", "metadata"}
        if for_update:
            allowed.discard("created_by")
        cols: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"不支持的资产字段: {key}")
            if key == "source_run_id":
                if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                    raise ValueError("source_run_id 必须为正整数或 null")
                cols["source_run_id"] = value
                continue
            if value is None:
                if for_update:
                    continue  # 更新时 null 表示不修改（仅 source_run_id 可显式清空）
                raise ValueError(f"字段 {key} 不能为 null")
            if key == "metadata":
                if not isinstance(value, dict):
                    raise ValueError("metadata 必须为 JSON 对象")
                try:
                    cols["metadata_json"] = _json_dumps(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError("metadata 含非法值（不允许 NaN/Inf 或不可序列化对象）") from exc
                continue
            if not isinstance(value, str):
                raise ValueError(f"字段 {key} 必须为字符串")
            if key == "kind" and value not in VALID_ASSET_KINDS:
                raise ValueError(f"非法资产类型 kind: {value}（可选 {'/'.join(VALID_ASSET_KINDS)}）")
            if key == "status" and value not in VALID_ASSET_STATUSES:
                raise ValueError(f"非法资产状态 status: {value}（可选 {'/'.join(VALID_ASSET_STATUSES)}）")
            if key == "name" and not value.strip():
                raise ValueError("资产名称 name 不能为空")
            cols[key] = value.strip() if key == "name" else value
        return cols

    @staticmethod
    def _require_run_of_project(conn: sqlite3.Connection, project_id: int, run_id: int) -> None:
        row = conn.execute(
            "SELECT project_id FROM experiment_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None or int(row["project_id"]) != int(project_id):
            raise ValueError(f"source_run_id={run_id} 不是本项目的实验 Run")

    def _fetch_asset(self, conn: sqlite3.Connection, asset_id: int) -> dict[str, Any] | None:
        row = conn.execute(
            f"{self._ASSET_SELECT_SQL} WHERE a.id = ?", (asset_id,)
        ).fetchone()
        return None if row is None else self._row_to_asset(row)

    def create_asset(self, project_id: int, *, kind: str, name: str, **fields: Any) -> dict[str, Any]:
        """可选字段：version/status/storage_uri/size_human/sha256_or_commit/source_run_id/metadata/description/created_by。
        source_run_id 须属于同项目，否则 ValueError；kind/status 非法 ValueError。"""
        cols = self._clean_asset_fields({"kind": kind, "name": name, **fields}, for_update=False)
        cols.setdefault("status", "ready")
        cols.setdefault("created_by", "agent")
        cols["created_by"] = cols["created_by"].strip() or "agent"
        now = _utc_now()
        cols["created_at"] = now
        cols["updated_at"] = now
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            if conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise NotFoundError(f"项目不存在: {project_id}")
            if cols.get("source_run_id") is not None:
                self._require_run_of_project(conn, project_id, cols["source_run_id"])
            names = ["project_id", *cols]
            cur = conn.execute(
                f"INSERT INTO assets ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})",
                (project_id, *cols.values()),
            )
            asset = self._fetch_asset(conn, int(cur.lastrowid))
        assert asset is not None
        return asset

    def list_assets(
        self, project_id: int, *, kind: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        clauses = ["a.project_id = ?"]
        params: list[Any] = [project_id]
        if kind is not None:
            if kind not in VALID_ASSET_KINDS:
                raise ValueError(f"非法资产类型 kind: {kind}（可选 {'/'.join(VALID_ASSET_KINDS)}）")
            clauses.append("a.kind = ?")
            params.append(kind)
        if status is not None:
            if status not in VALID_ASSET_STATUSES:
                raise ValueError(f"非法资产状态 status: {status}（可选 {'/'.join(VALID_ASSET_STATUSES)}）")
            clauses.append("a.status = ?")
            params.append(status)
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            if conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise NotFoundError(f"项目不存在: {project_id}")
            rows = conn.execute(
                f"{self._ASSET_SELECT_SQL} WHERE {' AND '.join(clauses)} ORDER BY a.id ASC",
                params,
            ).fetchall()
        return [self._row_to_asset(r) for r in rows]

    def get_asset(self, asset_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            return self._fetch_asset(conn, asset_id)

    def update_asset(self, asset_id: int, **fields: Any) -> dict[str, Any]:
        """部分更新；source_run_id 显式传 None 即清空，其余字段传 None 视为不修改。metadata 整体替换。"""
        cols = self._clean_asset_fields(fields, for_update=True)
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            existing = conn.execute(
                "SELECT project_id FROM assets WHERE id = ?", (asset_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"资产不存在: {asset_id}")
            if cols.get("source_run_id") is not None:
                self._require_run_of_project(conn, int(existing["project_id"]), cols["source_run_id"])
            if cols:
                cols["updated_at"] = _utc_now()
                conn.execute(
                    f"UPDATE assets SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                    (*cols.values(), asset_id),
                )
            asset = self._fetch_asset(conn, asset_id)
        assert asset is not None
        return asset

    def delete_asset(self, asset_id: int) -> dict[str, Any]:
        """返回被删除的记录（含 id / project_id，供变更广播）。"""
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            asset = self._fetch_asset(conn, asset_id)
            if asset is None:
                raise NotFoundError(f"资产不存在: {asset_id}")
            conn.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
        return asset


__all__ = ["ASSET_CHANGE_HOOKS", "ASSETS_SCHEMA_SQL", "AssetMixin", "NotFoundError", "_utc_now"]
