"""v0.6 群聊 / 私聊 / 长轮询（CONTRACT.md 10.2 与 10.1.3 发送者防冒充）。"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from research_hub import cli, cli_chat
from research_hub.app import create_app
from research_hub.db import HubDB
from research_hub.db_chat import extract_mentions

TOKEN = "rh-chat-test-token"
ROOT = {"Authorization": f"Bearer {TOKEN}"}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _add_agent(db: HubDB, project_id: int, handle: str, owner: str) -> None:
    """直接写 team_agents（不依赖 team 模块并行开发中的 create_agent）。"""
    now = "2026-01-01T00:00:00.000000Z"
    with db._connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO team_agents
                (project_id, owner_user_id, owner_username, handle, display_name, title,
                 role, status, model_hint, created_at, updated_at)
            VALUES (?, NULL, ?, ?, '', '', '', 'idle', '', ?, ?)
            """,
            (project_id, owner, handle, now, now),
        )


def _user_headers(db: HubDB, username: str, role: str = "member") -> dict[str, str]:
    user = db.create_user(username, role=role)
    token = db.issue_user_token(user["id"])["token"]
    return {"Authorization": f"Bearer {token}"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveServer:
    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _LiveServer:
        self.thread.start()
        deadline = time.monotonic() + 5
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.server.started
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _http(method: str, url: str, body: dict[str, Any] | None = None, timeout: float = 15) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(ROOT)
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


@pytest.fixture()
def hub(tmp_path: Path):
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TOKEN, static_dir=tmp_path)
    db: HubDB = app.state.get_db()
    project = db.create_project("p1", "Project One")
    return app, TestClient(app), db, project


def _general_id(client: TestClient) -> int:
    channels = client.get("/api/projects/p1/channels", headers=ROOT).json()
    return next(ch["id"] for ch in channels if ch["slug"] == "general")


def _mcp_call(client: TestClient, headers: dict[str, str], name: str, args: dict[str, Any]):
    res = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )
    assert res.status_code == 200, res.text
    result = res.json()["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


# ---------------------------------------------------------------------------
# 频道
# ---------------------------------------------------------------------------


def test_general_channel_created_with_project_and_on_first_list(hub) -> None:
    _, client, db, project = hub
    channels = db.list_channels(project["id"])
    assert [ch["slug"] for ch in channels] == ["general"]
    general = channels[0]
    assert general["name"] == "总群 · 团队协作" and general["kind"] == "group"
    assert general["member_handles"] == [] and general["message_count"] == 0
    assert general["last_message_at"] is None and general["last_message_preview"] == ""

    # 老库项目没有总群：首次列频道时自动补齐且幂等
    with db._connection(write=True) as conn:
        conn.execute("DELETE FROM chat_channels")
    res = client.get("/api/projects/p1/channels", headers=ROOT)
    assert res.status_code == 200
    assert [ch["slug"] for ch in res.json()] == ["general"]
    again = client.get("/api/projects/p1/channels", headers=ROOT).json()
    assert len(again) == 1
    assert db.ensure_general_channel(project["id"])["id"] == again[0]["id"]
    assert client.get("/api/projects/nope/channels", headers=ROOT).status_code == 404


def test_group_create_conflict_validation_and_patch(hub) -> None:
    _, client, _, _ = hub
    res = client.post(
        "/api/projects/p1/channels",
        headers=ROOT,
        json={"kind": "group", "name": "实验组", "slug": "exp", "topic": "跑实验"},
    )
    assert res.status_code == 201, res.text
    exp = res.json()
    assert exp["slug"] == "exp" and exp["created_by"] == "admin"
    assert exp["created_by_owner"] == "admin"

    dup = client.post(
        "/api/projects/p1/channels", headers=ROOT, json={"kind": "group", "name": "x", "slug": "exp"}
    )
    assert dup.status_code == 409
    bad_slug = client.post(
        "/api/projects/p1/channels", headers=ROOT, json={"name": "x", "slug": "Bad Slug"}
    )
    assert bad_slug.status_code == 400
    no_name = client.post("/api/projects/p1/channels", headers=ROOT, json={"kind": "group"})
    assert no_name.status_code == 400
    extra = client.post("/api/projects/p1/channels", headers=ROOT, json={"name": "x", "foo": 1})
    assert extra.status_code == 422

    auto = client.post("/api/projects/p1/channels", headers=ROOT, json={"name": "Lit Review"})
    assert auto.status_code == 201 and auto.json()["slug"].startswith("lit-review-")

    patched = client.patch(
        f"/api/channels/{exp['id']}",
        headers=ROOT,
        json={"name": "实验二组", "topic": "新主题", "member_handles": ["a", "b", "a"]},
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["name"] == "实验二组" and body["topic"] == "新主题"
    assert body["member_handles"] == ["a", "b"]
    assert client.patch("/api/channels/9999", headers=ROOT, json={"name": "x"}).status_code == 404
    assert client.get(f"/api/channels/{exp['id']}", headers=ROOT).json()["name"] == "实验二组"

    groups = client.get("/api/projects/p1/channels?kind=group", headers=ROOT).json()
    assert groups[0]["slug"] == "general"
    member_view = client.get("/api/projects/p1/channels?member_handle=zz", headers=ROOT).json()
    assert "exp" not in {ch["slug"] for ch in member_view}  # 定向群且 zz 非成员
    assert "general" in {ch["slug"] for ch in member_view}  # 公开群全员参与


def test_dm_idempotent_and_slug_format(hub) -> None:
    _, client, db, project = hub
    first = client.post(
        "/api/projects/p1/channels",
        headers=ROOT,
        json={"kind": "dm", "member_handles": ["zeta", "alpha"]},
    )
    assert first.status_code == 201, first.text
    dm = first.json()
    assert dm["slug"] == "dm:alpha:zeta" and dm["kind"] == "dm"
    assert dm["member_handles"] == ["alpha", "zeta"]
    second = client.post(
        "/api/projects/p1/channels",
        headers=ROOT,
        json={"kind": "dm", "member_handles": ["alpha", "zeta"]},
    ).json()
    assert second["id"] == dm["id"]
    assert db.open_dm(project["id"], "zeta", "alpha", created_by="x")["id"] == dm["id"]
    # 字典序（大写字母排在小写之前）
    assert db.open_dm(project["id"], "bob", "Bob", created_by="x")["slug"] == "dm:Bob:bob"

    for bad in (["alpha"], ["alpha", "alpha"], ["a", "b", "c"]):
        res = client.post(
            "/api/projects/p1/channels", headers=ROOT, json={"kind": "dm", "member_handles": bad}
        )
        assert res.status_code == 400, bad
    dms = client.get("/api/projects/p1/channels?kind=dm&member_handle=zeta", headers=ROOT).json()
    assert [ch["slug"] for ch in dms] == ["dm:alpha:zeta"]
    res = client.patch(f"/api/channels/{dm['id']}", headers=ROOT, json={"member_handles": ["x"]})
    assert res.status_code == 400


# ---------------------------------------------------------------------------
# 消息
# ---------------------------------------------------------------------------


def test_mentions_extraction() -> None:
    text = "hi @bob and @all, cc @bob. mail a@b.com @carol. @Dave_1-x ok"
    assert extract_mentions(text) == ["bob", "all", "carol", "Dave_1-x"]
    assert extract_mentions("no mentions") == []


def test_message_stats_mentions_filter_and_paging(hub) -> None:
    _, client, _, _ = hub
    gid = _general_id(client)
    for content in ("first", "hey @bob", "all hands @all", "x" * 300):
        res = client.post(f"/api/channels/{gid}/messages", headers=ROOT, json={"content_md": content})
        assert res.status_code == 201
    msgs = client.get(f"/api/channels/{gid}/messages", headers=ROOT).json()
    assert [m["content_md"][:5] for m in msgs] == ["first", "hey @", "all h", "xxxxx"]
    assert msgs[1]["mentions"] == ["bob"] and msgs[2]["mentions"] == ["all"]
    assert msgs[0]["metadata"] == {} and msgs[0]["project_id"] and msgs[0]["channel_id"] == gid

    general = next(
        ch for ch in client.get("/api/projects/p1/channels", headers=ROOT).json() if ch["id"] == gid
    )
    assert general["message_count"] == 4
    assert general["last_message_at"] == msgs[-1]["created_at"]
    assert general["last_message_preview"].startswith("xxx")
    assert len(general["last_message_preview"]) <= 120

    bob = client.get(f"/api/channels/{gid}/messages?mentions_handle=bob", headers=ROOT).json()
    assert [m["id"] for m in bob] == [msgs[1]["id"], msgs[2]["id"]]
    page = client.get(
        f"/api/channels/{gid}/messages?after_id={msgs[0]['id']}&limit=2", headers=ROOT
    ).json()
    assert [m["id"] for m in page] == [msgs[1]["id"], msgs[2]["id"]]
    latest = client.get(f"/api/channels/{gid}/messages?limit=2&latest=true", headers=ROOT).json()
    assert [m["id"] for m in latest] == [msgs[2]["id"], msgs[3]["id"]]
    assert client.get(f"/api/channels/{gid}/messages?limit=501", headers=ROOT).status_code == 422
    assert client.get(f"/api/channels/{gid}/messages?wait=31", headers=ROOT).status_code == 422
    assert client.get("/api/channels/9999/messages", headers=ROOT).status_code == 404


def test_content_validation_and_reply_to_same_channel(hub) -> None:
    _, client, _, _ = hub
    gid = _general_id(client)
    other = client.post("/api/projects/p1/channels", headers=ROOT, json={"name": "o", "slug": "o"})
    oid = other.json()["id"]
    assert client.post(f"/api/channels/{gid}/messages", headers=ROOT, json={"content_md": ""}).status_code == 422
    assert client.post(f"/api/channels/{gid}/messages", headers=ROOT, json={"content_md": "  \n"}).status_code == 400
    too_long = {"content_md": "x" * 20_001}
    assert client.post(f"/api/channels/{gid}/messages", headers=ROOT, json=too_long).status_code == 422

    parent = client.post(f"/api/channels/{gid}/messages", headers=ROOT, json={"content_md": "q"}).json()
    ok = client.post(
        f"/api/channels/{gid}/messages",
        headers=ROOT,
        json={"content_md": "a", "reply_to_id": parent["id"], "metadata": {"k": 1}},
    )
    assert ok.status_code == 201 and ok.json()["reply_to_id"] == parent["id"]
    assert ok.json()["metadata"] == {"k": 1}
    cross = client.post(
        f"/api/channels/{oid}/messages",
        headers=ROOT,
        json={"content_md": "a", "reply_to_id": parent["id"]},
    )
    assert cross.status_code == 400
    missing = client.post(
        f"/api/channels/{gid}/messages", headers=ROOT, json={"content_md": "a", "reply_to_id": 9999}
    )
    assert missing.status_code == 400
    assert client.post("/api/channels/9999/messages", headers=ROOT, json={"content_md": "a"}).status_code == 404


def test_sender_rules_human_agent_impersonation_admin_system(hub) -> None:
    _, client, db, project = hub
    alice = _user_headers(db, "alice")
    _user_headers(db, "bob")
    _add_agent(db, project["id"], "alice-bot", "alice")
    _add_agent(db, project["id"], "bob-bot", "bob")
    gid = _general_id(client)
    url = f"/api/channels/{gid}/messages"

    human = client.post(url, headers=alice, json={"content_md": "人类发言"}).json()
    assert (human["sender_kind"], human["sender_handle"], human["sender_owner"]) == (
        "human",
        "alice",
        "alice",
    )
    agent = client.post(url, headers=alice, json={"content_md": "hi", "sender_handle": "alice-bot"})
    assert agent.status_code == 201
    assert (agent.json()["sender_kind"], agent.json()["sender_owner"]) == ("agent", "alice")
    via_header = client.post(
        url, headers={**alice, "X-Agent-Handle": "alice-bot"}, json={"content_md": "hdr"}
    ).json()
    assert via_header["sender_handle"] == "alice-bot" and via_header["sender_kind"] == "agent"
    mismatch = client.post(
        url,
        headers={**alice, "X-Agent-Handle": "alice-bot"},
        json={"content_md": "x", "sender_handle": "bob-bot"},
    )
    assert mismatch.status_code == 400

    # 防冒充：他人名下 Agent -> 403；未知 Agent -> 404；人类冒充他人 -> 403
    impersonate = client.post(url, headers=alice, json={"content_md": "x", "sender_handle": "bob-bot"})
    assert impersonate.status_code == 403
    unknown = client.post(url, headers=alice, json={"content_md": "x", "sender_handle": "ghost"})
    assert unknown.status_code == 404
    as_bob = client.post(
        url, headers=alice, json={"content_md": "x", "sender_kind": "human", "sender_handle": "bob"}
    )
    assert as_bob.status_code == 403
    no_handle_agent = client.post(url, headers=alice, json={"content_md": "x", "sender_kind": "agent"})
    assert no_handle_agent.status_code == 400

    # admin 可代发任意 Agent，sender_owner 记录 admin 本人
    admin_proxy = client.post(url, headers=ROOT, json={"content_md": "x", "sender_handle": "bob-bot"})
    assert admin_proxy.status_code == 201
    assert (admin_proxy.json()["sender_handle"], admin_proxy.json()["sender_owner"]) == ("bob-bot", "admin")

    # system 仅 admin
    sys_member = client.post(url, headers=alice, json={"content_md": "x", "sender_kind": "system"})
    assert sys_member.status_code == 403
    sys_admin = client.post(url, headers=ROOT, json={"content_md": "公告", "sender_kind": "system"})
    assert sys_admin.status_code == 201
    assert (sys_admin.json()["sender_kind"], sys_admin.json()["sender_handle"]) == ("system", "system")

    # 本机免密（local-admin）同样可发言
    local = TestClient(client.app, base_url="http://127.0.0.1:8770", client=("127.0.0.1", 50000))
    loc = local.post(url, json={"content_md": "本机"}).json()
    assert loc["sender_handle"] == "local-admin" and loc["sender_kind"] == "human"

    # 建群时 X-Agent-Handle 同样校验归属
    res = client.post(
        "/api/projects/p1/channels",
        headers={**alice, "X-Agent-Handle": "bob-bot"},
        json={"name": "x", "slug": "x"},
    )
    assert res.status_code == 403
    ok = client.post(
        "/api/projects/p1/channels",
        headers={**alice, "X-Agent-Handle": "alice-bot"},
        json={"name": "x", "slug": "x"},
    ).json()
    assert (ok["created_by"], ok["created_by_owner"]) == ("alice-bot", "alice")


def test_change_event_scope_chat_message_entity_is_channel(hub) -> None:
    _, client, db, _ = hub
    events: list[tuple[str, dict[str, Any]]] = []
    db.add_change_listener(lambda scope, **kw: events.append((scope, kw)))
    gid = _general_id(client)
    client.post(f"/api/channels/{gid}/messages", headers=ROOT, json={"content_md": "hi"})
    client.post("/api/projects/p1/channels", headers=ROOT, json={"name": "g", "slug": "g"})
    msg_events = [kw for scope, kw in events if scope == "chat" and kw["action"] == "message"]
    assert msg_events == [
        {"project_slug": "p1", "entity_id": gid, "action": "message"}
    ]
    assert any(
        scope == "chat" and kw["action"] == "channel_created" for scope, kw in events
    )


# ---------------------------------------------------------------------------
# 长轮询
# ---------------------------------------------------------------------------


def test_long_poll_wakes_within_a_second_and_times_out_empty(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TOKEN, static_dir=tmp_path)
    db: HubDB = app.state.get_db()
    db.create_project("p1", "P")
    gid = db.list_channels(1)[0]["id"]
    entered = threading.Event()
    original = db.add_async_chat_waiter

    def spy(*args: Any, **kwargs: Any) -> Any:
        # REST 长轮询为 async：登记异步等待者即表示已进入等待
        original(*args, **kwargs)
        entered.set()

    db.add_async_chat_waiter = spy  # type: ignore[method-assign]
    with _LiveServer(app) as srv:
        out: dict[str, Any] = {}

        def poll() -> None:
            out["msgs"] = _http("GET", f"{srv.url}/api/channels/{gid}/messages?wait=5")
            out["done"] = time.monotonic()

        thread = threading.Thread(target=poll)
        thread.start()
        assert entered.wait(5)
        posted_at = time.monotonic()
        _http("POST", f"{srv.url}/api/channels/{gid}/messages", {"content_md": "wake @all"})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert [m["content_md"] for m in out["msgs"]] == ["wake @all"]
        assert out["done"] - posted_at < 1.0

        last_id = out["msgs"][0]["id"]
        start = time.monotonic()
        empty = _http("GET", f"{srv.url}/api/channels/{gid}/messages?wait=1&after_id={last_id}")
        elapsed = time.monotonic() - start
        assert empty == [] and 0.9 <= elapsed < 3.0


def test_db_waiter_woken_by_post_and_by_shutdown(tmp_path: Path) -> None:
    db = HubDB(tmp_path / "w.sqlite3")
    project = db.create_project("p1", "P")
    gid = db.list_channels(project["id"])[0]["id"]

    def blocked_waiters() -> int:
        return len(db._chat_cond._waiters)  # type: ignore[attr-defined]

    def run_waiter(out: dict[str, Any], after_id: int = 0) -> threading.Thread:
        def target() -> None:
            out["msgs"] = db.wait_for_messages(gid, after_id=after_id, wait_sec=30)
            out["done"] = time.monotonic()

        thread = threading.Thread(target=target)
        thread.start()
        deadline = time.monotonic() + 5
        while blocked_waiters() == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert blocked_waiters() == 1
        return thread

    out: dict[str, Any] = {}
    thread = run_waiter(out)
    t0 = time.monotonic()
    msg = db.post_message(gid, content_md="hi", sender_kind="human", sender_handle="u")
    thread.join(timeout=2)
    assert not thread.is_alive() and out["msgs"][0]["id"] == msg["id"]
    assert out["done"] - t0 < 0.5

    out2: dict[str, Any] = {}
    thread = run_waiter(out2, after_id=msg["id"])
    t0 = time.monotonic()
    db.shutdown_waiters()
    thread.join(timeout=2)
    assert not thread.is_alive() and out2["msgs"] == []
    assert out2["done"] - t0 < 0.5
    # 停机状态下新的等待立即返回；恢复后可正常等待
    t0 = time.monotonic()
    assert db.wait_for_messages(gid, after_id=msg["id"], wait_sec=30) == []
    assert time.monotonic() - t0 < 0.5
    db.resume_waiters()
    with pytest.raises(ValueError):
        db.wait_for_messages(gid, wait_sec=float("nan"))


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


def test_mcp_chat_tools(hub) -> None:
    _, client, db, project = hub
    alice = _user_headers(db, "alice")
    _add_agent(db, project["id"], "alice-bot", "alice")
    _add_agent(db, project["id"], "bob-bot", "bob")

    names = {
        t["name"]
        for t in client.post(
            "/mcp", headers=ROOT, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        ).json()["result"]["tools"]
    }
    assert {"chat_list_channels", "chat_create_channel", "chat_dm", "chat_send", "chat_read"} <= names

    err, channels = _mcp_call(client, alice, "chat_list_channels", {"project_slug": "p1"})
    assert not err and channels[0]["slug"] == "general"
    gid = channels[0]["id"]

    err, dm = _mcp_call(
        client, alice, "chat_dm", {"peer_handle": "bob-bot", "sender_handle": "alice-bot", "project_slug": "p1"}
    )
    assert not err and dm["slug"] == "dm:alice-bot:bob-bot"
    err, dm2 = _mcp_call(client, alice, "chat_dm", {"peer_handle": "alice-bot", "sender_handle": "bob-bot"})
    assert err and dm2["error"] == "forbidden"
    err, dm3 = _mcp_call(client, alice, "chat_dm", {"peer_handle": "carol", "project_slug": "p1"})
    assert not err and dm3["slug"] == "dm:alice:carol"

    err, grp = _mcp_call(
        client, alice, "chat_create_channel", {"project_slug": "p1", "name": "调研", "slug": "lit"}
    )
    assert not err and grp["created_by"] == "alice"

    err, sent = _mcp_call(
        client, alice, "chat_send", {"channel_id": gid, "content_md": "ping @bob-bot", "sender_handle": "alice-bot"}
    )
    assert not err and sent["sender_kind"] == "agent" and sent["mentions"] == ["bob-bot"]
    err, forb = _mcp_call(
        client, alice, "chat_send", {"channel_id": gid, "content_md": "x", "sender_handle": "bob-bot"}
    )
    assert err and forb["error"] == "forbidden"
    err, sysmsg = _mcp_call(client, alice, "chat_send", {"channel_id": gid, "content_md": "x", "sender_kind": "system"})
    assert err and sysmsg["error"] == "forbidden"
    err, _ = _mcp_call(client, ROOT, "chat_send", {"channel_id": gid, "content_md": "x", "sender_kind": "system"})
    assert not err
    err, missing = _mcp_call(client, alice, "chat_send", {"channel_id": 9999, "content_md": "x"})
    assert err

    err, read = _mcp_call(client, alice, "chat_read", {"channel_id": gid, "mentions_only_handle": "bob-bot"})
    assert not err and [m["id"] for m in read["messages"]] == [sent["id"]]
    assert read["last_id"] == sent["id"]
    # 在事件循环线程中分发时 wait_sec 兜底为立即返回（不卡死服务）；放入线程池后则真实等待 ≤1s
    t0 = time.monotonic()
    err, empty = _mcp_call(client, alice, "chat_read", {"channel_id": gid, "after_id": 10_000, "wait_sec": 1})
    assert not err and empty["messages"] == [] and empty["last_id"] == 10_000
    assert time.monotonic() - t0 < 3.0
    err, bad = _mcp_call(client, alice, "chat_read", {"channel_id": gid, "limit": 0})
    assert err and bad["error"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_channels_say_chat_and_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TOKEN, static_dir=tmp_path)
    db: HubDB = app.state.get_db()
    project = db.create_project("p1", "P")
    _add_agent(db, project["id"], "bot", "admin")
    with _LiveServer(app) as srv:
        base = ["--url", srv.url, "--token", TOKEN]
        assert cli.main([*base, "channels"]) == 0
        assert "general" in capsys.readouterr().out

        assert cli.main([*base, "say", "general", "hello @bot", "--project", "p1"]) == 0
        assert "hello @bot" in capsys.readouterr().out
        assert cli.main([*base, "say", "#general", "from bot", "--as", "bot", "--json"]) == 0
        sent = json.loads(capsys.readouterr().out)
        assert sent["sender_kind"] == "agent" and sent["sender_handle"] == "bot"
        assert cli.main([*base, "say", "general", "x", "--as", "ghost"]) == 1
        assert "404" in capsys.readouterr().err
        assert cli.main([*base, "say", "nope", "x"]) == 1
        assert "没有频道" in capsys.readouterr().err

        gid = sent["channel_id"]
        assert cli.main([*base, "chat", str(gid), "--limit", "1"]) == 0
        out = capsys.readouterr().out
        assert "from bot" in out and "hello @bot" not in out
        assert cli.main([*base, "chat", "general", "--json"]) == 0
        assert len(json.loads(capsys.readouterr().out)) == 2

        # --follow：第一次长轮询前由“别人”发一条消息，第二次长轮询时模拟 Ctrl-C
        monkeypatch.setattr(cli_chat, "FOLLOW_WAIT_SEC", 2.0)
        original = cli.HubClient.request
        follow_calls = {"n": 0}

        def fake_request(self: Any, method: str, path: str, **kwargs: Any) -> Any:
            params = kwargs.get("params") or {}
            if method == "GET" and "wait" in params:
                follow_calls["n"] += 1
                if follow_calls["n"] == 1:
                    db.post_message(gid, content_md="late news", sender_kind="human", sender_handle="u")
                else:
                    raise KeyboardInterrupt
            return original(self, method, path, **kwargs)

        monkeypatch.setattr(cli.HubClient, "request", fake_request)
        assert cli.main([*base, "chat", "general", "--follow"]) == 130
        out = capsys.readouterr().out
        assert "from bot" in out and "late news" in out
        assert follow_calls["n"] == 2


def test_before_id_pages_older_messages(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TOKEN, static_dir=tmp_path)
    db: HubDB = app.state.get_db()
    db.create_project("p1", "P")
    gid = db.list_channels(1)[0]["id"]
    ids = [db.post_message(gid, content_md=f"m{i}", sender_kind="system", sender_handle="system")["id"] for i in range(12)]
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    page = client.get(f"/api/channels/{gid}/messages", params={"before_id": ids[8], "latest": "true", "limit": 3}, headers=auth).json()
    assert [m["id"] for m in page] == ids[5:8]
    # 翻旧页时即使带 wait 也不阻塞
    t0 = time.monotonic()
    first = client.get(f"/api/channels/{gid}/messages", params={"before_id": ids[0], "wait": 5}, headers=auth).json()
    assert first == [] and time.monotonic() - t0 < 1.0
    assert client.get(f"/api/channels/{gid}/messages", params={"before_id": 0}, headers=auth).status_code == 422
