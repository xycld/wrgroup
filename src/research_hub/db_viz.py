"""v0.7 科研可视化与训练监控数据层（CONTRACT.md 第 11 节）。由 HubDB 以 mixin 方式继承。

包含：
- run_metric_points：Step 级训练时序指标（幂等覆盖、保极值降采样、同步最新值到 experiment_runs.metrics_json）
- media_artifacts：科研图表/媒体制品（内容寻址原子落盘、Magic Bytes 强校验、SVG 安全消毒、引用计数清理）
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
import weakref
from pathlib import Path
from typing import Any

from ._dbcore import ForbiddenError, NotFoundError, _json_dumps, _json_loads, _utc_now

MAX_METRICS_PER_BATCH = 10_000
MAX_MEDIA_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_SERIES_POINTS = 600
MAX_SERIES_POINTS_LIMIT = 5000

VALID_MEDIA_KINDS = ("plot", "confusion", "attention", "architecture", "replay", "other")
_DANGEROUS_SVG_RE = re.compile(
    r"<\s*script\b|<\s*foreignobject\b|javascript\s*:|vbscript\s*:|\son[a-z]+\s*=|(?:xlink:)?href\s*=\s*[\"']\s*https?://",
    re.IGNORECASE,
)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")

VIZ_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS run_metric_points (
    run_id INTEGER NOT NULL REFERENCES experiment_runs(id) ON DELETE CASCADE,
    step INTEGER NOT NULL,
    metric_key TEXT NOT NULL,
    value REAL NOT NULL,
    wall_time REAL NOT NULL,
    epoch REAL NULL,
    PRIMARY KEY (run_id, metric_key, step)
);
CREATE INDEX IF NOT EXISTS idx_run_metric_points_run_key_step
    ON run_metric_points(run_id, metric_key, step);

CREATE TABLE IF NOT EXISTS media_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id INTEGER NULL REFERENCES experiment_runs(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'plot'
        CHECK (kind IN ('plot', 'confusion', 'attention', 'architecture', 'replay', 'other')),
    step INTEGER NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    storage_relpath TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_project_run
    ON media_artifacts(project_id, run_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_media_storage_relpath
    ON media_artifacts(storage_relpath);
"""

VIZ_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "log_run_metrics": ("run_metrics", "logged", "run_id"),
    "create_media": ("media", "created"),
    "delete_media": ("media", "deleted"),
}


def _is_finite_real(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _clean_metric_key(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"metric_key 必须为字符串: {raw!r}")
    key = raw.strip()
    if not key or len(key) > 128 or any(ord(ch) < 32 for ch in key):
        raise ValueError(f"非法 metric_key（长度 1..128 且不含控制字符）: {raw!r}")
    return key


def _clean_step(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"step 必须为非负整数: {raw!r}")
    return raw


def _downsample_min_max(
    points: list[tuple[int, float, float]], max_points: int
) -> tuple[list[list[float | int]], bool]:
    """保极值桶降采样：始终保留首尾点，中间每个桶保留 min/max 并保持 step 递增，不抹平 loss spike。"""
    n = len(points)
    if max_points <= 0 or n <= max_points:
        return [[s, v, t] for s, v, t in points], False
    if max_points <= 2:
        picked = [points[0], points[-1]] if n >= 2 else list(points)
        return [[s, v, t] for s, v, t in picked], True

    interior = points[1:-1]
    bucket_count = max(1, (max_points - 2) // 2)
    m = len(interior)
    out: list[list[float | int]] = [[points[0][0], points[0][1], points[0][2]]]

    for b in range(bucket_count):
        lo = (b * m) // bucket_count
        hi = ((b + 1) * m) // bucket_count
        if lo >= hi:
            continue
        min_idx = lo
        max_idx = lo
        min_val = interior[lo][1]
        max_val = interior[lo][1]
        for idx in range(lo + 1, hi):
            val = interior[idx][1]
            if val < min_val:
                min_val = val
                min_idx = idx
            if val > max_val:
                max_val = val
                max_idx = idx
        if min_idx == max_idx:
            p = interior[min_idx]
            out.append([p[0], p[1], p[2]])
        else:
            first_idx, second_idx = (min_idx, max_idx) if min_idx < max_idx else (max_idx, min_idx)
            p1 = interior[first_idx]
            p2 = interior[second_idx]
            out.append([p1[0], p1[1], p1[2]])
            out.append([p2[0], p2[1], p2[2]])

    out.append([points[-1][0], points[-1][1], points[-1][2]])
    return out, True


def _sniff_and_validate_image(raw_bytes: bytes, declared_mime: str = "") -> tuple[str, str]:
    """根据 Magic Bytes 嗅探并校验安全图片格式；仅允许 PNG / JPEG / WebP / GIF / 安全 SVG。"""
    if not raw_bytes:
        raise ValueError("图片内容不能为空")
    if len(raw_bytes) > MAX_MEDIA_BYTES:
        raise ValueError(f"图片体积超限（最大 {MAX_MEDIA_BYTES // (1024 * 1024)} MiB）")

    detected: tuple[str, str] | None = None
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = ("image/png", ".png")
    elif raw_bytes.startswith(b"\xff\xd8\xff"):
        detected = ("image/jpeg", ".jpg")
    elif len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        detected = ("image/webp", ".webp")
    elif raw_bytes[:6] in (b"GIF87a", b"GIF89a"):
        detected = ("image/gif", ".gif")
    else:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        stripped = text.lstrip("\ufeff \t\r\n")
        if "<svg" in stripped[:2048].lower() and (
            stripped.startswith("<") and ("<svg" in stripped.lower())
        ):
            if _DANGEROUS_SVG_RE.search(text):
                raise ValueError("SVG 包含不允许的脚本、事件处理器或外链引用，已拒绝上传")
            detected = ("image/svg+xml", ".svg")

    if detected is None:
        raise ValueError("不支持或损坏的图片格式，仅允许 PNG / JPEG / WebP / GIF / 安全 SVG")

    decl = (declared_mime or "").strip().lower().split(";", 1)[0]
    if decl == "image/jpg":
        decl = "image/jpeg"
    if decl and decl != detected[0]:
        raise ValueError(f"声明的 MIME 类型 {decl!r} 与实际图片内容 {detected[0]!r} 不符")

    return detected


def _sanitize_display_filename(filename: str, fallback_ext: str) -> str:
    base = Path(filename or "").name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = f"plot{fallback_ext}"
    elif "." not in cleaned:
        cleaned = f"{cleaned}{fallback_ext}"
    return cleaned[:160]


class VizMixin:
    """v0.7 时序训练指标与科研图表制品存储层。"""

    def _get_media_root(self) -> Path:
        cached: Path | None = getattr(self, "_media_root_cache", None)
        if cached is not None:
            return cached
        if getattr(self, "_is_memory", False):
            tmp_dir = Path(tempfile.mkdtemp(prefix="rh-mem-media-"))
            weakref.finalize(self, shutil.rmtree, tmp_dir, True)
            self._media_root_cache = tmp_dir
            return tmp_dir
        db_file = Path(getattr(self, "db_path")).resolve()
        media_dir = db_file.parent / "media"
        self._media_root_cache = media_dir
        return media_dir

    # ---------- Step 级训练时序指标 ----------

    def log_run_metrics(
        self,
        run_id: int,
        points: list[dict[str, Any]],
        *,
        sync_latest_summary: bool = True,
    ) -> dict[str, Any]:
        """批量写入 Step 级指标点；幂等覆盖同 (run_id, metric_key, step)，可选同步最新值至 experiment_runs.metrics_json。"""
        if not isinstance(points, list) or not points:
            raise ValueError("points 不能为空列表")

        now_wall = time.time()
        rows_to_write: list[tuple[int, int, str, float, float, float | None]] = []
        touched_keys: set[str] = set()
        max_step = -1

        for entry in points:
            if not isinstance(entry, dict):
                raise ValueError("points 元素必须为 JSON 对象")
            step = _clean_step(entry.get("step"))
            wall_raw = entry.get("wall_time")
            if wall_raw is None:
                wall_time = now_wall
            elif _is_finite_real(wall_raw) and float(wall_raw) >= 0:
                wall_time = float(wall_raw)
            else:
                raise ValueError(f"wall_time 必须为非负有限时间戳: {wall_raw!r}")

            epoch_raw = entry.get("epoch")
            epoch: float | None
            if epoch_raw is None:
                epoch = None
            elif _is_finite_real(epoch_raw):
                epoch = float(epoch_raw)
            else:
                raise ValueError(f"epoch 必须为有限数值或 null: {epoch_raw!r}")

            # 兼容两种结构：{step, metrics: {k: v}} 或扁平 {step, key, value}
            if "metrics" in entry and entry["metrics"] is not None:
                metrics_obj = entry["metrics"]
                if not isinstance(metrics_obj, dict) or not metrics_obj:
                    raise ValueError("entry.metrics 必须为非空对象")
                for raw_k, raw_v in metrics_obj.items():
                    key = _clean_metric_key(raw_k)
                    if not _is_finite_real(raw_v):
                        raise ValueError(f"指标 {key!r} 的值必须为有限数值（禁止 NaN/Inf/bool）: {raw_v!r}")
                    rows_to_write.append((run_id, step, key, float(raw_v), wall_time, epoch))
                    touched_keys.add(key)
                    if step > max_step:
                        max_step = step
            elif "key" in entry and "value" in entry:
                key = _clean_metric_key(entry["key"])
                raw_v = entry["value"]
                if not _is_finite_real(raw_v):
                    raise ValueError(f"指标 {key!r} 的值必须为有限数值（禁止 NaN/Inf/bool）: {raw_v!r}")
                rows_to_write.append((run_id, step, key, float(raw_v), wall_time, epoch))
                touched_keys.add(key)
                if step > max_step:
                    max_step = step
            else:
                raise ValueError("每个 point 须提供 metrics 对象或 key+value 字段")

            if len(rows_to_write) > MAX_METRICS_PER_BATCH:
                raise ValueError(f"单次批量上报标量点超过上限 {MAX_METRICS_PER_BATCH}")

        now_iso = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            run_row = conn.execute(
                """
                SELECT r.id, r.project_id, r.metrics_json, p.slug AS project_slug
                FROM experiment_runs r
                JOIN projects p ON p.id = r.project_id
                WHERE r.id = ?
                """,
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise NotFoundError(f"实验 Run 不存在: {run_id}")

            conn.executemany(
                """
                INSERT INTO run_metric_points (run_id, step, metric_key, value, wall_time, epoch)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, metric_key, step) DO UPDATE SET
                    value = excluded.value,
                    wall_time = excluded.wall_time,
                    epoch = COALESCE(excluded.epoch, run_metric_points.epoch)
                """,
                rows_to_write,
            )

            latest_summary: dict[str, Any] | None = None
            if sync_latest_summary and touched_keys:
                existing_metrics = _json_loads(run_row["metrics_json"], dict)
                if not isinstance(existing_metrics, dict):
                    existing_metrics = {}
                # 对每个涉及的 key 取该 run 最大 step 的最新值（防乱序补传覆盖新值）
                for key in sorted(touched_keys):
                    latest = conn.execute(
                        """
                        SELECT value FROM run_metric_points
                        WHERE run_id = ? AND metric_key = ?
                        ORDER BY step DESC
                        LIMIT 1
                        """,
                        (run_id, key),
                    ).fetchone()
                    if latest is not None:
                        existing_metrics[key] = float(latest["value"])
                conn.execute(
                    "UPDATE experiment_runs SET metrics_json = ?, updated_at = ? WHERE id = ?",
                    (_json_dumps(existing_metrics), now_iso, run_id),
                )
                latest_summary = existing_metrics

            project_id = int(run_row["project_id"])
            project_slug = str(run_row["project_slug"])

        return {
            "run_id": int(run_id),
            "project_id": project_id,
            "project_slug": project_slug,
            "inserted": len(rows_to_write),
            "keys": sorted(touched_keys),
            "max_step": max_step,
            "latest_metrics": latest_summary,
        }

    def list_project_series_summary(self, project_id: int) -> dict[str, Any]:
        """返回项目下所有含时序指标的 Run 概要与全部 metric_keys。"""
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            proj = conn.execute(
                "SELECT id, slug FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"项目不存在: {project_id}")

            run_rows = conn.execute(
                """
                SELECT r.id AS run_id, r.name, r.exp_group, r.status, r.verdict,
                       COUNT(*) AS point_count,
                       MIN(p.step) AS min_step,
                       MAX(p.step) AS max_step,
                       COUNT(DISTINCT p.metric_key) AS key_count
                FROM run_metric_points p
                JOIN experiment_runs r ON r.id = p.run_id
                WHERE r.project_id = ?
                GROUP BY r.id
                ORDER BY r.id DESC
                """,
                (project_id,),
            ).fetchall()

            key_rows = conn.execute(
                """
                SELECT DISTINCT p.metric_key
                FROM run_metric_points p
                JOIN experiment_runs r ON r.id = p.run_id
                WHERE r.project_id = ?
                ORDER BY p.metric_key ASC
                """,
                (project_id,),
            ).fetchall()

        return {
            "project_id": int(proj["id"]),
            "project_slug": str(proj["slug"]),
            "keys": [str(r["metric_key"]) for r in key_rows],
            "runs": [
                {
                    "run_id": int(r["run_id"]),
                    "name": str(r["name"]),
                    "exp_group": str(r["exp_group"]),
                    "status": str(r["status"]),
                    "verdict": str(r["verdict"]),
                    "point_count": int(r["point_count"]),
                    "min_step": int(r["min_step"]),
                    "max_step": int(r["max_step"]),
                    "key_count": int(r["key_count"]),
                }
                for r in run_rows
            ],
        }

    def get_run_series(
        self,
        project_id: int,
        run_ids: list[int] | None = None,
        *,
        keys: list[str] | None = None,
        max_points: int = DEFAULT_MAX_SERIES_POINTS,
    ) -> dict[str, Any]:
        """查询项目内单/多 Run 的训练曲线（按 metric_key 分组并保极值降采样）。"""
        if not isinstance(max_points, int) or isinstance(max_points, bool) or max_points < 2:
            raise ValueError("max_points 必须为 >= 2 的整数")
        capped_max = min(max_points, MAX_SERIES_POINTS_LIMIT)

        cleaned_keys: list[str] = []
        if keys:
            cleaned_keys = sorted({_clean_metric_key(k) for k in keys if str(k).strip()})

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            proj = conn.execute(
                "SELECT id, slug FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"项目不存在: {project_id}")

            if run_ids is None:
                # 省略时自动取本项目最近 8 个有时序点的 Run
                auto_rows = conn.execute(
                    """
                    SELECT DISTINCT r.id
                    FROM run_metric_points p
                    JOIN experiment_runs r ON r.id = p.run_id
                    WHERE r.project_id = ?
                    ORDER BY r.id DESC
                    LIMIT 8
                    """,
                    (project_id,),
                ).fetchall()
                target_run_ids = [int(r["id"]) for r in auto_rows]
            else:
                target_run_ids = []
                for rid in run_ids:
                    if isinstance(rid, bool) or not isinstance(rid, int) or rid < 1:
                        raise ValueError(f"run_ids 包含非法 ID: {rid!r}")
                    if rid not in target_run_ids:
                        target_run_ids.append(rid)

            if not target_run_ids:
                return {
                    "project_id": int(proj["id"]),
                    "project_slug": str(proj["slug"]),
                    "run_ids": [],
                    "keys": [],
                    "series": {},
                }

            ph_runs = ", ".join("?" for _ in target_run_ids)
            meta_rows = conn.execute(
                f"""
                SELECT id, name, exp_group, status, verdict
                FROM experiment_runs
                WHERE project_id = ? AND id IN ({ph_runs})
                ORDER BY id ASC
                """,
                (project_id, *target_run_ids),
            ).fetchall()
            run_meta = {
                int(r["id"]): {
                    "run_id": int(r["id"]),
                    "run_name": str(r["name"]),
                    "exp_group": str(r["exp_group"]),
                    "status": str(r["status"]),
                    "verdict": str(r["verdict"]),
                }
                for r in meta_rows
            }
            valid_ids = [rid for rid in target_run_ids if rid in run_meta]
            if not valid_ids:
                return {
                    "project_id": int(proj["id"]),
                    "project_slug": str(proj["slug"]),
                    "run_ids": [],
                    "keys": [],
                    "series": {},
                }

            ph_valid = ", ".join("?" for _ in valid_ids)
            sql = f"""
                SELECT run_id, metric_key, step, value, wall_time
                FROM run_metric_points
                WHERE run_id IN ({ph_valid})
            """
            params: list[Any] = [*valid_ids]
            if cleaned_keys:
                ph_keys = ", ".join("?" for _ in cleaned_keys)
                sql += f" AND metric_key IN ({ph_keys})"
                params.extend(cleaned_keys)
            sql += " ORDER BY metric_key ASC, run_id ASC, step ASC"

            rows = conn.execute(sql, params).fetchall()

        # 按 (metric_key, run_id) 聚合
        grouped: dict[str, dict[int, list[tuple[int, float, float]]]] = {}
        run_t0: dict[int, float] = {}
        for row in rows:
            rid = int(row["run_id"])
            wt = float(row["wall_time"])
            if rid not in run_t0 or wt < run_t0[rid]:
                run_t0[rid] = wt

        for row in rows:
            rid = int(row["run_id"])
            key = str(row["metric_key"])
            t0 = run_t0.get(rid, float(row["wall_time"]))
            rel_sec = round(max(0.0, float(row["wall_time"]) - t0), 2)
            grouped.setdefault(key, {}).setdefault(rid, []).append(
                (int(row["step"]), float(row["value"]), rel_sec)
            )

        series_out: dict[str, list[dict[str, Any]]] = {}
        for key in sorted(grouped):
            entries: list[dict[str, Any]] = []
            by_run = grouped[key]
            for rid in valid_ids:
                pts = by_run.get(rid)
                if not pts:
                    continue
                sampled, downsampled = _downsample_min_max(pts, capped_max)
                meta = run_meta[rid]
                entries.append(
                    {
                        **meta,
                        "total_points": len(pts),
                        "downsampled": downsampled,
                        "t0": run_t0.get(rid, 0.0),
                        "points": sampled,
                    }
                )
            if entries:
                series_out[key] = entries

        return {
            "project_id": int(proj["id"]),
            "project_slug": str(proj["slug"]),
            "run_ids": valid_ids,
            "keys": sorted(series_out),
            "series": series_out,
        }

    # ---------- 科研图表 / 媒体制品 ----------

    @staticmethod
    def _row_to_media(row: sqlite3.Row) -> dict[str, Any]:
        tags = _json_loads(row["tags_json"], list)
        media_id = int(row["id"])
        title = str(row["title"])
        safe_alt = title.replace("[", "(").replace("]", ")")
        content_url = f"/api/media/{media_id}/content"
        return {
            "id": media_id,
            "project_id": int(row["project_id"]),
            "run_id": row["run_id"],
            "run_name": row["run_name"],
            "run_exp_group": row["run_exp_group"] or "",
            "title": title,
            "kind": str(row["kind"]),
            "step": row["step"],
            "filename": str(row["filename"]),
            "mime_type": str(row["mime_type"]),
            "size_bytes": int(row["size_bytes"]),
            "sha256": str(row["sha256"]),
            "caption": str(row["caption"]),
            "tags": tags if isinstance(tags, list) else [],
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
            "content_url": content_url,
            "markdown": f"![{safe_alt}]({content_url})",
        }

    def create_media(
        self,
        project_id: int,
        *,
        title: str,
        data_base64: str,
        filename: str = "",
        content_type: str = "",
        run_id: int | None = None,
        kind: str = "plot",
        step: int | None = None,
        caption: str = "",
        tags: list[str] | None = None,
        created_by: str = "agent",
    ) -> dict[str, Any]:
        """校验并原子落盘图片制品，返回元数据与可直接贴入 Markdown 的安全引用。"""
        clean_title = (title or "").strip()
        if not clean_title or len(clean_title) > 256:
            raise ValueError("title 不能为空且不超过 256 字符")
        if kind not in VALID_MEDIA_KINDS:
            raise ValueError(f"非法图表类型 kind: {kind!r}（可选 {'/'.join(VALID_MEDIA_KINDS)}）")
        if run_id is not None and (isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1):
            raise ValueError("run_id 必须为正整数或 null")
        if step is not None:
            step = _clean_step(step)
        clean_tags: list[str] = []
        if tags is not None:
            if not isinstance(tags, list):
                raise ValueError("tags 必须为字符串列表")
            seen_tags: set[str] = set()
            for t in tags:
                if not isinstance(t, str):
                    raise ValueError("tags 元素必须为字符串")
                s = t.strip()[:48]
                if s and s not in seen_tags:
                    seen_tags.add(s)
                    clean_tags.append(s)

        if not isinstance(data_base64, str) or not data_base64.strip():
            raise ValueError("data_base64 不能为空")
        b64_payload = data_base64.strip()
        # 兼容 data:image/png;base64,... 前缀
        if b64_payload.startswith("data:") and "," in b64_payload[:128]:
            b64_payload = b64_payload.split(",", 1)[1].strip()
        if len(b64_payload) > (MAX_MEDIA_BYTES * 4 // 3) + 1024:
            raise ValueError(f"图片体积超限（最大 {MAX_MEDIA_BYTES // (1024 * 1024)} MiB）")
        try:
            raw_bytes = base64.b64decode(b64_payload, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("data_base64 编码非法") from exc

        mime_type, ext = _sniff_and_validate_image(raw_bytes, declared_mime=content_type)
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        safe_filename = _sanitize_display_filename(filename or f"{clean_title}{ext}", ext)
        storage_relpath = f"{project_id}/{sha256[:2]}/{sha256}{ext}"
        actor = (created_by or "").strip() or "agent"
        now = _utc_now()

        # 先验证项目与 run 归属，再写盘入库（避免非法请求产生孤儿文件）
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            if conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise NotFoundError(f"项目不存在: {project_id}")
            if run_id is not None:
                run_row = conn.execute(
                    "SELECT project_id FROM experiment_runs WHERE id = ?", (run_id,)
                ).fetchone()
                if run_row is None or int(run_row["project_id"]) != int(project_id):
                    raise ValueError(f"run_id={run_id} 不是本项目的实验 Run")

        # 原子写入内容寻址磁盘路径（同内容自动去重）
        media_root = self._get_media_root().resolve()
        target_path = (media_root / storage_relpath).resolve()
        if not target_path.is_relative_to(media_root):
            raise ValueError("非法媒体存储路径")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        if not target_path.exists():
            tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
            try:
                tmp_path.write_bytes(raw_bytes)
                os.replace(tmp_path, target_path)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            cur = conn.execute(
                """
                INSERT INTO media_artifacts (
                    project_id, run_id, title, kind, step, filename, mime_type,
                    size_bytes, sha256, storage_relpath, caption, tags_json, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    run_id,
                    clean_title,
                    kind,
                    step,
                    safe_filename,
                    mime_type,
                    len(raw_bytes),
                    sha256,
                    storage_relpath,
                    (caption or "").strip(),
                    _json_dumps(clean_tags),
                    actor,
                    now,
                ),
            )
            media_id = int(cur.lastrowid)
            row = conn.execute(
                """
                SELECT m.*, r.name AS run_name, r.exp_group AS run_exp_group
                FROM media_artifacts m
                LEFT JOIN experiment_runs r ON r.id = m.run_id
                WHERE m.id = ?
                """,
                (media_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_media(row)

    def list_media(
        self,
        project_id: int,
        *,
        run_id: int | None = None,
        kind: str | None = None,
        tag: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if kind is not None and kind not in VALID_MEDIA_KINDS:
            raise ValueError(f"非法图表类型 kind: {kind!r}")
        clauses = ["m.project_id = ?"]
        params: list[Any] = [project_id]
        if run_id is not None:
            clauses.append("m.run_id = ?")
            params.append(run_id)
        if kind is not None:
            clauses.append("m.kind = ?")
            params.append(kind)
        capped_limit = max(1, min(int(limit), 500))

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT m.*, r.name AS run_name, r.exp_group AS run_exp_group
                FROM media_artifacts m
                LEFT JOIN experiment_runs r ON r.id = m.run_id
                WHERE {' AND '.join(clauses)}
                ORDER BY m.id DESC
                LIMIT ?
                """,
                (*params, capped_limit),
            ).fetchall()

        items = [self._row_to_media(r) for r in rows]
        if tag:
            needle = tag.strip().lower()
            items = [item for item in items if any(str(t).lower() == needle for t in item["tags"])]
        return items

    def get_media_content(self, media_id: int) -> tuple[dict[str, Any], bytes]:
        """读取媒体元数据与二进制字节内容；不存在时抛 NotFoundError。"""
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                """
                SELECT m.*, r.name AS run_name, r.exp_group AS run_exp_group
                FROM media_artifacts m
                LEFT JOIN experiment_runs r ON r.id = m.run_id
                WHERE m.id = ?
                """,
                (media_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"图表制品不存在: {media_id}")
        media_root = self._get_media_root().resolve()
        file_path = (media_root / str(row["storage_relpath"])).resolve()
        if not file_path.is_relative_to(media_root) or not file_path.is_file():
            raise NotFoundError(f"图表制品文件缺失: {media_id}")
        return self._row_to_media(row), file_path.read_bytes()

    def delete_media(
        self,
        media_id: int,
        *,
        actor_username: str,
        is_admin: bool,
    ) -> dict[str, Any]:
        """删除图表制品（仅管理员或上传者本人可删）；无其余引用时同步清理磁盘文件。"""
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT id, project_id, created_by, storage_relpath FROM media_artifacts WHERE id = ?",
                (media_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"图表制品不存在: {media_id}")
            if not is_admin and str(row["created_by"]) != actor_username:
                raise ForbiddenError("仅管理员或上传者本人可删除该图表制品")
            relpath = str(row["storage_relpath"])
            project_id = int(row["project_id"])
            conn.execute("DELETE FROM media_artifacts WHERE id = ?", (media_id,))
            ref_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM media_artifacts WHERE storage_relpath = ?",
                    (relpath,),
                ).fetchone()["c"]
            )

        if ref_count == 0:
            media_root = self._get_media_root().resolve()
            file_path = (media_root / relpath).resolve()
            if file_path.is_relative_to(media_root):
                try:
                    file_path.unlink(missing_ok=True)
                except OSError:
                    pass

        return {"id": int(media_id), "project_id": project_id, "deleted": True}
