"""Research Hub 极简终端命令行工具（`rh`）。

支持人类与命令行 Agent 一行直达：
- `rh brief [slug]`：查看项目科研简报
- `rh tasks [slug] [--ready]`：查看任务板/可执行任务
- `rh feedback "<title>" [--tool ...] [--detail ...] [--severity ...] [--reporter ...]`：上报工具问题
- `rh watch-feedback [--timeout 300] [--once]`：常驻修复工程师长轮询监听新反馈
- `rh fix-done <id> --note "..." [--commit ...]`：一键结单
- `rh whoami`：查看当前 Token 认证身份
- `rh token issue|list|revoke`：管理员签发、查看与吊销个人/Agent Token
- `rh checkpoints [slug] [--status ...] [--json]`：查看科研阶段闸门进度

本机回环地址（127.0.0.1 / ::1 / localhost）且未配置 Token 时，请求不带 Authorization 头，
由服务端本机免鉴权（CONTRACT.md 8.1）自动放行。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Sequence

from .auth import is_loopback_url, load_client_token, load_expected_token
from .db import ENV_DEFAULT_PROJECT
from .models import (
    VALID_CHECKPOINT_STATUSES,
    VALID_FEEDBACK_SEVERITIES,
    VALID_TASK_STATUSES,
    VALID_USER_ROLES,
)

# CONTRACT.md 9.3.2：GET 读请求在服务热发布重启窗口内的短退避重试（连接拒绝 / 502 / 503 / 504）
GET_RETRY_DELAYS: tuple[float, ...] = (0.2, 0.5, 1.0)

ENV_HUB_URL = "RESEARCH_HUB_URL"
DEFAULT_HUB_URL = "http://127.0.0.1:8770"


class HubAPIError(RuntimeError):
    """调用 Research Hub HTTP API 失败。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.timed_out = timed_out


class HubClient:
    """基于标准库 urllib 的零外部依赖 Research Hub HTTP 客户端。"""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        token_file: str | None = None,
    ) -> None:
        raw_url = (base_url or os.environ.get(ENV_HUB_URL) or DEFAULT_HUB_URL).strip()
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HubAPIError(
                f"无效的 Research Hub 地址（仅支持 http/https）: {raw_url}"
            )
        self.base_url = raw_url.rstrip("/")
        self.token = load_client_token(
            self.base_url, explicit_token=token, token_file=token_file
        )
        # 对回环地址绕过系统 HTTP(S)_PROXY，避免本机代理软件劫持 127.0.0.1 导致 400/502
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if is_loopback_url(self.base_url)
            else None
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 15.0,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        """发起请求；GET 遇连接失败或 502/503/504 时按 GET_RETRY_DELAYS 退避重试（写请求绝不重试）。"""
        delays = GET_RETRY_DELAYS if method.upper() == "GET" else ()
        attempt = 0
        while True:
            try:
                return self._request_once(
                    method,
                    path,
                    params=params,
                    body=body,
                    timeout=timeout,
                    extra_headers=extra_headers,
                )
            except HubAPIError as exc:
                retryable_now = exc.retryable and (
                    exc.status_code in (None, 502, 503, 504)
                ) and not exc.timed_out
                if not retryable_now or attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])
                attempt += 1

    def _request_once(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 15.0,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            filtered = {
                k: v for k, v in params.items() if v is not None and v != ""
            }
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra_headers:
            headers.update(extra_headers)

        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")

        req = urllib.request.Request(url=url, data=data, headers=headers, method=method)
        try:
            open_fn = self._opener.open if self._opener is not None else urllib.request.urlopen
            with open_fn(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except OSError:
                pass
            detail = err_body
            if err_body:
                try:
                    parsed_err = json.loads(err_body)
                    if isinstance(parsed_err, dict) and "detail" in parsed_err:
                        detail = str(parsed_err["detail"])
                except json.JSONDecodeError:
                    pass
            if exc.code == 401:
                hint = (
                    "请检查 RESEARCH_HUB_TOKEN 或 ~/.local/share/research-hub/service-token。"
                    if self.token
                    else "未配置 Token：非本机地址或服务端关闭了本机免鉴权，请设置 RESEARCH_HUB_TOKEN 或 --token。"
                )
                raise HubAPIError(
                    f"鉴权失败 (HTTP 401)：{hint}",
                    status_code=401,
                    retryable=False,
                ) from exc
            if exc.code == 403:
                msg = (
                    "该操作需要 admin 角色 Token。"
                    if (not detail or detail == "admin role required")
                    else detail
                )
                raise HubAPIError(
                    f"权限不足 (HTTP 403)：{msg}",
                    status_code=403,
                    retryable=False,
                ) from exc
            raise HubAPIError(
                f"HTTP {exc.code} 请求失败 ({method} {path}): {detail or exc.reason}",
                status_code=exc.code,
                retryable=exc.code in (502, 503, 504),
            ) from exc
        except urllib.error.URLError as exc:
            raise HubAPIError(
                f"无法连接 Research Hub ({self.base_url}): {exc.reason}",
                retryable=True,
                timed_out=isinstance(exc.reason, TimeoutError),
            ) from exc
        except TimeoutError as exc:
            raise HubAPIError(
                f"请求超时 ({method} {path}, timeout={timeout}s)",
                retryable=True,
                timed_out=True,
            ) from exc


def resolve_cli_project_slug(client: HubClient, slug: str | None = None) -> str:
    """CLI 侧解析项目 slug：显式参数 > RESEARCH_HUB_DEFAULT_PROJECT > 服务端单项目自动推断。"""
    if slug and slug.strip():
        return slug.strip()

    env_slug = os.environ.get(ENV_DEFAULT_PROJECT, "").strip()
    if env_slug:
        return env_slug

    projects = client.request("GET", "/api/projects")
    if isinstance(projects, list) and len(projects) == 1:
        return str(projects[0]["slug"])

    slugs = [str(p["slug"]) for p in projects] if isinstance(projects, list) else []
    if not slugs:
        raise HubAPIError(
            "未指定项目 slug 且服务端暂无项目，请先创建项目或设置 RESEARCH_HUB_DEFAULT_PROJECT。"
        )
    raise HubAPIError(
        f"未指定项目 slug 且存在多个项目，请显式传入 slug 或设置 {ENV_DEFAULT_PROJECT}。"
        f"可用项目: {', '.join(slugs)}"
    )


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _format_brief(brief: dict[str, Any]) -> str:
    proj = brief.get("project", {})
    counts = brief.get("counts", {})
    lines: list[str] = []

    lines.append(
        f"# Research Hub 简报 · {proj.get('name', '')} ({proj.get('slug', '')})"
    )
    if proj.get("description"):
        lines.append(f"  {proj['description']}")
    lines.append(
        "统计: "
        f"RQ={counts.get('rqs', 0)} | "
        f"假设={counts.get('hypotheses', 0)} | "
        f"实验={counts.get('runs', 0)} | "
        f"任务 ready={counts.get('tasks_ready', 0)} / review={counts.get('tasks_review', 0)} / total={counts.get('tasks_total', 0)} | "
        f"文档={counts.get('docs', 0)} (未解批注={counts.get('open_comments', 0)}) | "
        f"发现={counts.get('findings', 0)} | "
        f"待修反馈={counts.get('open_feedback', 0)}"
        + (
            f" (修复中={counts.get('fixing_feedback', 0)})"
            if counts.get("fixing_feedback")
            else ""
        )
    )

    checkpoints = brief.get("checkpoints") or []
    if checkpoints:
        active = brief.get("active_checkpoint")
        lines.append(
            f"\n## 科研闸门 (已通过 {counts.get('checkpoints_passed', 0)}/{counts.get('checkpoints_total', len(checkpoints))})"
        )
        for cp in checkpoints:
            marker = "▶ " if active and cp.get("id") == active.get("id") else "  "
            lines.append(
                f"{marker}[{cp['code']}] ({cp['status']}) {cp['title']} "
                f"验收 {cp.get('passed_count', 0)}/{cp.get('total_count', 0)}"
            )
    program_doc = brief.get("program_doc")
    if program_doc:
        lines.append(
            f"研究宪章: {program_doc['slug']} v{program_doc['version']} · {program_doc['title']}"
        )

    rqs = brief.get("rqs") or []
    if rqs:
        lines.append("\n## 研究问题与假设")
        for rq in rqs:
            lines.append(f"- [{rq['code']}] ({rq['status']}) {rq['title']}")
            for h in rq.get("hypotheses") or []:
                lines.append(f"    · {h['code']} [{h['status']}] {h['statement']}")

    ready_tasks = brief.get("ready_tasks") or []
    review_tasks = brief.get("review_tasks") or []
    lines.append("\n## 可认领任务 (Ready)")
    if ready_tasks:
        for t in ready_tasks:
            files = f" | 文件: {', '.join(t['files'])}" if t.get("files") else ""
            lines.append(f"- [#{t['id']}] [{t['priority']}] {t['title']}{files}")
    else:
        lines.append("- （无）")

    if review_tasks:
        lines.append("\n## 待验收任务 (Review)")
        for t in review_tasks:
            assignee = f" ({t['assignee']})" if t.get("assignee") else ""
            lines.append(f"- [#{t['id']}] [{t['priority']}] {t['title']}{assignee}")

    runs_compare = brief.get("runs_compare") or {}
    best_by_metric = runs_compare.get("best_by_metric") or {}
    recent_runs = brief.get("recent_runs") or []
    if recent_runs:
        lines.append("\n## 最近实验")
        for r in recent_runs[:5]:
            grp = f"[{r['exp_group']}] " if r.get("exp_group") else ""
            job = f" job#{r['gpuhub_job_id']}" if r.get("gpuhub_job_id") is not None else ""
            metrics_str = ", ".join(
                f"{k}={v}" for k, v in (r.get("metrics") or {}).items()
            )
            lines.append(
                f"- [#{r['id']}] {grp}{r['name']} ({r['status']}{job})"
                + (f" | {metrics_str}" if metrics_str else "")
            )
        if best_by_metric:
            items = list(best_by_metric.items())
            shown = items[:12]
            best_summary = ", ".join(
                f"{k}={info['value']} (run#{info['run_id']})"
                for k, info in shown
            )
            omitted = int(runs_compare.get("omitted_metric_keys") or 0) + max(0, len(items) - len(shown))
            suffix = f" …(+{omitted} 项，--full 查看全部)" if omitted > 0 else ""
            lines.append(f"  最优指标: {best_summary}{suffix}")

    docs = brief.get("docs") or []
    if docs:
        lines.append("\n## 共享文档")
        for d in docs:
            lines.append(
                f"- {d['slug']} v{d['version']} · {d['title']} "
                f"(未解批注: {d.get('open_comments_count', 0)})"
            )

    findings = brief.get("recent_findings") or []
    if findings:
        lines.append("\n## 最新发现")
        for f in findings[:5]:
            src = f" [{f['source_ref']}]" if f.get("source_ref") else ""
            lines.append(f"- {f['title']}{src} — by {f['author']}")

    return "\n".join(lines)


_CHECKPOINT_STATUS_LABELS = {
    "upcoming": "待启动",
    "active": "进行中",
    "awaiting_signoff": "待拍板",
    "passed": "已通过",
    "pivoted": "已转向",
}


def _format_checkpoints(checkpoints: list[dict[str, Any]], slug: str) -> str:
    lines = [f"# 科研闸门 · {slug}"]
    if not checkpoints:
        lines.append("（暂无闸门）")
        return "\n".join(lines)
    for cp in checkpoints:
        label = _CHECKPOINT_STATUS_LABELS.get(cp["status"], cp["status"])
        stage = f" · {cp['stage']}" if cp.get("stage") else ""
        lines.append(
            f"\n[{cp['code']}] {cp['title']}{stage} — {label} "
            f"(验收 {cp.get('passed_count', 0)}/{cp.get('total_count', 0)})"
        )
        for c in cp.get("gate_criteria") or []:
            mark = "x" if c.get("passed") else " "
            ev = f"  ← {c['evidence_ref']}" if c.get("evidence_ref") else ""
            lines.append(f"  [{mark}] {c.get('item', '')}{ev}")
        if cp.get("signed_off_at"):
            note = f"：{cp['decision_note']}" if cp.get("decision_note") else ""
            lines.append(
                f"  拍板: {cp['status']} by {cp.get('signed_off_by', '')} @ {cp['signed_off_at']}{note}"
            )
    return "\n".join(lines)


def _format_tasks(tasks: list[dict[str, Any]], slug: str, ready_only: bool) -> str:
    title = f"# 任务板 · {slug}" + (" (仅 Ready)" if ready_only else "")
    lines = [title]
    if not tasks:
        lines.append("（暂无匹配任务）")
        return "\n".join(lines)
    for t in tasks:
        assignee = f" @{t['assignee']}" if t.get("assignee") else ""
        blocked = (
            f" | 阻塞: {t['unmet_deps']}"
            if t.get("unmet_deps")
            else (" | 阻塞" if t.get("is_blocked") else "")
        )
        files = f" | 文件: {', '.join(t['files'])}" if t.get("files") else ""
        lines.append(
            f"- [#{t['id']}] [{t['status']}] [{t['priority']}] {t['title']}"
            f"{assignee}{blocked}{files}"
        )
    return "\n".join(lines)


def _cmd_brief(client: HubClient, args: argparse.Namespace) -> int:
    slug = resolve_cli_project_slug(client, args.project or args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params = None if getattr(args, "full", False) else {"compact": "true"}
    brief = client.request("GET", f"/api/projects/{encoded}/brief", params=params)
    if args.json:
        _print_json(brief)
    else:
        print(_format_brief(brief))
    return 0


def _cmd_tasks(client: HubClient, args: argparse.Namespace) -> int:
    slug = resolve_cli_project_slug(client, args.project or args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params: dict[str, Any] = {}
    if args.ready:
        params["ready_only"] = "true"
    if args.status:
        params["status"] = args.status
    tasks = client.request("GET", f"/api/projects/{encoded}/tasks", params=params)
    if args.json:
        _print_json(tasks)
    else:
        print(_format_tasks(tasks, slug, ready_only=args.ready))
    return 0


def _cmd_checkpoints(client: HubClient, args: argparse.Namespace) -> int:
    slug = resolve_cli_project_slug(client, args.project or args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params = {"status": args.status} if args.status else None
    checkpoints = client.request(
        "GET", f"/api/projects/{encoded}/checkpoints", params=params
    )
    if args.json:
        _print_json(checkpoints)
    else:
        print(_format_checkpoints(checkpoints, slug))
    return 0


def _cmd_feedback(client: HubClient, args: argparse.Namespace) -> int:
    repro_payload: dict[str, Any] | None = None
    if args.repro:
        try:
            parsed = json.loads(args.repro)
        except json.JSONDecodeError as exc:
            raise HubAPIError(f"--repro 必须为合法 JSON 对象: {exc}") from exc
        if not isinstance(parsed, dict):
            raise HubAPIError("--repro 必须为 JSON 对象")
        repro_payload = parsed

    project_slug = (
        args.project
        if args.project is not None
        else os.environ.get(ENV_DEFAULT_PROJECT, "").strip()
    )
    reporter = (
        args.reporter
        if args.reporter is not None
        else os.environ.get("RESEARCH_HUB_REPORTER", "").strip()
    )
    payload: dict[str, Any] = {
        "title": args.title,
        "tool_name": args.tool or "",
        "description": args.detail or "",
        "severity": args.severity,
        "reporter": reporter,
        "project_slug": project_slug,
    }
    if repro_payload is not None:
        payload["repro_payload"] = repro_payload

    created = client.request("POST", "/api/feedback", body=payload)
    if args.json:
        _print_json(created)
    else:
        tool_tag = f" ({created['tool_name']})" if created.get("tool_name") else ""
        print(
            f"已提交反馈 #{created['id']} [{created['severity']}] "
            f"{created['title']}{tool_tag} — 状态: {created['status']}"
        )
    return 0


def _cmd_watch_feedback(client: HubClient, args: argparse.Namespace) -> int:
    poll_timeout = min(max(float(args.timeout), 0.0), 300.0)
    http_timeout = max(poll_timeout, 1.0) + 15.0

    while True:
        try:
            resp = client.request(
                "GET",
                "/api/feedback/next",
                params={"timeout": poll_timeout},
                timeout=http_timeout,
            )
        except HubAPIError as exc:
            if args.once or not exc.retryable:
                raise
            print(f"[watch-feedback] {exc}，2 秒后重试...", file=sys.stderr, flush=True)
            time.sleep(2.0)
            continue

        feedback = resp.get("feedback") if isinstance(resp, dict) else None
        if feedback is not None:
            _print_json(feedback)
            return 0
        if args.once:
            _print_json({"feedback": None})
            return 0


def _cmd_fix_done(client: HubClient, args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
        "status": args.status,
        "resolution_note": args.note,
    }
    if args.commit is not None:
        payload["fix_commit"] = args.commit
    if args.assigned_to is not None:
        payload["assigned_to"] = args.assigned_to

    updated = client.request("PATCH", f"/api/feedback/{args.id}", body=payload)
    if args.json:
        _print_json(updated)
    else:
        commit_part = f" | commit: {updated['fix_commit']}" if updated.get("fix_commit") else ""
        print(
            f"已结单反馈 #{updated['id']} [{updated['status']}]{commit_part} | "
            f"说明: {updated['resolution_note']}"
        )
    return 0


def _cmd_whoami(client: HubClient, args: argparse.Namespace) -> int:
    me = client.request("GET", "/api/me")
    if args.json:
        _print_json(me)
    else:
        display = me.get("display_name") or me.get("username", "")
        token_desc = (
            f"#{me['token_id']} ({me.get('token_label', '')})"
            if me.get("token_id") is not None
            else me.get("token_label", "service-token")
        )
        print(f"当前身份: {display} (@{me.get('username', '')})")
        print(
            f"角色: {me.get('role', '')} | 认证方式: {me.get('auth_type', '')} | "
            f"Token: {token_desc}"
        )
    return 0


def _cmd_token_issue(client: HubClient, args: argparse.Namespace) -> int:
    users = client.request("GET", "/api/admin/users")
    existing = next(
        (u for u in (users or []) if u.get("username") == args.username),
        None,
    )

    if existing is None:
        resp = client.request(
            "POST",
            "/api/admin/users",
            body={
                "username": args.username,
                "display_name": args.name or "",
                "role": args.role,
                "issue_token": True,
                "token_label": args.label,
            },
        )
        user = resp["user"]
        token_obj = resp["token"]
        created_user = True
    else:
        token_obj = client.request(
            "POST",
            f"/api/admin/users/{existing['id']}/tokens",
            body={"label": args.label},
        )
        user = existing
        created_user = False

    raw_token = str(token_obj["token"])
    # CONTRACT.md 10.5.4：邀请地址默认取 /api/admin/invite-origins 首项，失败回退 CLI 连接地址
    invite_origin = (args.origin or "").strip().rstrip("/")
    if not invite_origin:
        try:
            origins = client.request("GET", "/api/admin/invite-origins")
        except HubAPIError:
            origins = None
        if isinstance(origins, list) and origins and origins[0].get("url"):
            invite_origin = str(origins[0]["url"]).rstrip("/")
        else:
            invite_origin = client.base_url
    login_url = f"{invite_origin}/?token={urllib.parse.quote(raw_token, safe='')}"
    invite_text = (
        f"点开链接直接进入我们的 Research Hub 看板（自动登录你的账号）：{login_url} ，"
        "进页面点左下角「一键复制管理 Agent 提示词」粘给你的 AI Agent 就能直接接入团队协作。"
    )
    mcp_config = {
        "mcpServers": {
            "research-hub": {
                "type": "http",
                "url": f"{invite_origin}/mcp",
                "headers": {
                    "Authorization": f"Bearer {raw_token}",
                },
            }
        }
    }

    if args.json:
        _print_json(
            {
                "created_user": created_user,
                "user": user,
                "token": token_obj,
                "login_url": login_url,
                "invite_origin": invite_origin,
                "invite_text": invite_text,
                "mcp_config": mcp_config,
            }
        )
        return 0

    action_text = "已创建用户并签发 Token" if created_user else "已为现有用户增发 Token"
    display = user.get("display_name") or user["username"]
    print(
        f"{action_text}: {display} (@{user['username']}, role={user['role']})"
    )
    print(
        f"Token ID: #{token_obj['id']} | 标签: {token_obj['label']} | "
        f"前缀: {token_obj['token_prefix']}..."
    )
    print("\n【一次性明文 Token（仅展示这一次，请立即保存）】")
    print(raw_token)
    print("\n【一键 Web 登录链接】")
    print(login_url)
    print("\n【一句话发给朋友（直接复制整段）】")
    print(invite_text)
    print("\n【MCP JSON 配置片段】")
    print(json.dumps(mcp_config, ensure_ascii=False, indent=2))
    return 0


def _cmd_token_list(client: HubClient, args: argparse.Namespace) -> int:
    users = client.request("GET", "/api/admin/users")
    if args.json:
        _print_json(users)
        return 0

    if not users:
        print("（暂无个人/Agent 用户，可使用 `rh token issue <username>` 签发）")
        return 0

    print("# 成员与个人 Token 列表")
    for u in users:
        state = "启用" if u.get("is_active") else "已禁用"
        display = f" ({u['display_name']})" if u.get("display_name") else ""
        print(f"- [#{u['id']}] @{u['username']}{display} [{u['role']}] [{state}]")
        tokens = u.get("tokens") or []
        if not tokens:
            print("    （无已签发 Token）")
            continue
        for t in tokens:
            t_state = f"已吊销 ({t['revoked_at']})" if t.get("revoked_at") else "有效"
            last_used = t.get("last_used_at") or "从未"
            print(
                f"    · token#{t['id']} [{t['label']}] {t['token_prefix']}... | "
                f"状态: {t_state} | 最近使用: {last_used}"
            )
    return 0


def _cmd_token_revoke(client: HubClient, args: argparse.Namespace) -> int:
    revoked = client.request("DELETE", f"/api/admin/tokens/{args.token_id}")
    if args.json:
        _print_json(revoked)
    else:
        print(
            f"已吊销 Token #{revoked['id']} ({revoked['token_prefix']}..., "
            f"label={revoked['label']}) | revoked_at={revoked['revoked_at']}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rh",
        description="Research Hub 极简命令行工具",
    )
    parser.add_argument(
        "--url",
        default=None,
        help=f"Research Hub 地址（默认读 {ENV_HUB_URL} 或 {DEFAULT_HUB_URL}）",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Bearer Token（默认读 RESEARCH_HUB_TOKEN 或 service-token 文件）",
    )
    parser.add_argument(
        "--token-file",
        default=None,
        help="Token 文件路径（覆盖 RESEARCH_HUB_TOKEN_FILE）",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # rh brief [slug] [--full] [-p PROJECT]
    p_brief = subparsers.add_parser("brief", help="终端一眼查看项目简报")
    p_brief.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_brief.add_argument("-p", "--project", default=None, help="项目 slug（与位置参数等效）")
    p_brief.add_argument("--full", action="store_true", help="输出全量非精简简报（含全部指标）")
    p_brief.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_brief.set_defaults(func=_cmd_brief)

    # rh checkpoints [slug] [--status ...] [--json]
    p_cp = subparsers.add_parser("checkpoints", help="查看科研阶段闸门（Checkpoints）进度")
    p_cp.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_cp.add_argument("-p", "--project", default=None, help="项目 slug（与位置参数等效）")
    p_cp.add_argument(
        "--status",
        choices=sorted(VALID_CHECKPOINT_STATUSES),
        default=None,
        help="按闸门状态过滤",
    )
    p_cp.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_cp.set_defaults(func=_cmd_checkpoints)

    # rh tasks [slug] [--ready]
    p_tasks = subparsers.add_parser("tasks", help="查看任务板或可认领任务")
    p_tasks.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_tasks.add_argument("-p", "--project", default=None, help="项目 slug（与位置参数等效）")
    p_tasks.add_argument("--ready", action="store_true", help="仅显示可认领的 Ready 任务")
    p_tasks.add_argument(
        "--status",
        choices=sorted(VALID_TASK_STATUSES),
        default=None,
        help="按状态过滤任务",
    )
    p_tasks.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_tasks.set_defaults(func=_cmd_tasks)

    # rh feedback "<title>"
    p_fb = subparsers.add_parser("feedback", help="一行上报工具问题或使用不便")
    p_fb.add_argument("title", help="问题简述")
    p_fb.add_argument("--tool", default="", help="涉及的工具名或接口名")
    p_fb.add_argument("--detail", default="", help="详细复现步骤与期望行为")
    p_fb.add_argument(
        "--severity",
        choices=sorted(VALID_FEEDBACK_SEVERITIES),
        default="bug",
        help="严重级别（默认 bug）",
    )
    p_fb.add_argument("--reporter", default=None, help="上报者标识")
    p_fb.add_argument("--project", default=None, help="关联项目 slug")
    p_fb.add_argument("--repro", default=None, help="复现入参 JSON 对象字符串")
    p_fb.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_fb.set_defaults(func=_cmd_feedback)

    # rh watch-feedback [--timeout 300] [--once]
    p_watch = subparsers.add_parser(
        "watch-feedback",
        help="常驻修复工程师长轮询监听新反馈（收到 open 反馈立即打印 JSON 并退出）",
    )
    p_watch.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="单次长轮询超时秒数（0~300，默认 300）",
    )
    p_watch.add_argument(
        "--once",
        action="store_true",
        help="仅轮询一次，超时无反馈则输出 {\"feedback\": null} 后退出",
    )
    p_watch.set_defaults(func=_cmd_watch_feedback)

    # rh fix-done <id> --note "..." [--commit ...]
    p_done = subparsers.add_parser("fix-done", help="一行结单工具反馈")
    p_done.add_argument("id", type=int, help="反馈 ID")
    p_done.add_argument("--note", required=True, help="修复与验证说明")
    p_done.add_argument("--commit", default=None, help="修复代码 Git Commit SHA")
    p_done.add_argument(
        "--status",
        choices=("fixed", "wontfix"),
        default="fixed",
        help="结单状态（默认 fixed）",
    )
    p_done.add_argument("--assigned-to", default=None, help="处理人标识")
    p_done.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_done.set_defaults(func=_cmd_fix_done)

    # rh whoami
    p_whoami = subparsers.add_parser("whoami", help="查看当前 Token 认证身份")
    p_whoami.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_whoami.set_defaults(func=_cmd_whoami)

    # rh token issue|list|revoke
    p_token = subparsers.add_parser("token", help="管理个人与 Agent API Token（仅 admin）")
    token_sub = p_token.add_subparsers(dest="token_command", required=True)

    p_tok_issue = token_sub.add_parser(
        "issue", help="为用户签发个人 Token（用户不存在则自动创建）"
    )
    p_tok_issue.add_argument("username", help="用户名（如 alice / research-agent）")
    p_tok_issue.add_argument("--name", default="", help="显示名称")
    p_tok_issue.add_argument(
        "--role",
        choices=sorted(VALID_USER_ROLES),
        default="member",
        help="角色（member|agent|admin，默认 member）",
    )
    p_tok_issue.add_argument("--label", default="default", help="Token 标签（默认 default）")
    p_tok_issue.add_argument(
        "--origin",
        default=None,
        help="邀请链接使用的访问地址（如 http://192.168.1.10:8770；默认取 /api/admin/invite-origins 首项，失败回退 --url）",
    )
    p_tok_issue.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_tok_issue.set_defaults(func=_cmd_token_issue)

    p_tok_list = token_sub.add_parser("list", help="列出所有用户及 Token 元数据")
    p_tok_list.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_tok_list.set_defaults(func=_cmd_token_list)

    p_tok_revoke = token_sub.add_parser("revoke", help="吊销指定 Token")
    p_tok_revoke.add_argument("token_id", type=int, help="待吊销的 Token ID")
    p_tok_revoke.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_tok_revoke.set_defaults(func=_cmd_token_revoke)

    # v0.6–v0.9（CONTRACT.md 第 10–13 节）功能模块子命令 + 本地运维命令（init/serve/backup/restore）
    from . import cli_assets, cli_chat, cli_ops, cli_playground, cli_repos, cli_team, cli_viz

    cli_ops.register(subparsers)
    for module in (cli_team, cli_chat, cli_assets, cli_viz, cli_playground, cli_repos):
        module.register(subparsers)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "ops_func", None) is not None:
        try:
            return int(args.ops_func(args))
        except Exception as exc:  # noqa: BLE001
            print(f"错误: {exc}", file=sys.stderr)
            return 1
    try:
        client = HubClient(
            base_url=args.url,
            token=args.token,
            token_file=args.token_file,
        )
        return int(args.func(client, args))
    except HubAPIError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
