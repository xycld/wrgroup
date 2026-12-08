"""v0.9 rh 子命令（内置轻量 Git 托管仓库：列出、创建、查看提交与删除）。

- `rh repo list [slug] [--json]`
- `rh repo create <repo_slug> [--title "..."] [--desc "..."] [--branch main] [--project SLUG] [--json]`
- `rh repo log <repo_slug> [--ref BRANCH] [--limit 15] [--project SLUG] [--json]`
- `rh repo delete <repo_slug> [--project SLUG] [--json]`
"""

from __future__ import annotations

import argparse
import urllib.parse
from typing import Any


def _cmd_repo_list(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    repos = client.request("GET", f"/api/projects/{encoded}/repos") or []
    if args.json:
        core._print_json(repos)
        return 0
    print(f"# 内置托管 Git 仓库 · {slug}（共 {len(repos)} 个）")
    if not repos:
        print("（暂无托管仓库，可用 `rh repo create <name>` 创建）")
        return 0
    for r in repos:
        head = r.get("short_commit") or "空仓库"
        url = f"{client.base_url}{r['git_path']}"
        print(
            f"  [{r['slug']}] {r['title']} ({r['default_branch']} @ {head}, "
            f"{r.get('branch_count', 0)} 分支) -> {url}"
        )
    return 0


def _cmd_repo_create(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.project)
    encoded = urllib.parse.quote(slug, safe="")
    body = {
        "slug": args.repo_slug,
        "title": args.title or "",
        "description": args.desc or "",
        "default_branch": args.branch or "main",
    }
    created = client.request("POST", f"/api/projects/{encoded}/repos", body=body)
    if args.json:
        core._print_json(created)
        return 0
    git_url = f"{client.base_url}{created['git_path']}"
    print(f"已创建托管 Git 仓库 [{created['slug']}] {created['title']}")
    print(f"远端地址: {git_url}")
    print("\n首次推送已有本地仓库：")
    print(f"  git remote add hub {git_url}")
    print(f"  git push -u hub {created['default_branch']}")
    return 0


def _cmd_repo_log(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.project)
    enc_p = urllib.parse.quote(slug, safe="")
    enc_r = urllib.parse.quote(args.repo_slug, safe="")
    params: dict[str, Any] = {"limit": args.limit}
    if args.ref:
        params["ref"] = args.ref
    data = client.request("GET", f"/api/projects/{enc_p}/repos/{enc_r}/commits", params=params)
    if args.json:
        core._print_json(data)
        return 0
    commits = data.get("commits") or []
    print(f"# {slug}/{args.repo_slug} ({data.get('ref')}) 最近 {len(commits)} 次提交")
    if not commits:
        print("（暂无提交）")
        return 0
    for c in commits:
        print(f"  {c['short_hash']}  {c['authored_at'][:19].replace('T', ' ')}  {c['author_name']}  {c['subject']}")
    return 0


def _cmd_repo_delete(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.project)
    enc_p = urllib.parse.quote(slug, safe="")
    enc_r = urllib.parse.quote(args.repo_slug, safe="")
    res = client.request("DELETE", f"/api/projects/{enc_p}/repos/{enc_r}")
    if args.json:
        core._print_json(res)
    else:
        print(f"已删除托管仓库 {res['project_slug']}/{res['slug']}")
    return 0


def register(subparsers: Any) -> None:
    p_repo = subparsers.add_parser("repo", help="管理项目内置托管 Git 仓库（支持直接 git clone/pull/push）")
    r_sub = p_repo.add_subparsers(dest="repo_command", required=True)

    p_ls = r_sub.add_parser("list", help="列出项目内所有内置托管 Git 仓库")
    p_ls.add_argument("slug", nargs="?", default=None, help="项目 slug（单项目可省）")
    p_ls.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ls.set_defaults(func=_cmd_repo_list)

    p_new = r_sub.add_parser("create", help="创建新的内置托管 Git 裸仓库")
    p_new.add_argument("repo_slug", help="仓库标识（如 model-core）")
    p_new.add_argument("--title", default="", help="仓库显示名称（可选）")
    p_new.add_argument("--desc", default="", help="仓库简介（可选）")
    p_new.add_argument("--branch", default="main", help="初始默认分支名（默认 main）")
    p_new.add_argument("--project", default=None, help="项目 slug（单项目可省）")
    p_new.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_new.set_defaults(func=_cmd_repo_create)

    p_log = r_sub.add_parser("log", help="查看托管仓库最近提交历史")
    p_log.add_argument("repo_slug", help="仓库标识")
    p_log.add_argument("--ref", default=None, help="分支名或 commit（可选）")
    p_log.add_argument("--limit", type=int, default=15, help="显示提交条数（默认 15）")
    p_log.add_argument("--project", default=None, help="项目 slug（单项目可省）")
    p_log.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_log.set_defaults(func=_cmd_repo_log)

    p_rm = r_sub.add_parser("delete", help="删除托管仓库（仅创建者或管理员）")
    p_rm.add_argument("repo_slug", help="仓库标识")
    p_rm.add_argument("--project", default=None, help="项目 slug（单项目可省）")
    p_rm.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_rm.set_defaults(func=_cmd_repo_delete)
