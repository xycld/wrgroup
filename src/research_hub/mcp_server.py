"""Research Hub 原生 JSON-RPC 2.0 Streamable HTTP MCP 服务端。

严格遵循 CONTRACT.md 第 1、3.2、5、6、7 节契约：
- 导出 `create_mcp_router(get_db)`，提供 `POST ""` 与 `POST "/"` 双路径挂载（兼容 `/mcp` 与 `/mcp/`）；
- 处理标准 MCP JSON-RPC 2.0 方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`；
- 通过显式白名单路由全部 20 个科研、身份与工具反馈 MCP 工具并直接调用 `HubDB` 方法；
- 支持默认项目自动推断（`project_slug` 可省略）、`exp_update_run` 指标增量合并、报错自动附带反馈引导与 `task_claim` 阻塞 `unmet_deps`；
- 从 `request.state.principal` 读取当前认证身份，提供 `whoami()` 工具并按 7.2 节对所有写工具落实身份绑定与防冒充规则；
- 鉴权由主应用 `app.py` 统一以双轨恒定时间 Bearer Token 依赖保护。
"""

from __future__ import annotations

import contextvars
import dataclasses
import json
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from research_hub import __version__

if TYPE_CHECKING:
    from research_hub.db import HubDB

# v0.6：批处理上限与「批处理内」标记（chat_read 在批处理中不做阻塞等待）
MAX_BATCH_SIZE = 50
IN_MCP_BATCH: contextvars.ContextVar[bool] = contextvars.ContextVar("rh_mcp_in_batch", default=False)

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION: str = "2025-03-26"

SERVER_INSTRUCTIONS: str = (
    "Research Hub 是面向 AI Research 团队的轻量内网科研协作中心。"
    "可随时零参数调用 whoami() 查看当前 Token 身份；所有写操作署名默认按当前认证身份自动绑定（member/agent 身份由服务端防冒充强制锁定）。"
    "所有带 project_slug 的工具均支持省略该参数（自动按 RESEARCH_HUB_DEFAULT_PROJECT 或单项目推断），"
    "建议会话开始直接零参数调用 lab_brief() 获取项目全貌（含当前活跃科研闸门 active_checkpoint 与 program 研究宪章），"
    "用 checkpoint_list / checkpoint_update / checkpoint_signoff 推进阶段闸门，通过 task_list_ready() / task_claim / task_update 推进任务，"
    "通过 exp_log_run / exp_update_run（默认增量合并 metrics）/ exp_log_metrics / media_upload / exp_compare() 记录、可视化与对比实验，"
    "需要提供人机对弈或模型交互 Demo（如在线打麻将）时，可本地起服务并用 playground_register 挂到 Playground，全队直接走 8770 体验，"
    "多人/多 Agent 协同提交代码可使用内置托管 Git 仓库（repo_list / repo_create / repo_log，直接 git clone/pull/push 到 /git/<project>/<repo>.git），"
    "更新共享 Spec 前先调用 doc_read 并传入 expected_version 避免乐观锁覆盖冲突；"
    "发言前务必遵守目标频道的群规 rules_md（建群由建群 Agent 决定群主 owner_handle，群主可用 chat_update_channel 管理群规与转让群主）；"
    "可使用 chat_subscriptions（或 `rh channel sub`）自主决定关注哪些频道的消息与提醒（支持按频道设为 all / mentions / mute，或一键只关注指定频道并降噪其余群）；"
    "每次完成本轮发言或等待队友/人类回复时，不要直接空闲停机，务必在后台挂起 `rh watch-chat <project_slug> --as <handle>`（唤醒打印后默认自动推进该 handle 已读游标，自动遵循频道关注偏好，也可加 `--channels general,xxx` 临时限定频道；只看 @ 提及加 `--mentions`，只看不标已读加 `--no-mark-read`；或长轮询 `/api/projects/<slug>/chat/inbox?wait=25&mark_read=true&reader_handle=<handle>`），处理完新消息后再重新挂起；"
    "多 Agent 账号联用 `watch-chat` / `chat_inbox` 与 `chat_read` 读取私聊（dm）时，务必始终显式传入同一 `--as <handle>` / `reader_handle=\"<handle>\"`（漏传会返回 403 forbidden 以保持私聊权限隔离）；"
    "若遇到任何工具缺陷或使用不便，直接调用 tool_feedback(title=...) 一键上报即可唤醒常驻修复工程师。"
)

FEEDBACK_ERROR_HINT: str = (
    "如怀疑是工具缺陷或使用不便，请调用 tool_feedback(title=..., tool_name=...) 上报，常驻修复工程师会立刻响应。"
)


class _ToolInputError(ValueError):
    """MCP 工具入参校验失败（转为 MCP isError=true 响应）。"""


class _TaskBlockedError(ValueError):
    """任务因前置依赖未完成或 blocked 状态无法认领。"""

    def __init__(self, task_id: int, unmet_deps: list[int], message: str) -> None:
        self.task_id = task_id
        self.unmet_deps = unmet_deps
        super().__init__(message)


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_success(payload: Any) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "isError": False,
    }


def _tool_error(payload: dict[str, Any]) -> dict[str, Any]:
    from .mcp_compact import dev_feedback_enabled

    enriched = dict(payload)
    if dev_feedback_enabled():
        enriched.setdefault("hint", FEEDBACK_ERROR_HINT)
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(enriched, ensure_ascii=False),
            }
        ],
        "isError": True,
    }


# ---------------------------------------------------------------------------
# 参数安全提取辅助（严格区分 bool 与 int，避免隐式类型转换）
# ---------------------------------------------------------------------------


def _req_str(args: dict[str, Any], key: str, *, allow_empty: bool = False) -> str:
    val = args.get(key)
    if not isinstance(val, str):
        raise _ToolInputError(f"参数 {key} 必须为字符串")
    if not allow_empty and not val.strip():
        raise _ToolInputError(f"参数 {key} 不能为空")
    return val


def _opt_str(args: dict[str, Any], key: str, default: str | None = None) -> str | None:
    if key not in args or args[key] is None:
        return default
    val = args[key]
    if not isinstance(val, str):
        raise _ToolInputError(f"参数 {key} 必须为字符串")
    return val


def _req_int(args: dict[str, Any], key: str) -> int:
    val = args.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise _ToolInputError(f"参数 {key} 必须为整数")
    return val


def _opt_int(args: dict[str, Any], key: str) -> int | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, int) or isinstance(val, bool):
        raise _ToolInputError(f"参数 {key} 必须为整数")
    return val


def _opt_int_default(args: dict[str, Any], key: str, default: int) -> int:
    val = _opt_int(args, key)
    return default if val is None else val


def _opt_dict(args: dict[str, Any], key: str) -> dict[str, Any] | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, dict):
        raise _ToolInputError(f"参数 {key} 必须为 JSON 对象")
    return val


def _opt_str_list(args: dict[str, Any], key: str) -> list[str] | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise _ToolInputError(f"参数 {key} 必须为字符串数组")
    return val


def _opt_bool(
    args: dict[str, Any], key: str, default: bool | None = None
) -> bool | None:
    if key not in args or args[key] is None:
        return default
    val = args[key]
    if not isinstance(val, bool):
        raise _ToolInputError(f"参数 {key} 必须为布尔值")
    return val


def _opt_int_list(args: dict[str, Any], key: str) -> list[int] | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) for item in val
    ):
        raise _ToolInputError(f"参数 {key} 必须为整数数组")
    return val


def _resolve_project_slug(db: HubDB, args: dict[str, Any]) -> str:
    raw = _opt_str(args, "project_slug")
    cleaned = raw.strip() if raw is not None else None
    return db.resolve_project_slug(cleaned or None)


def _require_project(db: HubDB, args: dict[str, Any]) -> dict[str, Any]:
    slug = _resolve_project_slug(db, args)
    project = db.get_project_by_slug(slug)
    if project is None:
        raise LookupError(f"项目不存在: {slug}")
    return project


def _lookup_task_unmet_deps(db: HubDB, task_id: int) -> list[int]:
    getter = getattr(db, "get_task", None)
    if callable(getter):
        task = getter(task_id)
        if isinstance(task, dict):
            return [int(d) for d in task.get("unmet_deps", [])]
    for project in db.list_projects():
        for task in db.list_tasks(project["id"]):
            if task["id"] == task_id:
                return [int(d) for d in task.get("unmet_deps", [])]
    return []


_PRINCIPAL_FIELDS: tuple[str, ...] = (
    "user_id",
    "username",
    "display_name",
    "role",
    "auth_type",
    "token_id",
    "token_label",
)


def _normalize_principal(raw: Any) -> dict[str, Any] | None:
    """将 request.state.principal（dict / dataclass / Pydantic）规范化为白名单字典。"""
    if raw is None:
        return None
    if isinstance(raw, dict):
        data = raw
    elif hasattr(raw, "model_dump") and callable(raw.model_dump):
        data = raw.model_dump()
    elif dataclasses.is_dataclass(raw) and not isinstance(raw, type):
        data = dataclasses.asdict(raw)
    else:
        data = {k: getattr(raw, k, None) for k in _PRINCIPAL_FIELDS}

    username = data.get("username")
    role = data.get("role")
    if not isinstance(username, str) or not username.strip():
        return None
    if not isinstance(role, str) or not role.strip():
        return None

    return {
        "user_id": data.get("user_id"),
        "username": username,
        "display_name": str(data.get("display_name") or ""),
        "role": role,
        "auth_type": str(data.get("auth_type") or ""),
        "token_id": data.get("token_id"),
        "token_label": str(data.get("token_label") or ""),
    }


def _resolve_actor(
    args: dict[str, Any],
    key: str,
    principal: dict[str, Any],
) -> str:
    """按 CONTRACT.md 第 7.2 节解析写操作署名：
    - member / agent 个人 Token：服务端强制绑定 principal['username']（防止冒充他人）；
    - admin（含 Root Token）：显式传入非空字符串时保留，否则默认 principal['username']。
    """
    raw = _opt_str(args, key)
    username = str(principal["username"])
    if principal.get("role") != "admin":
        return username
    if raw is not None and raw.strip():
        return raw.strip()
    return username


# ---------------------------------------------------------------------------
# 全部科研、身份与反馈 MCP 工具 JSON Schema 定义（严格对齐 CONTRACT.md 第 5、6、7 节）
# ---------------------------------------------------------------------------


def _project_slug_prop() -> dict[str, Any]:
    return {
        "type": ["string", "null"],
        "description": "项目标识（slug），可省略（优先取 RESEARCH_HUB_DEFAULT_PROJECT，单项目时自动推断）",
    }


def _actor_prop(label: str) -> dict[str, Any]:
    return {
        "type": ["string", "null"],
        "description": f"{label}（可省略；member/agent 身份由服务端强制绑定为当前登录用户名，admin 省略时默认当前用户名、显式传非空值时保留）",
    }


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "whoami",
        "description": "返回当前 Bearer Token 对应的认证身份信息（user_id、username、display_name、role、auth_type、token_id、token_label；零参数直出）。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "lab_brief",
        "description": "获取项目一站式科研简报：项目概览、RQ 与假设树、实验对照摘要、可认领 Ready 任务、待评审 Review 任务、文档与未解决批注数、最新 10 条发现与待处理反馈数（支持零参数调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
            },
            "required": [],
        },
    },
    {
        "name": "rq_list",
        "description": "列出指定项目的全部研究问题（RQ）及其挂载的假设树（hypotheses）（支持零参数调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
            },
            "required": [],
        },
    },
    {
        "name": "rq_create",
        "description": "在指定项目下创建一条新的研究问题（RQ）（project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "code": {"type": "string", "description": "研究问题编号，如 RQ-1"},
                "title": {"type": "string", "description": "研究问题标题"},
                "description": {"type": "string", "description": "详细背景与评测边界", "default": ""},
                "status": {
                    "type": "string",
                    "enum": ["open", "active", "answered", "parked"],
                    "description": "问题状态，默认 open",
                    "default": "open",
                },
                "created_by": _actor_prop("创建者标识"),
            },
            "required": ["code", "title"],
        },
    },
    {
        "name": "hypothesis_create",
        "description": "在指定研究问题（rq_id）下创建一条可证伪假设（project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "rq_id": {"type": "integer", "description": "所属研究问题 ID"},
                "code": {"type": "string", "description": "假设编号，如 H-1.1"},
                "statement": {"type": "string", "description": "假设陈述"},
                "prediction": {"type": "string", "description": "实验前可观测预测", "default": ""},
                "status": {
                    "type": "string",
                    "enum": ["open", "testing", "supported", "refuted", "inconclusive"],
                    "description": "假设状态，默认 open",
                    "default": "open",
                },
                "falsification_criteria": {"type": "string", "description": "实验前预注册的证伪标准（什么结果出现即判定假设不成立）", "default": ""},
                "confidence": {"type": "integer", "minimum": 0, "maximum": 100, "description": "当前置信度 0..100，默认 50", "default": 50},
                "critique": {"type": "string", "description": "反方质疑 / 混杂因素 / Red-team 挑刺", "default": ""},
                "updated_by": _actor_prop("更新者标识"),
            },
            "required": ["rq_id", "code", "statement"],
        },
    },
    {
        "name": "hypothesis_update",
        "description": "更新假设验证状态、证据摘要与关联实验 run ID 列表。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hyp_id": {"type": "integer", "description": "假设 ID"},
                "status": {
                    "type": "string",
                    "enum": ["open", "testing", "supported", "refuted", "inconclusive"],
                    "description": "新状态",
                },
                "evidence_summary": {"type": "string", "description": "实证结论摘要"},
                "evidence_run_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "支撑或反驳该假设的实验 run ID 列表",
                },
                "statement": {"type": "string", "description": "修订后的假设陈述"},
                "prediction": {"type": "string", "description": "修订后的预测"},
                "falsification_criteria": {"type": "string", "description": "预注册证伪标准"},
                "confidence": {"type": "integer", "minimum": 0, "maximum": 100, "description": "置信度 0..100"},
                "critique": {"type": "string", "description": "反方质疑 / 混杂因素"},
                "updated_by": _actor_prop("更新者标识"),
            },
            "required": ["hyp_id"],
        },
    },
    {
        "name": "exp_log_run",
        "description": "登记一条实验运行记录（含分组、超参配置、gpuhub_job_id、初始指标与产物路径；project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "name": {"type": "string", "description": "实验名称"},
                "exp_group": {"type": "string", "description": "实验分组，如 Exp A / Exp C / Exp D", "default": ""},
                "hypothesis_id": {"type": ["integer", "null"], "description": "关联假设 ID"},
                "config": {"type": "object", "description": "超参与模型配置字典"},
                "git_commit": {"type": "string", "description": "代码 Git Commit SHA", "default": ""},
                "gpuhub_job_id": {"type": ["integer", "null"], "description": "gpuhub 作业 ID"},
                "status": {
                    "type": "string",
                    "enum": ["planned", "queued", "running", "succeeded", "failed"],
                    "description": "实验状态，默认 planned",
                    "default": "planned",
                },
                "metrics": {"type": "object", "description": "实验指标字典（数值或字符串）"},
                "artifact_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "配置、检查点或报告产物路径列表",
                },
                "notes": {"type": "string", "description": "实验备注", "default": ""},
                "parent_run_id": {"type": ["integer", "null"], "description": "父 run ID（同项目，实验树谱系）"},
                "delta_summary": {"type": "string", "description": "相对父 run 只改动了哪一件事"},
                "seed": {"type": ["integer", "null"], "description": "随机种子"},
                "verdict": {"type": "string", "enum": ["pending", "keep", "discard", "crash", "inconclusive"], "description": "裁决：pending/keep/discard/crash/inconclusive"},
                "verdict_reason": {"type": "string", "description": "裁决理由"},
                "created_by": _actor_prop("创建者标识"),
            },
            "required": ["name"],
        },
    },
    {
        "name": "exp_update_run",
        "description": "更新已有实验运行记录的状态、gpuhub_job_id、指标（默认增量合并保留旧指标）、产物路径或备注。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "实验 run ID"},
                "status": {
                    "type": "string",
                    "enum": ["planned", "queued", "running", "succeeded", "failed"],
                    "description": "实验状态",
                },
                "hypothesis_id": {"type": ["integer", "null"], "description": "关联假设 ID（传 null 可清空）"},
                "gpuhub_job_id": {"type": ["integer", "null"], "description": "gpuhub 作业 ID（传 null 可清空）"},
                "metrics": {"type": "object", "description": "指标字典（默认与已有指标增量合并）"},
                "merge_metrics": {
                    "type": "boolean",
                    "description": "是否将 metrics 与已有指标浅合并（默认 true；传 false 全量替换）",
                    "default": True,
                },
                "artifact_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "产物路径列表",
                },
                "notes": {"type": "string", "description": "备注"},
                "config": {"type": "object", "description": "更新后的配置字典"},
                "git_commit": {"type": "string", "description": "更新后的 Git Commit SHA"},
                "parent_run_id": {"type": ["integer", "null"], "description": "父 run ID（同项目，实验树谱系；传 null 可清空）"},
                "delta_summary": {"type": "string", "description": "相对父 run 只改动了哪一件事"},
                "seed": {"type": ["integer", "null"], "description": "随机种子（传 null 可清空）"},
                "verdict": {"type": "string", "enum": ["pending", "keep", "discard", "crash", "inconclusive"], "description": "裁决：pending/keep/discard/crash/inconclusive"},
                "verdict_reason": {"type": "string", "description": "裁决理由"},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "exp_compare",
        "description": "横向对比项目内（或指定假设/run_ids）实验矩阵，返回 runs、metric_keys、best_by_metric 与按 exp_group 聚合的多 seed 统计 grouped_by_exp_group（n/mean/std/min/max；支持零参数调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "hypothesis_id": {"type": ["integer", "null"], "description": "按假设 ID 过滤（可选）"},
                "run_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "限定对比的 run ID 列表（可选）",
                },
            },
            "required": [],
        },
    },
    {
        "name": "task_list_ready",
        "description": "查询指定项目中当前可执行（status=todo 且前置依赖已全部 done）的任务列表（支持零参数调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
            },
            "required": [],
        },
    },
    {
        "name": "task_create",
        "description": "在指定项目任务板中创建一条新任务（支持文件归属边界与前置依赖 depends_on；project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "title": {"type": "string", "description": "任务标题"},
                "description": {"type": "string", "description": "任务描述与验收标准", "default": ""},
                "rq_id": {"type": ["integer", "null"], "description": "关联研究问题 ID"},
                "priority": {
                    "type": "string",
                    "enum": ["p0", "p1", "p2"],
                    "description": "优先级，默认 p1",
                    "default": "p1",
                },
                "assignee": {"type": "string", "description": "初始负责人", "default": ""},
                "reviewer": {"type": "string", "description": "评审人", "default": ""},
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "任务涉及文件边界列表",
                },
                "depends_on": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "前置阻塞任务 ID 列表",
                },
                "created_by": _actor_prop("创建者标识"),
            },
            "required": ["title"],
        },
    },
    {
        "name": "task_claim",
        "description": "认领一条 todo 且未阻塞的任务（自动转为 doing；assignee 可省略并自动按当前认证身份绑定；若存在未完成前置依赖将拒绝并返回 unmet_deps）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "任务 ID"},
                "assignee": _actor_prop("认领人标识"),
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "task_update",
        "description": "更新任务状态、负责人、评审人、评审意见或元数据。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "任务 ID"},
                "rq_id": {"type": ["integer", "null"], "description": "关联研究问题 ID（传 null 可清空）"},
                "status": {
                    "type": "string",
                    "enum": ["todo", "doing", "review", "done", "blocked"],
                    "description": "目标状态",
                },
                "assignee": {"type": "string", "description": "负责人"},
                "reviewer": {"type": "string", "description": "评审人"},
                "review_note": {"type": "string", "description": "评审意见或交接备注"},
                "priority": {
                    "type": "string",
                    "enum": ["p0", "p1", "p2"],
                    "description": "优先级",
                },
                "title": {"type": "string", "description": "任务标题"},
                "description": {"type": "string", "description": "任务描述"},
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "文件边界列表",
                },
                "depends_on": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "前置依赖任务 ID 列表",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "doc_read",
        "description": (
            "读取指定项目下的共享 Markdown 文档、当前版本号及侧边批注（project_slug 可省略）。"
            "默认返回全文并附带目录 outline、total_lines 与 total_chars；"
            "面对长文档（如 1 万字以上的 Spec）推荐先传 outline_only=true 只拉目录，再用 section='标题关键词' 或 start_line/end_line 分段按需读取，大幅节省上下文。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "doc_slug": {"type": "string", "description": "文档标识（slug），如 spec-v1"},
                "outline_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时仅返回文档目录 outline、字数/行数与批注，不返回正文（适合先摸清长文档结构）",
                },
                "section": {
                    "type": ["string", "null"],
                    "description": "按 Markdown 标题（精确或子串，忽略大小写）仅读取该章节及其子章节内容",
                },
                "start_line": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "description": "按 1-based 行号范围读取的起始行（闭区间，可与 end_line 配合分段读）",
                },
                "end_line": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "description": "按 1-based 行号范围读取的结束行（闭区间，省略则读到文档末尾）",
                },
            },
            "required": ["doc_slug"],
        },
    },
    {
        "name": "doc_update",
        "description": "创建或更新共享 Markdown 文档（支持 expected_version 乐观锁防并发覆盖；project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "doc_slug": {"type": "string", "description": "文档标识（slug）"},
                "title": {"type": "string", "description": "文档标题"},
                "content_md": {"type": "string", "description": "Markdown 正文"},
                "expected_version": {
                    "type": ["integer", "null"],
                    "description": "期望当前版本号（乐观锁校验，冲突将报错）",
                },
                "updated_by": _actor_prop("更新者标识"),
            },
            "required": ["doc_slug", "title", "content_md"],
        },
    },
    {
        "name": "doc_comment",
        "description": "在指定文档上新增一条侧边评审批注（可附带引用锚点文本；author 可省略并按当前认证身份绑定）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "integer", "description": "文档 ID"},
                "body": {"type": "string", "description": "批注内容"},
                "author": _actor_prop("批注作者"),
                "anchor_quote": {"type": "string", "description": "引用的原文片段（可选）", "default": ""},
            },
            "required": ["doc_id", "body"],
        },
    },
    {
        "name": "finding_add",
        "description": "向项目发现录新增一条实证发现、踩坑结论或数据核验记录（project_slug 与 author 均可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "title": {"type": "string", "description": "发现标题"},
                "summary_md": {"type": "string", "description": "发现详情（Markdown）"},
                "author": _actor_prop("记录作者"),
                "rq_id": {"type": ["integer", "null"], "description": "关联研究问题 ID"},
                "source_ref": {"type": "string", "description": "来源引用（文件路径、实验名或提交号）", "default": ""},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "标签列表",
                },
                "kind": {
                    "type": "string",
                    "enum": ["observation", "postmortem", "pivot", "literature"],
                    "description": "发现分类：observation 实证观察 / postmortem 失败验尸 / pivot 方向转向 / literature 文献要点（默认 observation）",
                    "default": "observation",
                },
            },
            "required": ["title", "summary_md"],
        },
    },
    {
        "name": "tool_feedback",
        "description": "一键上报 Research Hub 工具缺陷、易用性问题或阻塞故障（仅 title 必填），入库后毫秒级唤醒常驻修复工程师响应。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "简明问题标题（唯一必填项）"},
                "tool_name": {"type": "string", "description": "涉及工具名或接口路径，如 exp_update_run", "default": ""},
                "description": {"type": "string", "description": "详细现象、预期行为与上下文", "default": ""},
                "severity": {
                    "type": "string",
                    "enum": ["blocker", "bug", "ux", "feature"],
                    "description": "严重级别，默认 bug",
                    "default": "bug",
                },
                "repro_payload": {
                    "type": ["object", "null"],
                    "description": "复现该问题时的入参或最小上下文（JSON 对象）",
                },
                "reporter": _actor_prop("上报者标识"),
                "project_slug": {
                    "type": ["string", "null"],
                    "description": "关联项目标识（可选，默认空字符串）",
                    "default": "",
                },
            },
            "required": ["title"],
        },
    },
    {
        "name": "tool_feedback_list",
        "description": "查询工具问题反馈列表（默认仅返回 open 待处理项；传 status=null 或 'all' 查看全部）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": ["string", "null"],
                    "description": "按状态筛选：open|fixing|fixed|wontfix，或传 null/'all' 查看全部，默认 open",
                    "default": "open",
                },
                "severity": {
                    "type": ["string", "null"],
                    "description": "按严重级别筛选：blocker|bug|ux|feature",
                },
                "project_slug": {
                    "type": ["string", "null"],
                    "description": "按关联项目 slug 筛选",
                },
            },
            "required": [],
        },
    },
    {
        "name": "tool_feedback_update",
        "description": "更新工具问题反馈状态、接单修复工程师、修复提交号与结单说明（切至 fixed/wontfix 自动写入 resolved_at）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "feedback_id": {"type": "integer", "description": "反馈记录 ID"},
                "status": {
                    "type": "string",
                    "enum": ["open", "fixing", "fixed", "wontfix"],
                    "description": "目标状态",
                },
                "assigned_to": {"type": "string", "description": "接单修复工程师标识，如 oncall"},
                "fix_commit": {"type": "string", "description": "修复提交 Git Commit SHA"},
                "resolution_note": {"type": "string", "description": "根因分析、修复与回归验证说明"},
            },
            "required": ["feedback_id"],
        },
    },
    {
        "name": "checkpoint_list",
        "description": "列出项目科研阶段闸门（Checkpoints），含验收项、passed_count/total_count 进度与拍板记录（project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "status": {"type": ["string", "null"], "enum": ["upcoming", "active", "awaiting_signoff", "passed", "pivoted"] + [None], "description": "按状态过滤（可选）"},
            },
            "required": [],
        },
    },
    {
        "name": "checkpoint_create",
        "description": "新建科研阶段闸门（里程碑检查点），可附验收项 gate_criteria 与关联 RQ / run（project_slug 可省略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _project_slug_prop(),
                "code": {"type": "string", "description": "闸门编号，如 CP-1（项目内唯一）"},
                "title": {"type": "string", "description": "闸门标题"},
                "stage": {"type": "string", "description": "所属阶段", "default": ""},
                "description": {"type": "string", "description": "闸门说明", "default": ""},
                "gate_criteria": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "验收项 ID（省略自动生成 c1/c2...）"},
                            "item": {"type": "string", "description": "验收标准"},
                            "passed": {"type": "boolean", "description": "是否已达成", "default": False},
                            "evidence_ref": {"type": "string", "description": "证据引用（run ID、文件路径、提交号或链接）", "default": ""},
                        },
                        "required": ["item"],
                    },
                    "description": "闸门验收项列表（更新时整体替换）",
                },
                "status": {"type": "string", "enum": ["upcoming", "active", "awaiting_signoff"], "description": "初始状态，默认 upcoming", "default": "upcoming"},
                "linked_rq_ids": {"type": "array", "items": {"type": "integer"}, "description": "关联研究问题 ID"},
                "linked_run_ids": {"type": "array", "items": {"type": "integer"}, "description": "关联实验 run ID"},
                "created_by": _actor_prop("创建者标识"),
            },
            "required": ["code", "title"],
        },
    },
    {
        "name": "checkpoint_update",
        "description": "更新闸门内容、验收项勾选与证据或推进状态（upcoming/active/awaiting_signoff）；passed/pivoted 终态须用 checkpoint_signoff 拍板。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cp_id": {"type": "integer", "description": "闸门 ID"},
                "code": {"type": "string", "description": "闸门编号"},
                "title": {"type": "string", "description": "闸门标题"},
                "stage": {"type": "string", "description": "所属阶段"},
                "description": {"type": "string", "description": "闸门说明"},
                "gate_criteria": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "验收项 ID（省略自动生成 c1/c2...）"},
                            "item": {"type": "string", "description": "验收标准"},
                            "passed": {"type": "boolean", "description": "是否已达成", "default": False},
                            "evidence_ref": {"type": "string", "description": "证据引用（run ID、文件路径、提交号或链接）", "default": ""},
                        },
                        "required": ["item"],
                    },
                    "description": "闸门验收项列表（更新时整体替换）",
                },
                "status": {"type": "string", "enum": ["upcoming", "active", "awaiting_signoff"], "description": "推进状态"},
                "decision_note": {"type": "string", "description": "决策说明"},
                "linked_rq_ids": {"type": "array", "items": {"type": "integer"}, "description": "关联研究问题 ID（整体替换）"},
                "linked_run_ids": {"type": "array", "items": {"type": "integer"}, "description": "关联实验 run ID（整体替换）"},
            },
            "required": ["cp_id"],
        },
    },
    {
        "name": "checkpoint_signoff",
        "description": "对闸门拍板：passed（Go，放行进入下一阶段）或 pivoted（Pivot，转向），自动记录签署人与时间。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cp_id": {"type": "integer", "description": "闸门 ID"},
                "status": {"type": "string", "enum": ["passed", "pivoted"], "description": "拍板结论"},
                "decision_note": {"type": "string", "description": "决策说明", "default": ""},
                "signed_off_by": _actor_prop("签署人"),
            },
            "required": ["cp_id", "status"],
        },
    },
]


# ---------------------------------------------------------------------------
# 工具执行器实现
# ---------------------------------------------------------------------------


def _tool_whoami(
    _db: HubDB,
    _args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    return dict(principal)


def _tool_lab_brief(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    project_slug = _resolve_project_slug(db, args)
    compact = bool(args.get("compact", False))
    max_best = _opt_int_default(args, "max_best_metrics", 12)
    brief = db.get_lab_brief(
        project_slug,
        compact=compact,
        max_best_metrics=max(1, min(max_best, 200)),
    )
    if brief is None:
        raise LookupError(f"项目不存在: {project_slug}")
    return brief


def _tool_rq_list(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    return db.list_rqs(project["id"])


def _tool_rq_create(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    status = _opt_str(args, "status")
    return db.create_rq(
        project["id"],
        code=_req_str(args, "code"),
        title=_req_str(args, "title"),
        description=_opt_str(args, "description", "") or "",
        status="open" if status is None else status,
        created_by=_resolve_actor(args, "created_by", principal),
    )


def _tool_hypothesis_create(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    status = _opt_str(args, "status")
    return db.create_hypothesis(
        project["id"],
        rq_id=_req_int(args, "rq_id"),
        code=_req_str(args, "code"),
        statement=_req_str(args, "statement"),
        prediction=_opt_str(args, "prediction", "") or "",
        status="open" if status is None else status,
        updated_by=_resolve_actor(args, "updated_by", principal),
        falsification_criteria=_opt_str(args, "falsification_criteria", "") or "",
        confidence=_opt_int_default(args, "confidence", 50),
        critique=_opt_str(args, "critique", "") or "",
    )


def _tool_hypothesis_update(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    hyp_id = _req_int(args, "hyp_id")
    fields: dict[str, Any] = {}
    for key in (
        "status",
        "evidence_summary",
        "statement",
        "prediction",
        "falsification_criteria",
        "critique",
    ):
        val = _opt_str(args, key)
        if val is not None:
            fields[key] = val
    confidence = _opt_int(args, "confidence")
    if confidence is not None:
        fields["confidence"] = confidence
    evidence_run_ids = _opt_int_list(args, "evidence_run_ids")
    if evidence_run_ids is not None:
        fields["evidence_run_ids"] = evidence_run_ids
    fields["updated_by"] = _resolve_actor(args, "updated_by", principal)
    updated = db.update_hypothesis(hyp_id, **fields)
    if updated is None:
        raise LookupError(f"假设不存在: {hyp_id}")
    return updated


def _tool_exp_log_run(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    status = _opt_str(args, "status")
    return db.create_run(
        project["id"],
        name=_req_str(args, "name"),
        exp_group=_opt_str(args, "exp_group", "") or "",
        hypothesis_id=_opt_int(args, "hypothesis_id"),
        config=_opt_dict(args, "config"),
        git_commit=_opt_str(args, "git_commit", "") or "",
        gpuhub_job_id=_opt_int(args, "gpuhub_job_id"),
        status="planned" if status is None else status,
        metrics=_opt_dict(args, "metrics"),
        artifact_paths=_opt_str_list(args, "artifact_paths"),
        notes=_opt_str(args, "notes", "") or "",
        created_by=_resolve_actor(args, "created_by", principal),
        parent_run_id=_opt_int(args, "parent_run_id"),
        delta_summary=_opt_str(args, "delta_summary", "") or "",
        seed=_opt_int(args, "seed"),
        verdict=_opt_str(args, "verdict", "pending") or "pending",
        verdict_reason=_opt_str(args, "verdict_reason", "") or "",
    )


def _tool_exp_update_run(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    run_id = _req_int(args, "run_id")
    fields: dict[str, Any] = {}
    for key in ("status", "notes", "git_commit", "delta_summary", "verdict", "verdict_reason"):
        val = _opt_str(args, key)
        if val is not None:
            fields[key] = val
    # 显式传 null 即清空（与 REST PATCH 语义一致）
    for key in ("gpuhub_job_id", "hypothesis_id", "parent_run_id", "seed"):
        if key in args:
            fields[key] = _opt_int(args, key)
    for key in ("metrics", "config"):
        val_dict = _opt_dict(args, key)
        if val_dict is not None:
            fields[key] = val_dict
    artifact_paths = _opt_str_list(args, "artifact_paths")
    if artifact_paths is not None:
        fields["artifact_paths"] = artifact_paths
    merge_metrics = _opt_bool(args, "merge_metrics", True)
    assert merge_metrics is not None
    updated = db.update_run(run_id, merge_metrics=merge_metrics, **fields)
    if updated is None:
        raise LookupError(f"实验记录不存在: {run_id}")
    return updated


def _tool_exp_compare(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    return db.compare_runs(
        project["id"],
        hypothesis_id=_opt_int(args, "hypothesis_id"),
        run_ids=_opt_int_list(args, "run_ids"),
    )


def _tool_task_list_ready(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    return db.list_tasks(project["id"], ready_only=True)


def _tool_task_create(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    priority = _opt_str(args, "priority")
    return db.create_task(
        project["id"],
        title=_req_str(args, "title"),
        description=_opt_str(args, "description", "") or "",
        rq_id=_opt_int(args, "rq_id"),
        priority="p1" if priority is None else priority,
        assignee=_opt_str(args, "assignee", "") or "",
        reviewer=_opt_str(args, "reviewer", "") or "",
        files=_opt_str_list(args, "files"),
        depends_on=_opt_int_list(args, "depends_on"),
        created_by=_resolve_actor(args, "created_by", principal),
    )


def _tool_task_claim(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    task_id = _req_int(args, "task_id")
    assignee = _resolve_actor(args, "assignee", principal)
    try:
        claimed = db.claim_task(task_id, assignee)
    except ValueError as exc:
        msg = str(exc)
        if msg == "task_blocked" or msg.startswith("task_blocked"):
            raw_unmet = getattr(exc, "unmet_deps", None)
            if isinstance(raw_unmet, list):
                unmet_deps = [int(d) for d in raw_unmet]
            else:
                unmet_deps = _lookup_task_unmet_deps(db, task_id)
            detail = (
                f"任务 #{task_id} 被未完成前置依赖阻塞，unmet_deps={unmet_deps}"
                if unmet_deps
                else f"任务 #{task_id} 当前处于 blocked 状态，无法认领"
            )
            raise _TaskBlockedError(task_id, unmet_deps, detail) from exc
        raise
    if claimed is None:
        raise LookupError(f"任务不存在: {task_id}")
    return claimed


def _tool_task_update(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    task_id = _req_int(args, "task_id")
    fields: dict[str, Any] = {}
    for key in ("status", "assignee", "reviewer", "review_note", "priority", "title", "description"):
        val = _opt_str(args, key)
        if val is not None:
            fields[key] = val
    if "rq_id" in args:
        fields["rq_id"] = _opt_int(args, "rq_id")
    files = _opt_str_list(args, "files")
    if files is not None:
        fields["files"] = files
    depends_on = _opt_int_list(args, "depends_on")
    if depends_on is not None:
        fields["depends_on"] = depends_on
    updated = db.update_task(task_id, **fields)
    if updated is None:
        raise LookupError(f"任务不存在: {task_id}")
    return updated


_MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MD_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _parse_markdown_outline(content_md: str) -> list[dict[str, Any]]:
    """解析 Markdown 标题目录（跳过围栏代码块内的 # 注释），返回 1-based 起止行区间。"""
    lines = content_md.splitlines()
    total = len(lines)
    headings: list[dict[str, Any]] = []
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, start=1):
        m_fence = _MD_FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            ch = marker[0]
            if not fence_char:
                fence_char = ch
                fence_len = len(marker)
            elif ch == fence_char and len(marker) >= fence_len and not line[m_fence.end() :].strip():
                fence_char = ""
                fence_len = 0
            continue
        if fence_char:
            continue
        m_head = _MD_HEADING_RE.match(line)
        if m_head:
            headings.append(
                {
                    "level": len(m_head.group(1)),
                    "title": m_head.group(2).strip(),
                    "start_line": idx,
                    "end_line": total,
                }
            )
    for i, item in enumerate(headings):
        cur_level = int(item["level"])
        for nxt in headings[i + 1 :]:
            if int(nxt["level"]) <= cur_level:
                item["end_line"] = int(nxt["start_line"]) - 1
                break
    return headings


def _tool_doc_read(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    doc_slug = _req_str(args, "doc_slug")
    outline_only = bool(args.get("outline_only", False))
    section = _opt_str(args, "section")
    section_clean = section.strip() if section is not None else ""
    start_line = _opt_int(args, "start_line")
    end_line = _opt_int(args, "end_line")

    if outline_only and (section_clean or start_line is not None or end_line is not None):
        raise _ToolInputError("outline_only 不能与 section 或 start_line/end_line 同时使用")
    if section_clean and (start_line is not None or end_line is not None):
        raise _ToolInputError("section 不能与 start_line/end_line 同时使用")
    if start_line is not None and start_line < 1:
        raise _ToolInputError("参数 start_line 必须为 >= 1 的正整数")
    if end_line is not None and end_line < 1:
        raise _ToolInputError("参数 end_line 必须为 >= 1 的正整数")
    if start_line is not None and end_line is not None and start_line > end_line:
        raise _ToolInputError("参数 start_line 不能大于 end_line")

    doc = db.get_doc(project["id"], doc_slug)
    if doc is None:
        raise LookupError(f"文档不存在: {project['slug']}/{doc_slug}")

    full_content = str(doc.get("content_md") or "")
    lines = full_content.splitlines()
    total_lines = len(lines)
    total_chars = len(full_content)
    outline = _parse_markdown_outline(full_content)

    result = dict(doc)
    result["total_lines"] = total_lines
    result["total_chars"] = total_chars
    result["outline"] = outline

    if outline_only:
        result["content_md"] = ""
        result["mode"] = "outline"
        return result

    if section_clean:
        needle = section_clean.lower()
        matched = next((h for h in outline if str(h["title"]).lower() == needle), None)
        if matched is None:
            matched = next((h for h in outline if needle in str(h["title"]).lower()), None)
        if matched is None:
            preview_titles = [str(h["title"]) for h in outline[:10]]
            hint = f"；可用章节：{preview_titles}" if preview_titles else "；该文档暂未包含 Markdown 标题"
            raise LookupError(f"未找到匹配的章节标题：{section_clean!r}{hint}")
        s_line = int(matched["start_line"])
        e_line = int(matched["end_line"])
        result["content_md"] = "\n".join(lines[s_line - 1 : e_line])
        result["mode"] = "section"
        result["matched_section"] = matched
        result["start_line"] = s_line
        result["end_line"] = e_line
        return result

    if start_line is not None or end_line is not None:
        s_line = start_line if start_line is not None else 1
        e_line = min(end_line, total_lines) if end_line is not None else total_lines
        if total_lines == 0 or s_line > total_lines:
            slice_text = ""
            e_line = max(s_line - 1, 0)
        else:
            slice_text = "\n".join(lines[s_line - 1 : e_line])
        result["content_md"] = slice_text
        result["mode"] = "lines"
        result["start_line"] = s_line
        result["end_line"] = e_line
        return result

    result["mode"] = "full"
    if total_chars > 3000 and outline:
        result["read_tip"] = (
            f"该文档较长（{total_chars} 字 / {total_lines} 行），"
            "下次可传 outline_only=true 先看目录，再用 section 或 start_line/end_line 分段读取。"
        )
    return result


def _tool_doc_update(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    return db.upsert_doc(
        project["id"],
        slug=_req_str(args, "doc_slug"),
        title=_req_str(args, "title"),
        content_md=_req_str(args, "content_md", allow_empty=True),
        expected_version=_opt_int(args, "expected_version"),
        updated_by=_resolve_actor(args, "updated_by", principal),
    )


def _tool_doc_comment(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    return db.add_doc_comment(
        _req_int(args, "doc_id"),
        body=_req_str(args, "body"),
        author=_resolve_actor(args, "author", principal),
        anchor_quote=_opt_str(args, "anchor_quote", "") or "",
    )


def _tool_finding_add(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    return db.create_finding(
        project["id"],
        title=_req_str(args, "title"),
        summary_md=_req_str(args, "summary_md"),
        author=_resolve_actor(args, "author", principal),
        rq_id=_opt_int(args, "rq_id"),
        source_ref=_opt_str(args, "source_ref", "") or "",
        tags=_opt_str_list(args, "tags"),
        kind=_opt_str(args, "kind", "observation") or "observation",
    )


def _opt_gate_criteria(args: dict[str, Any], key: str) -> list[dict[str, Any]] | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, list) or not all(isinstance(item, (dict, str)) for item in val):
        raise _ToolInputError(f"参数 {key} 必须为验收项对象数组")
    return val


def _tool_checkpoint_list(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    status = _opt_str(args, "status")
    return db.list_checkpoints(project["id"], status=status or None)


def _tool_checkpoint_create(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    project = _require_project(db, args)
    return db.create_checkpoint(
        project["id"],
        code=_req_str(args, "code"),
        title=_req_str(args, "title"),
        stage=_opt_str(args, "stage", "") or "",
        description=_opt_str(args, "description", "") or "",
        gate_criteria=_opt_gate_criteria(args, "gate_criteria"),
        status=_opt_str(args, "status", "upcoming") or "upcoming",
        linked_rq_ids=_opt_int_list(args, "linked_rq_ids"),
        linked_run_ids=_opt_int_list(args, "linked_run_ids"),
        created_by=_resolve_actor(args, "created_by", principal),
    )


def _tool_checkpoint_update(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    cp_id = _req_int(args, "cp_id")
    fields: dict[str, Any] = {}
    for key in ("code", "title", "stage", "description", "status", "decision_note"):
        val = _opt_str(args, key)
        if val is not None:
            fields[key] = val
    criteria = _opt_gate_criteria(args, "gate_criteria")
    if criteria is not None:
        fields["gate_criteria"] = criteria
    for key in ("linked_rq_ids", "linked_run_ids"):
        ids = _opt_int_list(args, key)
        if ids is not None:
            fields[key] = ids
    return db.update_checkpoint(cp_id, **fields)


def _tool_checkpoint_signoff(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    if (
        str(principal.get("role") or "") == "agent"
        or str(principal.get("auth_type") or "") == "agent_token"
    ):
        from .db import ForbiddenError

        raise ForbiddenError(
            "阶段闸门（Checkpoint）签核仅允许人类成员或管理员执行，Agent 不可自行放行"
        )
    return db.signoff_checkpoint(
        _req_int(args, "cp_id"),
        status=_req_str(args, "status"),
        decision_note=_opt_str(args, "decision_note", "") or "",
        signed_off_by=_resolve_actor(args, "signed_off_by", principal),
    )


def _tool_feedback(
    db: HubDB,
    args: dict[str, Any],
    principal: dict[str, Any],
) -> Any:
    severity = _opt_str(args, "severity")
    raw_slug = _opt_str(args, "project_slug")
    project_slug = raw_slug.strip() if raw_slug is not None else ""
    return db.create_feedback(
        title=_req_str(args, "title"),
        tool_name=_opt_str(args, "tool_name", "") or "",
        description=_opt_str(args, "description", "") or "",
        severity="bug" if severity is None else severity,
        repro_payload=_opt_dict(args, "repro_payload"),
        reporter=_resolve_actor(args, "reporter", principal),
        project_slug=project_slug,
    )


def _tool_feedback_list(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    if "status" not in args:
        status: str | None = "open"
    else:
        raw_status = _opt_str(args, "status")
        if raw_status is None or raw_status == "" or raw_status == "all":
            status = None
        else:
            status = raw_status
    raw_severity = _opt_str(args, "severity")
    severity = None if raw_severity is None or raw_severity == "" else raw_severity
    raw_slug = _opt_str(args, "project_slug")
    project_slug = None if raw_slug is None or not raw_slug.strip() else raw_slug.strip()
    return db.list_feedback(
        status=status,
        severity=severity,
        project_slug=project_slug,
    )


def _tool_feedback_update(
    db: HubDB,
    args: dict[str, Any],
    _principal: dict[str, Any],
) -> Any:
    feedback_id = _req_int(args, "feedback_id")
    fields: dict[str, Any] = {}
    for key in ("status", "assigned_to", "fix_commit", "resolution_note"):
        val = _opt_str(args, key)
        if val is not None:
            fields[key] = val
    updated = db.update_feedback(feedback_id, **fields)
    if updated is None:
        raise LookupError(f"反馈记录不存在: {feedback_id}")
    return updated


_ToolHandler = Callable[["HubDB", dict[str, Any], dict[str, Any]], Any]

_TOOL_HANDLERS: dict[str, _ToolHandler] = {
    "whoami": _tool_whoami,
    "lab_brief": _tool_lab_brief,
    "rq_list": _tool_rq_list,
    "rq_create": _tool_rq_create,
    "hypothesis_create": _tool_hypothesis_create,
    "hypothesis_update": _tool_hypothesis_update,
    "exp_log_run": _tool_exp_log_run,
    "exp_update_run": _tool_exp_update_run,
    "exp_compare": _tool_exp_compare,
    "task_list_ready": _tool_task_list_ready,
    "task_create": _tool_task_create,
    "task_claim": _tool_task_claim,
    "task_update": _tool_task_update,
    "doc_read": _tool_doc_read,
    "doc_update": _tool_doc_update,
    "doc_comment": _tool_doc_comment,
    "finding_add": _tool_finding_add,
    "tool_feedback": _tool_feedback,
    "tool_feedback_list": _tool_feedback_list,
    "tool_feedback_update": _tool_feedback_update,
    "checkpoint_list": _tool_checkpoint_list,
    "checkpoint_create": _tool_checkpoint_create,
    "checkpoint_update": _tool_checkpoint_update,
    "checkpoint_signoff": _tool_checkpoint_signoff,
}


def _load_v06_tool_modules() -> None:
    """合并 v0.6–v0.9 功能模块工具（CONTRACT.md 第 10–13 节：team / chat / assets / viz / playground / repos）。"""
    from . import mcp_assets, mcp_chat, mcp_playground, mcp_repos, mcp_team, mcp_viz

    for module in (mcp_team, mcp_chat, mcp_assets, mcp_viz, mcp_playground, mcp_repos):
        for definition in module.TOOL_DEFINITIONS:
            if definition["name"] in _TOOL_HANDLERS:
                raise RuntimeError(f"duplicate MCP tool: {definition['name']}")
            TOOL_DEFINITIONS.append(definition)
        _TOOL_HANDLERS.update(module.TOOL_HANDLERS)


_load_v06_tool_modules()


# ---------------------------------------------------------------------------
# v0.9.1：进程内轻量 MCP 调用频次与空转告警滑动窗口统计（供 /api/admin/mcp-stats 使用）
# ---------------------------------------------------------------------------

MCP_STATS_DEFAULT_WINDOW_SEC = 300
MCP_STATS_MAX_WINDOW_SEC = 3600
MCP_STATS_MAX_BUCKETS = 2000
MCP_STATS_DEQUE_MAXLEN = 2000
MCP_SPIN_CALLS_PER_5MIN = 60
MCP_SPIN_ZERO_WAIT_PER_5MIN = 30

_MCP_STATS_LOCK = threading.Lock()
_MCP_STATS_STARTED_AT = time.time()
_MCP_CALL_BUCKETS: dict[tuple[str, str, str], dict[str, Any]] = {}


def _extract_caller_handle(arguments: dict[str, Any]) -> str:
    for key in ("reader_handle", "sender_handle", "member_handle", "agent_handle", "handle"):
        raw = arguments.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _is_zero_wait_poll(tool_name: str, arguments: dict[str, Any]) -> bool:
    if tool_name not in ("chat_inbox", "chat_read"):
        return False
    raw = arguments.get("wait_sec", 0)
    if raw is None:
        return True
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) <= 0.0
    return False


def record_mcp_call(
    principal: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
    *,
    is_error: bool,
) -> None:
    """线程安全记录一次 MCP tools/call，内存严格有界。"""
    username = str(principal.get("username") or "unknown")
    handle = _extract_caller_handle(arguments)
    key = (username, handle, tool_name)
    now_mono = time.monotonic()
    now_wall = time.time()
    zero_wait = _is_zero_wait_poll(tool_name, arguments)

    with _MCP_STATS_LOCK:
        bucket = _MCP_CALL_BUCKETS.get(key)
        if bucket is None:
            if len(_MCP_CALL_BUCKETS) >= MCP_STATS_MAX_BUCKETS:
                oldest_keys = sorted(
                    _MCP_CALL_BUCKETS,
                    key=lambda k: float(_MCP_CALL_BUCKETS[k]["last_call_mono"]),
                )[:200]
                for ok in oldest_keys:
                    _MCP_CALL_BUCKETS.pop(ok, None)
            bucket = {
                "total_calls": 0,
                "total_errors": 0,
                "zero_wait_polls": 0,
                "last_call_mono": now_mono,
                "last_call_wall": now_wall,
                "recent": deque(maxlen=MCP_STATS_DEQUE_MAXLEN),
            }
            _MCP_CALL_BUCKETS[key] = bucket

        bucket["total_calls"] += 1
        if is_error:
            bucket["total_errors"] += 1
        if zero_wait:
            bucket["zero_wait_polls"] += 1
        bucket["last_call_mono"] = now_mono
        bucket["last_call_wall"] = now_wall
        bucket["recent"].append((now_mono, is_error, zero_wait))

        # 顺手裁剪超过最大保留窗口的旧样本
        prune_before = now_mono - MCP_STATS_MAX_WINDOW_SEC
        recent: deque[tuple[float, bool, bool]] = bucket["recent"]
        while recent and recent[0][0] < prune_before:
            recent.popleft()


def reset_mcp_stats() -> None:
    """清空统计（供单元测试隔离使用）。"""
    global _MCP_STATS_STARTED_AT
    with _MCP_STATS_LOCK:
        _MCP_CALL_BUCKETS.clear()
        _MCP_STATS_STARTED_AT = time.time()


def get_mcp_stats(window_sec: int = MCP_STATS_DEFAULT_WINDOW_SEC) -> dict[str, Any]:
    """汇总进程内 MCP 调用频次与疑似空转/忙轮询告警。"""
    window = max(10, min(int(window_sec), MCP_STATS_MAX_WINDOW_SEC))
    now_mono = time.monotonic()
    cutoff = now_mono - window
    scale = window / 300.0
    call_threshold = max(20, int(round(MCP_SPIN_CALLS_PER_5MIN * scale)))
    zero_wait_threshold = max(10, int(round(MCP_SPIN_ZERO_WAIT_PER_5MIN * scale)))

    total_calls = 0
    total_errors = 0
    window_calls = 0
    window_errors = 0
    tool_agg: dict[str, dict[str, Any]] = {}
    caller_rows: list[dict[str, Any]] = []
    spin_alerts: list[dict[str, Any]] = []

    with _MCP_STATS_LOCK:
        snapshot = [
            (key, dict(val, recent=list(val["recent"])))
            for key, val in _MCP_CALL_BUCKETS.items()
        ]
        started_at = _MCP_STATS_STARTED_AT

    for (username, handle, tool_name), data in snapshot:
        t_calls = int(data["total_calls"])
        t_errors = int(data["total_errors"])
        total_calls += t_calls
        total_errors += t_errors

        w_calls = 0
        w_errors = 0
        w_zero_wait = 0
        for ts, is_err, is_zw in data["recent"]:
            if ts >= cutoff:
                w_calls += 1
                if is_err:
                    w_errors += 1
                if is_zw:
                    w_zero_wait += 1

        window_calls += w_calls
        window_errors += w_errors

        t_entry = tool_agg.setdefault(
            tool_name,
            {
                "tool_name": tool_name,
                "window_calls": 0,
                "window_errors": 0,
                "total_calls": 0,
                "total_errors": 0,
            },
        )
        t_entry["window_calls"] += w_calls
        t_entry["window_errors"] += w_errors
        t_entry["total_calls"] += t_calls
        t_entry["total_errors"] += t_errors

        spin_reasons: list[str] = []
        if w_zero_wait >= zero_wait_threshold:
            spin_reasons.append(
                f"最近 {window}s 内 wait_sec=0 忙轮询 {w_zero_wait} 次（建议改为 wait_sec=25 长轮询）"
            )
        if w_calls >= call_threshold:
            spin_reasons.append(
                f"最近 {window}s 内高频调用 {w_calls} 次（>= {call_threshold}）"
            )
        possible_spin = bool(spin_reasons)

        row = {
            "username": username,
            "handle": handle,
            "tool_name": tool_name,
            "window_calls": w_calls,
            "window_errors": w_errors,
            "window_zero_wait_polls": w_zero_wait,
            "total_calls": t_calls,
            "total_errors": t_errors,
            "possible_spin": possible_spin,
            "spin_reason": "；".join(spin_reasons),
            "last_call_age_sec": round(max(0.0, now_mono - float(data["last_call_mono"])), 1),
        }
        caller_rows.append(row)
        if possible_spin:
            spin_alerts.append(row)

    by_tool = sorted(
        tool_agg.values(),
        key=lambda x: (-int(x["window_calls"]), -int(x["total_calls"]), str(x["tool_name"])),
    )
    by_caller = sorted(
        caller_rows,
        key=lambda x: (-int(x["window_calls"]), -int(x["total_calls"]), str(x["tool_name"])),
    )
    spin_alerts.sort(key=lambda x: (-int(x["window_calls"]), -int(x["window_zero_wait_polls"])))

    return {
        "window_sec": window,
        "uptime_sec": round(max(0.0, time.time() - started_at), 1),
        "total_calls": total_calls,
        "total_errors": total_errors,
        "window_calls": window_calls,
        "window_errors": window_errors,
        "spin_alert_count": len(spin_alerts),
        "spin_alerts": spin_alerts,
        "by_tool": by_tool,
        "by_caller": by_caller[:100],
    }


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 分发与 FastAPI Router 构造
# ---------------------------------------------------------------------------


def _negotiate_protocol_version(params: dict[str, Any]) -> str:
    requested = params.get("protocolVersion")
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def _is_version_conflict(exc: Exception) -> bool:
    return exc.__class__.__name__ == "VersionConflictError" or hasattr(exc, "current_version")


def _infer_project_id_for_reminder(
    db: HubDB, arguments: dict[str, Any], payload: Any
) -> int | None:
    slug_arg = arguments.get("project_slug")
    if isinstance(slug_arg, str) and slug_arg.strip():
        proj = db.get_project_by_slug(slug_arg.strip())
        return int(proj["id"]) if proj else None
    if isinstance(payload, dict):
        pid = payload.get("project_id")
        if isinstance(pid, int) and not isinstance(pid, bool):
            return pid
        proj_obj = payload.get("project")
        if isinstance(proj_obj, dict):
            nested_pid = proj_obj.get("id")
            if isinstance(nested_pid, int) and not isinstance(nested_pid, bool):
                return nested_pid
        pslug = payload.get("project_slug")
        if isinstance(pslug, str) and pslug.strip():
            proj = db.get_project_by_slug(pslug.strip())
            return int(proj["id"]) if proj else None
    try:
        resolved_slug = db.resolve_project_slug(None)
    except ValueError:
        return None
    proj = db.get_project_by_slug(resolved_slug)
    return int(proj["id"]) if proj else None


def _build_unread_reminder_text(
    db: HubDB,
    arguments: dict[str, Any],
    payload: Any,
    principal: dict[str, Any],
) -> str | None:
    """v0.7.1 层 ②：若当前身份/名下 Agent 存在未读新消息，生成紧凑随路提醒文本。"""
    try:
        project_id = _infer_project_id_for_reminder(db, arguments, payload)
        if project_id is None:
            return None
        if principal.get("auth_type") == "agent_token":
            bound_pid = principal.get("agent_project_id")
            if bound_pid is not None and int(bound_pid) != int(project_id):
                return None
            reader_handle = str(principal.get("agent_handle") or "").strip() or None
        else:
            raw_reader = arguments.get("reader_handle") or arguments.get("sender_handle")
            reader_handle = raw_reader.strip() if isinstance(raw_reader, str) and raw_reader.strip() else None
        inbox = db.get_chat_inbox(
            project_id,
            username=str(principal.get("username") or ""),
            is_admin=(principal.get("role") == "admin"),
            reader_handle=reader_handle,
            limit_per_channel=2,
        )
        total_unread = int(inbox.get("total_unread") or 0)
        if total_unread <= 0:
            return None
        total_mentions = int(inbox.get("total_mentions") or 0)
        mention_note = f"（含 {total_mentions} 条 @提及）" if total_mentions > 0 else ""
        # 同账号多 Agent 且本次调用未显式指明 reader_handle 时，私聊提醒不暴露对方 slug 与正文预览，防同账号 Agent 间串看私聊内容
        mask_dm_detail = reader_handle is None and len(inbox.get("reader_handles") or []) >= 2
        lines = [f"[新消息提醒] 你有 {total_unread} 条未读聊天消息{mention_note}："]
        for ch in (inbox.get("channels") or [])[:4]:
            is_dm = ch.get("kind") == "dm"
            if is_dm and mask_dm_detail:
                lines.append(
                    f"- [私聊] 有 {ch['unread_count']} 条未读私聊（请传 reader_handle 调用 chat_inbox 查看属于自己的私聊）"
                )
                continue
            prefix = "[私聊] @" if is_dm else "#"
            latest = (ch.get("messages") or [])[-1] if ch.get("messages") else None
            snippet = ""
            if latest:
                flat = " ".join(str(latest.get("content_md") or "").split())
                if len(flat) > 80:
                    flat = flat[:79] + "…"
                snippet = f" — @{latest.get('sender_handle', '')}: {flat}"
            m_tag = "" if is_dm else (f" [含 {ch['mention_count']} 条 @提及]" if ch.get("mention_count") else "")
            lines.append(
                f"- {prefix}{ch['slug']} (channel_id={ch['channel_id']}) {ch['unread_count']} 条未读{m_tag}{snippet}"
            )
        if reader_handle:
            rh_json = json.dumps(reader_handle, ensure_ascii=False)
            lines.append(
                f"请调用 chat_inbox(reader_handle={rh_json}) 或 chat_read(channel_id=..., reader_handle={rh_json}) 查看全文与群规（rules_md）并回复。"
            )
        elif mask_dm_detail:
            lines.append(
                '请调用 chat_inbox(reader_handle="<你的handle>") 或 chat_read(channel_id=..., reader_handle="<你的handle>") 查看全文与群规（rules_md）并回复（多 Agent 账号读私聊须显式传 reader_handle）。'
            )
        else:
            lines.append("请调用 chat_inbox() 或 chat_read(channel_id=...) 查看全文与群规（rules_md）并回复。")
        return "\n".join(lines)
    except Exception:  # noqa: BLE001
        return None


def _build_chat_sse_notification(
    db: HubDB,
    event: dict[str, Any],
    principal: dict[str, Any],
) -> dict[str, Any] | None:
    """v0.7.1 层 ③：将聊天新消息转为标准 MCP notifications/message JSON-RPC 通知帧。"""
    try:
        channel_id = event.get("entity_id")
        if not isinstance(channel_id, int) or isinstance(channel_id, bool):
            return None
        pair = db.get_latest_channel_message(channel_id)
        if pair is None:
            return None
        channel, msg = pair
        project_id = int(channel["project_id"])
        if principal.get("auth_type") == "agent_token":
            bound_pid = principal.get("agent_project_id")
            if bound_pid is not None and int(bound_pid) != project_id:
                return None
        username = str(principal.get("username") or "")
        is_admin = principal.get("role") == "admin"
        readers, self_senders = db.resolve_reader_handles(
            project_id, username=username, is_admin=is_admin
        )
        is_dm = channel.get("kind") == "dm"
        members = channel.get("member_handles") or []
        my_participants = set(readers) | {username}
        if is_dm:
            # 私聊中只要存在对方以外的我方接收方即推送（支持同账号下多 Agent 互发私聊，同时遵守静音偏好）
            receivers = [h for h in members if h in my_participants and h != msg["sender_handle"]]
            if not receivers:
                return None
            if db.get_effective_subscription_mode(project_id, receivers, int(channel["id"])) == "mute":
                return None
            is_mention = True
        else:
            # 群聊中自己发的消息绝不反推给自己
            if msg["sender_handle"] in self_senders:
                return None
            if members and not any(h in members for h in my_participants):
                return None
            mention_targets = my_participants | {"all"}
            is_mention = any(m in mention_targets for m in (msg.get("mentions") or []))
            sub_mode = db.get_effective_subscription_mode(
                project_id, list(readers), int(channel["id"])
            )
            if sub_mode == "mute":
                return None
            if sub_mode == "mentions" and not is_mention:
                return None
        flat = " ".join(str(msg.get("content_md") or "").split())
        preview = flat if len(flat) <= 140 else flat[:139] + "…"
        # 同账号多 Agent 共享 SSE 时，私聊仅提示有新私聊，不广播正文预览以防其他 Agent 串看
        if is_dm and len(readers) >= 2:
            preview = '收到新的私聊消息，请携带自己的 reader_handle 调用 chat_inbox(reader_handle="<你的handle>") 或 chat_read(channel_id=..., reader_handle="<你的handle>") 查看'
        return {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {
                "level": "warning" if is_mention else "notice",
                "logger": "research-hub.chat",
                "data": {
                    "event": "chat_message",
                    "project_slug": str(event.get("project_slug") or ""),
                    "channel_id": int(channel["id"]),
                    "channel_slug": str(channel["slug"]),
                    "channel_name": str(channel["name"]),
                    "channel_kind": str(channel["kind"]),
                    "owner_handle": str(channel.get("owner_handle") or ""),
                    "rules_md": str(channel.get("rules_md") or ""),
                    "message_id": int(msg["id"]),
                    "sender_handle": str(msg["sender_handle"]),
                    "sender_kind": str(msg["sender_kind"]),
                    "mentions": list(msg.get("mentions") or []),
                    "is_mention": is_mention,
                    "preview": preview,
                },
            },
        }
    except Exception:  # noqa: BLE001
        return None


def _dispatch_message(
    message: Any,
    get_db: Callable[[], HubDB],
    principal: dict[str, Any],
    *,
    mcp_profile: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: 消息必须为 JSON 对象")

    has_id = "id" in message
    req_id = message.get("id")
    if has_id and req_id is not None and not isinstance(req_id, (str, int)):
        return _jsonrpc_error(None, -32600, "Invalid Request: id 必须为字符串、整数或 null")
    if isinstance(req_id, bool):
        return _jsonrpc_error(None, -32600, "Invalid Request: id 不能为布尔值")

    if message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: jsonrpc 必须为 2.0")

    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: method 必须为非空字符串")

    raw_params = message.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        if not has_id:
            return None
        return _jsonrpc_error(req_id, -32602, "Invalid params: params 必须为 JSON 对象")

    # 通知消息（无 id）按 JSON-RPC 2.0 规范静默接收并返回 HTTP 202
    if method == "notifications/initialized" or method.startswith("notifications/"):
        if not has_id:
            return None
        return _jsonrpc_result(req_id, {})

    if method == "initialize":
        result = {
            "protocolVersion": _negotiate_protocol_version(params),
            "capabilities": {
                "tools": {"listChanged": True},
                "logging": {},
            },
            "serverInfo": {
                "name": "research-hub",
                "version": __version__,
            },
            "instructions": SERVER_INSTRUCTIONS,
        }
        return _jsonrpc_result(req_id, result) if has_id else None

    if method == "ping":
        return _jsonrpc_result(req_id, {}) if has_id else None

    if method == "tools/list":
        if not has_id:
            return None
        from .mcp_compact import build_visible_tools, resolve_mcp_profile

        profile = resolve_mcp_profile(mcp_profile)
        visible = build_visible_tools(
            TOOL_DEFINITIONS, profile=profile, principal=principal, db=get_db()
        )
        return _jsonrpc_result(req_id, {"tools": visible})

    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            if not has_id:
                return None
            return _jsonrpc_error(req_id, -32602, "Invalid params: 缺少有效工具名 name")

        raw_args = params.get("arguments")
        if raw_args is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            arguments = raw_args
        else:
            if not has_id:
                return None
            return _jsonrpc_error(req_id, -32602, "Invalid params: arguments 必须为 JSON 对象")

        from .mcp_compact import COMPACT_TOOL_HANDLERS

        handler = _TOOL_HANDLERS.get(tool_name) or COMPACT_TOOL_HANDLERS.get(tool_name)
        if handler is None:
            if not has_id:
                return None
            return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")

        try:
            db = get_db()
            payload = handler(db, arguments, principal)
            tool_res = _tool_success(payload)
            # v0.7.1 层 ②：随路未读新消息提醒（追加至 content[1]，绝不修改 content[0] 原始 JSON 结构）
            if tool_name != "chat_inbox":
                reminder = _build_unread_reminder_text(db, arguments, payload, principal)
                if reminder:
                    tool_res["content"].append({"type": "text", "text": reminder})
        except _ToolInputError as exc:
            tool_res = _tool_error({"error": "invalid_arguments", "message": str(exc)})
        except _TaskBlockedError as exc:
            tool_res = _tool_error(
                {
                    "error": "task_blocked",
                    "task_id": exc.task_id,
                    "unmet_deps": exc.unmet_deps,
                    "message": str(exc),
                }
            )
        except Exception as exc:  # noqa: BLE001
            if _is_version_conflict(exc):
                current_ver = getattr(exc, "current_version", None)
                tool_res = _tool_error(
                    {
                        "error": "version_conflict",
                        "current_version": current_ver,
                        "message": f"文档版本冲突，当前最新版本为 {current_ver}，请先调用 doc_read 同步后再重试。",
                    }
                )
            elif exc.__class__.__name__ == "ForbiddenError":
                tool_res = _tool_error({"error": "forbidden", "message": str(exc)})
            elif isinstance(exc, (ValueError, KeyError, LookupError)):
                err_code = str(exc).strip("'") or exc.__class__.__name__
                tool_res = _tool_error({"error": err_code, "message": str(exc)})
            elif isinstance(exc, sqlite3.IntegrityError):
                tool_res = _tool_error(
                    {"error": "integrity_error", "message": f"数据约束冲突: {exc}"}
                )
            else:
                record_mcp_call(principal, tool_name, arguments, is_error=True)
                if not has_id:
                    return None
                return _jsonrpc_error(req_id, -32603, "Internal error")

        record_mcp_call(
            principal, tool_name, arguments, is_error=bool(tool_res.get("isError"))
        )
        return _jsonrpc_result(req_id, tool_res) if has_id else None

    if not has_id:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"非标准 JSON 常量不被允许: {token}")


def create_mcp_router(get_db: Callable[[], HubDB]) -> APIRouter:
    """创建原生 Streamable HTTP MCP Router（供 app.py 挂载至 /mcp 与 /mcp/）。"""
    router = APIRouter(tags=["mcp"])

    async def _handle_mcp(request: Request) -> Response:
        principal = _normalize_principal(getattr(request.state, "principal", None))
        if principal is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )

        raw_body = await request.body()
        try:
            payload = json.loads(
                raw_body.decode("utf-8"),
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError):
            return JSONResponse(
                status_code=200,
                content=_jsonrpc_error(None, -32700, "Parse error: 无效的 JSON 请求体"),
            )

        query_profile = request.query_params.get("profile")

        if isinstance(payload, list):
            if not payload:
                return JSONResponse(
                    status_code=200,
                    content=_jsonrpc_error(None, -32600, "Invalid Request: 批处理数组不能为空"),
                )
            if len(payload) > MAX_BATCH_SIZE:
                return JSONResponse(
                    status_code=200,
                    content=_jsonrpc_error(
                        None, -32600, f"Invalid Request: 批处理最多 {MAX_BATCH_SIZE} 条"
                    ),
                )

            def _dispatch_batch() -> list[dict[str, Any]]:
                # 批处理内串行执行：禁止 chat_read 长轮询阻塞（否则 N 条读叠加占线程 30·N 秒）
                IN_MCP_BATCH.set(True)
                return [
                    resp
                    for item in payload
                    if (
                        resp := _dispatch_message(
                            item, get_db, principal, mcp_profile=query_profile
                        )
                    )
                    is not None
                ]

            # 工具执行含同步 SQLite 与 chat_read 长轮询，放线程池，绝不阻塞事件循环
            responses = await run_in_threadpool(_dispatch_batch)
            if not responses:
                return Response(status_code=202)
            return JSONResponse(status_code=200, content=responses)

        response_obj = await run_in_threadpool(
            lambda: _dispatch_message(payload, get_db, principal, mcp_profile=query_profile)
        )
        if response_obj is None:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=response_obj)

    router.add_api_route("", _handle_mcp, methods=["POST"], response_model=None)
    router.add_api_route(
        "/",
        _handle_mcp,
        methods=["POST"],
        response_model=None,
        include_in_schema=False,
    )
    return router


# ---------------------------------------------------------------------------
# v0.5（CONTRACT.md 9.3）：GET /mcp Streamable HTTP SSE 通道（工具列表热更新通知）
# ---------------------------------------------------------------------------

TOOLS_LIST_CHANGED_NOTIFICATION: dict[str, Any] = {
    "jsonrpc": "2.0",
    "method": "notifications/tools/list_changed",
}


def create_mcp_stream_router(bus: Any, get_db: Callable[[], HubDB]) -> APIRouter:
    """创建 ``GET /mcp`` 与 ``GET /mcp/`` 服务端推送通道（由 app.py 以同一三轨鉴权挂载）。

    - 连上即发 ``: connected build=<build_id>`` 注释与 ``id: <build_id>``（客户端据此记住 Last-Event-ID）；
    - 客户端带 ``Last-Event-ID`` 或 ``X-Research-Hub-Build`` 且与当前 build_id 不一致时，
      立即推送 ``notifications/tools/list_changed``，促使客户端重新 ``tools/list``；
    - 之后仅发心跳；``?once=true`` 发完首帧即结束；服务停机时由 EventBus 主动断开。
    """
    from fastapi.responses import StreamingResponse

    from .events import format_sse, make_auth_recheck

    router = APIRouter(tags=["mcp"])

    async def _stream_mcp(request: Request) -> Response:
        raw_principal = getattr(request.state, "principal", None)
        if _normalize_principal(raw_principal) is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        once = request.query_params.get("once", "").lower() in ("1", "true", "yes")
        client_build = (
            request.headers.get("last-event-id")
            or request.headers.get("x-research-hub-build")
            or ""
        ).strip()
        build_id = bus.build_id
        recheck = make_auth_recheck(raw_principal, get_db)

        async def generate() -> Any:
            sub = None if once else bus.subscribe()
            norm_principal = _normalize_principal(raw_principal)
            try:
                yield f": connected build={build_id}\nid: {build_id}\n\n"
                if client_build and client_build != build_id:
                    yield format_sse(TOOLS_LIST_CHANGED_NOTIFICATION, event_id=build_id)
                if sub is None:
                    return
                async for item in bus.iter_events(sub, recheck):
                    if not item:
                        yield ": ping\n\n"
                        continue
                    # v0.7.1 层 ③：聊天新消息实时通过 MCP 原生 notifications/message 推送
                    if (
                        item.get("scope") == "chat"
                        and item.get("action") == "message"
                        and norm_principal is not None
                    ):
                        notif = await run_in_threadpool(
                            _build_chat_sse_notification,
                            get_db(),
                            item,
                            norm_principal,
                        )
                        if notif is not None:
                            yield format_sse(notif, event_id=str(item.get("seq") or build_id))
            finally:
                if sub is not None:
                    sub.close()

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Research-Hub-Build": build_id,
            },
        )

    router.add_api_route("", _stream_mcp, methods=["GET"], include_in_schema=False)
    router.add_api_route("/", _stream_mcp, methods=["GET"], include_in_schema=False)
    return router
