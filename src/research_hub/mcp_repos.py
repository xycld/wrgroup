"""v0.9 内置轻量 Git 仓库托管 MCP 工具（CONTRACT.md 第 13.3 节）。

由 mcp_server 合并进 TOOL_DEFINITIONS / _TOOL_HANDLERS（总数 45 → 48）：
- repo_list：列出项目内置托管的 Git 仓库（含 git_path、分支列表、最新 commit）
- repo_create：创建内置托管 Git 裸仓库（自动联动「数据与模型 → 代码仓库」，支持直接 git push）
- repo_log：查看托管仓库的分支、最近提交记录或单次提交 Diff
"""

from __future__ import annotations

from typing import Any

_PROJECT_SLUG_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "项目标识（slug），可省略（单项目时自动推断）",
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "repo_list",
        "description": (
            "列出项目内由 Research Hub 托管的 Git 仓库（支持直接 git clone / pull / push），"
            "返回仓库 slug、git_path（/git/<project>/<repo>.git）、分支列表与最新 head_commit。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
            },
        },
    },
    {
        "name": "repo_create",
        "description": (
            "在项目内创建一个由 Research Hub 托管的私有 Git 裸仓库（走现有 8770 端口 Smart HTTP，"
            "全队人类与 Agent 可直接 git remote add 并 git push/pull），同时自动登记到「数据与模型 → 代码仓库」。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "slug": {
                    "type": "string",
                    "description": "仓库短标识（小写字母/数字/./-/_，如 model-core），访问路径为 /git/<project>/<slug>.git",
                },
                "title": {"type": "string", "description": "仓库显示名称（可选，默认同 slug）"},
                "description": {"type": "string", "description": "仓库简介（可选）"},
                "default_branch": {
                    "type": "string",
                    "default": "main",
                    "description": "默认分支名（默认 main）",
                },
            },
            "required": ["slug"],
        },
    },
    {
        "name": "repo_log",
        "description": (
            "查看内置托管 Git 仓库的分支列表与最近提交记录；传入 commit_hash 时返回该次提交的变更统计与 Diff（适合代码评审）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "repo_slug": {"type": "string", "description": "托管仓库 slug（如 model-core）"},
                "ref": {"type": ["string", "null"], "description": "指定分支名或 ref（默认取默认分支）"},
                "limit": {
                    "type": "integer",
                    "default": 15,
                    "minimum": 1,
                    "maximum": 50,
                    "description": "返回最近提交条数（默认 15，上限 50）",
                },
                "commit_hash": {
                    "type": ["string", "null"],
                    "description": "若传入则直接查看该次提交的详情与 Diff（长 Diff 自动截断保护上下文）",
                },
            },
            "required": ["repo_slug"],
        },
    },
]


def _tool_repo_list(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    return db.list_git_repos(int(project["id"]))


def _tool_repo_create(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    return db.create_git_repo(
        int(project["id"]),
        slug=core._req_str(args, "slug"),
        title=core._opt_str(args, "title") or "",
        description=core._opt_str(args, "description") or "",
        default_branch=core._opt_str(args, "default_branch") or "main",
        created_by=core._resolve_actor(args, "created_by", principal),
    )


def _tool_repo_log(db: Any, args: dict[str, Any], _principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    repo_slug = core._req_str(args, "repo_slug")
    commit_hash = core._opt_str(args, "commit_hash")
    if commit_hash and commit_hash.strip():
        detail = db.git_get_commit_detail(project["slug"], repo_slug, commit_hash.strip())
        # MCP 返回额外防爆窗：超过 8000 字的 diff 在 MCP 响应中进一步折叠
        diff = str(detail.get("diff") or "")
        if len(diff) > 8000:
            detail["diff"] = diff[:8000] + f"\n… [Diff 已截断，原文 {len(diff)} 字]"
            detail["diff_truncated"] = True
        return detail

    limit = core._opt_int_default(args, "limit", 15)
    if not 1 <= limit <= 50:
        raise core._ToolInputError("参数 limit 须在 1..50 之间")
    branches = db.git_list_branches(project["slug"], repo_slug)
    log_data = db.git_list_commits(
        project["slug"],
        repo_slug,
        ref=core._opt_str(args, "ref"),
        limit=limit,
    )
    return {
        "repo_slug": repo_slug,
        "branches": branches,
        "ref": log_data["ref"],
        "commits": log_data["commits"],
    }


TOOL_HANDLERS: dict[str, Any] = {
    "repo_list": _tool_repo_list,
    "repo_create": _tool_repo_create,
    "repo_log": _tool_repo_log,
}
