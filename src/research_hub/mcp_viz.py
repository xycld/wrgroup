"""v0.7 科研可视化与训练监控 MCP 工具（CONTRACT.md 第 11.3 节）。

由 mcp_server 在模块末尾合并进 TOOL_DEFINITIONS / _TOOL_HANDLERS：
- exp_log_metrics：上报单步或批量 Step 级训练曲线指标
- exp_get_series：查询单/多 Run 的训练曲线（保极值降采样），便于 Agent 诊断收敛与过拟合
- media_upload：上传科研图表制品（仅收 data_base64，防 LFI），返回可直接贴入文档/群聊的 Markdown 引用
- media_list：列出项目或指定 Run 的科研图表制品
"""

from __future__ import annotations

from typing import Any

from .db_viz import DEFAULT_MAX_SERIES_POINTS, VALID_MEDIA_KINDS

_PROJECT_SLUG_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "项目标识（slug），可省略（单项目时自动推断）",
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "exp_log_metrics",
        "description": (
            "为实验 Run 上报 Step 级训练时序指标（支持单步 step+metrics 或批量 points 列表）。"
            "默认同时把每个指标的最新最大 step 值同步进 Run 摘要指标，并实时推流到看板训练曲线。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "目标实验 Run ID"},
                "step": {"type": "integer", "minimum": 0, "description": "单步上报时的训练步数（与 metrics 搭配）"},
                "metrics": {
                    "type": "object",
                    "description": "单步上报时的指标键值对（仅允许有限数值，如 {\"train/loss\": 1.42, \"val/acc\": 0.51}）",
                },
                "epoch": {"type": ["number", "null"], "description": "可选 epoch 数值"},
                "wall_time": {"type": ["number", "null"], "description": "可选 Unix 秒级时间戳"},
                "points": {
                    "type": "array",
                    "description": "批量上报列表，每项为 {step, metrics: {k: v}, wall_time?, epoch?}",
                    "items": {"type": "object"},
                },
                "sync_latest_summary": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否把最新最大 step 的值合并进 experiment_runs.metrics（默认 true）",
                },
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "exp_get_series",
        "description": "查询项目内一个或多个 Run 的 Step 级训练曲线（保极值降采样），用于分析收敛、过拟合或对照组趋势。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "run_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "integer"},
                    "description": "要对比的 Run ID 列表（省略时自动取本项目最近 8 个含曲线的 Run）",
                },
                "keys": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "限定返回的指标键列表（省略则返回全部）",
                },
                "max_points": {
                    "type": "integer",
                    "default": 200,
                    "minimum": 2,
                    "maximum": 5000,
                    "description": "每条曲线最大采样点数（默认 200，保极值降采样）",
                },
            },
        },
    },
    {
        "name": "media_upload",
        "description": (
            "上传科研图表制品（PNG / JPEG / WebP / 安全 SVG，base64 编码，上限 10 MiB）并可关联实验 Run。"
            "返回 content_url 与可直接粘贴到文档/发现/群聊中的 markdown 图片语法。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "title": {"type": "string", "description": "图表标题（如 混淆矩阵 step 5000）"},
                "data_base64": {"type": "string", "description": "图片二进制的 base64 编码（可带或不带 data: 前缀）"},
                "filename": {"type": "string", "description": "原始文件名（可选，如 confusion.png）"},
                "content_type": {"type": "string", "description": "可选 MIME 类型声明"},
                "run_id": {"type": ["integer", "null"], "description": "关联的同项目实验 Run ID（可选）"},
                "kind": {
                    "type": "string",
                    "enum": list(VALID_MEDIA_KINDS),
                    "default": "plot",
                    "description": "图表分类：plot / confusion / attention / architecture / replay / other",
                },
                "step": {"type": ["integer", "null"], "minimum": 0, "description": "对应的训练步数（可选）"},
                "caption": {"type": "string", "description": "图注与关键解读（可选）"},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "标签列表（可选）",
                },
                "created_by": {"type": ["string", "null"], "description": "上传者（可省略，由服务端身份绑定）"},
            },
            "required": ["title", "data_base64"],
        },
    },
    {
        "name": "media_list",
        "description": "列出项目或指定实验 Run 的科研图表制品（附带可直接贴入文档/聊天的 markdown 引用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "run_id": {"type": ["integer", "null"], "description": "按实验 Run ID 过滤（可选）"},
                "kind": {
                    "type": ["string", "null"],
                    "enum": [*VALID_MEDIA_KINDS, None],
                    "description": "按图表类型过滤（可选）",
                },
                "tag": {"type": ["string", "null"], "description": "按标签过滤（可选）"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
            },
        },
    },
]


def _tool_exp_log_metrics(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    run_id = core._req_int(args, "run_id")
    sync_raw = args.get("sync_latest_summary", True)
    if not isinstance(sync_raw, bool):
        raise ValueError("sync_latest_summary 必须为布尔值")

    points_arg = args.get("points")
    if points_arg is not None:
        if not isinstance(points_arg, list):
            raise ValueError("points 必须为数组")
        points = points_arg
    else:
        step = core._req_int(args, "step")
        metrics = core._opt_dict(args, "metrics")
        if not metrics:
            raise ValueError("请提供 points 列表，或同时提供 step 与非空 metrics 对象")
        entry: dict[str, Any] = {"step": step, "metrics": metrics}
        if args.get("epoch") is not None:
            entry["epoch"] = args["epoch"]
        if args.get("wall_time") is not None:
            entry["wall_time"] = args["wall_time"]
        points = [entry]

    return db.log_run_metrics(run_id, points, sync_latest_summary=sync_raw)


def _tool_exp_get_series(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    run_ids_raw = args.get("run_ids")
    run_ids: list[int] | None = None
    if run_ids_raw is not None:
        if not isinstance(run_ids_raw, list):
            raise ValueError("run_ids 必须为整数数组或 null")
        run_ids = run_ids_raw

    keys_raw = args.get("keys")
    keys: list[str] | None = None
    if keys_raw is not None:
        if not isinstance(keys_raw, list) or not all(isinstance(k, str) for k in keys_raw):
            raise ValueError("keys 必须为字符串数组或 null")
        keys = keys_raw

    max_points = core._opt_int(args, "max_points")
    if max_points is None:
        max_points = 200
    return db.get_run_series(
        int(project["id"]),
        run_ids,
        keys=keys,
        max_points=max_points if max_points >= 2 else DEFAULT_MAX_SERIES_POINTS,
    )


def _tool_media_upload(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    tags_raw = args.get("tags")
    if tags_raw is not None and (not isinstance(tags_raw, list) or not all(isinstance(t, str) for t in tags_raw)):
        raise ValueError("tags 必须为字符串数组")

    return db.create_media(
        int(project["id"]),
        title=core._req_str(args, "title"),
        data_base64=core._req_str(args, "data_base64"),
        filename=core._opt_str(args, "filename") or "",
        content_type=core._opt_str(args, "content_type") or "",
        run_id=core._opt_int(args, "run_id"),
        kind=core._opt_str(args, "kind") or "plot",
        step=core._opt_int(args, "step"),
        caption=core._opt_str(args, "caption") or "",
        tags=tags_raw,
        created_by=core._resolve_actor(args, "created_by", principal),
    )


def _tool_media_list(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    limit = core._opt_int(args, "limit")
    return db.list_media(
        int(project["id"]),
        run_id=core._opt_int(args, "run_id"),
        kind=core._opt_str(args, "kind") or None,
        tag=core._opt_str(args, "tag") or None,
        limit=limit if limit is not None else 50,
    )


TOOL_HANDLERS: dict[str, Any] = {
    "exp_log_metrics": _tool_exp_log_metrics,
    "exp_get_series": _tool_exp_get_series,
    "media_upload": _tool_media_upload,
    "media_list": _tool_media_list,
}
