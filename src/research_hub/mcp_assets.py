"""v0.6 MCP 工具（assets 模块，CONTRACT.md 第 10 节）。

由 mcp_server 在模块末尾合并进 TOOL_DEFINITIONS / _TOOL_HANDLERS。
处理器签名 handler(db, args, principal) -> Any；参数助手请用 `from . import mcp_server as core` 后在函数体内调用
（如 core._req_str / core._require_project / core._normalize_principal），勿在模块顶层 from-import，避免循环导入。

科研资产库工具：asset_list、asset_register、asset_update。
"""

from __future__ import annotations

from typing import Any

_KINDS = ["dataset", "weight", "repo"]
_STATUSES = ["planned", "downloading", "staged", "ready", "candidate", "best", "released", "archived"]
_TEXT_FIELDS = ("version", "status", "storage_uri", "size_human", "sha256_or_commit", "description")

_PROJECT_SLUG_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "项目标识（slug），可省略（优先取 RESEARCH_HUB_DEFAULT_PROJECT，单项目时自动推断）",
}

_FIELD_PROPS: dict[str, Any] = {
    "version": {"type": "string", "description": "版本号，如 v1 / 2009-shard / step-12000"},
    "status": {"type": "string", "enum": _STATUSES, "description": "资产状态（登记时默认 ready）"},
    "storage_uri": {"type": "string", "description": "存储位置：路径、gpuhub 目录、HF repo 或 git URL"},
    "size_human": {"type": "string", "description": "人类可读大小，如 12.3 GB"},
    "sha256_or_commit": {"type": "string", "description": "内容 sha256 或代码 commit"},
    "metadata": {"type": "object", "description": "任意扩展元数据（JSON 对象，不允许 NaN/Inf）"},
    "description": {"type": "string", "description": "说明"},
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "asset_list",
        "description": "列出项目科研资产库（数据集 / 模型权重 / 代码仓库），可按 kind、status 过滤；权重附带来源实验 Run。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "kind": {"type": "string", "enum": _KINDS, "description": "资产类型过滤（可省略）"},
                "status": {"type": "string", "enum": _STATUSES, "description": "资产状态过滤（可省略）"},
            },
        },
    },
    {
        "name": "asset_register",
        "description": "登记一项科研资产（数据集 / 模型权重 / 代码仓库）；权重可用 source_run_id 关联本项目产出它的实验 Run。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "kind": {"type": "string", "enum": _KINDS, "description": "资产类型"},
                "name": {"type": "string", "description": "资产名称"},
                **_FIELD_PROPS,
                "source_run_id": {"type": ["integer", "null"], "description": "来源实验 Run ID（须属于同项目）"},
                "created_by": {
                    "type": ["string", "null"],
                    "description": "登记者标识（可省略；member/agent 身份由服务端强制绑定为当前登录用户名，admin 省略时默认当前用户名）",
                },
            },
            "required": ["kind", "name"],
        },
    },
    {
        "name": "asset_update",
        "description": "更新已有科研资产（状态流转如 candidate→best、存储位置、版本、元数据整体替换等）；source_run_id 传 null 可解除关联。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {"type": "integer", "description": "资产 ID"},
                "kind": {"type": "string", "enum": _KINDS, "description": "资产类型"},
                "name": {"type": "string", "description": "资产名称"},
                **_FIELD_PROPS,
                "source_run_id": {"type": ["integer", "null"], "description": "来源实验 Run ID（同项目；传 null 可清空）"},
            },
            "required": ["asset_id"],
        },
    },
]


def _collect_fields(core: Any, args: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in keys:
        val = core._opt_str(args, key)
        if val is not None:
            fields[key] = val
    metadata = core._opt_dict(args, "metadata")
    if metadata is not None:
        fields["metadata"] = metadata
    return fields


def _tool_asset_list(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    return db.list_assets(
        project["id"],
        kind=core._opt_str(args, "kind") or None,
        status=core._opt_str(args, "status") or None,
    )


def _tool_asset_register(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    fields = _collect_fields(core, args, _TEXT_FIELDS)
    fields["source_run_id"] = core._opt_int(args, "source_run_id")
    return db.create_asset(
        project["id"],
        kind=core._req_str(args, "kind"),
        name=core._req_str(args, "name"),
        created_by=core._resolve_actor(args, "created_by", principal),
        **fields,
    )


def _tool_asset_update(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    asset_id = core._req_int(args, "asset_id")
    fields = _collect_fields(core, args, ("kind", "name", *_TEXT_FIELDS))
    if "source_run_id" in args:  # 显式传 null 即清空（与 REST PATCH 语义一致）
        fields["source_run_id"] = core._opt_int(args, "source_run_id")
    return db.update_asset(asset_id, **fields)


TOOL_HANDLERS: dict[str, Any] = {
    "asset_list": _tool_asset_list,
    "asset_register": _tool_asset_register,
    "asset_update": _tool_asset_update,
}
