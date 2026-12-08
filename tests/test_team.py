"""v0.6 team + onboarding 模块测试（CONTRACT.md 10.1 / 10.5）：Agent Team、凭证轮换、引导提示词、邀请地址、MCP 与 CLI。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_hub import api_team, cli
from research_hub.app import create_app
from research_hub.db import ConflictError, ForbiddenError, NotFoundError

ROOT_TOKEN = "rh-team-root-token-0123456789"
LOCAL_KW: dict[str, Any] = {"base_url": "http://127.0.0.1:8770", "client": ("127.0.0.1", 50000)}


@pytest.fixture()
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.delenv(api_team.ENV_PUBLIC_URL, raising=False)
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>RH</html>", encoding="utf-8")
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=ROOT_TOKEN, static_dir=static_dir)
    db = app.state.get_db()
    project = db.create_project("demo", "演示项目")
    db.create_checkpoint(project["id"], "CP-1", "基线复现", status="active")
    db.create_checkpoint(project["id"], "CP-2", "消融实验", status="upcoming")

    tokens: dict[str, str] = {}
    users: dict[str, dict[str, Any]] = {}
    for username, display, role in (
        ("alice", "爱丽丝", "member"),
        ("bob", "鲍勃", "member"),
        ("carol", "卡罗尔", "admin"),
    ):
        user = db.create_user(username, display_name=display, role=role)
        users[username] = user
        tokens[username] = db.issue_user_token(user["id"])["token"]

    events: list[tuple[str, str, Any, str]] = []

    def listener(scope: str, *, project_slug: str, entity_id: Any, action: str) -> None:
        events.append((scope, project_slug, entity_id, action))

    db.add_change_listener(listener)
    return {
        "app": app,
        "db": db,
        "client": TestClient(app),
        "project": project,
        "tokens": tokens,
        "users": users,
        "events": events,
    }


def _auth(hub: dict[str, Any], who: str) -> dict[str, str]:
    token = ROOT_TOKEN if who == "root" else hub["tokens"][who]
    return {"Authorization": f"Bearer {token}"}


def _create(hub: dict[str, Any], who: str, handle: str, **extra: Any) -> Any:
    return hub["client"].post(
        "/api/projects/demo/agents", headers=_auth(hub, who), json={"handle": handle, **extra}
    )


# ---------- 10.1.3 Agent Team REST ----------


def test_agents_crud_filters_and_conflict(hub: dict[str, Any]) -> None:
    client = hub["client"]
    res = _create(hub, "alice", "alice-lead", title="总管", role="统筹", status="online")
    assert res.status_code == 201, res.text
    lead = res.json()
    assert lead["owner_username"] == "alice"
    assert lead["owner_user_id"] == hub["users"]["alice"]["id"]
    assert lead["project_id"] == hub["project"]["id"]
    assert lead["status"] == "online" and lead["title"] == "总管"

    assert _create(hub, "alice", "alice.exp_1").status_code == 201
    assert _create(hub, "bob", "bob-lead").status_code == 201
    # 根 Token 创建：owner_user_id 为空，归属 admin
    root_agent = _create(hub, "root", "root-bot").json()
    assert root_agent["owner_user_id"] is None and root_agent["owner_username"] == "admin"

    dup = _create(hub, "bob", "alice-lead")
    assert dup.status_code == 409
    assert "alice-lead" in dup.json()["detail"]

    assert _create(hub, "alice", "-bad").status_code == 422
    assert _create(hub, "alice", "x" * 33).status_code == 422
    assert _create(hub, "alice", "ok", status="sleeping").status_code == 422
    assert _create(hub, "alice", "ok2", owner_username="bob").status_code == 422
    assert (
        client.post("/api/projects/nope/agents", headers=_auth(hub, "alice"), json={"handle": "x"}).status_code
        == 404
    )

    all_agents = client.get("/api/projects/demo/agents", headers=_auth(hub, "bob")).json()
    assert {a["handle"] for a in all_agents} == {"alice-lead", "alice.exp_1", "bob-lead", "root-bot"}
    mine = client.get(
        "/api/projects/demo/agents", params={"owner_username": "alice"}, headers=_auth(hub, "bob")
    ).json()
    assert {a["handle"] for a in mine} == {"alice-lead", "alice.exp_1"}
    online = client.get(
        "/api/projects/demo/agents", params={"status": "online"}, headers=_auth(hub, "bob")
    ).json()
    assert [a["handle"] for a in online] == ["alice-lead"]
    bad = client.get("/api/projects/demo/agents", params={"status": "zzz"}, headers=_auth(hub, "bob"))
    assert bad.status_code == 400


def test_agents_owner_permissions_and_admin_override(hub: dict[str, Any]) -> None:
    client = hub["client"]
    agent_id = _create(hub, "alice", "alice-lead").json()["id"]

    patched = client.patch(
        f"/api/agents/{agent_id}", headers=_auth(hub, "alice"), json={"status": "working", "title": "主管"}
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["status"] == "working" and body["title"] == "主管"
    assert body["last_seen_at"] is not None

    forbidden = client.patch(f"/api/agents/{agent_id}", headers=_auth(hub, "bob"), json={"title": "x"})
    assert forbidden.status_code == 403
    assert client.delete(f"/api/agents/{agent_id}", headers=_auth(hub, "bob")).status_code == 403
    assert (
        client.patch(f"/api/agents/{agent_id}", headers=_auth(hub, "alice"), json={"handle": "z"}).status_code
        == 422
    )
    assert (
        client.patch(f"/api/agents/{agent_id}", headers=_auth(hub, "alice"), json={"status": "nap"}).status_code
        == 422
    )

    # 个人 Token 的 admin 与 Root Token 均可管理他人 Agent
    by_admin = client.patch(f"/api/agents/{agent_id}", headers=_auth(hub, "carol"), json={"role": "复核"})
    assert by_admin.status_code == 200 and by_admin.json()["role"] == "复核"
    deleted = client.delete(f"/api/agents/{agent_id}", headers=_auth(hub, "root"))
    assert deleted.status_code == 200 and deleted.json()["handle"] == "alice-lead"
    assert client.delete(f"/api/agents/{agent_id}", headers=_auth(hub, "root")).status_code == 404
    assert client.patch("/api/agents/9999", headers=_auth(hub, "alice"), json={}).status_code == 404


def test_agent_changes_publish_agents_events(hub: dict[str, Any]) -> None:
    client = hub["client"]
    events = hub["events"]
    agent_id = _create(hub, "alice", "alice-lead").json()["id"]
    client.patch(f"/api/agents/{agent_id}", headers=_auth(hub, "alice"), json={"status": "idle"})
    client.delete(f"/api/agents/{agent_id}", headers=_auth(hub, "alice"))
    _create(hub, "bob", "alice-lead")  # 删除后可重新使用同名 handle
    agent_events = [e for e in events if e[0] == "agents"]
    assert agent_events[:3] == [
        ("agents", "demo", agent_id, "created"),
        ("agents", "demo", agent_id, "updated"),
        ("agents", "demo", agent_id, "deleted"),
    ]
    assert agent_events[3][3] == "created"
    # 失败的写入不广播
    before = len(events)
    assert _create(hub, "bob", "alice-lead").status_code == 409
    assert len(events) == before


def test_agent_events_reach_event_bus(hub: dict[str, Any]) -> None:
    bus = hub["app"].state.event_bus
    published: list[tuple[Any, ...]] = []
    original = bus.publish

    def spy(*args: Any, **kwargs: Any) -> Any:
        published.append((args, kwargs))
        return original(*args, **kwargs)

    bus.publish = spy  # type: ignore[method-assign]
    try:
        assert _create(hub, "alice", "spy-agent").status_code == 201
    finally:
        bus.publish = original  # type: ignore[method-assign]
    assert any("agents" in (list(a) + list(k.values())) for a, k in published)


def test_db_team_validation_errors(hub: dict[str, Any]) -> None:
    db = hub["db"]
    pid = hub["project"]["id"]
    with pytest.raises(ValueError):
        db.create_agent(pid, owner_user_id=None, owner_username="alice", handle="bad handle")
    with pytest.raises(ValueError):
        db.create_agent(pid, owner_user_id=None, owner_username="alice", handle="ok", status="x")
    agent = db.create_agent(pid, owner_user_id=None, owner_username="alice", handle="ok")
    with pytest.raises(ConflictError):
        db.create_agent(pid, owner_user_id=None, owner_username="bob", handle="ok")
    with pytest.raises(NotFoundError):
        db.create_agent(9999, owner_user_id=None, owner_username="alice", handle="ok")
    with pytest.raises(ValueError):
        db.update_agent(agent["id"], actor_username="alice", actor_is_admin=False, handle="x")
    with pytest.raises(ForbiddenError):
        db.delete_agent(agent["id"], actor_username="bob", actor_is_admin=False)
    assert db.get_agent(agent["id"])["handle"] == "ok"
    assert db.get_agent(9999) is None


# ---------- 10.1.2 个人凭证轮换 ----------


def test_token_rotate_revokes_old_token(hub: dict[str, Any]) -> None:
    client = hub["client"]
    old = hub["tokens"]["alice"]
    res = client.post("/api/me/token/rotate", headers=_auth(hub, "alice"))
    assert res.status_code == 200, res.text
    body = res.json()
    new = body["token"]
    assert new != old and new.startswith("rh_") and body["token_prefix"] == new[:12]
    assert body["label"] == "default" and body["revoked_at"] is None
    assert "token_hash" not in body

    assert client.get("/api/me", headers={"Authorization": f"Bearer {old}"}).status_code == 401
    me = client.get("/api/me", headers={"Authorization": f"Bearer {new}"})
    assert me.status_code == 200 and me.json()["username"] == "alice"
    assert any(e[0] == "tokens" and e[3] == "rotated" for e in hub["events"])

    # 再次轮换：仅新 Token 有效
    again = client.post("/api/me/token/rotate", headers={"Authorization": f"Bearer {new}"})
    assert again.status_code == 200
    assert client.get("/api/me", headers={"Authorization": f"Bearer {new}"}).status_code == 401


def test_token_rotate_rejects_root_and_localhost(hub: dict[str, Any]) -> None:
    root = hub["client"].post("/api/me/token/rotate", headers=_auth(hub, "root"))
    assert root.status_code == 400 and "个人 Token" in root.json()["detail"]
    local = TestClient(hub["app"], **LOCAL_KW).post("/api/me/token/rotate")
    assert local.status_code == 400 and "本机" in local.json()["detail"]
    assert hub["client"].post("/api/me/token/rotate").status_code == 401


def test_db_rotate_user_token_guards(hub: dict[str, Any]) -> None:
    db = hub["db"]
    alice, bob = hub["users"]["alice"], hub["users"]["bob"]
    bob_token_id = db.get_user(bob["id"])["tokens"][0]["id"]
    with pytest.raises(NotFoundError):
        db.rotate_user_token(alice["id"], bob_token_id)
    db.revoke_user_token(bob_token_id)
    with pytest.raises(ValueError):
        db.rotate_user_token(bob["id"], bob_token_id)
    assert len(db.get_user(bob["id"])["tokens"]) == 1  # 失败时不签发新 Token


# ---------- 10.5.1 管理 Agent 引导提示词 ----------


def _assert_prompt_points(prompt: str) -> None:
    for needle in (
        "whoami()",
        "lab_brief(",
        "chat_list_channels(",
        "asset_list(",
        "team_register_agent",
        "chat_create_channel",
        "chat_dm",
        "chat_send",
        "chat_read",
        "task_",
        "exp_",
        "asset_register",
        "checkpoint_",
        "tool_feedback(title=",
        "CP-1",
    ):
        assert needle in prompt, needle
    assert "CP-2" not in prompt  # 只列活跃 Checkpoint


def test_agent_prompt_localhost_mode(hub: dict[str, Any]) -> None:
    local = TestClient(hub["app"], **LOCAL_KW)
    res = local.get("/api/projects/demo/agent-prompt")
    assert res.status_code == 200
    body = res.json()
    assert body["project_slug"] == "demo"
    assert body["owner_username"] == "local-admin"
    assert body["auth_mode"] == "localhost_no_auth"
    assert body["api_base_url"] == "http://127.0.0.1:8770"
    assert body["mcp_url"] == "http://127.0.0.1:8770/mcp"
    prompt = body["prompt_md"]
    _assert_prompt_points(prompt)
    assert "本机管理员 (@local-admin)" in prompt
    assert "http://127.0.0.1:8770/mcp" in prompt
    assert "无需任何 Token" in prompt
    assert "Bearer" not in prompt


def test_agent_prompt_bearer_mode_never_leaks_token(hub: dict[str, Any]) -> None:
    alice_token = hub["tokens"]["alice"]
    res = hub["client"].get(
        "/api/projects/demo/agent-prompt",
        params={"origin": "https://hub.example.com:8443/"},
        headers=_auth(hub, "alice"),
    )
    assert res.status_code == 200
    body = res.json()
    assert alice_token not in res.text
    assert alice_token[:12] not in res.text
    assert body["auth_mode"] == "bearer_token"
    assert body["owner_username"] == "alice"
    assert body["api_base_url"] == "https://hub.example.com:8443"
    assert body["mcp_url"] == "https://hub.example.com:8443/mcp"
    prompt = body["prompt_md"]
    _assert_prompt_points(prompt)
    assert "爱丽丝 (@alice)" in prompt
    assert f"Authorization: Bearer {api_team.TOKEN_PLACEHOLDER}" in prompt
    assert body["token_placeholder"] == api_team.TOKEN_PLACEHOLDER

    # Root Token 同样不泄露，且缺省使用请求地址
    root = hub["client"].get("/api/projects/demo/agent-prompt", headers=_auth(hub, "root"))
    assert root.status_code == 200 and ROOT_TOKEN not in root.text
    assert root.json()["api_base_url"] == "http://testserver"
    assert hub["client"].get("/api/projects/nope/agent-prompt", headers=_auth(hub, "alice")).status_code == 404


@pytest.mark.parametrize(
    "origin",
    [
        "ftp://hub.example.com",
        "javascript:alert(1)",
        "http://hub.example.com/path",
        "http://user:pw@hub.example.com",
        "http://hub.example.com?x=1",
        "http://hub.example.com#frag",
        "http://hub.example.com:99999",
        "hub.example.com",
        "http://",
    ],
)
def test_agent_prompt_rejects_bad_origin(hub: dict[str, Any], origin: str) -> None:
    res = hub["client"].get(
        "/api/projects/demo/agent-prompt", params={"origin": origin}, headers=_auth(hub, "alice")
    )
    assert res.status_code == 400, origin
    assert "origin" in res.json()["detail"]


def test_normalize_origin_variants() -> None:
    assert api_team.normalize_origin("HTTP://Example.COM") == "http://example.com"
    assert api_team.normalize_origin("http://[::1]:8770/") == "http://[::1]:8770"
    assert api_team.normalize_origin(" http://10.0.0.5:8770 ") == "http://10.0.0.5:8770"


# ---------- 10.5.4 邀请地址 ----------


def test_invite_origins_admin_only_with_env_and_injected_interfaces(
    hub: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        api_team,
        "list_local_ipv4",
        lambda: [
            ("lo", "127.0.0.1"),
            ("tailscale0", "100.88.1.2"),
            ("eth0", "192.168.1.20"),
            ("docker0", "172.17.0.1"),
            ("Meta", "198.18.0.1"),
            ("eth1", "169.254.3.4"),
            ("wlan0", "10.0.0.7"),
            ("eth0", "192.168.1.20"),
        ],
    )
    monkeypatch.setenv(api_team.ENV_PUBLIC_URL, "https://hub.example.com/")
    client = TestClient(hub["app"], base_url="http://hub.local:8770")
    assert client.get("/api/admin/invite-origins", headers=_auth(hub, "alice")).status_code == 403

    res = client.get("/api/admin/invite-origins", headers=_auth(hub, "carol"))
    assert res.status_code == 200
    assert res.json() == [
        {"kind": "public", "url": "https://hub.example.com"},
        {"kind": "lan", "url": "http://192.168.1.20:8770"},
        {"kind": "lan", "url": "http://10.0.0.7:8770"},
        {"kind": "tailscale", "url": "http://100.88.1.2:8770"},
    ]

    monkeypatch.delenv(api_team.ENV_PUBLIC_URL)
    local = TestClient(hub["app"], **LOCAL_KW).get("/api/admin/invite-origins")
    assert local.status_code == 200
    assert [o["kind"] for o in local.json()] == ["lan", "lan", "tailscale"]


def test_list_local_ipv4_real_interfaces_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    addrs = api_team.list_local_ipv4()
    assert isinstance(addrs, list)
    for iface, ip in addrs:
        assert isinstance(iface, str) and ip.count(".") == 3

    def boom() -> list[tuple[str, str]]:
        raise OSError("no ioctl")

    monkeypatch.setattr(api_team, "_ioctl_ipv4_addresses", boom)
    fallback = api_team.list_local_ipv4()
    assert all(iface == "" for iface, _ in fallback)


# ---------- MCP 工具 ----------


def _mcp(hub: dict[str, Any], who: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    res = hub["client"].post(
        "/mcp",
        headers=_auth(hub, who),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    )
    assert res.status_code == 200, res.text
    result = res.json()["result"]
    return {"is_error": bool(result.get("isError")), "data": json.loads(result["content"][0]["text"])}


def test_mcp_team_tools(hub: dict[str, Any]) -> None:
    listed = hub["client"].post(
        "/mcp", headers=_auth(hub, "alice"), json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    ).json()["result"]["tools"]
    names = {t["name"] for t in listed}
    assert {"team_register_agent", "team_list_agents", "team_update_agent"} <= names

    reg = _mcp(hub, "alice", "team_register_agent", {"handle": "alice-lead", "title": "总管", "status": "online"})
    assert not reg["is_error"], reg
    assert reg["data"]["owner_username"] == "alice" and reg["data"]["status"] == "online"
    # project_slug 显式传入同样可用
    sub = _mcp(hub, "alice", "team_register_agent", {"handle": "alice-exp", "project_slug": "demo"})
    assert not sub["is_error"]
    assert _mcp(hub, "bob", "team_register_agent", {"handle": "bob-lead"})["data"]["owner_username"] == "bob"

    dup = _mcp(hub, "bob", "team_register_agent", {"handle": "alice-lead"})
    assert dup["is_error"]
    bad = _mcp(hub, "alice", "team_register_agent", {"handle": "bad handle"})
    assert bad["is_error"]
    missing = _mcp(hub, "alice", "team_register_agent", {})
    assert missing["is_error"] and missing["data"]["error"] == "invalid_arguments"

    listed_agents = _mcp(hub, "bob", "team_list_agents", {"owner_username": "alice"})
    assert {a["handle"] for a in listed_agents["data"]} == {"alice-lead", "alice-exp"}
    assert len(_mcp(hub, "bob", "team_list_agents", {})["data"]) == 3

    upd = _mcp(hub, "alice", "team_update_agent", {"handle": "alice-exp", "status": "working"})
    assert not upd["is_error"] and upd["data"]["status"] == "working"
    by_id = _mcp(hub, "alice", "team_update_agent", {"agent_id": reg["data"]["id"], "title": "主管"})
    assert by_id["data"]["title"] == "主管"

    denied = _mcp(hub, "bob", "team_update_agent", {"handle": "alice-lead", "status": "offline"})
    assert denied["is_error"] and denied["data"]["error"] == "forbidden"
    admin = _mcp(hub, "carol", "team_update_agent", {"handle": "alice-lead", "status": "offline"})
    assert not admin["is_error"] and admin["data"]["status"] == "offline"

    assert _mcp(hub, "alice", "team_update_agent", {"status": "idle"})["data"]["error"] == "invalid_arguments"
    assert _mcp(hub, "alice", "team_update_agent", {"handle": "ghost"})["is_error"]
    assert any(e[0] == "agents" and e[3] == "updated" for e in hub["events"])


# ---------- CLI ----------


def _route_cli(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    """把 HubClient.request 路由到进程内 TestClient（无需真实端口）。"""

    def fake_request(
        self: cli.HubClient,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        query = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        res = client.request(method, path, params=query, json=body, headers=headers)
        if res.status_code >= 400:
            raise cli.HubAPIError(f"HTTP {res.status_code}: {res.text}", status_code=res.status_code)
        return res.json()

    monkeypatch.setattr(cli.HubClient, "request", fake_request)


def test_cli_agents_and_prompt(
    hub: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = "http://hub.local:8770"
    _route_cli(monkeypatch, TestClient(hub["app"], base_url=base))
    alice = ["--url", base, "--token", hub["tokens"]["alice"]]
    _create(hub, "alice", "alice-lead", display_name="主管 Agent", status="working")

    assert cli.main([*alice, "agents"]) == 0  # 单项目自动推断 slug
    out = capsys.readouterr().out
    assert "@alice-lead" in out and "working" in out and "归属: alice" in out

    assert cli.main([*alice, "agents", "demo", "--owner", "bob", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    assert cli.main([*alice, "prompt", "demo"]) == 0
    out = capsys.readouterr().out
    assert "爱丽丝 (@alice)" in out and f"{base}/mcp" in out
    assert hub["tokens"]["alice"] not in out

    assert cli.main([*alice, "prompt", "--origin", "http://10.0.0.5:8770", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["mcp_url"] == "http://10.0.0.5:8770/mcp"

    assert cli.main([*alice, "prompt", "--origin", "ftp://x"]) == 1
    assert "origin" in capsys.readouterr().err


def test_cli_token_issue_prints_invite_sentence(
    hub: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = "http://127.0.0.1:8770"
    _route_cli(monkeypatch, TestClient(hub["app"], base_url=base))
    root = ["--url", base, "--token", ROOT_TOKEN]
    monkeypatch.setattr(
        api_team, "list_local_ipv4", lambda: [("eth0", "192.168.1.20"), ("tailscale0", "100.88.1.2")]
    )

    # 默认：取 invite-origins 首项（局域网地址，端口取自请求）
    assert cli.main([*root, "token", "issue", "dave", "--name", "戴夫", "--json"]) == 0
    issued = json.loads(capsys.readouterr().out)
    token = issued["token"]["token"]
    assert issued["invite_origin"] == "http://192.168.1.20:8770"
    assert issued["login_url"] == f"http://192.168.1.20:8770/?token={token}"
    assert issued["invite_text"] == (
        f"点开链接直接进入我们的 Research Hub 看板（自动登录你的账号）：http://192.168.1.20:8770/?token={token} ，"
        "进页面点左下角「一键复制管理 Agent 提示词」粘给你的 AI Agent 就能直接接入团队协作。"
    )
    assert issued["mcp_config"]["mcpServers"]["research-hub"]["url"] == "http://192.168.1.20:8770/mcp"

    # 显式 --origin（文本输出包含整句邀请）
    assert cli.main([*root, "token", "issue", "dave", "--origin", "https://hub.example.com/"]) == 0
    out = capsys.readouterr().out
    assert "一句话发给朋友" in out
    assert "（自动登录你的账号）：https://hub.example.com/?token=rh_" in out
    assert "一键复制管理 Agent 提示词" in out

    # 无可用外部地址时回退 CLI 连接地址
    monkeypatch.setattr(api_team, "list_local_ipv4", lambda: [])
    assert cli.main([*root, "token", "issue", "erin", "--json"]) == 0
    issued = json.loads(capsys.readouterr().out)
    assert issued["login_url"].startswith(f"{base}/?token=rh_")

    # 签发后的个人 Token 立即可用
    assert hub["client"].get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()["username"] == "dave"
