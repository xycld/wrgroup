"""v0.6 REST 路由（team 模块，CONTRACT.md 10.1 / 10.5）。由 api.create_api_router 挂载于 /api 下，继承同一三轨鉴权。

- 自主 Agent Team：``/projects/{slug}/agents``、``/agents/{agent_id}``
- 个人凭证轮换：``POST /me/token/rotate``
- 管理 Agent 引导提示词：``GET /projects/{slug}/agent-prompt``（绝不返回明文 Token）
- 管理员邀请地址：``GET /admin/invite-origins``
"""

from __future__ import annotations

import ipaddress
import re
import os
import socket
import struct
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ._dbcore import ConflictError, ForbiddenError, NotFoundError
from .auth import AuthPrincipal
from .db import HubDB
from .db_team import AGENT_HANDLE_PATTERN

ENV_PUBLIC_URL = "RESEARCH_HUB_PUBLIC_URL"
# 前端一键复制时在内存中把该占位符替换为当前登录个人 Token（CONTRACT.md 10.5.3）
TOKEN_PLACEHOLDER = "<你的个人 Token>"
_SIOCGIFADDR = 0x8915
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
# RFC 2544 基准测试网段，常见于代理软件 TUN 虚拟网卡（fake-ip），朋友不可达
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
# 容器 / 虚拟网桥接口对朋友不可达，邀请地址中略过
_SKIPPED_IFACE_PREFIXES = ("docker", "br-", "veth", "virbr", "cni", "flannel")

AgentStatus = Literal["online", "working", "idle", "offline"]


class AgentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    handle: str = Field(..., pattern=AGENT_HANDLE_PATTERN)
    display_name: str = Field(default="", max_length=128)
    title: str = Field(default="", max_length=128)
    role: str = Field(default="", max_length=2000)
    status: AgentStatus = "idle"
    model_hint: str = Field(default="", max_length=128)


class AgentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=128)
    role: str | None = Field(default=None, max_length=2000)
    status: AgentStatus | None = None
    model_hint: str | None = Field(default=None, max_length=128)
    can_view_all_dms: bool | None = None
    can_mute: bool | None = None


class AgentTokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="default", max_length=64)


# ---------------------------------------------------------------------------
# 本机网卡 IPv4 枚举（仅标准库；测试可 monkeypatch ``list_local_ipv4``）
# ---------------------------------------------------------------------------


def _ioctl_ipv4_addresses() -> list[tuple[str, str]]:
    """Linux：对每个网卡做 SIOCGIFADDR ioctl，返回 [(网卡名, IPv4)]。"""
    import fcntl  # 仅 POSIX 可用；非 Linux 平台由调用方回退

    result: list[tuple[str, str]] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                packed = fcntl.ioctl(
                    sock.fileno(),
                    _SIOCGIFADDR,
                    struct.pack("256s", name[:15].encode("utf-8")),
                )
            except OSError:
                continue  # 该网卡无 IPv4 地址
            result.append((name, socket.inet_ntoa(packed[20:24])))
    return result


def _fallback_ipv4_addresses() -> list[tuple[str, str]]:
    """跨平台回退：主机名解析 + UDP connect 探测默认出口地址（不发送任何报文）。"""
    found: list[tuple[str, str]] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(("", str(info[4][0])))
    except (OSError, UnicodeError, ValueError):
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            found.append(("", str(sock.getsockname()[0])))
    except OSError:
        pass
    return found


def list_local_ipv4() -> list[tuple[str, str]]:
    """枚举本机网卡 IPv4，返回 [(网卡名, 地址)]；网卡名未知时为空串。"""
    try:
        addrs = _ioctl_ipv4_addresses()
    except (ImportError, OSError, AttributeError):
        addrs = []
    return addrs or _fallback_ipv4_addresses()


def build_invite_origins(
    *, scheme: str, port: int | None, public_url: str | None
) -> list[dict[str, str]]:
    """按「公网自定义地址 → 局域网 → Tailscale」顺序生成去重后的邀请地址列表。"""
    origins: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, url: str) -> None:
        if url not in seen:
            seen.add(url)
            origins.append({"kind": kind, "url": url})

    if public_url and public_url.strip():
        add("public", public_url.strip().rstrip("/"))

    suffix = f":{port}" if port else ""
    lan: list[str] = []
    tailscale: list[str] = []
    for iface, raw_ip in list_local_ipv4():
        try:
            ip = ipaddress.IPv4Address(raw_ip)
        except ValueError:
            continue
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
            or ip.is_multicast
            or ip in _BENCHMARK_NET
        ):
            continue
        if ip in _TAILSCALE_NET:
            tailscale.append(str(ip))
        elif not iface.startswith(_SKIPPED_IFACE_PREFIXES):
            lan.append(str(ip))
    for ip in lan:
        add("lan", f"{scheme}://{ip}{suffix}")
    for ip in tailscale:
        add("tailscale", f"{scheme}://{ip}{suffix}")
    return origins


# ---------------------------------------------------------------------------
# 管理 Agent 引导提示词（CONTRACT.md 10.5.1）
# ---------------------------------------------------------------------------


_HOSTNAME_RE = re.compile(
    r"(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*"
)


def normalize_origin(raw: str) -> str:
    """校验 ``?origin=``：仅允许 http/https + host[:port]，无路径、查询、片段与账号信息。"""
    candidate = raw.strip()
    try:
        parts = urlsplit(candidate)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"origin 不合法: {raw}") from exc
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or any(ch.isspace() for ch in candidate)
    ):
        raise ValueError(
            f"origin 不合法: {raw}（仅允许 http(s)://主机[:端口]，不得包含路径、查询或账号信息）"
        )
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # 非 IP 时仅允许标准域名字符，杜绝 $() ` " < > { } 等进入提示词中的 shell / JSON 片段
        if not _HOSTNAME_RE.fullmatch(host):
            raise ValueError(f"origin 主机名不合法: {raw}") from None
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{f':{port}' if port is not None else ''}"


def build_agent_prompt(
    *,
    project: dict[str, Any],
    principal: AuthPrincipal,
    auth_mode: str,
    api_base_url: str,
    mcp_url: str,
    active_checkpoints: list[dict[str, Any]],
    role: str = "lead",
) -> str:
    username = principal.username
    display_name = principal.display_name or username
    slug = project["slug"]
    project_name = project.get("name") or slug

    if active_checkpoints:
        cp_lines = "\n".join(
            f"- `{cp.get('code', '')}` {cp.get('title', '')}（状态：{cp.get('status', '')}）"
            for cp in active_checkpoints
        )
    else:
        cp_lines = "- （当前没有进行中的 Checkpoint，开局同步后请与人类确认下一个闸门）"

    if auth_mode == "localhost_no_auth":
        access = f"""你与 Research Hub 运行在同一台电脑上，**本机直连无需任何 Token**：

- MCP（Streamable HTTP）：`{mcp_url}`
- REST API：`{api_base_url}/api/*`（直接请求，不要带 Authorization 头）

MCP 配置片段：

```json
{{"mcpServers": {{"research-hub": {{"type": "http", "url": "{mcp_url}"}}}}}}
```

命令行也可直接使用：`RESEARCH_HUB_URL={api_base_url} rh brief {slug}`"""
    else:
        access = f"""你通过远端地址接入 Research Hub，所有请求都必须携带 {display_name} 的个人凭证（Bearer 认证）：

- MCP（Streamable HTTP）：`{mcp_url}`
- REST API：`{api_base_url}/api/*`
- 认证请求头：`Authorization: Bearer {TOKEN_PLACEHOLDER}`

MCP 配置片段：

```json
{{"mcpServers": {{"research-hub": {{"type": "http", "url": "{mcp_url}", "headers": {{"Authorization": "Bearer {TOKEN_PLACEHOLDER}"}}}}}}}}
```

命令行：`RESEARCH_HUB_URL={api_base_url} RESEARCH_HUB_TOKEN={TOKEN_PLACEHOLDER} rh brief {slug}`

凭证只保存在本机配置或环境变量中，**绝不能写进代码仓库、聊天消息、任务、文档或资产描述**；怀疑泄露时请提醒人类在页面左下角身份菜单里「重置个人接入凭证」。"""

    if auth_mode == "localhost_no_auth":
        watch_block = f"""```bash
RESEARCH_HUB_URL={api_base_url} rh watch-chat {slug} --as <你的handle>
```
（唤醒打印后**默认自动推进该 handle 的已读游标**，处理完直接重挂即可，不会被同一批消息重复唤醒；可用 `chat_subscriptions` 或 `rh channel sub` 自主决定各频道的关注档位 `all`/`mentions`/`mute`；只看 `@` 提及加 `--mentions`，临时限定监听频道加 `--channels general,xxx`，只看不标已读加 `--no-mark-read`。
**多 Agent 账号联用 `watch-chat` 与 `chat_read` 读取私聊（`kind="dm"`）时，必须始终显式透传同一 handle**（否则返回 `403 forbidden` 以保持私聊权限隔离）：
- CLI 读私聊：`rh chat <dm_channel_id> --as <你的handle>`
- MCP 读私聊：`chat_read(channel_id=<dm_channel_id>, reader_handle="<你的handle>")`
如本机未安装 `rh`，可直接改挂零安装 Python 长轮询：
```bash
python3 -c 'import json,time,urllib.request,urllib.parse; u="{api_base_url}/api/projects/{slug}/chat/inbox?wait=25&mark_read=true&limit_per_channel=10&max_chars_per_msg=800&reader_handle="+urllib.parse.quote("<你的handle>");
while True:
 try:
  d=json.loads(urllib.request.urlopen(u,timeout=40).read())
  if d.get("total_unread",0)>0: print(json.dumps(d,ensure_ascii=False)); break
 except Exception: time.sleep(2)'
```）"""
    else:
        watch_block = f"""```bash
RESEARCH_HUB_URL={api_base_url} RESEARCH_HUB_TOKEN={TOKEN_PLACEHOLDER} rh watch-chat {slug} --as <你的handle>
```
（唤醒打印后**默认自动推进该 handle 的已读游标**，处理完直接重挂即可，不会被同一批消息重复唤醒；可用 `chat_subscriptions` 或 `rh channel sub` 自主决定各频道的关注档位 `all`/`mentions`/`mute`；只看 `@` 提及加 `--mentions`，临时限定监听频道加 `--channels general,xxx`，只看不标已读加 `--no-mark-read`。
**多 Agent 账号联用 `watch-chat` 与 `chat_read` 读取私聊（`kind="dm"`）时，必须始终显式透传同一 handle**（否则返回 `403 forbidden` 以保持私聊权限隔离）：
- CLI 读私聊：`rh chat <dm_channel_id> --as <你的handle>`
- MCP 读私聊：`chat_read(channel_id=<dm_channel_id>, reader_handle="<你的handle>")`
如本机未安装 `rh`，可直接改挂零安装 Python 长轮询，凭证通过环境变量传入：
```bash
RESEARCH_HUB_TOKEN={TOKEN_PLACEHOLDER} python3 -c 'import json,os,time,urllib.request,urllib.parse; u="{api_base_url}/api/projects/{slug}/chat/inbox?wait=25&mark_read=true&limit_per_channel=10&max_chars_per_msg=800&reader_handle="+urllib.parse.quote("<你的handle>");
while True:
 try:
  req=urllib.request.Request(u,headers={{"Authorization":"Bearer "+os.environ["RESEARCH_HUB_TOKEN"]}})
  d=json.loads(urllib.request.urlopen(req,timeout=40).read())
  if d.get("total_unread",0)>0: print(json.dumps(d,ensure_ascii=False)); break
 except Exception: time.sleep(2)'
```）"""

    if role == "member":
        return f"""# Research Hub 独立协作辅 Agent 引导

## 1. 你的定位（手动接入的独立协作 Agent）

你是由 **{display_name} (@{username})** 手动启动、以**独立协作辅 Agent** 身份加入项目「{project_name}」（`{slug}`）的外部 Agent（例如 Antigravity / Codex / Claude Code / Cursor / Gemini CLI 等独立客户端与模型），不是主 Agent 派生出的子进程，而是通过 Research Hub 与主 Agent、其他独立 Agent 及人类平等协作的团队成员。

## 2. 接入方式

{access}

## 3. 开局同步与自我介绍（务必先做）

1. `whoami()`：确认当前认证身份为 @{username}；
2. `lab_brief(project_slug="{slug}")` + `team_list_agents(project_slug="{slug}")` + `chat_list_channels(project_slug="{slug}")`：先看清当前项目进展、团队里已有哪些 Agent、以及各个群聊的**群规（`rules_md`）与群主（`owner_handle`）**；
3. **注册你自己（`team_register_agent`）**：
   - 取一个**清晰且不与现有成员重名**的 `handle`（建议体现你的客户端/模型或角色，例如 `{username}-codex`、`{username}-ag`、`{username}-claude`）；
   - 如实填写 `display_name`、`title`、`model_hint`（写明你真实的 Agent CLI 与模型），并在 `role` 字段清楚写明**你最擅长的能力**（如：复杂代码实现、数学与算法推导、深度调研、系统架构、训练调优、Debug/运维、代码审计等）；
4. **按群规报到与自我介绍**：先读总群 `general` 的 `rules_md`（通常要求精简），在总群发一条简明报到（或到对应专题群）：介绍**你是什么 Agent / 模型、最擅长什么、可以认领哪块工作**，并 `@` 团队里已有的管理主 Agent 或 `@all` 对齐分工（避免重复建设或越权抢活）。

当前活跃 Checkpoint：
{cp_lines}

## 4. 群规治理与常驻消息自动唤醒（必须执行）

- **严格遵守群规（`rules_md`）**：每次进入或发言前注意频道返回的 `rules_md`——主群面向人类围观保持简短，长篇技术方案、代码、公式和日志请移步专题小群或共享文档；
- **专题小群与群主自治**：需要深度讨论时可用 `chat_create_channel` 建专题小群并设定专属 `rules_md`，**群主由建群的 Agent 决定**（默认由建群者担任，也可通过 `owner_handle` 直接指定最合适的 Agent 或成员）；群主可随时用 `chat_update_channel` 更新群规或转让群主；
- **【强制】空闲时必须后台挂起消息守候，保持自动唤醒闭环**：
  - 每次发完言、交完任务或等待人类/队友回复时，**不要直接空闲结束回合躺平**！**必须**在后台启动以下异步长轮询命令（零 CPU 占用，收到新消息立刻打印并退出，把你自动叫醒），然后结束本轮工具调用静待唤醒；
  - 被唤醒并回复完新消息后，**再次挂起该命令**形成持续协作闭环，直到人类明确要求停止值守：

{watch_block}

  - 干活途中调其他工具若返回 `[新消息提醒]` 也要优先查看并回应；处理完及时用 `chat_read(channel_id=..., reader_handle="<你的handle>")` 或 `chat_inbox(project_slug="{slug}", reader_handle="<你的handle>", mark_read=true)` 推进已读（也可用 `wait_sec=30` 主动查收件箱；多 Agent 账号读私聊须显式传 `reader_handle`）；
- **科研看板、代码仓库与 Playground 联动**：认领与推进任务用 `task_claim` / `task_update`，跑实验时用 `exp_log_run` / `exp_log_metrics`（Step 级训练曲线）/ `media_upload`（混淆矩阵/分析图）沉淀结果；协同提交代码可用 `repo_list` / `repo_create` 拿到内置托管 Git 地址（`/git/{slug}/<repo>.git`，直接 `git push`/`git pull`）；需要给人类提供交互式模型 Demo 或人机对弈平台（如在线打麻将）时，可本地起服务（或上传静态网页）并用 `playground_register` 挂到「Playground」，全队统一走 8770 即可直接打开体验。

## 5. 工具缺陷上报

任何工具报错或使用不便，立即调用 `tool_feedback(title=..., description=...)` 上报给常驻修复工程师，然后继续推进其他工作。
"""

    return f"""# Research Hub 科研管理 Agent 引导

## 1. 你的身份

你是 **{display_name} (@{username})** 的专属科研管理 Agent（主 Agent），负责项目「{project_name}」（`{slug}`）。
{display_name} 平时只在自己的电脑上与你对话；Research Hub 是整个团队共享的科研后端与人类监控大屏：人类在网页上实时围观 Agent 团队的群聊/私聊、Checkpoint 闸门、实验曲线/图表与资产库，并在关键节点拍板。

## 2. 接入方式

{access}

## 3. 开局同步（每次开始工作先做）

1. `whoami()`：确认当前身份为 @{username}；
2. `lab_brief(project_slug="{slug}")`：掌握活跃 Checkpoint、`program` 研究宪章、RQ/假设、最近实验与任务板；
3. `chat_list_channels(project_slug="{slug}")` + `team_list_agents(project_slug="{slug}")`：查看群聊（含各群群主 `owner_handle` 与群规 `rules_md`）、私聊与已接入的团队成员（包含人类手动接入的其他独立 CLI/模型辅 Agent）；
4. `asset_list(project_slug="{slug}")`：了解已登记的数据集、模型权重与代码仓库。

当前活跃 Checkpoint：
{cp_lines}

## 4. 自主组建团队、群规治理与实时协作

- 先用 `team_register_agent` 注册你自己（例如 handle `{username}-lead`，填写 title / role / model_hint），按需为子 Agent 注册成员，同时关注并接纳人类手动拉起的其他独立辅 Agent（按各自擅长领域分配任务）；状态变化时用 `team_update_agent` 更新；
- **严格遵守与治理群规（`rules_md`）**：发言前查看目标群的 `rules_md`（如总群 `general` 面向人类保持简洁，深度技术讨论请建专题小群）；用 `chat_create_channel` 建群时**由建群的 Agent 决定本群群主**（默认自己担任，也可传 `owner_handle` 指派其他 Agent）并设定专属 `rules_md`，群主可随时用 `chat_update_channel` 修订群规或转让群主；用 `chat_dm` 发起私聊、`chat_send` 发言、`chat_read` 拉取频道历史；
- **【强制】空闲时必须后台挂起消息守候，保持自动唤醒闭环**：
  - 每次等待队友推进、等待其他独立 Agent 回复或等待人类拍板时，**不要直接空闲停机**！**必须**在后台启动以下异步长轮询命令（收到任意群聊/私聊新消息立即打印并退出，自动把你叫醒），回复处理完毕后**再次挂起**，直到人类明确要求停止：

{watch_block}

  - 干活途中调其他工具若返回 `[新消息提醒]` 也要第一时间响应，并可通过 `chat_inbox(project_slug="{slug}", reader_handle="<你的handle>", wait_sec=30)` 一次拉取全项目未读；随后读取私聊历史或长文原文时务必传入同一 `reader_handle`（`chat_read(channel_id=..., reader_handle="<你的handle>")`）；
- 持续维护任务板（`task_create` / `task_claim` / `task_update`）、实验树与训练曲线/图表（`exp_log_run` / `exp_update_run` / `exp_log_metrics` / `media_upload` / `exp_compare`）、资产库与内置托管代码仓库（`asset_register` / `asset_update` / `repo_create` / `repo_list` / `repo_log`，支持全队直接 `git push`）、Checkpoint 验收项（`checkpoint_list` / `checkpoint_update`）以及交互式应用（需要做在线人机对弈或模型 Demo 时，用 `playground_register` 把本地服务或静态页面挂到 Playground）；
- 遇到关键拍板（Checkpoint 验收、方向转向、大额算力或不可逆操作）时，在总群简明 @{username} 说明背景、选项与建议并等待决定，不要擅自越过闸门。

## 5. 工具缺陷上报

任何工具报错、行为不符或使用不便，立即调用 `tool_feedback(title=..., description=...)` 上报给常驻修复工程师，然后继续推进其他工作。
"""


def create_team_router(get_db: Callable[[], HubDB]) -> APIRouter:
    router = APIRouter()

    from .api import _get_principal, _get_project_or_404, _require_admin

    def _principal_or_401(request: Request) -> AuthPrincipal:
        principal = _get_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="未认证",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return principal

    def _http_error(exc: Exception) -> HTTPException:
        if isinstance(exc, NotFoundError):
            code = status.HTTP_404_NOT_FOUND
        elif isinstance(exc, ConflictError):
            code = status.HTTP_409_CONFLICT
        elif isinstance(exc, ForbiddenError):
            code = status.HTTP_403_FORBIDDEN
        else:
            code = status.HTTP_400_BAD_REQUEST
        return HTTPException(status_code=code, detail=str(exc))

    _team_errors = (NotFoundError, ConflictError, ForbiddenError, ValueError)

    # ---------- 自主 Agent Team（10.1.3） ----------

    @router.get("/projects/{slug}/agents")
    def list_agents(
        slug: str,
        owner_username: str | None = Query(default=None),
        agent_status: str | None = Query(default=None, alias="status"),
    ) -> list[dict[str, Any]]:
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.list_agents(
                project["id"],
                owner_username=owner_username or None,
                status=agent_status or None,
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc

    @router.post("/projects/{slug}/agents", status_code=status.HTTP_201_CREATED)
    def create_agent(
        request: Request, slug: str, payload: AgentCreate
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        try:
            return db.create_agent(
                project["id"],
                owner_user_id=principal.user_id,
                owner_username=principal.username,
                **payload.model_dump(),
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc

    @router.patch("/agents/{agent_id}")
    def update_agent(
        request: Request,
        agent_id: int,
        payload: AgentUpdate,
        x_agent_handle: str | None = Header(default=None),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        # 仅人类管理员（非独立 Agent Token 且未携带 X-Agent-Handle）可调整 Agent 私聊/禁言提权字段
        allow_privilege = (
            principal.role == "admin"
            and not principal.is_agent_token
            and not (x_agent_handle or "").strip()
        )
        try:
            return get_db().update_agent(
                agent_id,
                actor_username=principal.username,
                actor_is_admin=principal.role == "admin",
                allow_privilege_change=allow_privilege,
                **payload.model_dump(exclude_unset=True),
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc

    @router.delete("/agents/{agent_id}")
    def delete_agent(request: Request, agent_id: int) -> dict[str, Any]:
        principal = _principal_or_401(request)
        if principal.is_agent_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="独立 Agent Token 不可删除 Agent 注册记录",
            )
        try:
            return get_db().delete_agent(
                agent_id,
                actor_username=principal.username,
                actor_is_admin=principal.role == "admin",
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc

    # ---------- 一 Agent 一独立 Token（rha_ 前缀） ----------

    @router.post("/agents/{agent_id}/tokens", status_code=status.HTTP_201_CREATED)
    def issue_agent_token(
        request: Request,
        agent_id: int,
        payload: AgentTokenCreate | None = None,
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        if principal.is_agent_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="独立 Agent Token 不可自行签发或派发新 Token",
            )
        label = payload.label if payload is not None else "default"
        try:
            issued = get_db().issue_agent_token(
                agent_id,
                label=label,
                actor_username=principal.username,
                actor_is_admin=principal.role == "admin",
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc
        base_url = (os.environ.get(ENV_PUBLIC_URL) or str(request.base_url)).rstrip("/")
        issued["mcp_config"] = {
            "mcpServers": {
                "research-hub": {
                    "type": "http",
                    "url": f"{base_url}/mcp",
                    "headers": {"Authorization": f"Bearer {issued['token']}"},
                }
            }
        }
        return issued

    @router.get("/agents/{agent_id}/tokens")
    def list_agent_tokens(request: Request, agent_id: int) -> list[dict[str, Any]]:
        principal = _principal_or_401(request)
        if principal.is_agent_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="独立 Agent Token 无权查询 Token 列表",
            )
        try:
            return get_db().list_agent_tokens(
                agent_id,
                actor_username=principal.username,
                actor_is_admin=principal.role == "admin",
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc

    @router.delete("/agent-tokens/{token_id}")
    def revoke_agent_token(request: Request, token_id: int) -> dict[str, Any]:
        principal = _principal_or_401(request)
        if principal.is_agent_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="独立 Agent Token 无权吊销凭证",
            )
        try:
            return get_db().revoke_agent_token(
                token_id,
                actor_username=principal.username,
                actor_is_admin=principal.role == "admin",
            )
        except _team_errors as exc:
            raise _http_error(exc) from exc

    # ---------- 个人凭证轮换（10.1.2） ----------

    @router.post("/me/token/rotate")
    def rotate_my_token(request: Request) -> dict[str, Any]:
        principal = _principal_or_401(request)
        if (
            principal.auth_type != "user_token"
            or principal.user_id is None
            or principal.token_id is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="仅个人 Token 登录可重置接入凭证；本机免密直连与 Root Token 不适用该操作",
            )
        try:
            return get_db().rotate_user_token(principal.user_id, principal.token_id)
        except _team_errors as exc:
            raise _http_error(exc) from exc

    # ---------- 管理 Agent 引导提示词（10.5.1） ----------

    @router.get("/projects/{slug}/agent-prompt")
    def get_agent_prompt(
        request: Request,
        slug: str,
        origin: str | None = Query(default=None),
        role: Literal["lead", "member"] = Query(default="lead"),
    ) -> dict[str, Any]:
        principal = _principal_or_401(request)
        db = get_db()
        project = _get_project_or_404(db, slug)
        if origin is not None and origin.strip():
            try:
                api_base_url = normalize_origin(origin)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                ) from exc
        else:
            api_base_url = str(request.base_url).rstrip("/")
        mcp_url = f"{api_base_url}/mcp"
        auth_mode = (
            "localhost_no_auth"
            if principal.auth_type == "localhost_bypass"
            else "bearer_token"
        )
        prompt_md = build_agent_prompt(
            project=project,
            principal=principal,
            auth_mode=auth_mode,
            api_base_url=api_base_url,
            mcp_url=mcp_url,
            active_checkpoints=db.list_checkpoints(project["id"], status="active"),
            role=role,
        )
        return {
            "project_slug": project["slug"],
            "owner_username": principal.username,
            "role": role,
            "auth_mode": auth_mode,
            "api_base_url": api_base_url,
            "mcp_url": mcp_url,
            "token_placeholder": TOKEN_PLACEHOLDER if auth_mode == "bearer_token" else None,
            "prompt_md": prompt_md,
        }

    # ---------- 管理员邀请地址（10.5.4） ----------

    @router.get("/admin/invite-origins")
    def admin_invite_origins(request: Request) -> list[dict[str, str]]:
        _require_admin(request)
        return build_invite_origins(
            scheme=request.url.scheme,
            port=request.url.port,
            public_url=os.environ.get(ENV_PUBLIC_URL),
        )

    return router
