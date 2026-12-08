"""精简版高内聚 MCP 工具集（`compact` 模式：53 → 19 核心工具，立省 ~68% 上下文 Token）。

所有精简合并工具内部复用既有 `_TOOL_HANDLERS` / `HubDB` 逻辑，同时保留全部旧工具名在
`tools/call` 中 100% 向后兼容。此外补齐了旧版缺失的：
- `finding_manage`（list / add / update 勘正编辑）
- `doc_manage`（list / read / update / comment / resolve_comment）
- `task_manage`（list 全状态查询 / list_ready / create / claim / update）
- `chat_channels`（新增 pin / list_pinned）
- `repo_manage`（新增 tree / blob 读文件内容）
"""

from __future__ import annotations

import os
from typing import Any

ENV_MCP_PROFILE = "RESEARCH_HUB_MCP_PROFILE"  # "full" | "compact"
ENV_ENABLE_DEV_FEEDBACK = "RESEARCH_HUB_ENABLE_DEV_FEEDBACK"  # "1" | "0"

_FEEDBACK_TOOL_NAMES = frozenset({"tool_feedback", "tool_feedback_list", "tool_feedback_update"})

_P = {"type": "string", "description": "项目 slug（单项目可省）"}

COMPACT_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "whoami",
        "description": "查看当前认证身份（支持本机免密、个人 Token 与独立 Agent Token）。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "lab_brief",
        "description": "获取项目科研简报（默认 compact=true 分层裁剪：高频核心指标、最近 5 次实验摘要、活跃闸门与研究宪章摘录，避免撑爆上下文）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _P,
                "compact": {"type": "boolean", "default": True, "description": "是否启用分层精简摘要（默认 true）"},
                "max_best_metrics": {"type": "integer", "default": 12, "description": "compact 模式下最多返回的核心最优指标数"},
            },
            "required": [],
        },
    },
    {
        "name": "rq_manage",
        "description": "研究问题与可证伪假设管理（action: list | create_rq | create_hypothesis | update_hypothesis）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "create_rq", "create_hypothesis", "update_hypothesis"]},
                "project_slug": _P,
                "rq_id": {"type": "integer"},
                "hyp_id": {"type": "integer"},
                "code": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "statement": {"type": "string"},
                "prediction": {"type": "string"},
                "falsification_criteria": {"type": "string"},
                "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
                "critique": {"type": "string"},
                "status": {"type": "string"},
                "evidence_summary": {"type": "string"},
                "evidence_run_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["action"],
        },
    },
    {
        "name": "checkpoint_manage",
        "description": "科研阶段闸门管理（action: list | create | update | signoff；signoff 仅限人类成员/管理员）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "create", "update", "signoff"]},
                "project_slug": _P,
                "cp_id": {"type": "integer"},
                "code": {"type": "string"},
                "title": {"type": "string"},
                "stage": {"type": "string"},
                "description": {"type": "string"},
                "status": {"type": "string"},
                "decision_note": {"type": "string"},
                "gate_criteria": {"type": "array", "items": {"type": ["string", "object"]}},
                "linked_rq_ids": {"type": "array", "items": {"type": "integer"}},
                "linked_run_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["action"],
        },
    },
    {
        "name": "exp_manage",
        "description": "实验记录、对比与训练曲线管理（action: log_run | update_run | compare | log_metrics | get_series）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["log_run", "update_run", "compare", "log_metrics", "get_series"]},
                "project_slug": _P,
                "run_id": {"type": "integer"},
                "run_ids": {"type": "array", "items": {"type": "integer"}},
                "name": {"type": "string"},
                "exp_group": {"type": "string"},
                "hypothesis_id": {"type": ["integer", "null"]},
                "parent_run_id": {"type": ["integer", "null"]},
                "delta_summary": {"type": "string"},
                "seed": {"type": ["integer", "null"]},
                "git_commit": {"type": "string"},
                "external_job_id": {"type": ["integer", "null"], "description": "外部算力任务 ID（Slurm/K8s/GPUHub 等）"},
                "gpuhub_job_id": {"type": ["integer", "null"], "description": "external_job_id 的兼容别名"},
                "status": {"type": "string"},
                "verdict": {"type": "string", "enum": ["pending", "keep", "discard", "crash"]},
                "verdict_reason": {"type": "string"},
                "config": {"type": "object"},
                "metrics": {"type": "object"},
                "merge_metrics": {"type": "boolean", "default": True},
                "artifact_paths": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "points": {"type": "array", "items": {"type": "object"}},
                "keys": {"type": "array", "items": {"type": "string"}},
                "max_points": {"type": "integer", "default": 400},
            },
            "required": ["action"],
        },
    },
    {
        "name": "task_manage",
        "description": "协作任务板管理（action: list | list_ready | create | claim | update；支持全状态查询与 DAG 前置依赖）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "list_ready", "create", "claim", "update"]},
                "project_slug": _P,
                "task_id": {"type": "integer"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "rq_id": {"type": ["integer", "null"]},
                "priority": {"type": "string", "enum": ["p0", "p1", "p2"]},
                "status": {"type": "string", "enum": ["todo", "doing", "review", "done", "blocked"]},
                "assignee": {"type": "string"},
                "reviewer": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "depends_on": {"type": "array", "items": {"type": "integer"}},
                "review_note": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "doc_manage",
        "description": "乐观锁共享文档管理（action: list | read | update | comment | resolve_comment；read 支持 outline_only 与 section 分段读取）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "read", "update", "comment", "resolve_comment"]},
                "project_slug": _P,
                "slug": {"type": "string"},
                "title": {"type": "string"},
                "content_md": {"type": "string"},
                "expected_version": {"type": "integer"},
                "outline_only": {"type": "boolean"},
                "section": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
                "max_chars": {"type": "integer"},
                "body": {"type": "string"},
                "anchor_quote": {"type": "string"},
                "comment_id": {"type": "integer"},
                "status": {"type": "string", "enum": ["open", "resolved"]},
            },
            "required": ["action"],
        },
    },
    {
        "name": "finding_manage",
        "description": "实证发现录管理（action: list | add | update；支持直接原地勘正与修订）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "update"]},
                "project_slug": _P,
                "finding_id": {"type": "integer"},
                "rq_id": {"type": ["integer", "null"]},
                "kind": {"type": "string"},
                "title": {"type": "string"},
                "summary_md": {"type": "string"},
                "source_ref": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
        },
    },
    {
        "name": "asset_manage",
        "description": "科研资产库管理（action: list | register | update；覆盖 dataset / weight / repo）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "register", "update"]},
                "project_slug": _P,
                "asset_id": {"type": "integer"},
                "kind": {"type": "string", "enum": ["dataset", "weight", "repo"]},
                "name": {"type": "string"},
                "version": {"type": "string"},
                "status": {"type": "string"},
                "storage_uri": {"type": "string"},
                "size_human": {"type": "string"},
                "sha256_or_commit": {"type": "string"},
                "source_run_id": {"type": ["integer", "null"]},
                "metadata": {"type": "object"},
                "description": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "media_manage",
        "description": "科研图表与媒体库管理（action: upload | list）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["upload", "list"]},
                "project_slug": _P,
                "title": {"type": "string"},
                "file_path": {"type": "string"},
                "content_base64": {"type": "string"},
                "filename": {"type": "string"},
                "kind": {"type": "string"},
                "run_id": {"type": ["integer", "null"]},
                "step": {"type": ["integer", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "caption": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "repo_manage",
        "description": "内置托管 Git 仓库管理与只读浏览（action: list | create | log | tree | blob）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "create", "log", "tree", "blob"]},
                "project_slug": _P,
                "repo_slug": {"type": "string"},
                "slug": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "default_branch": {"type": "string"},
                "ref": {"type": "string"},
                "path": {"type": "string"},
                "commit_hash": {"type": "string"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["action"],
        },
    },
    {
        "name": "playground_manage",
        "description": "交互式模型 Demo / Playground 广场管理（action: list | register | update | delete）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "register", "update", "delete"]},
                "project_slug": _P,
                "playground_id": {"type": "integer"},
                "slug": {"type": "string"},
                "title": {"type": "string"},
                "mode": {"type": "string", "enum": ["proxy", "static", "external"]},
                "description": {"type": "string"},
                "upstream_port": {"type": "integer"},
                "upstream_path": {"type": "string"},
                "external_url": {"type": "string"},
                "entry_file": {"type": "string"},
                "health_path": {"type": "string"},
                "html_content": {"type": "string"},
                "files": {"type": "object"},
                "source_run_id": {"type": ["integer", "null"]},
                "source_asset_id": {"type": ["integer", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "owner_handle": {"type": "string"},
                "probe": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "team_manage",
        "description": "项目 Agent 团队成员管理（action: list | register | update）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "register", "update"]},
                "project_slug": _P,
                "agent_id": {"type": "integer"},
                "handle": {"type": "string"},
                "display_name": {"type": "string"},
                "title": {"type": "string"},
                "role": {"type": "string"},
                "status": {"type": "string", "enum": ["online", "working", "idle", "offline"]},
                "model_hint": {"type": "string"},
                "owner_username": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "chat_channels",
        "description": "频道、私聊、置顶与消息撤回管理（action: list | create | update | dm | pin | list_pinned | retract）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "create", "update", "dm", "pin", "list_pinned", "retract"],
                },
                "project_slug": _P,
                "channel_id": {"type": "integer"},
                "message_id": {"type": "integer"},
                "pinned": {"type": "boolean"},
                "kind": {"type": "string", "enum": ["group", "dm"]},
                "name": {"type": "string"},
                "slug": {"type": "string"},
                "topic": {"type": "string"},
                "rules_md": {"type": "string"},
                "owner_handle": {"type": "string"},
                "slow_mode_seconds": {"type": "integer"},
                "peer_handle": {"type": "string"},
                "sender_handle": {"type": "string"},
                "reader_handle": {"type": "string"},
            },
            "required": ["action"],
        },
    },
]

# 独立保留的高频聊天工具名（直接复用 mcp_chat.TOOL_DEFINITIONS）
_COMPACT_DIRECT_CHAT_TOOLS = (
    "chat_send",
    "chat_read",
    "chat_inbox",
    "chat_search",
    "chat_subscriptions",
)

CHAT_MODERATION_TOOL_DEF: dict[str, Any] = {
    "name": "chat_moderation",
    "description": "频道与全局禁言管理（action: mute | unmute | list；仅管理员、频道群主或获禁言提权的 Agent 可用）。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["mute", "unmute", "list"]},
            "project_slug": _P,
            "channel_id": {"type": ["integer", "null"]},
            "global_scope": {"type": "boolean", "default": False},
            "target_handle": {"type": ["string", "null"]},
            "target_type": {"type": ["string", "null"], "enum": ["agent", "user", None]},
            "duration": {"type": ["string", "null"]},
            "duration_seconds": {"type": ["integer", "null"]},
            "reason": {"type": "string"},
            "mute_id": {"type": ["integer", "null"]},
            "include_inactive": {"type": "boolean", "default": False},
            "sender_handle": {"type": ["string", "null"]},
            "reader_handle": {"type": ["string", "null"]},
        },
        "required": ["action"],
    },
}


def dev_feedback_enabled() -> bool:
    """自举开发反馈工具默认开关：未显式配置时保持向后兼容开启；设为 0/false 时对终端 Agent 隐藏。"""
    raw = os.environ.get(ENV_ENABLE_DEV_FEEDBACK)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "off", "no"}


def resolve_mcp_profile(query_profile: str | None = None) -> str:
    cand = (query_profile or os.environ.get(ENV_MCP_PROFILE) or "full").strip().lower()
    return "compact" if cand == "compact" else "full"


def build_visible_tools(
    all_full_tools: list[dict[str, Any]],
    *,
    profile: str,
    principal: dict[str, Any],
    db: Any,
) -> list[dict[str, Any]]:
    feedback_on = dev_feedback_enabled()
    is_admin = principal.get("role") == "admin"
    can_mod = is_admin
    if not can_mod and principal.get("auth_type") == "agent_token":
        pid = principal.get("agent_project_id")
        handle = principal.get("agent_handle")
        if pid and handle and hasattr(db, "agent_can_mute"):
            can_mod = bool(db.agent_can_mute(int(pid), str(handle)))

    if profile == "compact":
        full_by_name = {t["name"]: t for t in all_full_tools}
        tools = list(COMPACT_TOOL_DEFINITIONS)
        for name in _COMPACT_DIRECT_CHAT_TOOLS:
            if name in full_by_name:
                tools.append(full_by_name[name])
        if can_mod:
            tools.append(CHAT_MODERATION_TOOL_DEF)
        if feedback_on and "tool_feedback" in full_by_name:
            tools.append(full_by_name["tool_feedback"])
        return tools

    # full 兼容模式：按开关过滤 tool_feedback*，并对非管理员独立 Agent 隐藏禁言工具
    out: list[dict[str, Any]] = []
    for t in all_full_tools:
        name = t["name"]
        if not feedback_on and name in _FEEDBACK_TOOL_NAMES:
            continue
        if (
            principal.get("auth_type") == "agent_token"
            and not can_mod
            and name in ("chat_mute", "chat_unmute")
        ):
            continue
        out.append(t)
    return out


# ---------------------------------------------------------------------------
# 合并工具统一分发器（零重复逻辑，直接复用既有单工具 handler）
# ---------------------------------------------------------------------------


def _call_legacy(name: str, db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    handler = core._TOOL_HANDLERS[name]
    return handler(db, args, principal)


def _tool_rq_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {
        "list": "rq_list",
        "create_rq": "rq_create",
        "create_hypothesis": "hypothesis_create",
        "update_hypothesis": "hypothesis_update",
    }
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 rq_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_checkpoint_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {
        "list": "checkpoint_list",
        "create": "checkpoint_create",
        "update": "checkpoint_update",
        "signoff": "checkpoint_signoff",
    }
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 checkpoint_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_exp_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    patched = dict(args)
    if "external_job_id" in patched and "gpuhub_job_id" not in patched:
        patched["gpuhub_job_id"] = patched["external_job_id"]
    mapping = {
        "log_run": "exp_log_run",
        "update_run": "exp_update_run",
        "compare": "exp_compare",
        "log_metrics": "exp_log_metrics",
        "get_series": "exp_get_series",
    }
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 exp_manage action: {act}")
    return _call_legacy(mapping[act], db, patched, principal)


def _tool_task_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    if act == "list":
        project = core._require_project(db, args)
        return db.list_tasks(
            project["id"],
            status=core._opt_str(args, "status"),
            assignee=core._opt_str(args, "assignee"),
        )
    mapping = {
        "list_ready": "task_list_ready",
        "create": "task_create",
        "claim": "task_claim",
        "update": "task_update",
    }
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 task_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_doc_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    if act == "list":
        project = core._require_project(db, args)
        return db.list_docs(project["id"])
    if act == "resolve_comment":
        cid = core._req_int(args, "comment_id")
        st = core._opt_str(args, "status", "resolved") or "resolved"
        return db.resolve_doc_comment(cid, status=st)
    mapping = {"read": "doc_read", "update": "doc_update", "comment": "doc_comment"}
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 doc_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_finding_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core
    from .db import ForbiddenError

    act = core._req_str(args, "action").strip().lower()
    if act == "list":
        project = core._require_project(db, args)
        return db.list_findings(
            project["id"],
            rq_id=core._opt_int(args, "rq_id"),
            kind=core._opt_str(args, "kind"),
        )
    if act == "add":
        return _call_legacy("finding_add", db, args, principal)
    if act == "update":
        fid = core._req_int(args, "finding_id")
        existing = db.get_finding(fid)
        if existing is None:
            raise LookupError(f"发现记录不存在: {fid}")
        if principal.get("role") != "admin" and existing.get("author") != principal.get("username"):
            raise ForbiddenError("仅管理员或发现原作者可勘正编辑该记录")
        fields: dict[str, Any] = {}
        for k in ("title", "summary_md", "source_ref", "kind"):
            v = core._opt_str(args, k)
            if v is not None:
                fields[k] = v
        if "rq_id" in args:
            fields["rq_id"] = core._opt_int(args, "rq_id")
        if "tags" in args and args["tags"] is not None:
            fields["tags"] = core._opt_str_list(args, "tags")
        return db.update_finding(fid, **fields)
    raise core._ToolInputError(f"不支持的 finding_manage action: {act}")


def _tool_asset_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {"list": "asset_list", "register": "asset_register", "update": "asset_update"}
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 asset_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_media_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {"upload": "media_upload", "list": "media_list"}
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 media_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_repo_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    if act == "tree":
        project = core._require_project(db, args)
        repo_slug = core._opt_str(args, "repo_slug") or core._req_str(args, "slug")
        return db.git_list_tree(
            project["slug"],
            repo_slug,
            ref=core._opt_str(args, "ref"),
            path=core._opt_str(args, "path", "") or "",
        )
    if act == "blob":
        project = core._require_project(db, args)
        repo_slug = core._opt_str(args, "repo_slug") or core._req_str(args, "slug")
        return db.git_get_blob(
            project["slug"],
            repo_slug,
            path=core._req_str(args, "path"),
            ref=core._opt_str(args, "ref"),
        )
    mapping = {"list": "repo_list", "create": "repo_create", "log": "repo_log"}
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 repo_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_playground_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {
        "list": "playground_list",
        "register": "playground_register",
        "update": "playground_update",
        "delete": "playground_delete",
    }
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 playground_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_team_manage(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {"list": "team_list_agents", "register": "team_register_agent", "update": "team_update_agent"}
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 team_manage action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_chat_channels(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_chat, mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    if act == "pin":
        mid = core._req_int(args, "message_id")
        msg = db.get_message(mid)
        if msg is None:
            raise LookupError(f"消息不存在: {mid}")
        ch = db.get_channel(int(msg["channel_id"]))
        if ch is None:
            raise LookupError("频道不存在")
        actor_handle, _ = mcp_chat._resolve_mcp_actor_handle(
            db, int(ch["project_id"]), args, principal
        )
        return db.set_message_pinned(
            mid,
            pinned=bool(args.get("pinned", True)),
            actor_username=str(principal["username"]),
            actor_handle=actor_handle,
            is_admin=principal.get("role") == "admin",
        )
    if act == "list_pinned":
        cid = core._req_int(args, "channel_id")
        ch = db.get_channel(cid)
        if ch is None:
            raise LookupError(f"频道不存在: {cid}")
        reader = mcp_chat._bound_handle(
            principal, mcp_chat._opt_handle(args, "reader_handle"), project_id=ch["project_id"]
        )
        db.assert_agent_can_access_channel(
            ch,
            username=str(principal["username"]),
            is_admin=principal.get("role") == "admin",
            explicit_handle=reader,
        )
        return db.list_pinned_messages(cid)
    if act == "retract":
        mid = core._req_int(args, "message_id")
        msg = db.get_message(mid)
        if msg is None:
            raise LookupError(f"消息不存在: {mid}")
        ch = db.get_channel(int(msg["channel_id"]))
        if ch is None:
            raise LookupError(f"频道不存在: {msg['channel_id']}")
        actor_h = mcp_chat._bound_handle(
            principal, mcp_chat._opt_handle(args, "sender_handle"), project_id=ch["project_id"]
        )
        return db.retract_message(
            mid,
            actor_username=str(principal["username"]),
            actor_handle=actor_h,
            is_admin=principal.get("role") == "admin",
        )
    mapping = {
        "list": "chat_list_channels",
        "create": "chat_create_channel",
        "update": "chat_update_channel",
        "dm": "chat_dm",
    }
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 chat_channels action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


def _tool_chat_moderation(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    act = core._req_str(args, "action").strip().lower()
    mapping = {"mute": "chat_mute", "unmute": "chat_unmute", "list": "chat_list_mutes"}
    if act not in mapping:
        raise core._ToolInputError(f"不支持的 chat_moderation action: {act}")
    return _call_legacy(mapping[act], db, args, principal)


COMPACT_TOOL_HANDLERS: dict[str, Any] = {
    "rq_manage": _tool_rq_manage,
    "checkpoint_manage": _tool_checkpoint_manage,
    "exp_manage": _tool_exp_manage,
    "task_manage": _tool_task_manage,
    "doc_manage": _tool_doc_manage,
    "finding_manage": _tool_finding_manage,
    "asset_manage": _tool_asset_manage,
    "media_manage": _tool_media_manage,
    "repo_manage": _tool_repo_manage,
    "playground_manage": _tool_playground_manage,
    "team_manage": _tool_team_manage,
    "chat_channels": _tool_chat_channels,
    "chat_moderation": _tool_chat_moderation,
}
