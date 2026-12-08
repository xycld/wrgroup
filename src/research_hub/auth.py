"""Research Hub 双轨恒定时间 Bearer Token 鉴权模块（Root Token + 个人 Token）。"""

from __future__ import annotations

import hmac
import os
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request, status

ENV_DATA_DIR = "RESEARCH_HUB_DATA_DIR"
ENV_TOKEN = "RESEARCH_HUB_TOKEN"
ENV_TOKEN_FILE = "RESEARCH_HUB_TOKEN_FILE"
ENV_ALLOW_LOCALHOST = "RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
# 任一转发痕迹即视为经反代/隧道转入，拒绝免鉴权
PROXY_HEADERS = (
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
    "via",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-server",
    "x-original-forwarded-for",
    "x-client-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "fastly-client-ip",
)
# Host / Origin 仅用于“收紧”判定（防 DNS 重绑定与跨站请求伪造），绝不用于授予信任
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_FETCH_SITES = frozenset({"same-origin", "none"})
DEFAULT_TOKEN_FILE = Path.home() / ".local" / "share" / "research-hub" / "service-token"


def get_data_dir() -> Path:
    """统一解析数据目录：优先 RESEARCH_HUB_DATA_DIR，默认 ~/.local/share/research-hub。"""
    raw = os.environ.get(ENV_DATA_DIR, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local" / "share" / "research-hub"


def default_token_file() -> Path:
    """按当前环境返回默认 Root Token 文件路径（跟随 RESEARCH_HUB_DATA_DIR）。"""
    raw_dir = os.environ.get(ENV_DATA_DIR, "").strip()
    if raw_dir:
        return Path(raw_dir).expanduser() / "service-token"
    return DEFAULT_TOKEN_FILE


def is_loopback_url(url: str) -> bool:
    """判断给定 HTTP(S) URL 的主机名是否为本机回环地址（127.0.0.1 / localhost / ::1）。"""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return host in LOOPBACK_HOSTNAMES


class AuthPrincipal(dict[str, Any]):
    """当前认证主体（同时支持 dict 下标与属性访问，可直接 JSON 序列化返回）。"""

    def __init__(
        self,
        *,
        user_id: int | None,
        username: str,
        display_name: str,
        role: str,
        auth_type: str,
        token_id: int | None,
        token_label: str,
        agent_id: int | None = None,
        agent_handle: str | None = None,
        agent_project_id: int | None = None,
        owner_username: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "user_id": user_id,
            "username": username,
            "display_name": display_name,
            "role": role,
            "auth_type": auth_type,
            "token_id": token_id,
            "token_label": token_label,
        }
        if agent_id is not None:
            payload["agent_id"] = agent_id
        if agent_handle is not None:
            payload["agent_handle"] = agent_handle
        if agent_project_id is not None:
            payload["agent_project_id"] = agent_project_id
        if owner_username is not None:
            payload["owner_username"] = owner_username
        super().__init__(**payload)

    @property
    def agent_id(self) -> int | None:
        return self.get("agent_id")

    @property
    def agent_handle(self) -> str | None:
        return self.get("agent_handle")

    @property
    def agent_project_id(self) -> int | None:
        return self.get("agent_project_id")

    @property
    def owner_username(self) -> str | None:
        return self.get("owner_username")

    @property
    def is_agent_token(self) -> bool:
        return self.get("auth_type") == "agent_token" and bool(self.get("agent_handle"))

    @property
    def user_id(self) -> int | None:
        return self["user_id"]

    @property
    def username(self) -> str:
        return self["username"]

    @property
    def display_name(self) -> str:
        return self["display_name"]

    @property
    def role(self) -> str:
        return self["role"]

    @property
    def auth_type(self) -> str:
        return self["auth_type"]

    @property
    def token_id(self) -> int | None:
        return self["token_id"]

    @property
    def token_label(self) -> str:
        return self["token_label"]


def make_root_principal() -> AuthPrincipal:
    """构造服务级 Root Token 对应的内置超级管理员身份。"""
    return AuthPrincipal(
        user_id=None,
        username="admin",
        display_name="管理员",
        role="admin",
        auth_type="root_token",
        token_id=None,
        token_label="service-token",
    )


def make_localhost_principal() -> AuthPrincipal:
    """构造本机回环免鉴权（CONTRACT.md 8.1）对应的本机管理员身份。"""
    return AuthPrincipal(
        user_id=None,
        username="local-admin",
        display_name="本机管理员",
        role="admin",
        auth_type="localhost_bypass",
        token_id=None,
        token_label="localhost",
    )


def localhost_bypass_enabled() -> bool:
    """读取 RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH 开关（默认开启）。"""
    raw = os.environ.get(ENV_ALLOW_LOCALHOST)
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "off", "no"}


def _hostname_of(authority: str) -> str | None:
    """从 Host 头 / URL authority 中提取主机名（去端口、去 IPv6 方括号，转小写）。"""
    try:
        parsed = urlsplit(f"//{authority.strip()}")
        hostname = parsed.hostname
        _ = parsed.port  # 非法端口抛 ValueError
    except ValueError:
        return None
    return hostname.lower() if hostname else None


def _is_loopback_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin.strip())
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.hostname or "").lower() in LOOPBACK_HOSTNAMES


def is_trusted_localhost_request(request: Request) -> bool:
    """判定可免鉴权的本机请求（CONTRACT.md 8.1）。

    授予信任的唯一依据是底层连接对端地址 request.client.host（严禁据 Host 头放行）；
    在此之上逐条“收紧”：
    1. 携带任何反代 / 转发头一律拒绝；
    2. Host 头主机名必须是回环名（拦截 DNS 重绑定：恶意域名解析到 127.0.0.1 时 Host 为恶意域名）；
    3. Origin 若存在必须为回环源、Sec-Fetch-Site 若存在必须为 same-origin / none
       （拦截用户浏览器中任意网页对本机服务发起的跨站请求伪造）。
    """
    headers = request.headers
    if any(name in headers for name in PROXY_HEADERS):
        return False
    client = request.client
    if client is None or not client.host or client.host not in LOOPBACK_HOSTS:
        return False
    host_header = headers.get("host")
    if not host_header or _hostname_of(host_header) not in LOOPBACK_HOSTNAMES:
        return False
    origin = headers.get("origin")
    if origin is not None and not _is_loopback_origin(origin):
        return False
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.strip().lower() not in SAFE_FETCH_SITES:
        return False
    return True


def resolve_actor(
    principal: Mapping[str, Any] | None,
    provided: str | None = None,
    *,
    fallback: str = "agent",
) -> str:
    """按 CONTRACT.md 第 7.2 节解析写操作署名：普通成员与独立 Agent Token 强制绑定，管理员允许代录。"""
    cleaned = provided.strip() if isinstance(provided, str) else ""
    if principal is None:
        return cleaned or fallback
    if principal.get("auth_type") == "agent_token" and principal.get("agent_handle"):
        return str(principal["agent_handle"])
    role = str(principal.get("role") or "")
    username = str(principal.get("username") or fallback)
    if role == "admin":
        return cleaned or username
    return username


def bind_agent_token_handle(
    principal: Mapping[str, Any] | None,
    requested_handle: str | None,
    *,
    project_id: int | None = None,
) -> str | None:
    """当认证主体为独立 Agent Token 时，强制锁定为其绑定的 agent_handle 并校验项目范围，杜绝漏传与兄弟互冒充。"""
    if principal is None or principal.get("auth_type") != "agent_token":
        return requested_handle
    bound = str(principal.get("agent_handle") or "").strip()
    if not bound:
        return requested_handle
    bound_pid = principal.get("agent_project_id")
    if project_id is not None and bound_pid is not None and int(project_id) != int(bound_pid):
        from ._dbcore import ForbiddenError

        raise ForbiddenError("该独立 Agent Token 仅限其所属项目使用，禁止跨项目访问")
    req = (requested_handle or "").strip()
    if req and req != bound:
        from ._dbcore import ForbiddenError

        raise ForbiddenError(f"独立 Agent Token 已强制绑定 @{bound}，禁止冒充 @{req}")
    return bound


def load_expected_token(
    explicit_token: str | None = None,
    token_file: str | Path | None = None,
) -> str | None:
    """按优先级解析期望的 Root Bearer Token：显式参数 > 环境变量 > Token 文件。"""
    if explicit_token is not None:
        cleaned = explicit_token.strip()
        return cleaned or None

    env_val = os.environ.get(ENV_TOKEN)
    if env_val is not None:
        cleaned = env_val.strip()
        if cleaned:
            return cleaned

    file_candidate = token_file or os.environ.get(ENV_TOKEN_FILE) or default_token_file()
    path = Path(file_candidate).expanduser()
    try:
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            return content or None
    except OSError:
        return None
    return None


def load_client_token(
    base_url: str,
    *,
    explicit_token: str | None = None,
    token_file: str | Path | None = None,
) -> str | None:
    """客户端侧安全加载 Token：绝不把本机默认 service-token 发送给非回环远端主机。"""
    if explicit_token is not None:
        cleaned = explicit_token.strip()
        return cleaned or None

    env_val = os.environ.get(ENV_TOKEN)
    if env_val is not None:
        cleaned = env_val.strip()
        if cleaned:
            return cleaned

    explicit_file = token_file or os.environ.get(ENV_TOKEN_FILE)
    if explicit_file:
        path = Path(explicit_file).expanduser()
    elif is_loopback_url(base_url):
        path = default_token_file()
    else:
        # 远端地址且未显式指定 Token / Token 文件：禁止静默泄露本机 Root service-token
        return None

    try:
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            return content or None
    except OSError:
        return None
    return None


def extract_bearer_token(authorization: str | None) -> str | None:
    """严格提取 Authorization: Bearer <token> 中的 token 字符串。"""
    if not authorization:
        return None
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    provided = parts[1]
    return provided or None


def verify_bearer_header(
    authorization: str | None,
    expected_token: str | None,
) -> bool:
    """使用 hmac.compare_digest 恒定时间比对 Authorization: Bearer <token>。"""
    if not expected_token:
        return False
    provided = extract_bearer_token(authorization)
    if not provided:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8"),
        expected_token.encode("utf-8"),
    )


def make_bearer_dependency(
    explicit_token: str | None = None,
    token_file: str | Path | None = None,
    get_db: Callable[[], Any] | None = None,
) -> Callable[..., AuthPrincipal]:
    """构建 FastAPI 三轨（本机回环 + Root + 个人）Bearer Token 鉴权依赖，并将 AuthPrincipal 写入 request.state.principal。"""

    def require_bearer_auth(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> AuthPrincipal:
        # 轨道 0：本机回环免鉴权（仅当完全未携带 Authorization 头时生效，坏凭证绝不降级）
        if (
            authorization is None
            and localhost_bypass_enabled()
            and is_trusted_localhost_request(request)
        ):
            principal = make_localhost_principal()
            request.state.principal = principal
            return principal

        provided = extract_bearer_token(authorization)
        if not provided:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 轨道 1：服务级 Root Token（100% 向后兼容）
        expected = load_expected_token(
            explicit_token=explicit_token,
            token_file=token_file,
        )
        if expected and hmac.compare_digest(
            provided.encode("utf-8"),
            expected.encode("utf-8"),
        ):
            principal = make_root_principal()
            request.state.principal = principal
            return principal

        # 轨道 2：个人 API Token 或独立 Agent Token（SHA-256 + 恒定时间复核）
        if get_db is not None:
            db = get_db()
            raw_principal = db.authenticate_user_token(provided)
            if raw_principal is None and hasattr(db, "authenticate_agent_token"):
                raw_principal = db.authenticate_agent_token(provided)
            if raw_principal is not None:
                principal = (
                    raw_principal
                    if isinstance(raw_principal, AuthPrincipal)
                    else AuthPrincipal(**raw_principal)
                )
                request.state.principal = principal
                return principal

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return require_bearer_auth


def ensure_token_file(path: str | Path | None = None) -> tuple[Path, str]:
    """若 Token 文件不存在则生成高熵随机 Token 并以 0600 权限写入（供运维启动调用）。"""
    target = Path(path or os.environ.get(ENV_TOKEN_FILE) or default_token_file()).expanduser()
    if target.is_file():
        existing = target.read_text(encoding="utf-8").strip()
        if existing:
            return target, existing

    target.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{token}\n")
    except Exception:
        raise
    return target, token
