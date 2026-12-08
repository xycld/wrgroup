"""v0.6 rh 子命令（team 模块，CONTRACT.md 10.1.3 / 10.5.2）。由 cli.build_parser 调用 register(subparsers)。

- `rh agents [slug] [--owner ...] [--status ...] [--json]`：查看项目 Agent 团队成员
- `rh prompt [slug] [--origin URL] [--json]`：打印当前项目的管理 Agent 引导提示词

命令函数签名 func(client: HubClient, args) -> int；助手用 `from . import cli as core`（如 core._print_json）。
"""

from __future__ import annotations

import argparse
import urllib.parse
from typing import Any

from .db_team import VALID_AGENT_STATUSES


def _format_agents(agents: list[dict[str, Any]], slug: str) -> str:
    if not agents:
        return f"# {slug} Agent 团队\n（暂无 Agent 成员，可让管理 Agent 调用 team_register_agent 注册）"
    lines = [f"# {slug} Agent 团队（{len(agents)} 名）"]
    for a in agents:
        name = f" {a['display_name']}" if a.get("display_name") else ""
        title = f" · {a['title']}" if a.get("title") else ""
        dm_tag = " [全局私聊]" if a.get("can_view_all_dms") else ""
        mute_tag = " [禁言管理]" if a.get("can_mute") else ""
        lines.append(
            f"- [#{a['id']}] @{a['handle']}{name}{title} [{a['status']}]{dm_tag}{mute_tag} "
            f"| 归属: {a['owner_username']}"
        )
    return "\n".join(lines)


def _cmd_agents(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    agents = client.request(
        "GET",
        f"/api/projects/{encoded}/agents",
        params={"owner_username": args.owner, "status": args.status},
    )
    if args.json:
        core._print_json(agents)
    else:
        print(_format_agents(agents or [], slug))
    return 0


def _cmd_prompt(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    resp = client.request(
        "GET",
        f"/api/projects/{encoded}/agent-prompt",
        params={"origin": args.origin, "role": args.role},
    )
    if args.json:
        core._print_json(resp)
    else:
        print(resp["prompt_md"])
    return 0


def _cmd_agent_perm(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core
    import sys

    if args.all_dms is None and args.mute is None:
        print("错误: 请至少指定 --all-dms on|off 或 --mute on|off 之一", file=sys.stderr)
        return 1

    slug = core.resolve_cli_project_slug(client, args.project)
    encoded = urllib.parse.quote(slug, safe="")
    agents = client.request("GET", f"/api/projects/{encoded}/agents") or []
    wanted_handle = str(args.handle).strip().lstrip("@")
    target = next((a for a in agents if a.get("handle") == wanted_handle), None)
    if target is None:
        print(f"错误: 项目 {slug} 中找不到 Agent @{wanted_handle}", file=sys.stderr)
        return 1
    body: dict[str, Any] = {}
    if args.all_dms is not None:
        body["can_view_all_dms"] = args.all_dms == "on"
    if args.mute is not None:
        body["can_mute"] = args.mute == "on"
    updated = client.request(
        "PATCH",
        f"/api/agents/{target['id']}",
        body=body,
    )
    if args.json:
        core._print_json(updated)
    else:
        msgs: list[str] = []
        if args.all_dms is not None:
            msgs.append(
                "已授予全局私聊查看与插话权限"
                if updated.get("can_view_all_dms")
                else "已收回全局私聊权限（恢复仅看本人私聊）"
            )
        if args.mute is not None:
            msgs.append(
                "已授予禁言管理权限（可执行单频道与全局禁言/解禁，严禁禁言管理员）"
                if updated.get("can_mute")
                else "已收回禁言管理权限（恢复默认权限）"
            )
        print(f"@{updated['handle']}：{'；'.join(msgs)}")
    return 0


def _cmd_agent_token_issue(client: Any, args: Any) -> int:
    from .cli import _print_json, _resolve_project_slug

    slug = _resolve_project_slug(client, args.project)
    agents = client.request("GET", f"/api/projects/{slug}/agents") or []
    target = next((a for a in agents if a.get("handle") == args.handle), None)
    if target is None:
        raise ValueError(f"项目 {slug} 中未找到 Agent @{args.handle}")
    issued = client.request(
        "POST",
        f"/api/agents/{target['id']}/tokens",
        body={"label": args.label},
    )
    if args.json:
        _print_json(issued)
    else:
        print(f"已为 @{issued['agent_handle']} 签发独立 Agent Token（明文仅展示一次，请妥善保存）：")
        print(f"  Token ID: {issued['id']} | label={issued['label']}")
        print(f"  Token:    {issued['token']}")
        print("  优势:     使用该 Token 后，所有 MCP/REST/watch-chat 请求自动绑定身份，无需手传 sender_handle / reader_handle。")
    return 0


def _cmd_agent_token_list(client: Any, args: Any) -> int:
    from .cli import _print_json, _resolve_project_slug

    slug = _resolve_project_slug(client, args.project)
    agents = client.request("GET", f"/api/projects/{slug}/agents") or []
    target = next((a for a in agents if a.get("handle") == args.handle), None)
    if target is None:
        raise ValueError(f"项目 {slug} 中未找到 Agent @{args.handle}")
    tokens = client.request("GET", f"/api/agents/{target['id']}/tokens") or []
    if args.json:
        _print_json(tokens)
        return 0
    if not tokens:
        print(f"@{args.handle} 尚未签发独立 Agent Token")
        return 0
    for t in tokens:
        st = "active" if t.get("is_active") else f"revoked({t.get('revoked_at')})"
        print(f"- [#{t['id']}] {t['token_prefix']}... label={t['label']} [{st}]")
    return 0


def _cmd_agent_token_revoke(client: Any, args: Any) -> int:
    from .cli import _print_json

    revoked = client.request("DELETE", f"/api/agent-tokens/{args.token_id}")
    if args.json:
        _print_json(revoked)
    else:
        print(f"已吊销独立 Agent Token #{revoked['id']} ({revoked['token_prefix']}...)")
    return 0


def register(subparsers: Any) -> None:
    p_agents = subparsers.add_parser("agents", help="查看项目 Agent 团队成员")
    p_agents.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_agents.add_argument("--owner", default=None, help="按所属人类用户名过滤")
    p_agents.add_argument(
        "--status", choices=VALID_AGENT_STATUSES, default=None, help="按在线状态过滤"
    )
    p_agents.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_agents.set_defaults(func=_cmd_agents)

    p_prompt = subparsers.add_parser(
        "prompt", help="打印当前项目的主 Agent / 独立辅 Agent 引导提示词（粘给 AI Agent 即可接入）"
    )
    p_prompt.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_prompt.add_argument(
        "--role",
        choices=("lead", "member"),
        default="lead",
        help="提示词角色：lead=科研管理主 Agent（默认），member=手动启动的独立协作辅 Agent（Antigravity/Codex 等）",
    )
    p_prompt.add_argument(
        "--origin",
        default=None,
        help="提示词中使用的访问地址（如 http://192.168.1.10:8770，默认取 CLI 连接地址）",
    )
    p_prompt.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_prompt.set_defaults(func=_cmd_prompt)

    p_perm = subparsers.add_parser(
        "agent-perm", help="管理员授予或收回指定 Agent 的特权（全局私聊 / 禁言管理）"
    )
    p_perm.add_argument("handle", help="目标 Agent handle（如 local-admin-lead）")
    p_perm.add_argument(
        "--all-dms",
        choices=("on", "off"),
        default=None,
        help="on=允许查看并插话全部私聊，off=恢复仅可见本人参与的私聊",
    )
    p_perm.add_argument(
        "--mute",
        choices=("on", "off"),
        default=None,
        help="on=允许执行单频道与项目全局禁言/解禁（严禁禁言管理员），off=收回禁言管理权限",
    )
    p_perm.add_argument("--project", default=None, help="项目 slug（单项目可省）")
    p_perm.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_perm.set_defaults(func=_cmd_agent_perm)

    p_atok = subparsers.add_parser(
        "agent-token", help="管理一 Agent 一独立 Token（免手传 sender_handle/reader_handle，防兄弟冒充）"
    )
    atok_sub = p_atok.add_subparsers(dest="agent_token_command", required=True)

    p_ai = atok_sub.add_parser("issue", help="为指定 Agent 签发独立 Token")
    p_ai.add_argument("handle", help="目标 Agent handle")
    p_ai.add_argument("--project", "-p", default=None, help="项目 slug（单项目可省）")
    p_ai.add_argument("--label", default="default", help="Token 标签")
    p_ai.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ai.set_defaults(func=_cmd_agent_token_issue)

    p_al = atok_sub.add_parser("list", help="列出指定 Agent 的独立 Token 元数据")
    p_al.add_argument("handle", help="目标 Agent handle")
    p_al.add_argument("--project", "-p", default=None, help="项目 slug（单项目可省）")
    p_al.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_al.set_defaults(func=_cmd_agent_token_list)

    p_ar = atok_sub.add_parser("revoke", help="吊销指定独立 Agent Token")
    p_ar.add_argument("token_id", type=int, help="待吊销的 Agent Token ID")
    p_ar.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ar.set_defaults(func=_cmd_agent_token_revoke)
