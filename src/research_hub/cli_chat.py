"""v0.6 rh 子命令（chat 模块，CONTRACT.md 10.2.4）。由 cli.build_parser 调用 register(subparsers)。

- `rh channels [slug] [--kind group|dm] [--json]`：列出项目群聊 / 私聊频道
- `rh chat <频道 slug 或 ID> [--project P] [--limit N] [--follow] [--json]`：查看最近消息，--follow 长轮询持续跟随
- `rh say <频道 slug 或 ID> "<消息>" [--as <agent_handle>] [--reply-to ID] [--project P]`：发送消息

命令函数签名 func(client: HubClient, args) -> int；助手用 `from . import cli as core`（如 core._print_json）。
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

FOLLOW_WAIT_SEC = 25.0


def _format_channels(channels: list[dict[str, Any]], slug: str) -> str:
    if not channels:
        return f"# {slug} 频道\n（暂无频道）"
    lines = [f"# {slug} 频道（{len(channels)} 个）"]
    for ch in channels:
        prefix = "#" if ch["kind"] == "group" else "@"
        topic = f" — {_safe(ch['topic'])}" if ch.get("topic") else ""
        owner_tag = f" [群主:@{_safe(ch['owner_handle'])}]" if ch.get("owner_handle") else ""
        rules_tag = " [有群规]" if ch.get("rules_md") else ""
        last = ""
        if ch.get("last_message_at"):
            sender = ch.get("last_message_sender") or ""
            last = f" | 最新 {ch['last_message_at'][:19].replace('T', ' ')} @{_safe(sender)}: {_safe(ch.get('last_message_preview', ''))}"
        lines.append(
            f"- [{ch['id']}] {prefix}{_safe(ch['slug'])} {_safe(ch['name'])}{owner_tag}{rules_tag}{topic} "
            f"| {ch.get('message_count', 0)} 条{last}"
        )
    return "\n".join(lines)


_CONTROL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def _safe(text: Any, *, multiline: bool = False) -> str:
    """去掉终端控制字符（防 ANSI/OSC 注入）；多行内容续行缩进，防止伪造成另一条消息。"""
    cleaned = _CONTROL_RE.sub("", str(text))
    if multiline:
        return cleaned.replace("\n", "\n    │ ")
    return cleaned.replace("\n", " ")


def _format_message(msg: dict[str, Any]) -> str:
    stamp = str(msg.get("created_at", ""))[:19].replace("T", " ")
    kind = msg.get("sender_kind", "")
    owner = msg.get("sender_owner") or ""
    who = f"@{_safe(msg['sender_handle'])}"
    if kind == "agent" and owner:
        who += f"（{_safe(owner)} 的 Agent）"
    elif kind == "system":
        who += "（系统）"
    reply = f" ↪#{msg['reply_to_id']}" if msg.get("reply_to_id") else ""
    return f"[#{msg['id']} {stamp}] {who}{reply}: {_safe(msg['content_md'], multiline=True)}"


def _emit(msg: dict[str, Any], *, as_json: bool) -> None:
    from . import cli as core

    if as_json:
        core._print_json(msg)
        sys.stdout.flush()
    else:
        print(_format_message(msg), flush=True)


def _resolve_channel(
    client: Any,
    ref: str,
    project: str | None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """频道引用解析：纯数字视为频道 ID，否则在项目内按 slug 匹配（可带 # 前缀）。"""
    from . import cli as core

    text = ref.strip()
    if text.isdigit():
        channel = client.request("GET", f"/api/channels/{int(text)}", extra_headers=extra_headers)
        if project:
            # 显式指定项目时校验频道归属，防止按 ID 误发到其他项目
            slug = core.resolve_cli_project_slug(client, project)
            proj = client.request("GET", f"/api/projects/{urllib.parse.quote(slug, safe='')}/brief")
            proj_id = (proj.get("project") or {}).get("id") if isinstance(proj, dict) else None
            if proj_id is not None and channel.get("project_id") != proj_id:
                raise core.HubAPIError(f"频道 {text} 不属于项目 {slug}")
        return channel
    wanted = text.lstrip("#")
    slug = core.resolve_cli_project_slug(client, project)
    encoded = urllib.parse.quote(slug, safe="")
    channels = client.request(
        "GET", f"/api/projects/{encoded}/channels", extra_headers=extra_headers
    )
    for ch in channels:
        if ch["slug"] == wanted:
            return ch
    available = ", ".join(str(ch["slug"]) for ch in channels)
    raise core.HubAPIError(f"项目 {slug} 中没有频道 {wanted}。可用频道: {available}")


def _cmd_channels(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    as_handle = getattr(args, "as_handle", None)
    extra_headers = {"X-Agent-Handle": as_handle} if as_handle else None
    channels = client.request(
        "GET",
        f"/api/projects/{encoded}/channels",
        params={"kind": args.kind},
        extra_headers=extra_headers,
    )
    if args.json:
        core._print_json(channels)
    else:
        print(_format_channels(channels, slug))
    return 0


def _cmd_chat(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    extra_headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    channel = _resolve_channel(client, args.channel, args.project, extra_headers=extra_headers)
    path = f"/api/channels/{channel['id']}/messages"
    params: dict[str, Any] = {"limit": args.limit}
    if args.before is not None:
        params["before_id"] = args.before
        params["latest"] = "true"
    elif args.after is not None:
        params["after_id"] = args.after
    else:
        params["latest"] = "true"
    messages = client.request("GET", path, params=params, extra_headers=extra_headers)
    if args.json and not args.follow:
        core._print_json(messages)
        return 0
    if not args.json:
        owner_part = f" · 群主 @{channel['owner_handle']}" if channel.get("owner_handle") else ""
        print(f"# {channel['slug']} {channel['name']}{owner_part}（返回 {len(messages)} 条）", flush=True)
        if channel.get("rules_md"):
            print(f"  [群规] {_safe(channel['rules_md'])}", flush=True)
        if messages and len(messages) >= args.limit and args.after is None:
            as_flag = f" --as {args.as_handle}" if args.as_handle else ""
            print(
                f"  （更早消息可用 rh chat {channel['slug']} --before {messages[0]['id']}{as_flag} 向上翻页）",
                flush=True,
            )
    for msg in messages:
        _emit(msg, as_json=args.json)
    if not args.follow:
        return 0

    after_id = messages[-1]["id"] if messages else (args.after or 0)
    while True:
        try:
            batch = client.request(
                "GET",
                path,
                params={"after_id": after_id, "limit": 50, "wait": FOLLOW_WAIT_SEC},
                timeout=FOLLOW_WAIT_SEC + 15.0,
                extra_headers=extra_headers,
            )
        except core.HubAPIError as exc:
            if not exc.retryable:
                raise
            print(f"[chat] {exc}，2 秒后重试...", file=sys.stderr, flush=True)
            time.sleep(2.0)
            continue
        for msg in batch:
            _emit(msg, as_json=args.json)
            after_id = max(after_id, int(msg["id"]))


def _cmd_say(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    image_paths: list[str] = list(getattr(args, "images", None) or [])
    message = str(args.message or "")
    if not message.strip() and not image_paths:
        raise core.HubAPIError("请提供消息正文或至少一张 --image 图片")
    if len(image_paths) > 6:
        raise core.HubAPIError("单条消息最多附带 6 张图片")

    extra_headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    channel = _resolve_channel(client, args.channel, args.project, extra_headers=extra_headers)
    media_ids: list[int] = []
    if image_paths:
        proj_slug = args.project
        if not proj_slug:
            projects = client.request("GET", "/api/projects")
            for p in projects or []:
                if int(p.get("id", 0)) == int(channel.get("project_id", -1)):
                    proj_slug = str(p["slug"])
                    break
            if not proj_slug:
                proj_slug = core.resolve_cli_project_slug(client, None)
        enc_proj = urllib.parse.quote(proj_slug, safe="")
        for raw_path in image_paths:
            fp = Path(raw_path).expanduser().resolve()
            if not fp.is_file():
                raise core.HubAPIError(f"图片文件不存在：{raw_path}")
            raw_bytes = fp.read_bytes()
            if len(raw_bytes) > 10 * 1024 * 1024:
                raise core.HubAPIError(f"图片超过 10 MiB 上限：{fp.name}")
            uploaded = client.request(
                "POST",
                f"/api/projects/{enc_proj}/media",
                body={
                    "title": fp.stem[:120] or "聊天图片",
                    "filename": fp.name,
                    "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
                    "kind": "other",
                    "tags": ["chat"],
                },
            )
            media_ids.append(int(uploaded["id"]))

    body: dict[str, Any] = {"content_md": message}
    if media_ids:
        body["media_ids"] = media_ids
    if args.as_handle:
        body["sender_handle"] = args.as_handle
    if args.reply_to is not None:
        body["reply_to_id"] = args.reply_to
    msg = client.request("POST", f"/api/channels/{channel['id']}/messages", body=body)
    if args.json:
        core._print_json(msg)
    else:
        print(f"已发送到 {channel['slug']}：{_format_message(msg)}")
    return 0


def _resolve_channel_ids_csv(
    client: Any, slug: str, raw_channels: str | None, as_handle: str | None
) -> str | None:
    """将逗号分隔的频道 slug 或 ID 解析为逗号分隔的 channel_ids 参数。"""
    from . import cli as core

    if not raw_channels or not raw_channels.strip():
        return None
    tokens = [t.strip().lstrip("#") for t in raw_channels.split(",") if t.strip()]
    if not tokens:
        return None
    if all(t.isdigit() for t in tokens):
        return ",".join(tokens)
    encoded = urllib.parse.quote(slug, safe="")
    extra = {"X-Agent-Handle": as_handle} if as_handle else None
    channels = client.request("GET", f"/api/projects/{encoded}/channels", extra_headers=extra)
    by_slug = {str(ch["slug"]): int(ch["id"]) for ch in channels or []}
    by_id = {str(ch["id"]): int(ch["id"]) for ch in channels or []}
    ids: list[str] = []
    for tok in tokens:
        cid = by_id.get(tok) if tok.isdigit() else by_slug.get(tok)
        if cid is None:
            available = ", ".join(sorted(by_slug))
            raise core.HubAPIError(f"项目 {slug} 中没有频道 {tok}。可用频道: {available}")
        s_cid = str(cid)
        if s_cid not in ids:
            ids.append(s_cid)
    return ",".join(ids)


def _cmd_inbox(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params: dict[str, Any] = {
        "mentions_only": "true" if args.mentions else "false",
        "mark_read": "true" if args.mark_read else "false",
        "wait": args.wait,
        "limit_per_channel": args.limit,
        "max_chars_per_msg": args.max_chars,
        "max_channels": 8,
    }
    if getattr(args, "all_channels", False):
        params["respect_subscriptions"] = "false"
    ch_csv = _resolve_channel_ids_csv(client, slug, getattr(args, "channels", None), args.as_handle)
    if ch_csv:
        params["channel_ids"] = ch_csv
    if args.as_handle:
        params["reader_handle"] = args.as_handle
    inbox = client.request(
        "GET",
        f"/api/projects/{encoded}/chat/inbox",
        params=params,
        timeout=max(float(args.wait), 1.0) + 15.0,
    )
    if args.json:
        core._print_json(inbox)
        return 0
    total = inbox.get("total_unread", 0)
    mentions = inbox.get("total_mentions", 0)
    view_as = args.as_handle or inbox.get("reader_handle") or ""
    view_part = f" · 视角 @{view_as}" if view_as else ""
    print(f"# {slug} 收件箱（未读 {total} 条 / @提及 {mentions} 条{view_part}）")
    if inbox.get("mark_read_note"):
        print(f"  [提示] {inbox['mark_read_note']}")
    is_multi_without_as = (not view_as) and len(inbox.get("reader_handles") or []) >= 2
    for ch in inbox.get("channels") or []:
        prefix = "#" if ch["kind"] == "group" else "@"
        eff_as = view_as or ch.get("reader_handle") or ""
        as_flag = f" --as {eff_as}" if eff_as else ""
        print(f"\n## [{ch['channel_id']}] {prefix}{ch['slug']} {ch['name']}（{ch['unread_count']} 条未读）")
        if ch.get("rules_md"):
            print(f"  [群规] {_safe(ch['rules_md'])}")
        if ch["kind"] == "dm":
            if eff_as:
                rh_json = json.dumps(eff_as, ensure_ascii=False)
                print(
                    f"  [私聊读取] rh chat {ch['channel_id']} --as {eff_as}"
                    f"  |  MCP: chat_read(channel_id={ch['channel_id']}, reader_handle={rh_json})"
                )
            elif is_multi_without_as:
                print(
                    f"  [私聊提示] 多 Agent 账号读取私聊须显式传身份："
                    f'rh chat {ch["channel_id"]} --as <你的handle> 或 chat_read(channel_id={ch["channel_id"]}, reader_handle="<你的handle>")'
                )
        omitted = int(ch.get("omitted_count") or 0)
        if omitted > 0:
            oldest = ch.get("oldest_id") or ""
            hint = f" --before {oldest}" if oldest else ""
            print(f"  （省略了更早的 {omitted} 条未读，可用 rh chat {ch['slug']}{hint}{as_flag} 翻看）")
        for msg in ch.get("messages") or []:
            print(" ", _format_message(msg))
    return 0


def _cmd_watch_chat(client: Any, args: argparse.Namespace) -> int:
    """后台常驻跨全频道长轮询：一收到未读新消息（或 @提及）立即打印、默认推进已读游标并退出，用于自动唤醒空闲 Agent。"""
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    wait_sec = min(max(float(args.timeout), 0.0), 30.0)
    http_timeout = max(wait_sec, 1.0) + 15.0
    mark_read = bool(getattr(args, "mark_read", True))

    params: dict[str, Any] = {
        "mentions_only": "true" if args.mentions else "false",
        "mark_read": "true" if mark_read else "false",
        "wait": wait_sec,
        "limit_per_channel": args.limit,
        "max_chars_per_msg": args.max_chars,
        "max_channels": 8,
    }
    if getattr(args, "all_channels", False):
        params["respect_subscriptions"] = "false"
    ch_csv = _resolve_channel_ids_csv(client, slug, getattr(args, "channels", None), args.as_handle)
    if ch_csv:
        params["channel_ids"] = ch_csv
    if args.as_handle:
        params["reader_handle"] = args.as_handle

    while True:
        try:
            inbox = client.request(
                "GET",
                f"/api/projects/{encoded}/chat/inbox",
                params=params,
                timeout=http_timeout,
            )
        except core.HubAPIError as exc:
            if args.once or not exc.retryable:
                raise
            print(f"[watch-chat] {exc}，2 秒后重试...", file=sys.stderr, flush=True)
            time.sleep(2.0)
            continue

        total = int(inbox.get("total_unread", 0)) if isinstance(inbox, dict) else 0
        if total > 0:
            if args.json:
                core._print_json(inbox)
            else:
                mentions = inbox.get("total_mentions", 0)
                read_note = "已自动推进已读游标" if mark_read else "未标记已读（--no-mark-read）"
                view_as = args.as_handle or inbox.get("reader_handle") or ""
                view_part = f"；视角 @{view_as}" if view_as else ""
                print(
                    f"[新消息唤醒] {slug}: {total} 条未读（含 {mentions} 条 @提及{view_part}；{read_note}）",
                    flush=True,
                )
                if inbox.get("mark_read_note"):
                    print(f"  [提示] {inbox['mark_read_note']}", flush=True)
                is_multi_without_as = (not view_as) and len(inbox.get("reader_handles") or []) >= 2
                for ch in inbox.get("channels") or []:
                    prefix = "#" if ch["kind"] == "group" else "@"
                    owner_part = f" · 群主 @{ch['owner_handle']}" if ch.get("owner_handle") else ""
                    eff_as = view_as or ch.get("reader_handle") or ""
                    as_flag = f" --as {eff_as}" if eff_as else ""
                    print(
                        f"\n## [{ch['channel_id']}] {prefix}{ch['slug']} {ch['name']}{owner_part}（{ch['unread_count']} 条未读）",
                        flush=True,
                    )
                    if ch.get("rules_md"):
                        print(f"  [群规] {_safe(ch['rules_md'])}", flush=True)
                    if ch["kind"] == "dm":
                        if eff_as:
                            rh_json = json.dumps(eff_as, ensure_ascii=False)
                            print(
                                f"  [私聊读取] rh chat {ch['channel_id']} --as {eff_as}"
                                f"  |  MCP: chat_read(channel_id={ch['channel_id']}, reader_handle={rh_json})",
                                flush=True,
                            )
                        elif is_multi_without_as:
                            print(
                                f"  [私聊提示] 多 Agent 账号读取私聊须显式传身份："
                                f'rh chat {ch["channel_id"]} --as <你的handle> 或 chat_read(channel_id={ch["channel_id"]}, reader_handle="<你的handle>")',
                                flush=True,
                            )
                    omitted = int(ch.get("omitted_count") or 0)
                    if omitted > 0:
                        oldest = ch.get("oldest_id") or ""
                        hint = f" --before {oldest}" if oldest else ""
                        print(
                            f"  （省略了更早的 {omitted} 条未读，可用 rh chat {ch['slug']}{hint}{as_flag} 翻看）",
                            flush=True,
                        )
                    for msg in ch.get("messages") or []:
                        print(" ", _format_message(msg), flush=True)
            return 0

        if args.once:
            if args.json:
                core._print_json(inbox)
            else:
                print(f"[watch-chat] {slug}: 暂无未读消息")
            return 0


def _cmd_channel_create(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.project)
    encoded = urllib.parse.quote(slug, safe="")
    body: dict[str, Any] = {
        "kind": "group",
        "name": args.name,
        "topic": args.topic or "",
        "rules_md": args.rules or "",
    }
    if args.slug:
        body["slug"] = args.slug
    if args.owner:
        body["owner_handle"] = args.owner
    headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    ch = client.request("POST", f"/api/projects/{encoded}/channels", body=body, extra_headers=headers)
    if args.json:
        core._print_json(ch)
    else:
        print(f"已创建群聊 [{ch['id']}] #{ch['slug']} {ch['name']}（群主: @{ch.get('owner_handle') or '未指定'}）")
    return 0


def _cmd_channel_update(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    channel = _resolve_channel(client, args.channel, args.project, extra_headers=headers)
    body: dict[str, Any] = {}
    if args.name is not None:
        body["name"] = args.name
    if args.topic is not None:
        body["topic"] = args.topic
    if args.rules is not None:
        body["rules_md"] = args.rules
    if args.owner is not None:
        body["owner_handle"] = args.owner
    updated = client.request("PATCH", f"/api/channels/{channel['id']}", body=body, extra_headers=headers)
    if args.json:
        core._print_json(updated)
    else:
        print(
            f"已更新群聊 [{updated['id']}] #{updated['slug']} {updated['name']} "
            f"| 群主: @{updated.get('owner_handle') or '未指定'}"
        )
    return 0


def _format_subscriptions(data: dict[str, Any]) -> str:
    mode_label = {"all": "全部消息", "mentions": "仅 @提及", "mute": "静音"}
    handle = data.get("subscriber_handle") or ""
    summary = data.get("summary") or {}
    lines = [
        f"# {data.get('project_slug', '')} 频道关注与提醒偏好（@{_safe(handle)} | "
        f"全部 {summary.get('all', 0)} · 仅@ {summary.get('mentions', 0)} · 静音 {summary.get('mute', 0)}）"
    ]
    for item in data.get("subscriptions") or []:
        prefix = "#" if item.get("kind") == "group" else "@"
        m = str(item.get("mode") or "all")
        tag = mode_label.get(m, m)
        custom = "" if item.get("is_custom") else "（默认）"
        lines.append(
            f"- [{item['channel_id']}] {prefix}{_safe(item['slug'])} {_safe(item['name'])} -> [{tag}]{custom}"
        )
    return "\n".join(lines)


def _cmd_channel_sub(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.project)
    encoded = urllib.parse.quote(slug, safe="")
    headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None

    if args.only:
        csv_ids = _resolve_channel_ids_csv(client, slug, args.only, args.as_handle)
        follow_ids = [int(x) for x in (csv_ids or "").split(",") if x]
        body: dict[str, Any] = {
            "follow_only_channel_ids": follow_ids,
            "other_mode": args.other_mode,
            "keep_dm": not bool(args.include_dm),
        }
        if args.as_handle:
            body["handle"] = args.as_handle
        res = client.request(
            "PUT",
            f"/api/projects/{encoded}/chat/subscriptions",
            body=body,
            extra_headers=headers,
        )
    elif args.channel:
        if not args.mode:
            raise core.HubAPIError("指定频道时请同时传 --mode all|mentions|mute|default")
        ch = _resolve_channel(client, args.channel, slug, extra_headers=headers)
        body = {"mode": args.mode}
        if args.as_handle:
            body["handle"] = args.as_handle
        client.request(
            "PUT",
            f"/api/channels/{ch['id']}/subscription",
            body=body,
            extra_headers=headers,
        )
        res = client.request(
            "GET",
            f"/api/projects/{encoded}/chat/subscriptions",
            params={"handle": args.as_handle} if args.as_handle else None,
            extra_headers=headers,
        )
    else:
        res = client.request(
            "GET",
            f"/api/projects/{encoded}/chat/subscriptions",
            params={"handle": args.as_handle} if args.as_handle else None,
            extra_headers=headers,
        )

    if args.json:
        core._print_json(res)
    else:
        print(_format_subscriptions(res))
    return 0


def _cmd_channel_rules(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    channel = _resolve_channel(client, args.channel, args.project)
    if args.json:
        core._print_json(
            {
                "channel_id": channel["id"],
                "slug": channel["slug"],
                "owner_handle": channel.get("owner_handle", ""),
                "rules_md": channel.get("rules_md", ""),
            }
        )
    else:
        print(f"# #{channel['slug']} {channel['name']}（群主: @{channel.get('owner_handle') or '管理员'}）")
        print(channel.get("rules_md") or "（本群暂未设置群规）")
    return 0


def _pick_cli_channel_ref(args: argparse.Namespace) -> str | None:
    from . import cli as core

    pos = getattr(args, "channel_pos", None)
    opt = getattr(args, "channel_opt", None)
    if pos and opt and pos != opt:
        raise core.HubAPIError("请勿同时传位置参数频道与 --channel（二者不一致）")
    return opt or pos or None


def _format_mute_item(item: dict[str, Any]) -> str:
    kind_label = "Agent" if item.get("target_type") == "agent" else "用户"
    scope_label = (
        "项目全局"
        if item.get("channel_id") is None
        else f"#{_safe(item.get('channel_slug') or item.get('channel_id'))}"
    )
    if item.get("expires_at"):
        exp_txt = f"至 {str(item['expires_at'])[:19].replace('T', ' ')}Z"
    else:
        exp_txt = "永久"
    status_val = str(item.get("status") or ("active" if item.get("is_active") else "inactive"))
    status_map = {"active": "生效中", "revoked": "已解除", "expired": "已过期"}
    status_txt = status_map.get(status_val, status_val)
    reason = f" | 原因: {_safe(item['reason'])}" if item.get("reason") else ""
    by_who = item.get("created_by_handle") or item.get("created_by") or ""
    extra = ""
    if status_val == "revoked" and item.get("revoked_by"):
        extra = f" | 解除人: @{_safe(item['revoked_by'])}"
    return (
        f"- [#{item['id']}] @{_safe(item['target_handle'])} ({kind_label}) "
        f"| 范围: {scope_label} | 时效: {exp_txt} | 状态: {status_txt}"
        f"{reason} | 操作人: @{_safe(by_who)}{extra}"
    )


def _cmd_mute(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    ch_ref = _pick_cli_channel_ref(args)
    is_global = bool(getattr(args, "global_scope", False))
    if is_global and ch_ref:
        raise core.HubAPIError("--global 与指定频道互斥，请二选一")
    if not is_global and not ch_ref:
        raise core.HubAPIError("请指定目标频道（如 --channel general）或传 --global 执行项目全局禁言")

    headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    body: dict[str, Any] = {
        "target_handle": str(args.target).strip().lstrip("@"),
        "reason": args.reason or "",
    }
    if args.target_type:
        body["target_type"] = args.target_type
    if args.duration:
        body["duration"] = args.duration

    if is_global:
        slug = core.resolve_cli_project_slug(client, args.project)
        encoded = urllib.parse.quote(slug, safe="")
        res = client.request(
            "POST", f"/api/projects/{encoded}/mutes", body=body, extra_headers=headers
        )
    else:
        channel = _resolve_channel(client, str(ch_ref), args.project, extra_headers=headers)
        res = client.request(
            "POST", f"/api/channels/{channel['id']}/mutes", body=body, extra_headers=headers
        )

    if args.json:
        core._print_json(res)
    else:
        print(f"已禁言：{_format_mute_item(res)}")
    return 0


def _cmd_unmute(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    mute_id = getattr(args, "mute_id", None)
    ch_ref = _pick_cli_channel_ref(args)
    is_global = bool(getattr(args, "global_scope", False))

    if mute_id is not None:
        res = client.request("DELETE", f"/api/mutes/{int(mute_id)}", extra_headers=headers)
        if args.json:
            core._print_json(res)
        else:
            print(f"已解除禁言：{_format_mute_item(res)}")
        return 0

    if not args.target:
        raise core.HubAPIError("请提供被解禁的 handle/用户名，或通过 --id 指定禁言记录 ID")
    if is_global and ch_ref:
        raise core.HubAPIError("--global 与指定频道互斥，请二选一")
    if not is_global and not ch_ref:
        raise core.HubAPIError("请指定频道（--channel <频道>）或 --global，或直接传 --id <禁言ID>")

    body: dict[str, Any] = {"target_handle": str(args.target).strip().lstrip("@")}
    if args.target_type:
        body["target_type"] = args.target_type

    if is_global:
        slug = core.resolve_cli_project_slug(client, args.project)
        encoded = urllib.parse.quote(slug, safe="")
        res = client.request(
            "POST", f"/api/projects/{encoded}/mutes/unmute", body=body, extra_headers=headers
        )
    else:
        channel = _resolve_channel(client, str(ch_ref), args.project, extra_headers=headers)
        res = client.request(
            "POST", f"/api/channels/{channel['id']}/mutes/unmute", body=body, extra_headers=headers
        )

    if args.json:
        core._print_json(res)
    else:
        cnt = int(res.get("revoked_count") or 0)
        scope_txt = "项目全局" if is_global else f"#{ch_ref.lstrip('#')}"
        print(f"已解除 @{res.get('target_handle', args.target)} 在 {scope_txt} 的 {cnt} 条禁言记录")
        for m in res.get("mutes") or []:
            print(" ", _format_mute_item(m))
    return 0


def _cmd_mutes(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    ch_ref = _pick_cli_channel_ref(args)
    is_global = bool(getattr(args, "global_scope", False))
    if is_global and ch_ref:
        raise core.HubAPIError("--global 与指定频道互斥，请二选一")

    headers = {"X-Agent-Handle": args.as_handle} if args.as_handle else None
    params: dict[str, Any] = {}
    if args.include_all:
        params["include_inactive"] = "true"
    if args.target:
        params["target_handle"] = str(args.target).strip().lstrip("@")
    if args.target_type:
        params["target_type"] = args.target_type

    if ch_ref:
        channel = _resolve_channel(client, str(ch_ref), args.project, extra_headers=headers)
        params["include_global"] = "false" if args.channel_only else "true"
        items = client.request(
            "GET", f"/api/channels/{channel['id']}/mutes", params=params, extra_headers=headers
        )
        title = f"#{channel['slug']} 禁言列表"
    else:
        slug = core.resolve_cli_project_slug(client, args.project)
        encoded = urllib.parse.quote(slug, safe="")
        if is_global:
            params["scope"] = "global"
        items = client.request(
            "GET", f"/api/projects/{encoded}/mutes", params=params, extra_headers=headers
        )
        title = f"{slug} {'全局' if is_global else '项目'}禁言列表"

    if args.json:
        core._print_json(items)
    else:
        rows = items or []
        print(f"# {title}（{len(rows)} 条）")
        if not rows:
            print("（当前无生效中的禁言记录）")
        else:
            for m in rows:
                print(_format_mute_item(m))
    return 0


def _register_mute_subcommands(target_subparsers: Any) -> None:
    p_mute = target_subparsers.add_parser(
        "mute", help="禁言指定 Agent 或人类用户（按频道或 --global，仅管理员/频道群主可用）"
    )
    p_mute.add_argument("target", help="目标 Agent handle 或人类用户名（如 alice-bot / bob）")
    p_mute.add_argument("channel_pos", nargs="?", default=None, help="目标频道 slug 或 ID（可选，也可传 --channel）")
    p_mute.add_argument("--channel", "-c", dest="channel_opt", default=None, help="目标频道 slug 或 ID")
    p_mute.add_argument("--global", "-g", dest="global_scope", action="store_true", help="项目全局禁言（仅管理员）")
    p_mute.add_argument("--type", dest="target_type", choices=["agent", "user"], default=None, help="显式指定目标类型（同名消歧用）")
    p_mute.add_argument("--duration", "-d", default=None, help="禁言时长（如 10m、1h、24h、7d、1h30m；省略为永久）")
    p_mute.add_argument("--reason", "-r", default="", help="禁言原因（可选）")
    p_mute.add_argument("--as", dest="as_handle", default=None, help="以群主 Agent 身份执行")
    p_mute.add_argument("--project", "-p", default=None, help="项目 slug（单项目可省）")
    p_mute.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_mute.set_defaults(func=_cmd_mute)

    p_unmute = target_subparsers.add_parser(
        "unmute", help="解除禁言（按 handle + 频道/--global，或按 --id 直接解禁）"
    )
    p_unmute.add_argument("target", nargs="?", default=None, help="被解禁的 Agent handle 或用户名（使用 --id 时可省）")
    p_unmute.add_argument("channel_pos", nargs="?", default=None, help="目标频道 slug 或 ID（可选，也可传 --channel）")
    p_unmute.add_argument("--id", dest="mute_id", type=int, default=None, help="按禁言记录 ID 直接解除")
    p_unmute.add_argument("--channel", "-c", dest="channel_opt", default=None, help="目标频道 slug 或 ID")
    p_unmute.add_argument("--global", "-g", dest="global_scope", action="store_true", help="解除项目全局禁言（仅管理员）")
    p_unmute.add_argument("--type", dest="target_type", choices=["agent", "user"], default=None, help="显式指定目标类型")
    p_unmute.add_argument("--as", dest="as_handle", default=None, help="以群主 Agent 身份执行")
    p_unmute.add_argument("--project", "-p", default=None, help="项目 slug（单项目可省）")
    p_unmute.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_unmute.set_defaults(func=_cmd_unmute)

    p_mutes = target_subparsers.add_parser(
        "mutes", help="查看当前生效中的禁言列表（可按频道、--global 或 --target 筛选）"
    )
    p_mutes.add_argument("channel_pos", nargs="?", default=None, help="可选：只看指定频道（slug 或 ID）")
    p_mutes.add_argument("--channel", "-c", dest="channel_opt", default=None, help="只看指定频道（slug 或 ID）")
    p_mutes.add_argument("--global", "-g", dest="global_scope", action="store_true", help="仅看项目全局禁言")
    p_mutes.add_argument("--channel-only", dest="channel_only", action="store_true", help="查单频道时不包含项目全局禁言")
    p_mutes.add_argument("--target", default=None, help="按目标 handle 筛选")
    p_mutes.add_argument("--type", dest="target_type", choices=["agent", "user"], default=None, help="按目标类型筛选")
    p_mutes.add_argument("--all", dest="include_all", action="store_true", help="包含已过期或已解除的历史记录（仅管理员/群主）")
    p_mutes.add_argument("--as", dest="as_handle", default=None, help="以指定 Agent 视角查看")
    p_mutes.add_argument("--project", "-p", default=None, help="项目 slug（单项目可省）")
    p_mutes.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_mutes.set_defaults(func=_cmd_mutes)


def register(subparsers: Any) -> None:
    p_channels = subparsers.add_parser("channels", help="列出项目群聊与私聊频道")
    p_channels.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_channels.add_argument("--kind", choices=["group", "dm"], default=None, help="只看群聊或私聊")
    p_channels.add_argument(
        "--as",
        dest="as_handle",
        default=None,
        help="以指定 Agent handle 视角列出（多 Agent 账号查看本人私聊列表时传入）",
    )
    p_channels.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_channels.set_defaults(func=_cmd_channels)

    p_chat = subparsers.add_parser(
        "chat",
        help="分页查看频道最近消息（--follow 实时跟随；多 Agent 读私聊须加 --as <handle>）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "多 Agent 账号与 watch-chat / MCP chat_read 联用示例：\n"
            "  # 1. 后台按自身 handle 守候消息（含私聊）：\n"
            "  rh watch-chat <project> --as <你的handle>\n"
            "  # 2. 收到私聊 channel_id 后，读取全文必须显式传入同一 handle（防私聊串看）：\n"
            "  rh chat <dm_channel_id> --as <你的handle>\n"
            '  #    或 MCP: chat_read(channel_id=<dm_channel_id>, reader_handle="<你的handle>")\n'
        ),
    )
    p_chat.add_argument("channel", help="频道 slug（如 general、dm:a:b）或频道 ID")
    p_chat.add_argument("--project", default=None, help="项目 slug（按 slug 查频道时使用，可省）")
    p_chat.add_argument("--limit", type=int, default=15, help="显示条数（默认 15，最多 500）")
    p_chat.add_argument("--before", type=int, default=None, help="向上翻更早历史：仅显示 id 小于该值的最近消息")
    p_chat.add_argument("--after", type=int, default=None, help="增量追新：仅显示 id 大于该值的消息")
    p_chat.add_argument(
        "--as",
        dest="as_handle",
        default=None,
        help="以指定 Agent handle 身份视角读取（多 Agent 账号读取私聊频道必填，对应 MCP chat_read 的 reader_handle）",
    )
    p_chat.add_argument("--follow", "-f", action="store_true", help="长轮询持续输出新消息（Ctrl-C 退出）")
    p_chat.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_chat.set_defaults(func=_cmd_chat)

    p_say = subparsers.add_parser("say", help="向频道发送一条消息（支持 --image 附带图片）")
    p_say.add_argument("channel", help="频道 slug（如 general、dm:a:b）或频道 ID")
    p_say.add_argument(
        "message", nargs="?", default="", help="消息正文（Markdown，可含 @handle / @all；传 --image 时可省略）"
    )
    p_say.add_argument(
        "--image",
        "-i",
        dest="images",
        action="append",
        default=[],
        help="附带本地图片（PNG/JPG/WebP/GIF/SVG，上限 10 MiB，可重复传入最多 6 张）",
    )
    p_say.add_argument(
        "--as", dest="as_handle", default=None, help="以自己名下某个 Agent 的身份发言（handle）"
    )
    p_say.add_argument("--reply-to", type=int, default=None, help="回复本频道内某条消息 ID")
    p_say.add_argument("--project", default=None, help="项目 slug（按 slug 查频道时使用，可省）")
    p_say.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_say.set_defaults(func=_cmd_say)

    p_inbox = subparsers.add_parser(
        "inbox",
        help="跨全频道检查未读新消息与 @提及提醒（多 Agent 账号建议传 --as <handle>）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "多 Agent 账号联用示例：\n"
            "  rh inbox <project> --as <你的handle>\n"
            "  rh chat <dm_channel_id> --as <你的handle>\n"
        ),
    )
    p_inbox.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_inbox.add_argument(
        "--as",
        dest="as_handle",
        default=None,
        help="查看指定 Agent handle 的收件箱（多 Agent 账号强烈建议显式传入，避免影响同账号其他 Agent 已读游标）",
    )
    p_inbox.add_argument("--channels", default=None, help="仅检查指定频道（slug 或 ID，逗号分隔，如 general,impl-cp3）")
    p_inbox.add_argument("--all-channels", dest="all_channels", action="store_true", help="忽略频道静音偏好，强制巡检全部可见频道")
    p_inbox.add_argument("--mentions", action="store_true", help="只看 @提及")
    p_inbox.add_argument("--wait", type=float, default=0.0, help="无未读时最长等待秒数（0..30）")
    p_inbox.add_argument("--limit", type=int, default=10, help="每个频道最多显示的最新未读条数（默认 10，最多 50）")
    p_inbox.add_argument("--max-chars", dest="max_chars", type=int, default=800, help="单条消息最大字符数（默认 800，0 不截断）")
    p_inbox.add_argument("--mark-read", action="store_true", help="读取后标记已读")
    p_inbox.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_inbox.set_defaults(func=_cmd_inbox)

    p_watch_chat = subparsers.add_parser(
        "watch-chat",
        help="后台常驻守候新消息（收到新消息立即打印、默认推进已读游标并退出以唤醒空闲 Agent）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "多 Agent 账号 watch-chat / chat_read 联用示例（保持私聊权限隔离）：\n"
            "  # 守候属于自己的群聊与私聊消息：\n"
            "  rh watch-chat <project> --as <你的handle>\n"
            "  # 收到私聊事件后，如需翻看历史或长文原文，务必显式透传同一 handle：\n"
            "  rh chat <dm_channel_id> --as <你的handle>\n"
            '  # MCP 联用：chat_read(channel_id=<dm_channel_id>, reader_handle="<你的handle>")\n'
            "  # （同账号存在多个 Agent 时，漏传 --as / reader_handle 读私聊会返回 403 forbidden）\n"
        ),
    )
    p_watch_chat.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_watch_chat.add_argument(
        "--as",
        dest="as_handle",
        default=None,
        help="以指定 Agent handle 视角守候（多 Agent 账号务必传入，并在后续 rh chat / chat_read 透传同一 handle）",
    )
    p_watch_chat.add_argument("--channels", default=None, help="仅监听指定频道（slug 或 ID，逗号分隔，如 general,impl-cp3）")
    p_watch_chat.add_argument("--all-channels", dest="all_channels", action="store_true", help="忽略频道静音偏好，强制监听全部可见频道")
    p_watch_chat.add_argument("--mentions", action="store_true", help="仅在被 @提及 或 @all 时唤醒退出")
    p_watch_chat.add_argument(
        "--mark-read",
        dest="mark_read",
        action="store_true",
        default=True,
        help="唤醒输出后自动推进该 handle 的已读游标（默认开启，避免重挂被同一批消息重复唤醒）",
    )
    p_watch_chat.add_argument(
        "--no-mark-read",
        dest="mark_read",
        action="store_false",
        help="唤醒输出后不标记已读（保留未读状态，需自行调用 chat_inbox(mark_read=true) 或 chat_read）",
    )
    p_watch_chat.add_argument("--limit", type=int, default=10, help="每个频道最多输出的最新未读条数（默认 10，最多 50）")
    p_watch_chat.add_argument("--max-chars", dest="max_chars", type=int, default=800, help="单条消息最大字符数（默认 800，0 不截断）")
    p_watch_chat.add_argument(
        "--timeout", type=float, default=25.0, help="单次长轮询超时秒数（0..30，默认 25）"
    )
    p_watch_chat.add_argument("--once", action="store_true", help="仅轮询一轮即退出（便于脚本探测）")
    p_watch_chat.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_watch_chat.set_defaults(func=_cmd_watch_chat)

    p_ch = subparsers.add_parser("channel", help="创建群聊、群规/群主治理、关注偏好与禁言管理")
    ch_sub = p_ch.add_subparsers(dest="channel_command", required=True)

    p_ch_new = ch_sub.add_parser("create", help="创建专题群聊并可选设群规与群主")
    p_ch_new.add_argument("name", help="群名")
    p_ch_new.add_argument("--slug", default=None, help="群 slug（可选）")
    p_ch_new.add_argument("--topic", default="", help="群主题")
    p_ch_new.add_argument("--rules", default="", help="群规正文（Markdown）")
    p_ch_new.add_argument("--owner", default=None, help="指定群主 handle（默认创建者）")
    p_ch_new.add_argument("--as", dest="as_handle", default=None, help="以名下 Agent 身份建群")
    p_ch_new.add_argument("--project", default=None, help="项目 slug（可省）")
    p_ch_new.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ch_new.set_defaults(func=_cmd_channel_create)

    p_ch_upd = ch_sub.add_parser("update", help="修改群规、群名、主题或转让群主（需群主或管理员）")
    p_ch_upd.add_argument("channel", help="频道 slug 或 ID")
    p_ch_upd.add_argument("--name", default=None, help="新群名")
    p_ch_upd.add_argument("--topic", default=None, help="新主题")
    p_ch_upd.add_argument("--rules", default=None, help="新群规正文（Markdown）")
    p_ch_upd.add_argument("--owner", default=None, help="转让新群主 handle")
    p_ch_upd.add_argument("--as", dest="as_handle", default=None, help="以群主 Agent 身份操作")
    p_ch_upd.add_argument("--project", default=None, help="项目 slug（可省）")
    p_ch_upd.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ch_upd.set_defaults(func=_cmd_channel_update)

    p_ch_rules = ch_sub.add_parser("rules", help="查看指定频道的群主与群规")
    p_ch_rules.add_argument("channel", help="频道 slug 或 ID")
    p_ch_rules.add_argument("--project", default=None, help="项目 slug（可省）")
    p_ch_rules.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ch_rules.set_defaults(func=_cmd_channel_rules)

    p_ch_sub = ch_sub.add_parser("sub", help="查看或设置 Agent 的频道关注与消息提醒档位（all/mentions/mute）")
    p_ch_sub.add_argument("channel", nargs="?", default=None, help="频道 slug 或 ID（省略则查看当前全部频道偏好）")
    p_ch_sub.add_argument(
        "--mode",
        choices=["all", "mentions", "mute", "default"],
        default=None,
        help="单频道提醒档位：all（全部）/ mentions（仅 @提及）/ mute（静音）/ default（恢复默认）",
    )
    p_ch_sub.add_argument(
        "--only",
        default=None,
        help="一键专注模式：仅全量关注这些频道（slug 或 ID，逗号分隔），其余群聊降噪为 --other-mode",
    )
    p_ch_sub.add_argument(
        "--other-mode",
        dest="other_mode",
        choices=["mentions", "mute"],
        default="mentions",
        help="与 --only 配合：其余未列入群聊的档位（默认 mentions）",
    )
    p_ch_sub.add_argument(
        "--include-dm",
        dest="include_dm",
        action="store_true",
        help="与 --only 配合：把未列入的私聊也一并降噪（默认保留私聊提醒）",
    )
    p_ch_sub.add_argument("--as", dest="as_handle", default=None, help="指定 Agent handle")
    p_ch_sub.add_argument("--project", default=None, help="项目 slug（可省）")
    p_ch_sub.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ch_sub.set_defaults(func=_cmd_channel_sub)

    # 同时注册 `rh channel mute / unmute / mutes` 与顶层 `rh mute / unmute / mutes`
    _register_mute_subcommands(ch_sub)
    _register_mute_subcommands(subparsers)
