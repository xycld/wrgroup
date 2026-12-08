"""v0.8 Playground 应用广场 MCP 工具（CONTRACT.md 第 12.3 节）。

由 mcp_server 合并进 TOOL_DEFINITIONS / _TOOL_HANDLERS（总数 41 → 45）：
- playground_list：列出项目内已挂载的 Playground 应用
- playground_register：注册本地反向代理服务（proxy）、上传静态网页应用（static）或外部链接（external）
- playground_update：更新应用信息、上游端口或覆盖静态网页包
- playground_delete：删除 Playground 应用并清理静态文件
"""

from __future__ import annotations

from typing import Any

from .db_playground import VALID_PLAYGROUND_MODES

_PROJECT_SLUG_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "项目标识（slug），可省略（单项目时自动推断）",
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "playground_list",
        "description": (
            "列出项目内已挂载的 Playground 交互式应用（如在线人机打麻将、牌谱复盘页、模型 Demo 等），"
            "返回应用 ID、slug、模式、访问路径 play_url 及关联实验 Run / 权重信息。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "mode": {
                    "type": ["string", "null"],
                    "enum": [*VALID_PLAYGROUND_MODES, None],
                    "description": "按接入模式过滤：proxy（本地反代）/ static（静态托管）/ external（外部链接）",
                },
                "tag": {
                    "type": ["string", "null"],
                    "description": "按标签过滤（可选）",
                },
            },
        },
    },
    {
        "name": "playground_register",
        "description": (
            "在项目 Playground 应用广场注册或上传一个交互式应用，让全队通过 Research Hub 的 8770 端口直接打开体验。"
            "支持三种模式：proxy（反向代理本机 127.0.0.1:<upstream_port>，支持 HTTP + WebSocket，仅管理员/本机 Agent 可注册）；"
            "static（直接上传单文件 html_content 或多文件 files 静态网页包，上限 20 MiB）；"
            "external（登记外部 http/https 链接卡片）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "slug": {
                    "type": "string",
                    "description": "应用短标识（小写字母/数字/-/_，如 demo-arena），用于访问路径 /play/<project>/<slug>/",
                },
                "title": {"type": "string", "description": "应用标题（如 在线人机麻将对战平台）"},
                "mode": {
                    "type": "string",
                    "enum": list(VALID_PLAYGROUND_MODES),
                    "description": "接入模式：proxy / static / external",
                },
                "description": {"type": "string", "description": "应用简介、玩法或操作说明（可选）"},
                "upstream_port": {
                    "type": ["integer", "null"],
                    "minimum": 1024,
                    "maximum": 65535,
                    "description": "proxy 模式必填：本机监听的高端口（1024..65535，不含 8770）",
                },
                "upstream_path": {
                    "type": "string",
                    "description": "proxy 模式可选：转发到上游时附加的路径前缀（如 /app）",
                },
                "health_path": {
                    "type": "string",
                    "default": "/",
                    "description": "proxy 模式可选：健康检查探测路径（默认 /）",
                },
                "external_url": {
                    "type": "string",
                    "description": "external 模式必填：http:// 或 https:// 链接",
                },
                "entry_file": {
                    "type": "string",
                    "default": "index.html",
                    "description": "static 模式可选：入口 HTML 相对路径（默认 index.html）",
                },
                "html_content": {
                    "type": ["string", "null"],
                    "description": "static 模式快捷字段：单页应用完整 HTML 内容（自动存为 entry_file）",
                },
                "files": {
                    "type": ["object", "null"],
                    "description": "static 模式多文件字典：{相对路径: 文本或 'base64:...' 内容}，须包含 entry_file",
                },
                "source_run_id": {
                    "type": ["integer", "null"],
                    "description": "关联的同项目实验 Run ID（可选）",
                },
                "source_asset_id": {
                    "type": ["integer", "null"],
                    "description": "关联的同项目模型权重/数据集资产 ID（可选）",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "标签列表（如 ['arena', 'rl']）",
                },
                "owner_handle": {
                    "type": ["string", "null"],
                    "description": "负责人 handle（默认当前 Agent 或登录用户）",
                },
            },
            "required": ["slug", "title", "mode"],
        },
    },
    {
        "name": "playground_update",
        "description": "更新已注册 Playground 应用的标题、说明、上游端口、关联实验/权重，或覆盖更新静态应用文件包（仅负责人或管理员可操作）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "playground_id": {"type": "integer", "description": "Playground 应用 ID"},
                "title": {"type": ["string", "null"]},
                "description": {"type": ["string", "null"]},
                "mode": {
                    "type": ["string", "null"],
                    "enum": [*VALID_PLAYGROUND_MODES, None],
                },
                "upstream_port": {"type": ["integer", "null"], "minimum": 1024, "maximum": 65535},
                "upstream_path": {"type": ["string", "null"]},
                "health_path": {"type": ["string", "null"]},
                "external_url": {"type": ["string", "null"]},
                "entry_file": {"type": ["string", "null"]},
                "html_content": {"type": ["string", "null"]},
                "files": {"type": ["object", "null"]},
                "source_run_id": {"type": ["integer", "null"]},
                "source_asset_id": {"type": ["integer", "null"]},
                "tags": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "owner_handle": {"type": ["string", "null"]},
            },
            "required": ["playground_id"],
        },
    },
    {
        "name": "playground_delete",
        "description": "删除指定的 Playground 应用并清理其托管静态文件（仅应用负责人或管理员可操作）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "playground_id": {"type": "integer", "description": "待删除的 Playground 应用 ID"},
            },
            "required": ["playground_id"],
        },
    },
]


def _tool_playground_list(
    db: Any, args: dict[str, Any], _principal: dict[str, Any]
) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    return db.list_playgrounds(
        int(project["id"]),
        mode=core._opt_str(args, "mode") or None,
        tag=core._opt_str(args, "tag") or None,
    )


def _tool_playground_register(
    db: Any, args: dict[str, Any], principal: dict[str, Any]
) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    tags = core._opt_str_list(args, "tags")
    files_raw = core._opt_dict(args, "files")
    actor_username = str(principal.get("username") or "")
    is_admin = principal.get("role") == "admin"
    created_by = core._resolve_actor(args, "owner_handle", principal)
    owner_handle = core._opt_str(args, "owner_handle") or created_by

    return db.create_playground(
        int(project["id"]),
        slug=core._req_str(args, "slug"),
        title=core._req_str(args, "title"),
        mode=core._req_str(args, "mode"),
        description=core._opt_str(args, "description") or "",
        upstream_port=core._opt_int(args, "upstream_port"),
        upstream_path=core._opt_str(args, "upstream_path") or "",
        external_url=core._opt_str(args, "external_url") or "",
        entry_file=core._opt_str(args, "entry_file") or "index.html",
        health_path=core._opt_str(args, "health_path") or "/",
        html_content=core._opt_str(args, "html_content"),
        files=files_raw,
        source_run_id=core._opt_int(args, "source_run_id"),
        source_asset_id=core._opt_int(args, "source_asset_id"),
        tags=tags,
        owner_handle=owner_handle,
        created_by=created_by,
        actor_username=actor_username,
        is_admin=is_admin,
    )


def _tool_playground_update(
    db: Any, args: dict[str, Any], principal: dict[str, Any]
) -> Any:
    from . import mcp_server as core

    pg_id = core._req_int(args, "playground_id")
    fields: dict[str, Any] = {}
    for key in (
        "title",
        "description",
        "mode",
        "upstream_path",
        "health_path",
        "external_url",
        "entry_file",
        "html_content",
        "owner_handle",
    ):
        if key in args:
            val = core._opt_str(args, key)
            if val is not None or key in ("description", "upstream_path", "external_url"):
                fields[key] = val
    for key in ("upstream_port", "source_run_id", "source_asset_id"):
        if key in args:
            fields[key] = core._opt_int(args, key)
    if "tags" in args and args["tags"] is not None:
        fields["tags"] = core._opt_str_list(args, "tags")
    if "files" in args and args["files"] is not None:
        fields["files"] = core._opt_dict(args, "files")

    return db.update_playground(
        pg_id,
        actor_username=str(principal.get("username") or ""),
        is_admin=(principal.get("role") == "admin"),
        **fields,
    )


def _tool_playground_delete(
    db: Any, args: dict[str, Any], principal: dict[str, Any]
) -> Any:
    from . import mcp_server as core

    pg_id = core._req_int(args, "playground_id")
    return db.delete_playground(
        pg_id,
        actor_username=str(principal.get("username") or ""),
        is_admin=(principal.get("role") == "admin"),
    )


TOOL_HANDLERS: dict[str, Any] = {
    "playground_list": _tool_playground_list,
    "playground_register": _tool_playground_register,
    "playground_update": _tool_playground_update,
    "playground_delete": _tool_playground_delete,
}
