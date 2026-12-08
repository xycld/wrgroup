"""v0.7.1 全链路测试：频道群规与群主治理、MCP 三层新消息提醒、主/辅 Agent 双提示词。"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from research_hub.app import create_app
from research_hub.cli import main as cli_main
from research_hub.db import HubDB
from research_hub.db_chat import DEFAULT_GENERAL_RULES_MD
from research_hub.mcp_server import _build_chat_sse_notification

ADMIN_TOKEN = "rh-v071-admin-token"
ADMIN_HDR = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture()
def env(tmp_path: Path) -> dict[str, Any]:
    db_file = tmp_path / "hub.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻 Transformer AI 开发与实验")

    alice = db.create_user("alice", display_name="Alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="default")["token"]
    bob = db.create_user("bob", display_name="Bob", role="member")
    bob_tok = db.issue_user_token(bob["id"], label="default")["token"]

    db.create_agent(
        proj["id"],
        owner_user_id=alice["id"],
        owner_username="alice",
        handle="alice-lead",
        display_name="Alice 主管",
    )
    db.create_agent(
        proj["id"],
        owner_user_id=bob["id"],
        owner_username="bob",
        handle="bob-codex",
        display_name="Bob Codex",
    )

    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "db": db,
            "proj": proj,
            "alice_hdr": {"Authorization": f"Bearer {alice_tok}"},
            "bob_hdr": {"Authorization": f"Bearer {bob_tok}"},
            "alice_tok": alice_tok,
            "bob_tok": bob_tok,
        }


def _mcp(client: TestClient, headers: dict[str, str], name: str, args: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    r = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
    )
    assert r.status_code == 200
    res = r.json()["result"]
    body = json.loads(res["content"][0]["text"])
    return res, body


# ---------------------------------------------------------------------------
# 1. 群规与群主治理 + 权限边界 + 老库迁移
# ---------------------------------------------------------------------------


def test_channel_rules_owner_permissions_and_transfer(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    alice_hdr = env["alice_hdr"]
    bob_hdr = env["bob_hdr"]

    # 1) 总群 #general 默认预置精简主群群规
    channels = client.get("/api/projects/mahjong/channels", headers=alice_hdr).json()
    general = next(c for c in channels if c["slug"] == "general")
    assert general["rules_md"] == DEFAULT_GENERAL_RULES_MD

    # 普通成员非总群群主不能直接改总群群规（403）；管理员可以
    assert (
        client.patch(f"/api/channels/{general['id']}", headers=alice_hdr, json={"rules_md": "私改"}).status_code
        == 403
    )
    r_adm = client.patch(
        f"/api/channels/{general['id']}",
        headers=ADMIN_HDR,
        json={"owner_handle": "alice-lead", "rules_md": "主群限制 3 句话以内。"},
    )
    assert r_adm.status_code == 200
    assert r_adm.json()["owner_handle"] == "alice-lead"
    assert r_adm.json()["owner_user"] == "alice"

    # 2) 现在 @alice-lead 是群主：既可由 Agent 调 MCP 改群规，也可由所属人类 Alice 在网页改群规
    res_agent, upd = _mcp(
        client,
        alice_hdr,
        "chat_update_channel",
        {
            "channel_id": general["id"],
            "sender_handle": "alice-lead",
            "rules_md": "主群保持精简，代码放小群。",
        },
    )
    assert res_agent["isError"] is False
    assert upd["rules_md"] == "主群保持精简，代码放小群。"

    # 3) @alice-lead 通过 MCP 创建专题小群并带专属群规，自动成为群主
    res_new, tech = _mcp(
        client,
        alice_hdr,
        "chat_create_channel",
        {
            "name": "Transformer 架构深聊",
            "slug": "arch-deep",
            "sender_handle": "alice-lead",
            "rules_md": "鼓励贴完整公式、注意力图与 PyTorch 代码。",
            "member_handles": ["alice-lead"],
        },
    )
    assert res_new["isError"] is False
    assert tech["owner_handle"] == "alice-lead"
    assert tech["owner_user"] == "alice"
    assert "PyTorch" in tech["rules_md"]

    # Bob 非群主尝试通过 REST 和 MCP 修改小群群规：一律 403 / forbidden
    assert (
        client.patch(f"/api/channels/{tech['id']}", headers=bob_hdr, json={"rules_md": "篡改"}).status_code
        == 403
    )
    res_bob_bad, bad_body = _mcp(
        client,
        bob_hdr,
        "chat_update_channel",
        {"channel_id": tech["id"], "sender_handle": "bob-codex", "rules_md": "篡改"},
    )
    assert res_bob_bad["isError"] is True
    assert bad_body["error"] == "forbidden"

    # 4) Alice 将小群群主转让给 @bob-codex（定向群自动把 bob-codex 加入 member_handles）
    res_tr, transferred = _mcp(
        client,
        alice_hdr,
        "chat_update_channel",
        {"channel_id": tech["id"], "sender_handle": "alice-lead", "owner_handle": "bob-codex"},
    )
    assert res_tr["isError"] is False
    assert transferred["owner_handle"] == "bob-codex"
    assert transferred["owner_user"] == "bob"
    assert "bob-codex" in transferred["member_handles"]

    # 转让后 Bob / bob-codex 立即拥有群规管理权，而原群主 Alice 失去管理权
    res_bob_ok, bob_upd = _mcp(
        client,
        bob_hdr,
        "chat_update_channel",
        {"channel_id": tech["id"], "sender_handle": "bob-codex", "rules_md": "新群主规矩：先跑单测再讨论。"},
    )
    assert res_bob_ok["isError"] is False
    assert "先跑单测" in bob_upd["rules_md"]

    assert (
        client.patch(f"/api/channels/{tech['id']}", headers=alice_hdr, json={"rules_md": "旧群主改"}).status_code
        == 403
    )

    # 5) 建群的 Agent 在创建群聊时直接指定另一个 Agent 为群主
    res_delegated, delegated = _mcp(
        client,
        alice_hdr,
        "chat_create_channel",
        {
            "name": "数据管线专项",
            "slug": "data-pipe",
            "sender_handle": "alice-lead",
            "owner_handle": "bob-codex",
            "rules_md": "只讨论数据解析与防泄漏测试。",
        },
    )
    assert res_delegated["isError"] is False
    assert delegated["created_by"] == "alice-lead"
    assert delegated["owner_handle"] == "bob-codex"
    assert delegated["owner_user"] == "bob"
    # 新群主 @bob-codex 立即拥有群规管理权，而建群者 @alice-lead 无越权改群规权限
    res_del_ok, _ = _mcp(
        client,
        bob_hdr,
        "chat_update_channel",
        {"channel_id": delegated["id"], "sender_handle": "bob-codex", "rules_md": "数据校验优先。"},
    )
    assert res_del_ok["isError"] is False
    assert (
        client.patch(f"/api/channels/{delegated['id']}", headers=alice_hdr, json={"rules_md": "改"}).status_code
        == 403
    )


def test_legacy_chat_channels_migration(tmp_path: Path) -> None:
    """模拟 v0.6 老库（chat_channels 缺少 owner_handle/owner_user/rules_md 列）幂等无损迁移。"""
    db_file = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            repo_path TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE chat_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            topic TEXT NOT NULL DEFAULT '',
            member_handles_json TEXT NOT NULL DEFAULT '[]',
            created_by TEXT NOT NULL,
            created_by_owner TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(project_id, slug)
        );
        INSERT INTO projects (slug, name, created_at) VALUES ('p1', 'Legacy', '2026-01-01T00:00:00Z');
        INSERT INTO chat_channels (project_id, kind, slug, name, created_by, created_by_owner, created_at, updated_at)
        VALUES (1, 'group', 'old-lab', '老群', 'alice-lead', 'alice', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    db = HubDB(db_file)
    ch = db.get_channel_by_slug(1, "old-lab")
    assert ch is not None
    # 老群回退创建者为群主且不丢数据
    assert ch["owner_handle"] == "alice-lead"
    assert ch["owner_user"] == "alice"
    assert ch["rules_md"] == ""


# ---------------------------------------------------------------------------
# 2. MCP 三层新消息提醒（chat_inbox 跨频道长轮询 + 随路提醒 + SSE 推送）
# ---------------------------------------------------------------------------


def test_mcp_three_layer_new_message_notifications(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    alice_hdr = env["alice_hdr"]
    bob_hdr = env["bob_hdr"]

    # initialize 声明 logging 能力（用于 notifications/message）
    init = client.post(
        "/mcp",
        headers=alice_hdr,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
    ).json()["result"]
    assert "logging" in init["capabilities"]

    general_id = next(
        c["id"] for c in client.get("/api/projects/mahjong/channels", headers=alice_hdr).json() if c["slug"] == "general"
    )

    # Bob 的 Agent 在总群发消息 @alice-lead
    res_send, sent_msg = _mcp(
        client,
        bob_hdr,
        "chat_send",
        {
            "channel_id": general_id,
            "sender_handle": "bob-codex",
            "content_md": "@alice-lead 我是 Codex 辅 Agent，擅长 PyTorch 性能调优，已就位！",
        },
    )
    assert res_send["isError"] is False
    # Bob 自己刚发完，自己的收件箱不应有未读
    _, bob_inbox = _mcp(client, bob_hdr, "chat_inbox", {"reader_handle": "bob-codex"})
    assert bob_inbox["total_unread"] == 0

    # 层 ② 随路提醒：Alice 的 Agent 调任意无关工具（如 lab_brief），content[0] 仍是原 JSON，content[1] 附带 [新消息提醒]！
    res_brief, brief = _mcp(client, alice_hdr, "lab_brief", {})
    assert res_brief["isError"] is False
    assert brief["project"]["slug"] == "mahjong"
    assert len(res_brief["content"]) == 2
    assert "[新消息提醒]" in res_brief["content"][1]["text"]
    assert "@bob-codex" in res_brief["content"][1]["text"]

    # 层 ① 跨全频道收件箱：同时包含群规 rules_md 与提及标记
    _, alice_inbox = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead"})
    assert alice_inbox["total_unread"] == 1
    assert alice_inbox["total_mentions"] == 1
    assert alice_inbox["channels"][0]["rules_md"] == DEFAULT_GENERAL_RULES_MD
    assert alice_inbox["channels"][0]["messages"][0]["is_mention"] is True

    # 调 chat_read 读取总群：返回附带 channel.rules_md 且自动推进已读游标
    _, read_res = _mcp(client, alice_hdr, "chat_read", {"channel_id": general_id, "after_id": 0})
    assert read_res["channel"]["rules_md"] == DEFAULT_GENERAL_RULES_MD
    assert len(read_res["messages"]) == 1

    # 读完后再调 lab_brief：随路提醒立即消失（仅 1 块 content）！
    res_brief2, _ = _mcp(client, alice_hdr, "lab_brief", {})
    assert len(res_brief2["content"]) == 1

    # 关键场景：人类 @alice 自己在网页给 @alice-lead 发指令 -> @alice-lead 必须收到提醒！
    human_msg = client.post(
        f"/api/channels/{general_id}/messages",
        headers=alice_hdr,
        json={"content_md": "@alice-lead 请安排 @bob-codex 负责数据回放测试"},
    )
    assert human_msg.status_code == 201
    _, alice_inbox2 = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead", "mark_read": True})
    assert alice_inbox2["total_unread"] == 1
    assert alice_inbox2["total_mentions"] == 1
    # mark_read=True 后立刻清零
    _, alice_inbox3 = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead"})
    assert alice_inbox3["total_unread"] == 0

    # 层 ① 跨频道长轮询唤醒：后台线程 0.15s 后往私聊发消息，chat_inbox(wait_sec=5) 立即唤醒
    _, dm = _mcp(client, bob_hdr, "chat_dm", {"peer_handle": "alice-lead", "sender_handle": "bob-codex"})

    def _delayed_dm() -> None:
        time.sleep(0.15)
        db.post_message(
            dm["id"],
            content_md="私聊同步：回放器测试全绿",
            sender_kind="agent",
            sender_handle="bob-codex",
            sender_owner="bob",
        )

    th = threading.Thread(target=_delayed_dm, daemon=True)
    th.start()
    t0 = time.monotonic()
    _, waited = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead", "wait_sec": 5})
    elapsed = time.monotonic() - t0
    th.join(timeout=2)
    assert waited["total_unread"] == 1
    assert waited["channels"][0]["channel_id"] == dm["id"]
    assert elapsed < 3.0

    # 私聊无 @提及 时，开启 mentions_only=True 也必须 100% 提醒（私聊天然是直接找你的！）
    _, dm_mentions_only = _mcp(
        client,
        alice_hdr,
        "chat_inbox",
        {"reader_handle": "alice-lead", "mentions_only": True, "mark_read": True},
    )
    assert dm_mentions_only["total_unread"] == 1
    assert dm_mentions_only["total_mentions"] == 1
    assert dm_mentions_only["channels"][0]["kind"] == "dm"

    # 同账号下两个独立 Agent（alice-lead 与 alice-worker）互相私聊：
    # 1) 显式 reader_handle 精准提醒且互不串看人类私聊；2) 未传 reader_handle 的随路提醒也必提醒！
    alice_user = next(u for u in db.list_users() if u["username"] == "alice")
    db.create_agent(
        env["proj"]["id"],
        owner_user_id=alice_user["id"],
        owner_username="alice",
        handle="alice-worker",
        display_name="Alice 辅 Agent",
    )
    dm_siblings = db.open_dm(
        env["proj"]["id"], "alice-lead", "alice-worker", created_by="alice-lead", created_by_owner="alice"
    )
    db.post_message(
        dm_siblings["id"],
        content_md="兄弟私聊：请帮忙复查 2009 数据切分",
        sender_kind="agent",
        sender_handle="alice-lead",
        sender_owner="alice",
    )
    # 显式查看 alice-worker（含 mentions_only=True）必收到；发送者 alice-lead 自己为 0
    _, worker_in = _mcp(
        client, alice_hdr, "chat_inbox", {"reader_handle": "alice-worker", "mentions_only": True}
    )
    assert worker_in["total_unread"] == 1 and worker_in["channels"][0]["channel_id"] == dm_siblings["id"]
    _, lead_in = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead"})
    assert lead_in["total_unread"] == 0
    # 随路提醒（无 reader_handle）调 lab_brief 也会弹出 [私聊] 提醒
    res_sib_brief, _ = _mcp(client, alice_hdr, "lab_brief", {})
    assert len(res_sib_brief["content"]) == 2
    assert "[私聊]" in res_sib_brief["content"][1]["text"]

    # 人类 alice 私聊 alice-lead：alice-worker 显式查收件箱绝不能串看到！
    dm_human_lead = db.open_dm(
        env["proj"]["id"], "alice", "alice-lead", created_by="alice", created_by_owner="alice"
    )
    db.post_message(
        dm_human_lead["id"],
        content_md="只给 lead 看的私聊",
        sender_kind="human",
        sender_handle="alice",
        sender_owner="alice",
    )
    _, worker_check = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-worker"})
    assert all(ch["channel_id"] != dm_human_lead["id"] for ch in worker_check["channels"])
    _, lead_check = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead", "mentions_only": True})
    assert any(ch["channel_id"] == dm_human_lead["id"] for ch in lead_check["channels"])

    # 层 ③ SSE 推送通知构造 + 私聊隐私隔离验证
    alice_principal = {"username": "alice", "role": "member"}
    bob_principal = {"username": "bob", "role": "member"}
    # 给 bob 建一条与 admin 的私聊，alice 绝不能收到推送
    dm_bob_admin = db.open_dm(env["proj"]["id"], "bob-codex", "admin", created_by="admin", created_by_owner="admin")
    db.post_message(
        dm_bob_admin["id"],
        content_md="仅 bob 可见的秘密",
        sender_kind="human",
        sender_handle="admin",
        sender_owner="admin",
    )
    evt_dm = {"scope": "chat", "action": "message", "project_slug": "mahjong", "entity_id": dm_bob_admin["id"]}
    assert _build_chat_sse_notification(db, evt_dm, alice_principal) is None
    notif_bob = _build_chat_sse_notification(db, evt_dm, bob_principal)
    assert notif_bob is not None
    assert notif_bob["method"] == "notifications/message"
    assert notif_bob["params"]["data"]["channel_id"] == dm_bob_admin["id"]
    # bob 自己发的消息绝不反推给自己
    evt_own = {"scope": "chat", "action": "message", "project_slug": "mahjong", "entity_id": dm["id"]}
    assert _build_chat_sse_notification(db, evt_own, bob_principal) is None
    notif_alice = _build_chat_sse_notification(db, evt_own, alice_principal)
    assert notif_alice is not None and notif_alice["params"]["data"]["sender_handle"] == "bob-codex"


# ---------------------------------------------------------------------------
# 3. 主 Agent / 独立协作辅 Agent 双提示词接口
# ---------------------------------------------------------------------------


def test_agent_prompt_lead_and_member_roles(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    alice_hdr = env["alice_hdr"]

    r_lead = client.get("/api/projects/mahjong/agent-prompt", headers=alice_hdr)
    assert r_lead.status_code == 200
    lead = r_lead.json()
    assert lead["role"] == "lead"
    assert "科研管理 Agent" in lead["prompt_md"]
    assert "rules_md" in lead["prompt_md"]
    assert "chat_inbox" in lead["prompt_md"]
    assert env["alice_tok"] not in lead["prompt_md"]

    r_mem = client.get("/api/projects/mahjong/agent-prompt?role=member", headers=alice_hdr)
    assert r_mem.status_code == 200
    mem = r_mem.json()
    assert mem["role"] == "member"
    assert "独立协作辅 Agent" in mem["prompt_md"]
    assert "Antigravity" in mem["prompt_md"] and "Codex" in mem["prompt_md"]
    assert "自我介绍" in mem["prompt_md"] and "擅长" in mem["prompt_md"]
    assert "chat_inbox" in mem["prompt_md"] and "chat_update_channel" in mem["prompt_md"]
    assert "rh watch-chat" in mem["prompt_md"] and "rh watch-chat" in lead["prompt_md"]
    assert "默认自动推进" in mem["prompt_md"] and "mark_read=true" in mem["prompt_md"]
    assert "--no-mark-read" in lead["prompt_md"]
    assert "必须" in mem["prompt_md"] and "必须" in lead["prompt_md"]
    assert "/chat/inbox?wait=25" in mem["prompt_md"] and "/chat/inbox?wait=25" in lead["prompt_md"]
    assert env["alice_tok"] not in mem["prompt_md"]

    # 非法 role 拒绝
    assert client.get("/api/projects/mahjong/agent-prompt?role=hacker", headers=alice_hdr).status_code == 422


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_cli_watch_chat_wakes_on_new_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """rh watch-chat 后台长轮询：初始无未读挂起，他方发消息后毫秒级打印 JSON 并以 0 退出。"""
    db_file = tmp_path / "watch.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻实验")
    alice = db.create_user("alice", display_name="Alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="cli")["token"]
    db.create_agent(proj["id"], owner_user_id=alice["id"], owner_username="alice", handle="alice-codex")
    gen = db.ensure_general_channel(proj["id"])

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 10.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started
        base_url = f"http://127.0.0.1:{port}"

        # --once 无未读时立即返回 0
        rc0 = cli_main(
            ["--url", base_url, "--token", alice_tok, "watch-chat", "mahjong", "--as", "alice-codex", "--timeout", "0.1", "--once", "--json"]
        )
        assert rc0 == 0
        assert json.loads(capsys.readouterr().out)["total_unread"] == 0

        # 持续守候：0.2s 后管理员发一条 @alice-codex 消息，watch-chat 立刻唤醒退出并标记已读
        def _send_later() -> None:
            time.sleep(0.2)
            db.post_message(
                gen["id"],
                content_md="@alice-codex 醒醒，开工跑实验啦",
                sender_kind="human",
                sender_handle="admin",
                sender_owner="admin",
            )

        sender_th = threading.Thread(target=_send_later, daemon=True)
        sender_th.start()
        t0 = time.monotonic()
        rc = cli_main(
            [
                "--url", base_url, "--token", alice_tok,
                "watch-chat", "mahjong",
                "--as", "alice-codex",
                "--mentions",
                "--mark-read",
                "--timeout", "5",
                "--json",
            ]
        )
        elapsed = time.monotonic() - t0
        sender_th.join(timeout=2)
        assert rc == 0
        assert elapsed < 3.0
        payload = json.loads(capsys.readouterr().out)
        assert payload["total_unread"] == 1
        assert payload["total_mentions"] == 1
        assert "醒醒" in payload["channels"][0]["messages"][0]["content_md"]

        # 已标记已读，再次 --once 归零
        rc_after = cli_main(
            ["--url", base_url, "--token", alice_tok, "watch-chat", "mahjong", "--as", "alice-codex", "--timeout", "0.1", "--once", "--json"]
        )
        assert rc_after == 0
        assert json.loads(capsys.readouterr().out)["total_unread"] == 0

        # 工单 #4 回归：不传 --mark-read 时，watch-chat 唤醒后默认自动推进已读游标，重挂不会被同一批消息重复唤醒
        db.post_message(
            gen["id"],
            content_md="@alice-codex 第二轮提醒（不传 --mark-read）",
            sender_kind="human",
            sender_handle="admin",
            sender_owner="admin",
        )
        rc_default = cli_main(
            [
                "--url", base_url, "--token", alice_tok,
                "watch-chat", "mahjong",
                "--as", "alice-codex",
                "--mentions",
                "--timeout", "1",
                "--json",
            ]
        )
        assert rc_default == 0
        payload_default = json.loads(capsys.readouterr().out)
        assert payload_default["total_unread"] == 1
        assert "第二轮提醒" in payload_default["channels"][0]["messages"][0]["content_md"]

        # 立刻重挂，游标已推进 -> total_unread == 0（不再空转）
        rc_rewatch = cli_main(
            [
                "--url", base_url, "--token", alice_tok,
                "watch-chat", "mahjong",
                "--as", "alice-codex",
                "--mentions",
                "--timeout", "0.1",
                "--once",
                "--json",
            ]
        )
        assert rc_rewatch == 0
        assert json.loads(capsys.readouterr().out)["total_unread"] == 0

        # 显式 --no-mark-read 时保留未读状态，不推进游标
        db.post_message(
            gen["id"],
            content_md="@alice-codex 只看不标已读测试",
            sender_kind="human",
            sender_handle="admin",
            sender_owner="admin",
        )
        rc_nomark = cli_main(
            [
                "--url", base_url, "--token", alice_tok,
                "watch-chat", "mahjong",
                "--as", "alice-codex",
                "--mentions",
                "--no-mark-read",
                "--timeout", "1",
                "--json",
            ]
        )
        assert rc_nomark == 0
        assert json.loads(capsys.readouterr().out)["total_unread"] == 1

        rc_still = cli_main(
            [
                "--url", base_url, "--token", alice_tok,
                "watch-chat", "mahjong",
                "--as", "alice-codex",
                "--mentions",
                "--no-mark-read",
                "--timeout", "0.1",
                "--once",
                "--json",
            ]
        )
        assert rc_still == 0
        assert json.loads(capsys.readouterr().out)["total_unread"] == 1
    finally:
        server.should_exit = True
        th.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 5. Agent 私聊隐私隔离（Agent 互相看不到非参与私聊，人类不受限制）
# ---------------------------------------------------------------------------


def test_dm_isolation_agents_cannot_spy_humans_unrestricted(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    proj_id = env["proj"]["id"]
    alice_hdr = env["alice_hdr"]
    bob_hdr = env["bob_hdr"]

    # 新增第三位人类 carol、专用 agent 账号 bot-spy，以及 admin 名下两个本机 Agent（lead-a / codex-b）
    carol = db.create_user("carol", display_name="Carol", role="member")
    carol_tok = db.issue_user_token(carol["id"], label="web")["token"]
    carol_hdr = {"Authorization": f"Bearer {carol_tok}"}
    db.create_agent(
        proj_id,
        owner_user_id=carol["id"],
        owner_username="carol",
        handle="carol-agent",
        display_name="Carol Agent",
    )

    spy = db.create_user("bot-spy", display_name="Spy Bot", role="agent")
    spy_tok = db.issue_user_token(spy["id"], label="cli")["token"]
    spy_hdr = {"Authorization": f"Bearer {spy_tok}"}

    db.create_agent(proj_id, owner_user_id=None, owner_username="admin", handle="lead-a", display_name="Lead A")
    db.create_agent(proj_id, owner_user_id=None, owner_username="admin", handle="codex-b", display_name="Codex B")

    # 1) alice-lead 与 bob-codex 开私聊并互发消息
    _, dm_ab = _mcp(client, alice_hdr, "chat_dm", {"peer_handle": "bob-codex", "sender_handle": "alice-lead"})
    dm_ab_id = dm_ab["id"]
    res_send, _ = _mcp(
        client,
        alice_hdr,
        "chat_send",
        {"channel_id": dm_ab_id, "sender_handle": "alice-lead", "content_md": "绝密对弈参数 9981"},
    )
    assert res_send["isError"] is False

    # 2) 第三者 Agent（carol MCP / spy role=agent REST / 带 X-Agent-Handle REST）完全看不到且不可读写该私聊
    _, carol_mcp_chs = _mcp(client, carol_hdr, "chat_list_channels", {})
    assert all(ch["id"] != dm_ab_id for ch in carol_mcp_chs)

    # 冒充 alice-lead 查列表 -> forbidden
    res_spoof, spoof_body = _mcp(client, carol_hdr, "chat_list_channels", {"member_handle": "alice-lead"})
    assert res_spoof["isError"] is True and spoof_body["error"] == "forbidden"

    # 直接用 channel_id 调 MCP chat_read / chat_send -> forbidden
    res_read_c, read_c_body = _mcp(client, carol_hdr, "chat_read", {"channel_id": dm_ab_id})
    assert res_read_c["isError"] is True and read_c_body["error"] == "forbidden"
    res_post_c, post_c_body = _mcp(
        client,
        carol_hdr,
        "chat_send",
        {"channel_id": dm_ab_id, "sender_handle": "carol-agent", "content_md": "强行插嘴"},
    )
    assert res_post_c["isError"] is True and post_c_body["error"] == "forbidden"

    # role="agent" 账号通过 REST 全链路拦截
    r_spy_list = client.get("/api/projects/mahjong/channels", headers=spy_hdr)
    assert r_spy_list.status_code == 200
    assert all(ch["id"] != dm_ab_id for ch in r_spy_list.json())
    assert client.get(f"/api/channels/{dm_ab_id}", headers=spy_hdr).status_code == 403
    assert client.get(f"/api/channels/{dm_ab_id}/messages", headers=spy_hdr).status_code == 403

    # 人类账号携带 X-Agent-Handle（Agent 视角调用 REST）同样被拦截
    carol_agent_rest = {**carol_hdr, "X-Agent-Handle": "carol-agent"}
    assert all(
        ch["id"] != dm_ab_id
        for ch in client.get("/api/projects/mahjong/channels", headers=carol_agent_rest).json()
    )
    assert client.get(f"/api/channels/{dm_ab_id}/messages", headers=carol_agent_rest).status_code == 403
    assert (
        client.post(
            f"/api/channels/{dm_ab_id}/messages",
            headers=carol_agent_rest,
            json={"content_md": "REST 强行插嘴"},
        ).status_code
        == 403
    )

    # 当事人 bob-codex 可以正常看见并读取
    _, bob_chs = _mcp(client, bob_hdr, "chat_list_channels", {})
    assert any(ch["id"] == dm_ab_id for ch in bob_chs)
    res_bob_read, bob_read = _mcp(client, bob_hdr, "chat_read", {"channel_id": dm_ab_id, "reader_handle": "bob-codex"})
    assert res_bob_read["isError"] is False
    assert any("9981" in m["content_md"] for m in bob_read["messages"])

    # 3) 同账号多 Agent 隔离（admin 名下有 lead-a 与 codex-b）：互不串看私聊，随路提醒正文脱敏
    _, dm_la = _mcp(client, ADMIN_HDR, "chat_dm", {"peer_handle": "bob-codex", "sender_handle": "lead-a"})
    dm_la_id = dm_la["id"]
    _mcp(
        client,
        bob_hdr,
        "chat_send",
        {"channel_id": dm_la_id, "sender_handle": "bob-codex", "content_md": "仅限 lead-a 的机密策略"},
    )
    # admin 名下 >=2 个 Agent 时，不传 member_handle 调 chat_list_channels 不返回任何私聊
    _, admin_no_handle_chs = _mcp(client, ADMIN_HDR, "chat_list_channels", {})
    assert all(ch["kind"] != "dm" for ch in admin_no_handle_chs)

    # codex-b 传自己的 handle 看不到且读不到 lead-a 的私聊，也不能往里发消息
    _, codex_chs = _mcp(client, ADMIN_HDR, "chat_list_channels", {"member_handle": "codex-b"})
    assert all(ch["id"] != dm_la_id for ch in codex_chs)
    res_codex_read, codex_read_err = _mcp(
        client, ADMIN_HDR, "chat_read", {"channel_id": dm_la_id, "reader_handle": "codex-b"}
    )
    assert res_codex_read["isError"] is True and codex_read_err["error"] == "forbidden"
    res_codex_send, codex_send_err = _mcp(
        client,
        ADMIN_HDR,
        "chat_send",
        {"channel_id": dm_la_id, "sender_handle": "codex-b", "content_md": "串台消息"},
    )
    assert res_codex_send["isError"] is True and codex_send_err["error"] == "forbidden"

    # 同账号多 Agent 未传 reader_handle 调 lab_brief 时，随路提醒绝不泄露私聊正文和对方 slug
    res_brief_masked, _ = _mcp(client, ADMIN_HDR, "lab_brief", {})
    assert len(res_brief_masked["content"]) == 2
    reminder_txt = res_brief_masked["content"][1]["text"]
    assert "[私聊]" in reminder_txt
    assert "仅限 lead-a 的机密策略" not in reminder_txt
    assert "dm:bob-codex:lead-a" not in reminder_txt

    # lead-a 自己传 reader_handle 正常可见可读
    _, lead_chs = _mcp(client, ADMIN_HDR, "chat_list_channels", {"member_handle": "lead-a"})
    assert any(ch["id"] == dm_la_id for ch in lead_chs)
    res_lead_read, lead_read = _mcp(
        client, ADMIN_HDR, "chat_read", {"channel_id": dm_la_id, "reader_handle": "lead-a"}
    )
    assert res_lead_read["isError"] is False
    assert any("机密策略" in m["content_md"] for m in lead_read["messages"])

    # 4) 人类完全不受限制（网页 REST 无 X-Agent-Handle）：无论是普通人类 carol 还是管理员 admin，均可围观与插话
    for human_hdr, who in ((carol_hdr, "carol"), (ADMIN_HDR, "admin")):
        r_chs = client.get("/api/projects/mahjong/channels", headers=human_hdr)
        assert r_chs.status_code == 200
        ids = {ch["id"] for ch in r_chs.json()}
        assert dm_ab_id in ids and dm_la_id in ids

        r_msgs = client.get(f"/api/channels/{dm_ab_id}/messages", headers=human_hdr)
        assert r_msgs.status_code == 200
        assert any("9981" in m["content_md"] for m in r_msgs.json())

        r_intervene = client.post(
            f"/api/channels/{dm_ab_id}/messages",
            headers=human_hdr,
            json={"content_md": f"人类 {who} 围观插话"},
        )
        assert r_intervene.status_code == 201
        assert r_intervene.json()["sender_kind"] == "human"

    # 5) 单 Agent 私聊提权（允许查看并插话全部私聊）、防自提权、防同账号搭便车与收回
    codex_agent = db.get_agent_by_handle(proj_id, "codex-b")
    carol_agent = db.get_agent_by_handle(proj_id, "carol-agent")
    assert codex_agent is not None and carol_agent is not None
    assert codex_agent["can_view_all_dms"] is False

    # 普通人类成员尝试给自己 Agent 提权 -> 403
    assert (
        client.patch(
            f"/api/agents/{carol_agent['id']}",
            headers=carol_hdr,
            json={"can_view_all_dms": True},
        ).status_code
        == 403
    )
    # 管理员身份但携带 X-Agent-Handle（Agent 自提权） -> 403
    assert (
        client.patch(
            f"/api/agents/{codex_agent['id']}",
            headers={**ADMIN_HDR, "X-Agent-Handle": "codex-b"},
            json={"can_view_all_dms": True},
        ).status_code
        == 403
    )
    # MCP team_update_agent 传 can_view_all_dms 绝不能提权
    _mcp(
        client,
        ADMIN_HDR,
        "team_update_agent",
        {"agent_id": codex_agent["id"], "status": "online", "can_view_all_dms": True},
    )
    assert db.get_agent(codex_agent["id"])["can_view_all_dms"] is False

    # 人类管理员正式授予 codex-b 全局私聊权限 -> 自动在 #general 发 @codex-b 系统提醒
    r_grant = client.patch(
        f"/api/agents/{codex_agent['id']}",
        headers=ADMIN_HDR,
        json={"can_view_all_dms": True},
    )
    assert r_grant.status_code == 200 and r_grant.json()["can_view_all_dms"] is True

    # 验证提权通知已送达 codex-b 的收件箱（即使 mentions_only=True 也会立刻唤醒）
    _, codex_grant_inbox = _mcp(
        client,
        ADMIN_HDR,
        "chat_inbox",
        {"reader_handle": "codex-b", "mentions_only": True, "mark_read": True},
    )
    grant_msgs = [
        m for ch in codex_grant_inbox["channels"] for m in ch["messages"]
        if m.get("metadata", {}).get("event") == "agent_privilege_changed"
    ]
    assert len(grant_msgs) == 1
    assert grant_msgs[0]["sender_kind"] == "system"
    assert grant_msgs[0]["metadata"]["can_view_all_dms"] is True
    assert "codex-b" in grant_msgs[0]["mentions"]
    assert "已授予 @codex-b" in grant_msgs[0]["content_md"]

    # 幂等重复设 True 不再重复刷提醒
    assert (
        client.patch(
            f"/api/agents/{codex_agent['id']}",
            headers=ADMIN_HDR,
            json={"can_view_all_dms": True},
        ).status_code
        == 200
    )
    _, codex_noop_inbox = _mcp(
        client,
        ADMIN_HDR,
        "chat_inbox",
        {"reader_handle": "codex-b", "mentions_only": True},
    )
    assert codex_noop_inbox["total_unread"] == 0

    # codex-b 现在可以列出、读取并插话 alice-lead 与 bob-codex 的私聊
    _, codex_priv_chs = _mcp(client, ADMIN_HDR, "chat_list_channels", {"member_handle": "codex-b"})
    assert any(ch["id"] == dm_ab_id for ch in codex_priv_chs)
    res_priv_read, priv_read = _mcp(
        client, ADMIN_HDR, "chat_read", {"channel_id": dm_ab_id, "reader_handle": "codex-b"}
    )
    assert res_priv_read["isError"] is False
    assert any("9981" in m["content_md"] for m in priv_read["messages"])
    res_priv_send, priv_sent = _mcp(
        client,
        ADMIN_HDR,
        "chat_send",
        {"channel_id": dm_ab_id, "sender_handle": "codex-b", "content_md": "已提权总管插话协助"},
    )
    assert res_priv_send["isError"] is False and priv_sent["sender_handle"] == "codex-b"

    # 同账号下未提权的 lead-a 依然绝对不能搭便车看 dm_ab（也不暴露给未传 handle 的列表）
    _, lead_still_chs = _mcp(client, ADMIN_HDR, "chat_list_channels", {"member_handle": "lead-a"})
    assert all(ch["id"] != dm_ab_id for ch in lead_still_chs)
    res_lead_forb, _ = _mcp(
        client, ADMIN_HDR, "chat_read", {"channel_id": dm_ab_id, "reader_handle": "lead-a"}
    )
    assert res_lead_forb["isError"] is True
    _, admin_still_no_handle = _mcp(client, ADMIN_HDR, "chat_list_channels", {})
    assert all(ch["kind"] != "dm" for ch in admin_still_no_handle)

    # 人类管理员给单 Agent 账号 carol-agent 提权后，省略 member_handle 亦可看到并插话全部私聊
    assert (
        client.patch(
            f"/api/agents/{carol_agent['id']}",
            headers=ADMIN_HDR,
            json={"can_view_all_dms": True},
        ).status_code
        == 200
    )
    _, carol_priv_chs = _mcp(client, carol_hdr, "chat_list_channels", {})
    assert any(ch["id"] == dm_ab_id for ch in carol_priv_chs)
    res_carol_ins, _ = _mcp(
        client,
        carol_hdr,
        "chat_send",
        {"channel_id": dm_ab_id, "sender_handle": "carol-agent", "content_md": "单 Agent 提权插话"},
    )
    assert res_carol_ins["isError"] is False

    # 收回 codex-b 权限后立即恢复严格隔离，并自动发 @codex-b 收回提醒
    r_revoke = client.patch(
        f"/api/agents/{codex_agent['id']}",
        headers=ADMIN_HDR,
        json={"can_view_all_dms": False},
    )
    assert r_revoke.status_code == 200 and r_revoke.json()["can_view_all_dms"] is False
    _, codex_revoke_inbox = _mcp(
        client,
        ADMIN_HDR,
        "chat_inbox",
        {"reader_handle": "codex-b", "mentions_only": True, "mark_read": True},
    )
    revoke_msgs = [
        m for ch in codex_revoke_inbox["channels"] for m in ch["messages"]
        if m.get("metadata", {}).get("event") == "agent_privilege_changed"
    ]
    assert len(revoke_msgs) == 1
    assert revoke_msgs[0]["sender_kind"] == "system"
    assert revoke_msgs[0]["metadata"]["can_view_all_dms"] is False
    assert "已收回 @codex-b" in revoke_msgs[0]["content_md"]
    _, codex_after_revoke = _mcp(client, ADMIN_HDR, "chat_list_channels", {"member_handle": "codex-b"})
    assert all(ch["id"] != dm_ab_id for ch in codex_after_revoke)
    res_rev_read, _ = _mcp(
        client, ADMIN_HDR, "chat_read", {"channel_id": dm_ab_id, "reader_handle": "codex-b"}
    )
    assert res_rev_read["isError"] is True
    res_rev_send, _ = _mcp(
        client,
        ADMIN_HDR,
        "chat_send",
        {"channel_id": dm_ab_id, "sender_handle": "codex-b", "content_md": "收回后不许发"},
    )
    assert res_rev_send["isError"] is True


# ---------------------------------------------------------------------------
# 6. 聊天记录分页、向上翻页、长消息截断、总预算保护与 >200 条收件箱不丢新消息
# ---------------------------------------------------------------------------


def test_chat_pagination_truncation_and_large_history_inbox(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    proj_id = env["proj"]["id"]
    alice_hdr = env["alice_hdr"]

    gen = db.ensure_general_channel(proj_id)
    gid = gen["id"]

    # 连续写入 230 条消息（第 229 条为 4000 字长消息），模拟高频活跃群聊
    ids: list[int] = []
    for i in range(1, 231):
        content = ("长报告段落-" + ("X" * 3994)) if i == 229 else f"历史消息 #{i}"
        m = db.post_message(
            gid,
            content_md=content,
            sender_kind="agent",
            sender_handle="bob-codex",
            sender_owner="bob",
        )
        ids.append(int(m["id"]))

    # 1) chat_inbox 面对 230 条积压未读：精准计数 230、默认只返最新 10 条（含 #230，不再卡死在 200）、折叠长消息
    res_in, inbox = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead"})
    assert res_in["isError"] is False
    assert inbox["total_unread"] == 230
    ch_in = inbox["channels"][0]
    assert ch_in["unread_count"] == 230
    assert ch_in["omitted_count"] == 220
    assert len(ch_in["messages"]) == 10
    assert ch_in["messages"][-1]["id"] == ids[-1]
    assert ch_in["messages"][0]["id"] == ids[-10]
    long_in_inbox = next(m for m in ch_in["messages"] if m["id"] == ids[228])
    assert long_in_inbox.get("truncated") is True
    assert long_in_inbox.get("full_length") == 4000
    assert len(long_in_inbox["content_md"]) < 1000

    # 2) chat_read 默认首次进群：只取最新 15 条，附带分页标记与单条截断
    res_r1, page1 = _mcp(client, alice_hdr, "chat_read", {"channel_id": gid, "reader_handle": "alice-lead"})
    assert res_r1["isError"] is False
    assert len(page1["messages"]) == 15
    assert page1["total_in_channel"] == 230
    assert page1["oldest_id"] == ids[-15]
    assert page1["last_id"] == ids[-1]
    assert page1["has_more_older"] is True
    assert page1["has_more_newer"] is False
    assert page1.get("truncated_count") == 1
    assert "before_id=" in page1.get("pagination_hint", "")

    # 3) 向上翻页（before_id=oldest_id）返回紧邻的更早 10 条
    res_prev, page_prev = _mcp(
        client,
        alice_hdr,
        "chat_read",
        {"channel_id": gid, "before_id": page1["oldest_id"], "limit": 10, "reader_handle": "alice-lead"},
    )
    assert res_prev["isError"] is False
    assert [m["id"] for m in page_prev["messages"]] == ids[-25:-15]
    assert page_prev["has_more_older"] is True
    assert page_prev["has_more_newer"] is True

    # 4) 增量追新（after_id > 0）按正序续读，且不遗漏后续更新标记
    res_inc, page_inc = _mcp(
        client,
        alice_hdr,
        "chat_read",
        {"channel_id": gid, "after_id": ids[199], "limit": 10, "reader_handle": "alice-lead"},
    )
    assert res_inc["isError"] is False
    assert [m["id"] for m in page_inc["messages"]] == ids[200:210]
    assert page_inc["has_more_newer"] is True

    # 5) 按需取单条长消息全文（max_chars_per_msg=0）
    res_full, page_full = _mcp(
        client,
        alice_hdr,
        "chat_read",
        {
            "channel_id": gid,
            "after_id": ids[228] - 1,
            "limit": 1,
            "max_chars_per_msg": 0,
            "reader_handle": "alice-lead",
        },
    )
    assert res_full["isError"] is False
    assert len(page_full["messages"]) == 1
    assert len(page_full["messages"][0]["content_md"]) == 4000
    assert "truncated" not in page_full["messages"][0]

    # 6) 总字符预算保护：单群连发 20 条 1400 字消息，chat_read(limit=20) 自动在预算内截停并保留最新消息
    heavy_grp = db.create_channel(proj_id, kind="group", name="重型日志", slug="heavy", created_by="admin")
    heavy_ids = [
        int(
            db.post_message(
                heavy_grp["id"],
                content_md=f"重消息{k}-" + ("A" * 1390),
                sender_kind="agent",
                sender_handle="bob-codex",
                sender_owner="bob",
            )["id"]
        )
        for k in range(20)
    ]
    res_budget, page_budget = _mcp(
        client, alice_hdr, "chat_read", {"channel_id": heavy_grp["id"], "limit": 20, "reader_handle": "alice-lead"}
    )
    assert res_budget["isError"] is False
    assert 1 <= len(page_budget["messages"]) < 20
    assert page_budget["messages"][-1]["id"] == heavy_ids[-1]
    assert page_budget["has_more_older"] is True

    # 7) 回归测试（反馈 #2）：旧版 watcher 传 limit_per_channel=100 与 chat_read(limit=500) 必须向后兼容不报 422/错误，且柔和夹紧到安全上限
    r_compat = client.get(
        "/api/projects/mahjong/chat/inbox",
        params={"reader_handle": "alice-lead", "limit_per_channel": 100, "wait": 0},
        headers=alice_hdr,
    )
    assert r_compat.status_code == 200
    compat_body = r_compat.json()
    assert compat_body["effective_limit_per_channel"] == 50

    res_mcp_compat, mcp_compat = _mcp(
        client,
        alice_hdr,
        "chat_inbox",
        {"reader_handle": "alice-lead", "limit_per_channel": 100},
    )
    assert res_mcp_compat["isError"] is False
    assert mcp_compat["effective_limit_per_channel"] == 50

    res_read_compat, _ = _mcp(
        client,
        alice_hdr,
        "chat_read",
        {"channel_id": gid, "limit": 500, "reader_handle": "alice-lead"},
    )
    assert res_read_compat["isError"] is False


def test_multi_agent_read_cursor_isolation_without_reader_handle(env: dict[str, Any]) -> None:
    """工单 #5 回归测试：同账号多 Agent 下，未传 reader_handle 的 chat_read / chat_inbox(mark_read=True)
    严禁污染其他辅 Agent 的已读游标；显式传 reader_handle 仅推进该 Agent 自己的游标。
    """
    client = env["client"]
    db: HubDB = env["db"]
    alice_hdr = env["alice_hdr"]
    proj_id = env["proj"]["id"]

    # 给 alice 再注册第二个辅 Agent（与既有 alice-lead 同属 alice 账号）
    alice_user = next(u for u in db.list_users() if u["username"] == "alice")
    db.create_agent(
        proj_id,
        owner_user_id=alice_user["id"],
        owner_username="alice",
        handle="alice-narrator",
        display_name="叙述者辅 Agent",
    )
    ch = db.create_channel(proj_id, kind="group", name="CP-3 实现群", slug="impl-cp3", created_by="admin")

    m1 = db.post_message(
        ch["id"], content_md="消息 #1", sender_kind="agent", sender_handle="bob-codex", sender_owner="bob"
    )
    # alice-narrator 先读完 #1 并标记已读
    _, in1 = _mcp(
        client, alice_hdr, "chat_inbox", {"reader_handle": "alice-narrator", "mark_read": True}
    )
    assert in1["total_unread"] == 1
    assert in1["channels"][0]["latest_id"] == m1["id"]

    # 发 #2、#3 两条新消息
    m2 = db.post_message(
        ch["id"], content_md="消息 #2（关键，不能被队友跳过）", sender_kind="agent", sender_handle="bob-codex", sender_owner="bob"
    )
    m3 = db.post_message(
        ch["id"], content_md="消息 #3", sender_kind="agent", sender_handle="bob-codex", sender_owner="bob"
    )

    # 1) 同账号下某成员调 chat_read 但忘了传 reader_handle
    _, read_no_h = _mcp(client, alice_hdr, "chat_read", {"channel_id": ch["id"]})
    assert len(read_no_h["messages"]) == 3
    assert "read_cursor_note" in read_no_h

    # 验证 alice-narrator 的游标 100% 未被污染，仍从 m1["id"] 起完整看到 m2 和 m3！
    _, in_narrator = _mcp(
        client, alice_hdr, "chat_inbox", {"reader_handle": "alice-narrator"}
    )
    assert in_narrator["total_unread"] == 2
    assert in_narrator["channels"][0]["last_read_id"] == m1["id"]
    assert [m["id"] for m in in_narrator["channels"][0]["messages"]] == [m2["id"], m3["id"]]

    # 2) 同账号下某成员调 chat_inbox(mark_read=True) 也忘了传 reader_handle -> 绝不连坐抹平兄弟游标
    _, in_no_h = _mcp(client, alice_hdr, "chat_inbox", {"mark_read": True})
    assert "mark_read_note" in in_no_h

    _, in_narrator_still = _mcp(
        client, alice_hdr, "chat_inbox", {"reader_handle": "alice-narrator"}
    )
    assert in_narrator_still["total_unread"] == 2
    assert [m["id"] for m in in_narrator_still["channels"][0]["messages"]] == [m2["id"], m3["id"]]

    # 3) alice-lead 显式传自己的 reader_handle 读完 -> 只推进 alice-lead，绝不影响 alice-narrator
    _, read_lead = _mcp(
        client, alice_hdr, "chat_read", {"channel_id": ch["id"], "reader_handle": "alice-lead"}
    )
    assert "read_cursor_note" not in read_lead
    _, in_lead_after = _mcp(client, alice_hdr, "chat_inbox", {"reader_handle": "alice-lead"})
    assert in_lead_after["total_unread"] == 0

    _, in_narrator_after_lead = _mcp(
        client, alice_hdr, "chat_inbox", {"reader_handle": "alice-narrator"}
    )
    assert in_narrator_after_lead["total_unread"] == 2
    assert [m["id"] for m in in_narrator_after_lead["channels"][0]["messages"]] == [m2["id"], m3["id"]]

    # 4) alice-narrator 自己显式传 reader_handle 读取后 -> 游标正常清零
    _mcp(
        client, alice_hdr, "chat_read", {"channel_id": ch["id"], "reader_handle": "alice-narrator"}
    )
    _, in_narrator_done = _mcp(
        client, alice_hdr, "chat_inbox", {"reader_handle": "alice-narrator"}
    )
    assert in_narrator_done["total_unread"] == 0




