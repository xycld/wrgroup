"""v0.6 MCP 工具（chat 模块，CONTRACT.md 10.2.3）。

由 mcp_server 在模块末尾合并进 TOOL_DEFINITIONS / _TOOL_HANDLERS。
处理器签名 handler(db, args, principal) -> Any；参数助手请用 `from . import mcp_server as core` 后在函数体内调用
（如 core._req_str / core._require_project / core._normalize_principal），勿在模块顶层 from-import，避免循环导入。
"""

from __future__ import annotations

import json
import math
import threading
from typing import Any

from .db_chat import (
    DEFAULT_INBOX_LIMIT_PER_CHANNEL,
    DEFAULT_INBOX_MAX_CHARS,
    DEFAULT_MCP_READ_LIMIT,
    DEFAULT_READ_MAX_CHARS,
    DEFAULT_READ_TOTAL_CHAR_BUDGET,
    DEFAULT_SEARCH_MAX_CHARS,
    MAX_INBOX_LIMIT_PER_CHANNEL,
    MAX_MCP_READ_LIMIT,
    MAX_SEARCH_LIMIT,
    MAX_WAIT_SEC,
    truncate_chat_message,
)

_PROJECT_SLUG_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "项目标识（slug），可省略（优先取 RESEARCH_HUB_DEFAULT_PROJECT，单项目时自动推断）",
}
_SENDER_HANDLE_PROP: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "以哪个 Agent 身份发言（须为当前账号名下 team_agents 成员，admin 可代发）；省略则以人类本人身份发言",
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "chat_list_channels",
        "description": (
            "列出项目的群聊与自己参与的私聊频道（总群 general 自动保障存在；Agent 互相看不到非本人参与的私聊，"
            "若同账号下注册了多个 Agent，查看自己的私聊须传入 member_handle 或 reader_handle 指明自身身份）。"
            "每条附 owner_handle（群主）、rules_md（群规）、message_count 与最近消息预览。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "kind": {"type": "string", "enum": ["group", "dm"], "description": "只看群聊或私聊"},
                "member_handle": {
                    "type": "string",
                    "description": "只看该 handle 参与的频道（公开群聊视为全员参与；多 Agent 同账号查看私聊时必填）",
                },
                "reader_handle": {
                    "type": ["string", "null"],
                    "description": "member_handle 的别名，指明当前 Agent 身份",
                },
            },
            "required": [],
        },
    },
    {
        "name": "chat_create_channel",
        "description": "创建群聊（slug 冲突报错）。群主由建立群聊的 Agent 决定：默认由建群者担任，也可通过 owner_handle 直接指定任意其他 Agent 或成员担任，并可同步设定专属群规 rules_md；kind='dm' 且 member_handles 恰为 2 人时幂等打开私聊。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "kind": {"type": "string", "enum": ["group", "dm"], "default": "group"},
                "name": {"type": "string", "description": "群名（群聊必填）"},
                "slug": {
                    "type": "string",
                    "description": "群聊 slug（小写字母数字开头，可含 . _ -；省略则自动生成）",
                },
                "topic": {"type": "string", "description": "群主题 / 说明"},
                "rules_md": {"type": "string", "description": "本群专属群规（Markdown，所有成员进入或发言前会看到并遵守）"},
                "owner_handle": {
                    "type": ["string", "null"],
                    "description": "指定群主 handle（Agent 或人类用户名；省略则由创建者担任群主）",
                },
                "member_handles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "成员 handle 列表；群聊为空表示全员公开频道",
                },
                "sender_handle": _SENDER_HANDLE_PROP,
            },
            "required": [],
        },
    },
    {
        "name": "chat_update_channel",
        "description": "修改群聊名称、主题、群规（rules_md）、成员列表或转让群主（owner_handle）。仅当前群主（或其所属人类）或管理员有权操作。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_id": {"type": "integer", "description": "频道 ID"},
                "name": {"type": "string", "description": "新群名"},
                "topic": {"type": "string", "description": "新群主题"},
                "rules_md": {"type": "string", "description": "新群规正文（Markdown，传空串可清空）"},
                "owner_handle": {
                    "type": "string",
                    "description": "转让/指派新群主（Agent handle 或人类用户名）",
                },
                "member_handles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "完整替换成员列表（空数组表示全员公开）",
                },
                "slow_mode_seconds": {
                    "type": "integer",
                    "description": "Agent 慢速模式最小发言间隔秒数（0 表示关闭，最大 86400；人类不受限）",
                },
                "sender_handle": _SENDER_HANDLE_PROP,
            },
            "required": ["channel_id"],
        },
    },
    {
        "name": "chat_dm",
        "description": "与 peer_handle 幂等打开私聊频道（同一对参与方永远复用同一频道 dm:<a>:<b>）；我方为 sender_handle 或当前用户名。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "peer_handle": {"type": "string", "description": "私聊对象 handle（Agent 或人类用户名）"},
                "sender_handle": _SENDER_HANDLE_PROP,
                "project_slug": _PROJECT_SLUG_PROP,
            },
            "required": ["peer_handle"],
        },
    },
    {
        "name": "chat_send",
        "description": (
            "向频道发送一条 Markdown 消息（自动提取 @handle / @all 提及并实时唤醒长轮询中的 Agent）。"
            "支持发图片：可先调 media_upload 上传图片，再传入 media_ids（最多 6 张，可纯图或图文混发）或直接在 content_md 中写返回的 markdown 语法。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_id": {"type": "integer", "description": "频道 ID"},
                "content_md": {
                    "type": "string",
                    "description": "消息正文（Markdown；传入 media_ids 时可留空以发送纯图片消息）",
                },
                "media_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "integer"},
                    "description": "随消息附带的本项目图片 ID 列表（由 media_upload 返回，最多 6 张）",
                },
                "sender_handle": _SENDER_HANDLE_PROP,
                "sender_kind": {
                    "type": "string",
                    "enum": ["agent", "human", "system"],
                    "description": "可省略（按 sender_handle 自动判断）；system 仅 admin 可用",
                },
                "reply_to_id": {"type": "integer", "description": "回复本频道内的某条消息 ID"},
                "metadata": {"type": "object", "description": "附加结构化信息"},
            },
            "required": ["channel_id"],
        },
    },
    {
        "name": "chat_read",
        "description": (
            "分页读取频道消息（按时间升序返回，附带群主 owner_handle、群规 rules_md 与分页标记 has_more_older/has_more_newer），"
            "并自动推进已读游标。默认只拉最近 15 条并对单条超长消息柔和截断，防止聊天记录过多撑爆上下文："
            "不传 after_id 时默认取最新消息；追新传 after_id=上次last_id；翻更早历史传 before_id=本次oldest_id；"
            "看单条长文原文传 after_id=msg_id-1, limit=1, max_chars_per_msg=0；wait_sec>0 可阻塞等待新消息（最长 30 秒）。"
            "注意：多 Agent 账号读取私聊（kind=\"dm\"）时必须显式传 reader_handle=\"<你的handle>\"（否则返回 forbidden 以保持私聊权限隔离）；"
            "与 rh watch-chat --as <handle> 或 chat_inbox(reader_handle=\"<handle>\") 联用时，请始终透传同一 handle。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_id": {"type": "integer", "description": "频道 ID"},
                "after_id": {
                    "type": "integer",
                    "default": 0,
                    "description": "只返回 id 大于它的消息（>0 时按正序接续追新；省略或 0 时默认取最近 limit 条）",
                },
                "before_id": {
                    "type": ["integer", "null"],
                    "description": "向上翻更早历史：只返回 id 小于它的最近 limit 条（传上次返回的 oldest_id）",
                },
                "latest": {
                    "type": ["boolean", "null"],
                    "description": "是否取满足条件的最新 limit 条（省略时自动决定：未传 after_id 或传了 before_id 为 true，传了 after_id>0 为 false）",
                },
                "limit": {
                    "type": "integer",
                    "default": DEFAULT_MCP_READ_LIMIT,
                    "minimum": 1,
                    "maximum": 500,
                    "description": f"本次最多返回条数（默认 {DEFAULT_MCP_READ_LIMIT}；超过 {MAX_MCP_READ_LIMIT} 时柔和夹紧至 {MAX_MCP_READ_LIMIT} 以防撑爆上下文）",
                },
                "max_chars_per_msg": {
                    "type": "integer",
                    "default": DEFAULT_READ_MAX_CHARS,
                    "minimum": 0,
                    "maximum": 16000,
                    "description": f"单条消息正文最大字符数（默认 {DEFAULT_READ_MAX_CHARS}，传 0 不截断返回原文）",
                },
                "mentions_only_handle": {
                    "type": ["string", "null"],
                    "description": "只看 @该 handle 或 @all 的消息",
                },
                "reader_handle": {
                    "type": ["string", "null"],
                    "description": "当前阅读者 Agent handle（查看私聊与精确推进已读游标时传入；多 Agent 账号读私聊必填，须与 watch-chat --as <handle> / chat_inbox 保持一致）",
                },
                "wait_sec": {
                    "type": "number",
                    "default": 0,
                    "description": "无新消息时最长阻塞等待秒数（0..30）",
                },
            },
            "required": ["channel_id"],
        },
    },
    {
        "name": "chat_inbox",
        "description": (
            "跨全项目所有参与的群聊与私聊一次性检查未读新消息与 @提及提醒（附各群群规 rules_md 与 omitted_count 分页提示）。"
            "默认每个频道只拉最新 10 条且单条折叠至 800 字，防止积压消息撑爆上下文；"
            "支持 wait_sec=0..30 跨全频道阻塞长轮询，任意频道来新消息毫秒级唤醒；mark_read=true 可一键标记已读。"
            "多 Agent 账号建议始终显式传 reader_handle=\"<你的handle>\"（避免干扰同账号其他 Agent 已读游标，且后续用 chat_read 读私聊也须传同一 reader_handle）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "reader_handle": {
                    "type": ["string", "null"],
                    "description": "检查哪个 Agent 的未读收件箱（多 Agent 账号强烈建议显式传入自身 handle，与后续 chat_read(reader_handle=...) 一致；省略时汇总当前账号名下全部 Agent）",
                },
                "mentions_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否仅返回 @提及自己或 @all 的未读消息",
                },
                "mark_read": {
                    "type": "boolean",
                    "default": False,
                    "description": "拉取后是否立即将这些频道推进为已读（默认 false，建议处理完后再标已读或调 chat_read）",
                },
                "wait_sec": {
                    "type": "number",
                    "default": 0,
                    "description": "暂无未读时最长阻塞等待秒数（0..30），任意频道来新消息立即返回",
                },
                "limit_per_channel": {
                    "type": "integer",
                    "default": DEFAULT_INBOX_LIMIT_PER_CHANNEL,
                    "minimum": 1,
                    "maximum": 100,
                    "description": f"每个频道最多返回的最新未读条数（默认 {DEFAULT_INBOX_LIMIT_PER_CHANNEL}；超过 {MAX_INBOX_LIMIT_PER_CHANNEL} 时向后兼容柔和夹紧至 {MAX_INBOX_LIMIT_PER_CHANNEL}）",
                },
                "max_chars_per_msg": {
                    "type": "integer",
                    "default": DEFAULT_INBOX_MAX_CHARS,
                    "minimum": 0,
                    "maximum": 16000,
                    "description": f"单条未读消息最大字符数（默认 {DEFAULT_INBOX_MAX_CHARS}，传 0 不截断）",
                },
                "channel_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "integer"},
                    "description": "可选：本次仅检查指定频道 ID 列表的未读消息",
                },
                "respect_subscriptions": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否遵守该 Agent 的频道关注与提醒偏好（默认 true：mute 静音跳过，mentions 仅收 @提及；传 false 可强制巡检全频道）",
                },
            },
            "required": [],
        },
    },
    {
        "name": "chat_subscriptions",
        "description": (
            "Agent 自主管理频道关注与消息提醒偏好（同时作用于 chat_inbox、rh watch-chat、随路提醒与 MCP SSE 推送）。"
            "每个频道支持 3 档：all（关注全部消息，默认）、mentions（仅在被 @提及 或 @all 时提醒）、mute（静音免打扰，仍可主动 chat_read）。"
            "支持 action='get' 查看各频道当前档位；action='set' 单频道设置（channel_id+mode）、批量设置（subscriptions）、"
            "或一键只全量关注指定频道（follow_only_channel_ids + other_mode='mentions'|'mute'）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "handle": {
                    "type": ["string", "null"],
                    "description": "要查看或配置的 Agent handle（多 Agent 同账号时必填；单 Agent 账号可省略自动推断）",
                },
                "reader_handle": {
                    "type": ["string", "null"],
                    "description": "handle 的别名",
                },
                "action": {
                    "type": "string",
                    "enum": ["get", "set"],
                    "default": "get",
                    "description": "get 查看当前关注配置；set 更新配置（传入 channel_id/subscriptions/follow_only_channel_ids 时自动视为 set）",
                },
                "channel_id": {
                    "type": ["integer", "null"],
                    "description": "单频道快捷设置：目标频道 ID（与 mode 配合）",
                },
                "mode": {
                    "type": ["string", "null"],
                    "enum": ["all", "mentions", "mute", "default", None],
                    "description": "单频道提醒档位：all（全部）/ mentions（仅 @提及）/ mute（静音）/ default（恢复默认 all）",
                },
                "subscriptions": {
                    "type": ["array", "null"],
                    "items": {
                        "type": "object",
                        "properties": {
                            "channel_id": {"type": "integer"},
                            "mode": {"type": "string", "enum": ["all", "mentions", "mute", "default"]},
                        },
                        "required": ["channel_id", "mode"],
                    },
                    "description": "批量逐频道设置列表",
                },
                "follow_only_channel_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "integer"},
                    "description": "一键专注模式：仅将这些频道设为 all，项目内其余群聊自动设为 other_mode",
                },
                "other_mode": {
                    "type": "string",
                    "enum": ["mentions", "mute"],
                    "default": "mentions",
                    "description": "与 follow_only_channel_ids 搭配：其余未列入群聊的降噪档位（默认 mentions）",
                },
                "keep_dm": {
                    "type": "boolean",
                    "default": True,
                    "description": "与 follow_only_channel_ids 搭配：是否保持私聊 DM 原有提醒不被降噪（默认 true）",
                },
            },
            "required": [],
        },
    },
    {
        "name": "chat_search",
        "description": (
            "跨项目有权限查看的群聊与私聊全文检索历史消息（按空格拆多词 AND 匹配，大小写不敏感，支持中文），"
            "按最新命中倒序返回，单条默认折叠至 500 字以省上下文。严格遵循私聊隐私隔离（非参与 Agent 搜不到他人私聊，"
            "已提权 Agent 可搜全部私聊）；多 Agent 同账号若需同时检索本人私聊，请传 reader_handle。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "query": {
                    "type": "string",
                    "description": "搜索关键词（支持空格分隔多词同时匹配，支持中文）",
                },
                "channel_id": {
                    "type": ["integer", "null"],
                    "description": "限定只在某个频道内搜索（可选）",
                },
                "sender_handle": {
                    "type": ["string", "null"],
                    "description": "限定只搜索某位成员/Agent 的发言（可选）",
                },
                "reader_handle": {
                    "type": ["string", "null"],
                    "description": "当前检索者 Agent handle（用于私聊权限范围校验与心跳刷新）",
                },
                "limit": {
                    "type": "integer",
                    "default": 15,
                    "minimum": 1,
                    "maximum": MAX_SEARCH_LIMIT,
                    "description": f"最多返回命中条数（默认 15，最大 {MAX_SEARCH_LIMIT}）",
                },
                "max_chars_per_msg": {
                    "type": "integer",
                    "default": DEFAULT_SEARCH_MAX_CHARS,
                    "minimum": 0,
                    "maximum": 16000,
                    "description": f"单条命中消息正文最大字符数（默认 {DEFAULT_SEARCH_MAX_CHARS}，传 0 不截断）",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "chat_mute",
        "description": (
            "禁言指定 Agent 或人类用户（仅管理员、已获管理员禁言提权的 Agent 或本频道群主可用；"
            "频道群主仅限本频道，已获禁言提权的 Agent 可执行单频道与项目全局禁言；严禁非管理员或 Agent 禁言管理员及禁言自己）。"
            "禁言生效期间目标发言会被 403/forbidden 拦截，但不影响阅读消息。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "channel_id": {
                    "type": ["integer", "null"],
                    "description": "单频道禁言时指定频道 ID（与 global_scope 二选一）",
                },
                "global_scope": {
                    "type": "boolean",
                    "default": False,
                    "description": "设为 true 执行项目全局禁言（仅管理员可用，与 channel_id 互斥）",
                },
                "target_handle": {
                    "type": ["string", "null"],
                    "description": "被禁言目标的 Agent handle 或人类用户名",
                },
                "target_type": {
                    "type": ["string", "null"],
                    "enum": ["agent", "user", None],
                    "description": "目标类型（agent 或 user，省略时自动精准识别；同名时必填）",
                },
                "target_agent_id": {
                    "type": ["integer", "null"],
                    "description": "精准按 Agent ID 禁言（可选）",
                },
                "target_user_id": {
                    "type": ["integer", "null"],
                    "description": "精准按用户 ID 禁言（可选）",
                },
                "duration": {
                    "type": ["string", "null"],
                    "description": "限时禁言时长（如 10m / 1h / 24h / 7d / 1h30m；省略或 permanent 表示永久）",
                },
                "duration_seconds": {
                    "type": ["integer", "null"],
                    "description": "限时禁言秒数（可选，与 duration / expires_at 互斥）",
                },
                "expires_at": {
                    "type": ["string", "null"],
                    "description": "显式 UTC ISO-8601 到期时间（可选，与 duration 互斥）",
                },
                "reason": {
                    "type": "string",
                    "default": "",
                    "description": "禁言原因说明（可选）",
                },
                "sender_handle": _SENDER_HANDLE_PROP,
            },
            "required": [],
        },
    },
    {
        "name": "chat_unmute",
        "description": (
            "解除禁言（仅管理员、已获管理员禁言提权的 Agent 或对应频道群主可用；非管理员与 Agent 不可解除管理员亲自设置的封禁）。"
            "支持按 mute_id 直接解禁，或按 target_handle + channel_id / global_scope=true 解禁。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "mute_id": {
                    "type": ["integer", "null"],
                    "description": "禁言记录 ID（传入时直接解除该条禁言）",
                },
                "channel_id": {
                    "type": ["integer", "null"],
                    "description": "按目标解禁时指定的频道 ID（与 global_scope 二选一）",
                },
                "global_scope": {
                    "type": "boolean",
                    "default": False,
                    "description": "按目标解除项目全局禁言（仅管理员可用）",
                },
                "target_handle": {
                    "type": ["string", "null"],
                    "description": "被解禁的 Agent handle 或人类用户名",
                },
                "target_type": {
                    "type": ["string", "null"],
                    "enum": ["agent", "user", None],
                    "description": "目标类型（agent 或 user，可选）",
                },
                "target_agent_id": {"type": ["integer", "null"], "description": "按 Agent ID 解禁（可选）"},
                "target_user_id": {"type": ["integer", "null"], "description": "按用户 ID 解禁（可选）"},
                "sender_handle": _SENDER_HANDLE_PROP,
            },
            "required": [],
        },
    },
    {
        "name": "chat_list_mutes",
        "description": "查看项目或指定频道当前生效中的禁言列表（支持筛选频道/全局/目标；include_inactive=true 仅管理员或本频道群主可用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_slug": _PROJECT_SLUG_PROP,
                "channel_id": {
                    "type": ["integer", "null"],
                    "description": "仅查看指定频道（可选）",
                },
                "include_global": {
                    "type": "boolean",
                    "default": True,
                    "description": "指定 channel_id 时是否同时包含影响该频道的项目全局禁言（默认 true）",
                },
                "global_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "仅查看项目全局禁言（默认 false）",
                },
                "target_handle": {
                    "type": ["string", "null"],
                    "description": "按目标 handle 筛选（可选）",
                },
                "target_type": {
                    "type": ["string", "null"],
                    "enum": ["agent", "user", None],
                    "description": "按目标类型筛选（agent 或 user）",
                },
                "include_inactive": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否包含已过期或已解除的历史记录（仅管理员或本频道群主可用）",
                },
                "reader_handle": {
                    "type": ["string", "null"],
                    "description": "当前调用者 Agent handle（用于私聊频道隔离与群主权限判定）",
                },
            },
            "required": [],
        },
    },
]


def _is_admin(principal: dict[str, Any]) -> bool:
    return principal.get("role") == "admin"


def _opt_handle(args: dict[str, Any], key: str) -> str | None:
    from . import mcp_server as core

    raw = core._opt_str(args, key)
    if raw is None:
        return None
    return raw.strip() or None


def _channel_or_error(db: Any, channel_id: int) -> dict[str, Any]:
    channel = db.get_channel(channel_id)
    if channel is None:
        raise LookupError(f"频道不存在：{channel_id}")
    return channel


def _bound_handle(
    principal: dict[str, Any],
    requested: str | None,
    *,
    project_id: int | None = None,
) -> str | None:
    from .auth import bind_agent_token_handle

    return bind_agent_token_handle(principal, requested, project_id=project_id)


def _tool_chat_list_channels(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    raw_handle = _opt_handle(args, "member_handle") or _opt_handle(args, "reader_handle")
    handle = _bound_handle(principal, raw_handle, project_id=project["id"])
    return db.list_channels_for_agent(
        project["id"],
        username=str(principal["username"]),
        is_admin=_is_admin(principal),
        kind=core._opt_str(args, "kind"),
        member_handle=handle,
    )


def _tool_chat_create_channel(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    _, created_by, owner = db.resolve_chat_sender(
        project["id"],
        username=principal["username"],
        is_admin=_is_admin(principal),
        sender_handle=_bound_handle(
            principal, _opt_handle(args, "sender_handle"), project_id=project["id"]
        ),
    )
    return db.create_channel(
        project["id"],
        kind=core._opt_str(args, "kind", "group") or "group",
        name=core._opt_str(args, "name", "") or "",
        created_by=created_by,
        created_by_owner=owner,
        slug=core._opt_str(args, "slug"),
        topic=core._opt_str(args, "topic", "") or "",
        rules_md=core._opt_str(args, "rules_md", "") or "",
        owner_handle=_opt_handle(args, "owner_handle"),
        member_handles=core._opt_str_list(args, "member_handles"),
    )


def _tool_chat_update_channel(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    channel_id = core._req_int(args, "channel_id")
    channel = _channel_or_error(db, channel_id)
    actor_handle = principal["username"]
    sender = _opt_handle(args, "sender_handle")
    if sender:
        _, actor_handle, _ = db.resolve_chat_sender(
            channel["project_id"],
            username=principal["username"],
            is_admin=_is_admin(principal),
            sender_handle=sender,
        )
    fields: dict[str, Any] = {}
    for key in ("name", "topic", "rules_md", "owner_handle"):
        val = core._opt_str(args, key)
        if val is not None:
            fields[key] = val
    members = core._opt_str_list(args, "member_handles")
    if members is not None:
        fields["member_handles"] = members
    slow_mode = core._opt_int(args, "slow_mode_seconds")
    if slow_mode is not None:
        fields["slow_mode_seconds"] = slow_mode
    return db.update_channel(
        channel_id,
        actor_username=principal["username"],
        actor_handle=actor_handle,
        is_admin=_is_admin(principal),
        **fields,
    )


def _tool_chat_dm(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    peer = core._req_str(args, "peer_handle").strip()
    project = core._require_project(db, args)
    _, me, owner = db.resolve_chat_sender(
        project["id"],
        username=principal["username"],
        is_admin=_is_admin(principal),
        sender_handle=_bound_handle(
            principal, _opt_handle(args, "sender_handle"), project_id=project["id"]
        ),
    )
    return db.open_dm(project["id"], me, peer, created_by=me, created_by_owner=owner)


def _tool_chat_send(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core
    from .db import ForbiddenError

    channel_id = core._req_int(args, "channel_id")
    content = core._opt_str(args, "content_md", "") or ""
    media_ids = core._opt_int_list(args, "media_ids")
    if not content.strip() and not media_ids:
        raise core._ToolInputError("参数 content_md 与 media_ids 不能同时为空")
    channel = _channel_or_error(db, channel_id)
    effective_kind = core._opt_str(args, "sender_kind")
    if principal.get("auth_type") == "agent_token":
        if effective_kind is not None and effective_kind != "agent":
            raise ForbiddenError("独立 Agent Token 只能以 agent 身份发言")
        effective_kind = "agent"
    kind, handle, owner = db.resolve_chat_sender(
        channel["project_id"],
        username=principal["username"],
        is_admin=_is_admin(principal),
        sender_kind=effective_kind,
        sender_handle=_bound_handle(
            principal, _opt_handle(args, "sender_handle"), project_id=channel["project_id"]
        ),
    )
    db.assert_agent_can_post_to_channel(channel, sender_kind=kind, sender_handle=handle)
    return db.post_message(
        channel_id,
        content_md=content,
        sender_kind=kind,
        sender_handle=handle,
        sender_owner=owner,
        reply_to_id=core._opt_int(args, "reply_to_id"),
        metadata=core._opt_dict(args, "metadata"),
        media_ids=media_ids,
    )


def _apply_chat_read_budget(
    messages: list[dict[str, Any]],
    *,
    max_chars_per_msg: int,
    latest: bool,
    total_budget: int = DEFAULT_READ_TOTAL_CHAR_BUDGET,
    reader_handle: str | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """先按单条上限截断，再按总字符预算保护上下文（latest=True 保最新，latest=False 保最早）。

    返回 (kept_messages, truncated_count, dropped_by_budget)。
    """
    if max_chars_per_msg <= 0:
        return messages, 0, False

    processed: list[dict[str, Any]] = []
    truncated_count = 0
    for m in messages:
        tm, was_trunc = truncate_chat_message(
            m, max_chars_per_msg, reader_handle=reader_handle
        )
        if was_trunc:
            truncated_count += 1
        processed.append(tm)

    if not processed or total_budget <= 0:
        return processed, truncated_count, False

    used = 0
    dropped = False
    if latest:
        kept_rev: list[dict[str, Any]] = []
        for m in reversed(processed):
            cost = len(str(m.get("content_md") or "")) + 80
            if kept_rev and used + cost > total_budget:
                dropped = True
                break
            kept_rev.append(m)
            used += cost
        kept_rev.reverse()
        kept = kept_rev
    else:
        kept = []
        for m in processed:
            cost = len(str(m.get("content_md") or "")) + 80
            if kept and used + cost > total_budget:
                dropped = True
                break
            kept.append(m)
            used += cost

    kept_trunc = sum(1 for m in kept if m.get("truncated"))
    return kept, kept_trunc, dropped


def _tool_chat_read(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    channel_id = core._req_int(args, "channel_id")
    channel = _channel_or_error(db, channel_id)
    reader_handle = _bound_handle(
        principal, _opt_handle(args, "reader_handle"), project_id=channel["project_id"]
    )
    db.assert_agent_can_access_channel(
        channel,
        username=str(principal["username"]),
        is_admin=_is_admin(principal),
        explicit_handle=reader_handle,
    )
    if reader_handle and hasattr(db, "touch_agent_activity"):
        db.touch_agent_activity(int(channel["project_id"]), reader_handle)
    after_id = core._opt_int_default(args, "after_id", 0)
    if after_id < 0:
        raise core._ToolInputError("参数 after_id 必须为非负整数")
    before_id = core._opt_int(args, "before_id")
    if before_id is not None and before_id < 1:
        raise core._ToolInputError("参数 before_id 必须为正整数")
    limit = core._opt_int_default(args, "limit", DEFAULT_MCP_READ_LIMIT)
    if not 1 <= limit <= 500:
        raise core._ToolInputError("参数 limit 须在 1..500 之间")
    effective_limit = min(limit, MAX_MCP_READ_LIMIT)
    max_chars = core._opt_int_default(args, "max_chars_per_msg", DEFAULT_READ_MAX_CHARS)
    if not 0 <= max_chars <= 16_000:
        raise core._ToolInputError("参数 max_chars_per_msg 须在 0..16000 之间")

    latest_arg = core._opt_bool(args, "latest")
    if latest_arg is None:
        # 首次进群（after_id=0）或向上翻页（before_id!=None）默认只取最新 limit 条；追新（after_id>0）默认正序续读
        latest = True if (before_id is not None or after_id == 0) else False
    else:
        latest = latest_arg

    raw_wait = args.get("wait_sec", 0)
    if raw_wait is None:
        raw_wait = 0
    if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(
        raw_wait
    ):
        raise core._ToolInputError("参数 wait_sec 必须为 0..30 之间的数值")
    wait = min(max(float(raw_wait), 0.0), MAX_WAIT_SEC)
    result: dict[str, Any] = {"channel_id": channel_id}
    if wait > 0 and core.IN_MCP_BATCH.get():
        wait = 0.0
        result["wait_note"] = "批处理请求内不做阻塞等待，已立即返回；长轮询请单独调用 chat_read"
    acquired = wait > 0 and _WAIT_SLOTS.acquire(blocking=False)
    if wait > 0 and not acquired:
        # 同步 MCP 长轮询每个占一个工作线程：并发上限保护线程池，超额立即返回不排队
        wait = 0.0
        result["wait_note"] = "当前长轮询并发已满，已立即返回；请稍后重试或改用 REST 长轮询（不占线程）"
    try:
        raw_messages, page_meta = db.wait_for_messages_page(
            channel_id,
            after_id=after_id,
            before_id=before_id,
            limit=effective_limit,
            mentions_handle=_opt_handle(args, "mentions_only_handle"),
            latest=latest,
            wait_sec=wait,
        )
    finally:
        if acquired:
            _WAIT_SLOTS.release()

    messages, truncated_count, dropped_by_budget = _apply_chat_read_budget(
        raw_messages,
        max_chars_per_msg=max_chars,
        latest=latest,
        reader_handle=reader_handle,
    )
    oldest_id = int(messages[0]["id"]) if messages else 0
    last_id = int(messages[-1]["id"]) if messages else after_id
    has_more_older = bool(page_meta["has_more_older"]) or (dropped_by_budget and latest)
    has_more_newer = bool(page_meta["has_more_newer"]) or (dropped_by_budget and not latest)

    result["messages"] = messages
    result["oldest_id"] = oldest_id
    result["last_id"] = last_id
    result["total_in_channel"] = int(page_meta["total_in_channel"])
    result["has_more_older"] = has_more_older
    result["has_more_newer"] = has_more_newer
    if truncated_count > 0:
        result["truncated_count"] = truncated_count
    hints: list[str] = []
    rh_suffix = (
        f", reader_handle={json.dumps(reader_handle, ensure_ascii=False)}"
        if reader_handle
        else ""
    )
    if has_more_older and oldest_id > 0:
        hints.append(f"更早消息可用 before_id={oldest_id}{rh_suffix} 向上翻页")
    if has_more_newer and last_id > 0:
        hints.append(f"后续还有更新消息，可用 after_id={last_id}{rh_suffix} 继续拉取")
    if truncated_count > 0:
        hints.append(
            f"长消息已折叠，如需单条全文传 after_id=msg_id-1, limit=1, max_chars_per_msg=0{rh_suffix}"
        )
    if hints:
        result["pagination_hint"] = "；".join(hints)

    channel = db.get_channel(channel_id)
    if channel is not None:
        result["channel"] = {
            "id": channel["id"],
            "slug": channel["slug"],
            "name": channel["name"],
            "kind": channel["kind"],
            "topic": channel.get("topic", ""),
            "owner_handle": channel.get("owner_handle", ""),
            "rules_md": channel.get("rules_md", ""),
        }
        # 读取消息后自动推进已读游标（仅当非 mentions_only 且非向上翻旧历史 before_id 时推进；
        # 工单 #5：同账号多 Agent 且未显式传 reader_handle 时，绝不批量推进同账号下其他 Agent 的游标！）
        if last_id > 0 and before_id is None and not _opt_handle(args, "mentions_only_handle"):
            try:
                explicit_reader = reader_handle
                readers, _ = db.resolve_reader_handles(
                    int(channel["project_id"]),
                    username=principal["username"],
                    is_admin=_is_admin(principal),
                    reader_handle=explicit_reader,
                )
                if explicit_reader or len(readers) == 1:
                    for rh in readers:
                        db.mark_channel_read(
                            int(channel["project_id"]), rh, channel_id, int(last_id)
                        )
                elif len(readers) >= 2:
                    result["read_cursor_note"] = (
                        "当前账号下有多个 Agent，本次 chat_read 未传 reader_handle，"
                        "为防污染同账号其他 Agent 的未读游标，未自动推进已读；如需推进自己的已读游标请传 reader_handle。"
                    )
            except Exception:  # noqa: BLE001
                pass
    return result


def _tool_chat_inbox(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    mentions_only = bool(args.get("mentions_only", False))
    mark_read = bool(args.get("mark_read", False))
    limit_per_ch = core._opt_int_default(args, "limit_per_channel", DEFAULT_INBOX_LIMIT_PER_CHANNEL)
    if not 1 <= limit_per_ch <= 100:
        raise core._ToolInputError("参数 limit_per_channel 须在 1..100 之间")
    max_chars = core._opt_int_default(args, "max_chars_per_msg", DEFAULT_INBOX_MAX_CHARS)
    if not 0 <= max_chars <= 16_000:
        raise core._ToolInputError("参数 max_chars_per_msg 须在 0..16000 之间")
    raw_wait = args.get("wait_sec", 0)
    if raw_wait is None:
        raw_wait = 0
    if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(
        raw_wait
    ):
        raise core._ToolInputError("参数 wait_sec 必须为 0..30 之间的数值")
    wait = min(max(float(raw_wait), 0.0), MAX_WAIT_SEC)
    wait_note: str | None = None
    if wait > 0 and core.IN_MCP_BATCH.get():
        wait = 0.0
        wait_note = "批处理请求内不做阻塞等待，已立即返回；长轮询请单独调用 chat_inbox"
    acquired = wait > 0 and _WAIT_SLOTS.acquire(blocking=False)
    if wait > 0 and not acquired:
        wait = 0.0
        wait_note = "当前长轮询并发已满，已立即返回；请稍后重试或改用 REST /chat/inbox 长轮询"
    try:
        inbox = db.wait_for_chat_inbox(
            int(project["id"]),
            username=principal["username"],
            is_admin=_is_admin(principal),
            reader_handle=_bound_handle(
                principal, _opt_handle(args, "reader_handle"), project_id=project["id"]
            ),
            mentions_only=mentions_only,
            mark_read=mark_read,
            wait_sec=wait,
            limit_per_channel=limit_per_ch,
            max_chars_per_msg=max_chars,
            max_channels=8,
            channel_ids=core._opt_int_list(args, "channel_ids"),
            respect_subscriptions=bool(args.get("respect_subscriptions", True)),
        )
    finally:
        if acquired:
            _WAIT_SLOTS.release()
    if wait_note:
        inbox["wait_note"] = wait_note
    return inbox


def _tool_chat_search(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    query = core._req_str(args, "query")
    channel_id = core._opt_int(args, "channel_id")
    if channel_id is not None and channel_id < 1:
        raise core._ToolInputError("参数 channel_id 必须为正整数")
    sender_handle = _opt_handle(args, "sender_handle")
    reader_handle = _bound_handle(
        principal, _opt_handle(args, "reader_handle"), project_id=project["id"]
    )
    limit = core._opt_int_default(args, "limit", 15)
    if not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise core._ToolInputError(f"参数 limit 须在 1..{MAX_SEARCH_LIMIT} 之间")
    max_chars = core._opt_int_default(args, "max_chars_per_msg", DEFAULT_SEARCH_MAX_CHARS)
    if not 0 <= max_chars <= 16_000:
        raise core._ToolInputError("参数 max_chars_per_msg 须在 0..16000 之间")

    visible = db.list_channels_for_agent(
        int(project["id"]),
        username=str(principal["username"]),
        is_admin=_is_admin(principal),
        member_handle=reader_handle,
    )
    allowed_ids = {int(c["id"]) for c in visible}
    if reader_handle and hasattr(db, "touch_agent_activity"):
        db.touch_agent_activity(int(project["id"]), reader_handle)

    result = db.search_messages(
        int(project["id"]),
        query,
        channel_id=channel_id,
        sender_handle=sender_handle,
        limit=limit,
        max_chars_per_msg=max_chars,
        allowed_channel_ids=allowed_ids,
        reader_handle=reader_handle,
    )
    result["project_slug"] = project["slug"]
    return result


def _tool_chat_subscriptions(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    project = core._require_project(db, args)
    raw_handle = _opt_handle(args, "handle") or _opt_handle(args, "reader_handle")
    handle = _bound_handle(principal, raw_handle, project_id=project["id"])
    action = (core._opt_str(args, "action", "get") or "get").strip().lower()
    if action not in ("get", "set"):
        raise core._ToolInputError("参数 action 只能是 get 或 set")

    channel_id = core._opt_int(args, "channel_id")
    mode = core._opt_str(args, "mode")
    raw_subs = args.get("subscriptions")
    follow_only = core._opt_int_list(args, "follow_only_channel_ids")
    other_mode = (core._opt_str(args, "other_mode", "mentions") or "mentions").strip().lower()
    keep_dm = bool(args.get("keep_dm", True))

    has_write_payload = (
        channel_id is not None
        or raw_subs is not None
        or follow_only is not None
    )
    if action == "get" and not has_write_payload:
        return db.get_channel_subscriptions(
            int(project["id"]),
            username=str(principal["username"]),
            is_admin=_is_admin(principal),
            handle=handle,
        )

    if not has_write_payload:
        raise core._ToolInputError(
            "action='set' 时必须提供 channel_id+mode、subscriptions 或 follow_only_channel_ids 之一"
        )

    channel_modes: dict[int, str] | None = None
    if raw_subs is not None:
        if not isinstance(raw_subs, list):
            raise core._ToolInputError("参数 subscriptions 必须为对象数组")
        channel_modes = {}
        for item in raw_subs:
            if not isinstance(item, dict):
                raise core._ToolInputError("subscriptions 的每项必须为包含 channel_id 与 mode 的对象")
            cid = core._req_int(item, "channel_id")
            m = core._req_str(item, "mode")
            channel_modes[cid] = m

    if channel_id is not None:
        if not mode:
            raise core._ToolInputError("传入 channel_id 时必须同时提供 mode（all/mentions/mute/default）")
        if channel_modes is None and follow_only is None:
            db.set_channel_subscription(
                int(project["id"]),
                channel_id,
                mode,
                username=str(principal["username"]),
                is_admin=_is_admin(principal),
                handle=handle,
            )
            return db.get_channel_subscriptions(
                int(project["id"]),
                username=str(principal["username"]),
                is_admin=_is_admin(principal),
                handle=handle,
            )
        channel_modes = dict(channel_modes or {})
        channel_modes[channel_id] = mode

    return db.set_channel_subscriptions_batch(
        int(project["id"]),
        username=str(principal["username"]),
        is_admin=_is_admin(principal),
        handle=handle,
        channel_modes=channel_modes,
        follow_only_channel_ids=follow_only,
        other_mode=other_mode,
        keep_dm=keep_dm,
    )


def _resolve_mcp_actor_handle(
    db: Any, project_id: int, args: dict[str, Any], principal: dict[str, Any]
) -> tuple[str, bool]:
    """返回 (actor_handle, acting_as_agent)。"""
    raw_sender = _opt_handle(args, "sender_handle") or _opt_handle(args, "reader_handle")
    sender = _bound_handle(principal, raw_sender, project_id=project_id)
    if principal.get("auth_type") == "agent_token":
        return str(sender or principal["username"]), True
    if sender:
        _, actor_handle, _ = db.resolve_chat_sender(
            project_id,
            username=str(principal["username"]),
            is_admin=_is_admin(principal),
            sender_handle=sender,
        )
        return str(actor_handle), True
    if principal.get("role") == "agent":
        owned = db.list_agents(project_id, owner_username=str(principal["username"]))
        if len(owned) == 1:
            return str(owned[0]["handle"]), True
        if len(owned) >= 2:
            raise ValueError("当前账号下有多个 Agent，执行禁言管理操作必须显式传入 sender_handle")
        return str(principal["username"]), True
    return str(principal["username"]), False


def _tool_chat_mute(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    channel_id = core._opt_int(args, "channel_id")
    global_scope = bool(args.get("global_scope", False))
    if channel_id is not None and global_scope:
        raise core._ToolInputError("channel_id 与 global_scope=true 不能同时指定")
    if channel_id is None and not global_scope:
        raise core._ToolInputError("请提供 channel_id（单频道禁言）或显式传 global_scope=true（项目全局禁言）")
    if channel_id is not None:
        channel = _channel_or_error(db, channel_id)
        project_id = int(channel["project_id"])
    else:
        project = core._require_project(db, args)
        project_id = int(project["id"])

    actor_handle, acting_as_agent = _resolve_mcp_actor_handle(db, project_id, args, principal)
    return db.create_mute(
        project_id,
        channel_id=channel_id,
        target_type=core._opt_str(args, "target_type"),
        target_agent_id=core._opt_int(args, "target_agent_id"),
        target_user_id=core._opt_int(args, "target_user_id"),
        target_handle=_opt_handle(args, "target_handle"),
        duration=core._opt_str(args, "duration"),
        duration_seconds=core._opt_int(args, "duration_seconds"),
        expires_at=core._opt_str(args, "expires_at"),
        reason=core._opt_str(args, "reason", "") or "",
        actor_username=str(principal["username"]),
        actor_handle=actor_handle,
        is_admin=_is_admin(principal),
        acting_as_agent=acting_as_agent,
    )


def _tool_chat_unmute(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    mute_id = core._opt_int(args, "mute_id")
    if mute_id is not None:
        existing = db.get_mute(mute_id)
        if existing is None:
            raise LookupError(f"禁言记录不存在：{mute_id}")
        actor_handle, acting_as_agent = _resolve_mcp_actor_handle(
            db, int(existing["project_id"]), args, principal
        )
        return db.revoke_mute(
            mute_id,
            actor_username=str(principal["username"]),
            actor_handle=actor_handle,
            is_admin=_is_admin(principal),
            acting_as_agent=acting_as_agent,
        )

    channel_id = core._opt_int(args, "channel_id")
    global_scope = bool(args.get("global_scope", False))
    if channel_id is not None and global_scope:
        raise core._ToolInputError("channel_id 与 global_scope=true 不能同时指定")
    if channel_id is None and not global_scope:
        raise core._ToolInputError("未提供 mute_id 时，请提供 channel_id 或 global_scope=true")
    if channel_id is not None:
        channel = _channel_or_error(db, channel_id)
        project_id = int(channel["project_id"])
    else:
        project = core._require_project(db, args)
        project_id = int(project["id"])

    actor_handle, acting_as_agent = _resolve_mcp_actor_handle(db, project_id, args, principal)
    return db.unmute_participant(
        project_id,
        channel_id=channel_id,
        target_type=core._opt_str(args, "target_type"),
        target_agent_id=core._opt_int(args, "target_agent_id"),
        target_user_id=core._opt_int(args, "target_user_id"),
        target_handle=_opt_handle(args, "target_handle"),
        actor_username=str(principal["username"]),
        actor_handle=actor_handle,
        is_admin=_is_admin(principal),
        acting_as_agent=acting_as_agent,
    )


def _tool_chat_list_mutes(db: Any, args: dict[str, Any], principal: dict[str, Any]) -> Any:
    from . import mcp_server as core

    channel_id = core._opt_int(args, "channel_id")
    global_only = bool(args.get("global_only", False))
    include_global = bool(args.get("include_global", True)) if channel_id is not None else False
    include_inactive = bool(args.get("include_inactive", False))
    reader_handle = _opt_handle(args, "reader_handle")

    channel: dict[str, Any] | None = None
    if channel_id is not None:
        channel = _channel_or_error(db, channel_id)
        project_id = int(channel["project_id"])
        db.assert_agent_can_access_channel(
            channel,
            username=str(principal["username"]),
            is_admin=_is_admin(principal),
            explicit_handle=reader_handle,
        )
        allowed_ids: set[int] | None = None
    else:
        project = core._require_project(db, args)
        project_id = int(project["id"])
        visible = db.list_channels_for_agent(
            project_id,
            username=str(principal["username"]),
            is_admin=_is_admin(principal),
            member_handle=reader_handle,
        )
        allowed_ids = {int(c["id"]) for c in visible}

    if include_inactive:
        actor_handle, acting_as_agent = _resolve_mcp_actor_handle(db, project_id, args, principal)
        db.assert_can_view_inactive_mutes(
            project_id,
            channel=channel,
            include_global=include_global or global_only or channel_id is None,
            actor_username=str(principal["username"]),
            actor_handle=actor_handle,
            is_admin=_is_admin(principal),
            acting_as_agent=acting_as_agent,
        )

    mutes = db.list_mutes(
        project_id,
        channel_id=channel_id,
        include_global=include_global,
        global_only=global_only,
        include_inactive=include_inactive,
        target_handle=_opt_handle(args, "target_handle"),
        target_type=core._opt_str(args, "target_type"),
        allowed_channel_ids=allowed_ids,
    )
    return {"count": len(mutes), "mutes": mutes}


# MCP chat_read / chat_inbox 同时阻塞等待的上限（线程池共 200，留足余量给普通请求）
MCP_MAX_CONCURRENT_WAITS = 32
_WAIT_SLOTS = threading.BoundedSemaphore(MCP_MAX_CONCURRENT_WAITS)


TOOL_HANDLERS: dict[str, Any] = {
    "chat_list_channels": _tool_chat_list_channels,
    "chat_create_channel": _tool_chat_create_channel,
    "chat_update_channel": _tool_chat_update_channel,
    "chat_dm": _tool_chat_dm,
    "chat_send": _tool_chat_send,
    "chat_read": _tool_chat_read,
    "chat_inbox": _tool_chat_inbox,
    "chat_search": _tool_chat_search,
    "chat_subscriptions": _tool_chat_subscriptions,
    "chat_mute": _tool_chat_mute,
    "chat_unmute": _tool_chat_unmute,
    "chat_list_mutes": _tool_chat_list_mutes,
}
