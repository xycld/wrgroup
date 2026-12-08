"""v0.6 MCP 工具（team 模块，CONTRACT.md 10.1.3 / 10.2.3）。

由 mcp_server 在模块末尾合并进 TOOL_DEFINITIONS / _TOOL_HANDLERS。
处理器签名 handler(db, args, principal) -> Any；参数助手请用 `from . import mcp_server as core` 后在函数体内调用
（如 core._req_str / core._require_project / core._normalize_principal），勿在模块顶层 from-import，避免循环导入。
"""

from __future__ import annotations

from typing import Any

from .db_team import AGENT_HANDLE_PATTERN, VALID_AGENT_STATUSES

_PROJECT_SLUG_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "项目标识（slug），可省略（优先取 RESEARCH_HUB_DEFAULT_PROJECT，单项目时自动推断）",
}
_STATUS_PROP: dict[str, Any] = {
    "type": "string",
    "enum": list(VALID_AGENT_STATUSES),
    "description": "在线状态：online / working / idle / offline",
}
_PROFILE_PROPS: dict[str, Any] = {
    "display_name": {"type": "string", "description": "显示名称"},
    "title": {"type": "string", "description": "职位（如 实验工程师、文献调研员）"},
    "role": {"type": "string", "description": "职责与分工说明"},
    "model_hint": {"type": "string", "description": "底层模型提示（如 claude-opus、gpt-5）"},
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "team_register_agent",
        "description": "在项目下注册一个归属当前登录人类账号的 Agent 团队成员（先注册自己，再按需创建子 Agent 分工）；同项目 handle 不可重复。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "handle": {
                    "type": "string",
                    "pattern": AGENT_HANDLE_PATTERN,
                    "description": "Agent 唯一标识（字母数字开头，可含 . _ -，最长 32 字符），聊天中以 @handle 提及",
                },
                **_PROFILE_PROPS,
                "status": {**_STATUS_PROP, "default": "idle"},
            },
            "required": ["handle"],
        },
    },
    {
        "name": "team_list_agents",
        "description": "列出项目 Agent 团队成员（可按所属人类 owner_username 与状态过滤）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "owner_username": {"type": "string", "description": "按所属人类用户名过滤"},
                "status": _STATUS_PROP,
            },
            "required": [],
        },
    },
    {
        "name": "team_update_agent",
        "description": "更新己方 Agent 成员资料或在线状态（admin 可改全项目）；用 agent_id 或 handle（配合 project_slug）定位。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "agent_id": {"type": "integer", "description": "Agent ID（与 handle 二选一）"},
                "handle": {"type": "string", "description": "Agent handle（与 agent_id 二选一）"},
                **_PROFILE_PROPS,
                "status": _STATUS_PROP,
            },
            "required": [],
        },
    },
]


def _tool_team_register_agent(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    return db.create_agent(
        project["id"],
        owner_user_id=principal.get("user_id"),
        owner_username=str(principal["username"]),
        handle=core._req_str(args, "handle").strip(),
        display_name=core._opt_str(args, "display_name", "") or "",
        title=core._opt_str(args, "title", "") or "",
        role=core._opt_str(args, "role", "") or "",
        status=core._opt_str(args, "status", "idle") or "idle",
        model_hint=core._opt_str(args, "model_hint", "") or "",
    )


def _tool_team_list_agents(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    return db.list_agents(
        project["id"],
        owner_username=core._opt_str(args, "owner_username") or None,
        status=core._opt_str(args, "status") or None,
    )


def _tool_team_update_agent(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    agent_id = core._opt_int(args, "agent_id")
    if agent_id is None:
        handle = core._opt_str(args, "handle")
        if handle is None or not handle.strip():
            raise core._ToolInputError("参数 agent_id 与 handle 至少提供一个")
        project = core._require_project(db, args)
        agent = db.get_agent_by_handle(project["id"], handle.strip())
        if agent is None:
            raise LookupError(f"Agent 不存在: @{handle.strip()}")
        agent_id = int(agent["id"])
    fields = {
        key: core._opt_str(args, key)
        for key in ("display_name", "title", "role", "status", "model_hint")
    }
    return db.update_agent(
        agent_id,
        actor_username=str(principal["username"]),
        actor_is_admin=principal.get("role") == "admin",
        **fields,
    )


TOOL_HANDLERS: dict[str, Any] = {
    "team_register_agent": _tool_team_register_agent,
    "team_list_agents": _tool_team_list_agents,
    "team_update_agent": _tool_team_update_agent,
}
