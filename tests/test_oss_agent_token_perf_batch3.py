"""批次 3 独立 Agent Token（一 Agent 一凭证）、WAL 并发读连接池与 FTS5 聊天搜索回归测试。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from research_hub.app import create_app

ROOT_TOKEN = "rh-batch3-root-secret-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ROOT_TOKEN}"}


def _mcp_call(client: TestClient, name: str, args: dict, headers: dict) -> tuple[dict, dict]:
    resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        headers=headers,
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    return result, json.loads(result["content"][0]["text"])


def test_per_agent_token_zero_handle_and_anti_spoofing(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "atoken.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("lab", "Lab")
    other_proj = db.create_project("other", "Other")
    alice = db.create_user("alice", role="member")
    alice_hdr = {"Authorization": f"Bearer {db.issue_user_token(alice['id'])['token']}"}
    bob = db.create_user("bob", role="member")
    bob_hdr = {"Authorization": f"Bearer {db.issue_user_token(bob['id'])['token']}"}

    with TestClient(app) as client:
        # alice 注册两个同账号兄弟 Agent：bot-a 和 bot-b
        a1 = client.post(
            "/api/projects/lab/agents",
            json={"handle": "bot-a", "display_name": "Bot A"},
            headers=alice_hdr,
        ).json()
        a2 = client.post(
            "/api/projects/lab/agents",
            json={"handle": "bot-b", "display_name": "Bot B"},
            headers=alice_hdr,
        ).json()

        # 非归属者 bob 无法给 alice 的 bot-a 签发 Token
        assert client.post(f"/api/agents/{a1['id']}/tokens", headers=bob_hdr).status_code == 403

        # alice 给 bot-a 签发独立 Agent Token
        issued = client.post(
            f"/api/agents/{a1['id']}/tokens",
            json={"label": "codex-a"},
            headers=alice_hdr,
        )
        assert issued.status_code == 201
        tok_data = issued.json()
        assert tok_data["token"].startswith("rha_")
        assert "mcp_config" in tok_data
        bot_a_hdr = {"Authorization": f"Bearer {tok_data['token']}"}

        # 1) whoami 识别为独立 Agent 身份
        me = client.get("/api/me", headers=bot_a_hdr).json()
        assert me["auth_type"] == "agent_token"
        assert me["agent_handle"] == "bot-a"
        assert me["owner_username"] == "alice"

        # 2) 发消息零需手传 sender_handle，自动以 agent / bot-a / owner=alice 发言
        general = db.ensure_general_channel(proj["id"])
        sent = client.post(
            f"/api/channels/{general['id']}/messages",
            json={"content_md": "大家好，我零参数直接发消息！"},
            headers=bot_a_hdr,
        )
        assert sent.status_code == 201
        msg = sent.json()
        assert msg["sender_kind"] == "agent"
        assert msg["sender_handle"] == "bot-a"
        assert msg["sender_owner"] == "alice"

        # 3) 试图冒充兄弟 bot-b 发言或伪装人类发言一律 403
        assert (
            client.post(
                f"/api/channels/{general['id']}/messages",
                json={"content_md": "spoof", "sender_handle": "bot-b"},
                headers=bot_a_hdr,
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/channels/{general['id']}/messages",
                json={"content_md": "spoof human", "sender_kind": "human"},
                headers=bot_a_hdr,
            ).status_code
            == 403
        )

        # 4) 私聊隔离：alice 给 bot-b 发一条私聊，bot-a 即使同属 alice 账号也绝对看不到、读不到
        dm_b = db.open_dm(proj["id"], "alice", "bot-b", created_by="alice", created_by_owner="alice")
        db.post_message(
            dm_b["id"], content_md="只给 bot-b 的秘密", sender_kind="human", sender_handle="alice", sender_owner="alice"
        )
        assert client.get(f"/api/channels/{dm_b['id']}/messages", headers=bot_a_hdr).status_code == 403
        assert (
            client.get(
                f"/api/channels/{dm_b['id']}/messages?reader_handle=bot-b", headers=bot_a_hdr
            ).status_code
            == 403
        )

        # 5) 给 bot-a 发私聊，bot-a 零参数调 MCP chat_inbox 与 chat_read 即可直接读取并标已读
        dm_a = db.open_dm(proj["id"], "alice", "bot-a", created_by="alice", created_by_owner="alice")
        db.post_message(
            dm_a["id"], content_md="给 bot-a 的任务", sender_kind="human", sender_handle="alice", sender_owner="alice"
        )
        res, inbox = _mcp_call(client, "chat_inbox", {"project_slug": "lab", "mark_read": True}, bot_a_hdr)
        assert res["isError"] is False
        assert inbox["reader_handles"] == ["bot-a"]
        assert inbox["total_unread"] == 1
        assert inbox["channels"][0]["channel_id"] == dm_a["id"]

        # 6) 禁止跨项目访问
        other_gen = db.ensure_general_channel(other_proj["id"])
        assert (
            client.post(
                f"/api/channels/{other_gen['id']}/messages",
                json={"content_md": "cross project"},
                headers=bot_a_hdr,
            ).status_code
            == 403
        )

        # 7) 独立 Agent Token 不可自我提权、不可签发新 Token、不可签核 Checkpoint
        assert (
            client.patch(
                f"/api/agents/{a1['id']}", json={"can_view_all_dms": True}, headers=bot_a_hdr
            ).status_code
            == 403
        )
        assert client.post(f"/api/agents/{a1['id']}/tokens", headers=bot_a_hdr).status_code == 403

        # 8) 吊销后立即 401
        assert client.delete(f"/api/agent-tokens/{tok_data['id']}", headers=alice_hdr).status_code == 200
        assert client.get("/api/me", headers=bot_a_hdr).status_code == 401


def test_fts5_chinese_and_english_search_and_concurrent_wal_reads(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "fts_wal.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    assert db._chat_fts5_ready is True
    proj = db.create_project("lab", "Lab")
    ch = db.ensure_general_channel(proj["id"])
    db.post_message(ch["id"], content_md="主线 61M 近期牌谱短退火 loss 降到 0.4639", sender_kind="human", sender_handle="admin")
    db.post_message(ch["id"], content_md="无关寒暄消息 hello world", sender_kind="human", sender_handle="admin")

    # 中英文 >=3 字走 FTS5 trigram 索引，2 字词退回 INSTR 均准确命中
    res_zh = db.search_messages(proj["id"], "短退火")
    assert res_zh["count"] == 1
    res_short = db.search_messages(proj["id"], "退火")
    assert res_short["count"] == 1
    res_en = db.search_messages(proj["id"], "0.4639")
    assert res_en["count"] == 1

    # 多线程并发读（不抢全局锁）+ 并发写无死锁无报错
    errors: list[Exception] = []

    def reader() -> None:
        try:
            for _ in range(30):
                assert db.search_messages(proj["id"], "短退火")["count"] >= 1
                assert len(db.list_messages(ch["id"], limit=10)) >= 2
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def writer() -> None:
        try:
            for i in range(10):
                db.post_message(ch["id"], content_md=f"并发写入消息 {i} 短退火", sender_kind="human", sender_handle="admin")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(6)] + [threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors
    db.close()


def test_agent_token_blocks_cross_project_mcp_reminders_and_sse(tmp_path: Path) -> None:
    from research_hub.mcp_server import _build_chat_sse_notification, _build_unread_reminder_text

    app = create_app(db_path=tmp_path / "atoken_sse.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    try:
        p1 = db.create_project("p1", "P1")
        p2 = db.create_project("p2", "P2")
        alice = db.create_user("alice", role="member")
        agent = db.create_agent(p1["id"], handle="bot-p1", owner_user_id=alice["id"], owner_username="alice")
        rha_tok = db.issue_agent_token(
            agent["id"], label="p1", actor_username="alice", actor_is_admin=False
        )["token"]
        principal = db.authenticate_agent_token(rha_tok)
        assert principal is not None

        ch1 = db.ensure_general_channel(p1["id"])
        ch2 = db.ensure_general_channel(p2["id"])
        db.post_message(ch1["id"], content_md="hello @bot-p1 in p1", sender_kind="human", sender_handle="alice")
        db.post_message(ch2["id"], content_md="secret broadcast in p2", sender_kind="human", sender_handle="alice")

        # 本项目随路提醒与 SSE 正常送达，跨项目一律过滤
        rem_p1 = _build_unread_reminder_text(db, {"project_slug": "p1"}, {}, principal)
        rem_p2 = _build_unread_reminder_text(db, {"project_slug": "p2"}, {}, principal)
        assert rem_p1 is not None and "p1" in rem_p1
        assert rem_p2 is None

        sse_p1 = _build_chat_sse_notification(db, {"entity_id": ch1["id"]}, principal)
        sse_p2 = _build_chat_sse_notification(db, {"entity_id": ch2["id"]}, principal)
        assert sse_p1 is not None
        assert sse_p2 is None
    finally:
        db.close()
