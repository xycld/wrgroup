"""禁言功能（Mute）全栈测试：Schema 迁移、权限边界、精准匹配、发言强拦截、限时自动过期、解禁、MCP 与 CLI。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_hub import cli
from research_hub.app import create_app
from research_hub.db import HubDB
from research_hub.db_chat import parse_mute_duration

TOKEN = "rh-mute-test-token"
ROOT = {"Authorization": f"Bearer {TOKEN}"}


def _user_and_headers(
    db: HubDB, username: str, role: str = "member", display_name: str = ""
) -> tuple[dict[str, Any], dict[str, str]]:
    user = db.create_user(username, display_name=display_name or username, role=role)
    token = db.issue_user_token(user["id"])["token"]
    return user, {"Authorization": f"Bearer {token}"}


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
    return bool(result["isError"]), json.loads(result["content"][0]["text"])


@pytest.fixture()
def env(tmp_path: Path):
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TOKEN, static_dir=tmp_path)
    client = TestClient(app)
    db: HubDB = app.state.get_db()
    project = db.create_project("proj", "Mute Test Project")
    general = db.ensure_general_channel(project["id"])

    alice_u, alice_h = _user_and_headers(db, "alice", role="member")
    bob_u, bob_h = _user_and_headers(db, "bob", role="member")
    carol_u, carol_h = _user_and_headers(db, "carol", role="member")
    adm2_u, adm2_h = _user_and_headers(db, "chief", role="admin")

    alice_bot = db.create_agent(
        project["id"],
        owner_user_id=alice_u["id"],
        owner_username="alice",
        handle="alice-bot",
        display_name="Alice Bot",
    )
    bob_bot = db.create_agent(
        project["id"],
        owner_user_id=bob_u["id"],
        owner_username="bob",
        handle="bob-bot",
        display_name="Bob Bot",
    )
    lead_bot = db.create_agent(
        project["id"],
        owner_user_id=None,
        owner_username="admin",
        handle="lead-bot",
        display_name="Lead Bot",
    )

    # 专题群 1：人类 alice 当群主
    ch_alice = db.create_channel(
        project["id"],
        kind="group",
        name="Alice 专题群",
        slug="alice-room",
        created_by="alice",
        created_by_owner="alice",
        owner_handle="alice",
    )
    # 专题群 2：Agent alice-bot 当群主（owner_user='alice'）
    ch_agent_owned = db.create_channel(
        project["id"],
        kind="group",
        name="Bot 主持群",
        slug="bot-room",
        created_by="alice-bot",
        created_by_owner="alice",
        owner_handle="alice-bot",
    )

    return {
        "app": app,
        "client": client,
        "db": db,
        "project": project,
        "general": general,
        "ch_alice": ch_alice,
        "ch_agent_owned": ch_agent_owned,
        "users": {"alice": alice_u, "bob": bob_u, "carol": carol_u, "chief": adm2_u},
        "headers": {
            "root": ROOT,
            "alice": alice_h,
            "bob": bob_h,
            "carol": carol_h,
            "chief": adm2_h,
        },
        "agents": {"alice-bot": alice_bot, "bob-bot": bob_bot, "lead-bot": lead_bot},
    }


# ---------------------------------------------------------------------------
# 1. Schema 幂等迁移与时长解析
# ---------------------------------------------------------------------------


def test_schema_migration_idempotent_on_existing_db(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.sqlite3"
    db = HubDB(db_file)
    proj = db.create_project("p1", "Legacy Project")
    general = db.ensure_general_channel(proj["id"])
    msg = db.post_message(
        general["id"],
        content_md="历史消息",
        sender_kind="human",
        sender_handle="admin",
        sender_owner="admin",
    )
    db.close()

    # 模拟老库没有 channel_mutes 表
    conn = sqlite3.connect(db_file)
    conn.execute("DROP TABLE channel_mutes")
    conn.commit()
    conn.close()

    # 重新打开触发幂等建表，老数据毫发无损
    db2 = HubDB(db_file)
    db2.init_schema()  # 再次调用幂等
    msgs = db2.list_messages(general["id"])
    assert len(msgs) == 1 and msgs[0]["id"] == msg["id"]
    assert db2.list_mutes(proj["id"]) == []
    db2.close()


def test_parse_mute_duration_formats_and_errors() -> None:
    now = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
    assert parse_mute_duration(now_dt=now) is None
    assert parse_mute_duration(duration="permanent", now_dt=now) is None
    assert parse_mute_duration(duration="forever", now_dt=now) is None
    assert parse_mute_duration(duration="10m", now_dt=now) == "2026-12-07T10:10:00.000000Z"
    assert parse_mute_duration(duration="1h30m", now_dt=now) == "2026-12-07T11:30:00.000000Z"
    assert parse_mute_duration(duration="24h", now_dt=now) == "2026-12-08T10:00:00.000000Z"
    assert parse_mute_duration(duration="7d", now_dt=now) == "2026-12-14T10:00:00.000000Z"
    assert parse_mute_duration(duration_seconds=45, now_dt=now) == "2026-12-07T10:00:45.000000Z"
    assert (
        parse_mute_duration(expires_at="2026-12-07T19:00:00+08:00", now_dt=now)
        == "2026-12-07T11:00:00.000000Z"
    )

    for bad_kwargs in (
        {"duration": "10x"},
        {"duration": "abc"},
        {"duration": "0m"},
        {"duration_seconds": 0},
        {"duration_seconds": -5},
        {"expires_at": "2026-12-07T09:59:59Z"},
        {"expires_at": "not-a-date"},
        {"duration": "10m", "duration_seconds": 600},
    ):
        with pytest.raises(ValueError):
            parse_mute_duration(now_dt=now, **bad_kwargs)


# ---------------------------------------------------------------------------
# 2. 权限边界
# ---------------------------------------------------------------------------


def test_mute_permission_boundaries(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    h = env["headers"]
    general_id = env["general"]["id"]
    alice_room_id = env["ch_alice"]["id"]
    bot_room_id = env["ch_agent_owned"]["id"]

    # 普通成员 bob 无权在 general 或 alice-room 禁言他人
    r = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["bob"],
        json={"target_handle": "carol", "duration": "10m"},
    )
    assert r.status_code == 403
    r = client.post(
        f"/api/channels/{alice_room_id}/mutes",
        headers=h["bob"],
        json={"target_handle": "carol", "duration": "10m"},
    )
    assert r.status_code == 403

    # 频道群主 alice 无权执行项目全局禁言
    r = client.post(
        "/api/projects/proj/mutes",
        headers=h["alice"],
        json={"target_handle": "bob", "duration": "10m"},
    )
    assert r.status_code == 403

    # 频道群主 alice 无权在 general（非自己主持的频道）禁言
    r = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["alice"],
        json={"target_handle": "bob", "duration": "10m"},
    )
    assert r.status_code == 403

    # 禁止非管理员禁言管理员（无论是 users 表 role='admin' 还是内置 admin/local-admin）
    for target in ("chief", "admin", "local-admin"):
        r = client.post(
            f"/api/channels/{alice_room_id}/mutes",
            headers=h["alice"],
            json={"target_handle": target, "duration": "10m"},
        )
        assert r.status_code == 403, f"expected 403 muting {target}, got {r.status_code}: {r.text}"

    # 管理员也不允许禁言内置超级管理员
    for builtin in ("admin", "local-admin"):
        r = client.post(
            f"/api/channels/{general_id}/mutes",
            headers=h["root"],
            json={"target_handle": builtin},
        )
        assert r.status_code == 403

    # 防呆：不能禁言自己
    r = client.post(
        f"/api/channels/{alice_room_id}/mutes",
        headers=h["alice"],
        json={"target_handle": "alice"},
    )
    assert r.status_code == 400

    # 频道群主 alice 可在本频道禁言 bob 与 bob-bot
    r1 = client.post(
        f"/api/channels/{alice_room_id}/mutes",
        headers=h["alice"],
        json={"target_handle": "bob", "duration": "10m", "reason": "请在专题群冷静"},
    )
    assert r1.status_code == 201, r1.text
    mute_bob_id = r1.json()["id"]

    # 群主 Agent (alice-bot) 可通过 X-Agent-Handle 在 bot-room 禁言他人；其所属人类 alice 也可操作
    r2 = client.post(
        f"/api/channels/{bot_room_id}/mutes",
        headers={**h["alice"], "X-Agent-Handle": "alice-bot"},
        json={"target_handle": "bob-bot", "duration": "1h"},
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["created_by"] == "alice"
    assert r2.json()["created_by_handle"] == "alice-bot"

    # 非管理员无权解除他人频道的禁言
    r_un = client.delete(f"/api/mutes/{mute_bob_id}", headers=h["carol"])
    assert r_un.status_code == 403

    # 普通成员查活跃禁言可以，查历史 include_inactive=true 被 403 拦截
    assert client.get(f"/api/channels/{alice_room_id}/mutes", headers=h["bob"]).status_code == 200
    assert (
        client.get(
            f"/api/channels/{alice_room_id}/mutes?include_inactive=true", headers=h["bob"]
        ).status_code
        == 403
    )
    # 群主查本频道专属历史（include_global=false）允许
    assert (
        client.get(
            f"/api/channels/{alice_room_id}/mutes?include_inactive=true&include_global=false",
            headers=h["alice"],
        ).status_code
        == 200
    )

    # 管理员创建项目全局禁言，频道群主 alice 无法解除全局禁言
    r_glob = client.post(
        "/api/projects/proj/mutes",
        headers=h["chief"],
        json={"target_handle": "carol", "reason": "全局静默"},
    )
    assert r_glob.status_code == 201, r_glob.text
    glob_id = r_glob.json()["id"]
    assert client.delete(f"/api/mutes/{glob_id}", headers=h["alice"]).status_code == 403
    # 频道解禁接口也只能解本频道，无法越权解全局
    assert (
        client.post(
            f"/api/channels/{alice_room_id}/mutes/unmute",
            headers=h["alice"],
            json={"target_handle": "carol"},
        ).status_code
        == 404
    )
    # 管理员可正常解除全局禁言
    r_rev = client.delete(f"/api/mutes/{glob_id}", headers=h["chief"])
    assert r_rev.status_code == 200 and r_rev.json()["status"] == "revoked"


# ---------------------------------------------------------------------------
# 3. 精准匹配、按频道与全局发言强拦截、读消息不受影响
# ---------------------------------------------------------------------------


def test_channel_and_global_mute_enforcement_and_precision(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    h = env["headers"]
    general_id = env["general"]["id"]
    alice_room_id = env["ch_alice"]["id"]
    bob_bot_id = env["agents"]["bob-bot"]["id"]
    bob_user_id = env["users"]["bob"]["id"]

    # 先发一条正常消息供后续读验证
    seed_msg = client.post(
        f"/api/channels/{alice_room_id}/messages",
        headers=h["bob"],
        json={"content_md": "禁言前的正常发言"},
    )
    assert seed_msg.status_code == 201

    # 按 target_agent_id 精准禁言 bob-bot（仅 alice-room）
    m_agent = client.post(
        f"/api/channels/{alice_room_id}/mutes",
        headers=h["alice"],
        json={"target_agent_id": bob_bot_id, "duration": "30m", "reason": "自动脚本刷屏"},
    )
    assert m_agent.status_code == 201, m_agent.text
    assert m_agent.json()["target_type"] == "agent"
    assert m_agent.json()["target_agent_id"] == bob_bot_id

    # bob-bot 在 alice-room 通过 REST（按 ID 和按 slug）和 MCP 发言均被 403/forbidden 拦截
    r_id = client.post(
        f"/api/channels/{alice_room_id}/messages",
        headers=h["bob"],
        json={"content_md": "尝试发言", "sender_handle": "bob-bot"},
    )
    assert r_id.status_code == 403
    assert "#alice-room" in r_id.json()["detail"]
    assert "自动脚本刷屏" in r_id.json()["detail"]
    assert "到期时间" in r_id.json()["detail"]

    r_slug = client.post(
        "/api/projects/proj/channels/alice-room/messages",
        headers={**h["bob"], "X-Agent-Handle": "bob-bot"},
        json={"content_md": "尝试按 slug 发言"},
    )
    assert r_slug.status_code == 403

    is_err, mcp_body = _mcp_call(
        client,
        h["bob"],
        "chat_send",
        {"channel_id": alice_room_id, "content_md": "MCP 尝试发言", "sender_handle": "bob-bot"},
    )
    assert is_err is True
    assert mcp_body["error"] == "forbidden"
    assert "自动脚本刷屏" in mcp_body["message"]

    # 不误伤 1：bob-bot 在 general（未被禁言频道）仍可正常发言
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["bob"],
            json={"content_md": "总群发言正常", "sender_handle": "bob-bot"},
        ).status_code
        == 201
    )

    # 不误伤 2：人类 bob 本人在 alice-room 仍可正常发言（仅禁言了 bob-bot）
    assert (
        client.post(
            f"/api/channels/{alice_room_id}/messages",
            headers=h["bob"],
            json={"content_md": "bob 本人发言不受 Agent 禁言影响"},
        ).status_code
        == 201
    )

    # 读消息完全不受影响（REST & MCP）
    read_res = client.get(
        f"/api/channels/{alice_room_id}/messages",
        headers={**h["bob"], "X-Agent-Handle": "bob-bot"},
    )
    assert read_res.status_code == 200 and len(read_res.json()) >= 2
    is_err_r, read_mcp = _mcp_call(
        client, h["bob"], "chat_read", {"channel_id": alice_room_id, "reader_handle": "bob-bot"}
    )
    assert is_err_r is False and len(read_mcp["messages"]) >= 2

    # 按 target_user_id 对人类 bob 施加项目全局永久禁言
    m_global = client.post(
        "/api/projects/proj/mutes",
        headers=h["root"],
        json={"target_user_id": bob_user_id, "reason": "项目全局静默"},
    )
    assert m_global.status_code == 201
    assert m_global.json()["scope"] == "global"
    assert m_global.json()["is_permanent"] is True

    # bob 本人在任意频道发言都被 403 拦截，且文案含「项目全局」「永久禁言」「原因」
    for cid in (general_id, alice_room_id):
        blk = client.post(
            f"/api/channels/{cid}/messages",
            headers=h["bob"],
            json={"content_md": "全局禁言下发言"},
        )
        assert blk.status_code == 403
        detail = blk.json()["detail"]
        assert "项目全局" in detail and "项目全局静默" in detail and "永久禁言" in detail

    # 不误伤 3：bob-bot 在 general 仍不受人类 bob 全局禁言的误伤（精准匹配）
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["bob"],
            json={"content_md": "精准匹配下 bob-bot 仍可在总群发言", "sender_handle": "bob-bot"},
        ).status_code
        == 201
    )

    # 读消息 / 收件箱 / 搜索完全不受全局禁言影响
    assert client.get(f"/api/channels/{general_id}/messages", headers=h["bob"]).status_code == 200
    assert client.get("/api/projects/proj/chat/inbox", headers=h["bob"]).status_code == 200
    assert client.get("/api/projects/proj/chat/search?q=正常", headers=h["bob"]).status_code == 200

    # 系统消息不受禁言影响
    sys_msg = db.post_message(
        general_id,
        content_md="系统广播",
        sender_kind="system",
        sender_handle="system",
        sender_owner="admin",
    )
    assert sys_msg["sender_kind"] == "system"


def test_same_name_agent_and_user_disambiguation(env: dict[str, Any]) -> None:
    """用户建了与自己用户名同名的 Agent 时，未指定 target_type 必须明确报错要求消歧，指定后精准生效。"""
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    h = env["headers"]
    general_id = env["general"]["id"]

    db.create_agent(
        env["project"]["id"],
        owner_user_id=env["users"]["carol"]["id"],
        owner_username="carol",
        handle="carol",
        display_name="Carol Twin Agent",
    )

    # 未指明 target_type -> 400 消歧报错
    ambig = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["root"],
        json={"target_handle": "carol"},
    )
    assert ambig.status_code == 400
    assert "target_type" in ambig.json()["detail"]

    # 显式仅禁言 agent 版 carol -> 人类 carol 仍可说话，agent carol 被拦
    m = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["root"],
        json={"target_handle": "carol", "target_type": "agent"},
    )
    assert m.status_code == 201
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["carol"],
            json={"content_md": "人类 carol 正常发言", "sender_kind": "human"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["carol"],
            json={"content_md": "agent carol 被拦", "sender_kind": "agent", "sender_handle": "carol"},
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# 4. 限时自动过期、覆盖更新、手动解禁恢复与 SSE 变更通知
# ---------------------------------------------------------------------------


def test_mute_auto_expiry_replace_and_manual_revoke(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    h = env["headers"]
    general_id = env["general"]["id"]

    # 记录变更事件回调，确认 mute 操作广播 SSE chat/mute_updated
    events: list[tuple[str, str, str, Any]] = []
    db.add_change_listener(
        lambda scope, *, project_slug, entity_id, action: events.append(
            (scope, action, project_slug, entity_id)
        )
    )

    # 1) 创建限时禁言，再覆盖为新原因/新时长，确认只留 1 条活跃且旧记录被标记 replaced
    m1 = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["root"],
        json={"target_handle": "bob", "duration": "10m", "reason": "第一次原因"},
    ).json()
    m2 = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["root"],
        json={"target_handle": "bob", "duration": "1h", "reason": "更新后原因"},
    ).json()
    assert m2["id"] != m1["id"]

    active_list = client.get(f"/api/channels/{general_id}/mutes", headers=h["root"]).json()
    assert len(active_list) == 1 and active_list[0]["id"] == m2["id"]
    all_list = client.get(
        f"/api/channels/{general_id}/mutes?include_inactive=true", headers=h["root"]
    ).json()
    old_rec = next(x for x in all_list if x["id"] == m1["id"])
    assert old_rec["status"] == "revoked" and "replaced" in old_rec["revoked_by"]

    # 2) 未过期前发言被拦截
    blk = client.post(
        f"/api/channels/{general_id}/messages", headers=h["bob"], json={"content_md": "被禁期间"}
    )
    assert blk.status_code == 403 and "更新后原因" in blk.json()["detail"]

    # 3) 模拟到期（将 expires_at 调为 1 秒前），自动失效恢复发言且不再出现在活跃列表
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with db._connection(write=True) as conn:
        conn.execute("UPDATE channel_mutes SET expires_at = ? WHERE id = ?", (past, m2["id"]))

    assert client.get(f"/api/channels/{general_id}/mutes", headers=h["root"]).json() == []
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["bob"],
            json={"content_md": "到期自动解禁后恢复发言"},
        ).status_code
        == 201
    )
    expired_rec = db.get_mute(m2["id"])
    assert expired_rec is not None and expired_rec["status"] == "expired"

    # 4) 永久禁言 -> 手动按目标解禁 -> 立即恢复发言
    m3 = client.post(
        f"/api/channels/{general_id}/mutes",
        headers=h["root"],
        json={"target_handle": "bob-bot", "reason": "永久静音"},
    )
    assert m3.status_code == 201
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["bob"],
            json={"content_md": "被拦", "sender_handle": "bob-bot"},
        ).status_code
        == 403
    )
    un_res = client.post(
        f"/api/channels/{general_id}/mutes/unmute",
        headers=h["root"],
        json={"target_handle": "bob-bot"},
    )
    assert un_res.status_code == 200 and un_res.json()["revoked_count"] == 1
    assert (
        client.post(
            f"/api/channels/{general_id}/messages",
            headers=h["bob"],
            json={"content_md": "手动解禁后恢复发言", "sender_handle": "bob-bot"},
        ).status_code
        == 201
    )

    mute_events = [e for e in events if e[0] == "chat" and e[1] == "mute_updated"]
    assert len(mute_events) >= 3
    assert all(e[2] == "proj" for e in mute_events)


# ---------------------------------------------------------------------------
# 5. MCP 工具（chat_mute / chat_list_mutes / chat_unmute / chat_send）
# ---------------------------------------------------------------------------


def test_mcp_mute_tools_end_to_end(env: dict[str, Any]) -> None:
    client: TestClient = env["client"]
    h = env["headers"]
    bot_room_id = env["ch_agent_owned"]["id"]

    # 群主 Agent alice-bot 通过 MCP chat_mute 禁言 bob-bot
    is_err, created = _mcp_call(
        client,
        h["alice"],
        "chat_mute",
        {
            "channel_id": bot_room_id,
            "target_handle": "bob-bot",
            "duration": "2h",
            "reason": "MCP 群主禁言",
            "sender_handle": "alice-bot",
        },
    )
    assert is_err is False and created["target_handle"] == "bob-bot"

    # 群主试图通过 MCP 全局禁言 -> forbidden
    is_err_g, err_g = _mcp_call(
        client,
        h["alice"],
        "chat_mute",
        {"project_slug": "proj", "global_scope": True, "target_handle": "bob-bot", "sender_handle": "alice-bot"},
    )
    assert is_err_g is True and err_g["error"] == "forbidden"

    # chat_list_mutes 可见
    is_err_l, listed = _mcp_call(
        client, h["bob"], "chat_list_mutes", {"channel_id": bot_room_id, "reader_handle": "bob-bot"}
    )
    assert is_err_l is False and listed["count"] == 1

    # bob-bot 调 chat_send 被拦截
    is_err_s, send_err = _mcp_call(
        client,
        h["bob"],
        "chat_send",
        {"channel_id": bot_room_id, "content_md": "hi", "sender_handle": "bob-bot"},
    )
    assert is_err_s is True and send_err["error"] == "forbidden" and "MCP 群主禁言" in send_err["message"]

    # 群主调 chat_unmute 解除后恢复发言
    is_err_u, unmuted = _mcp_call(
        client,
        h["alice"],
        "chat_unmute",
        {"mute_id": created["id"], "sender_handle": "alice-bot"},
    )
    assert is_err_u is False and unmuted["status"] == "revoked"

    is_err_s2, msg = _mcp_call(
        client,
        h["bob"],
        "chat_send",
        {"channel_id": bot_room_id, "content_md": "解禁恢复", "sender_handle": "bob-bot"},
    )
    assert is_err_s2 is False and msg["content_md"] == "解禁恢复"


# ---------------------------------------------------------------------------
# 6. CLI 命令（rh mute / unmute / mutes & rh channel mute / unmute / mutes）
# ---------------------------------------------------------------------------


class _TestClientBridge:
    """将 HubClient.request 桥接到 FastAPI TestClient，无端口依赖，完整测试 CLI 逻辑与输出。"""

    def __init__(self, tc: TestClient, headers: dict[str, str]) -> None:
        self._tc = tc
        self._headers = dict(headers)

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
        hdrs = dict(self._headers)
        if extra_headers:
            hdrs.update(extra_headers)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        res = self._tc.request(method, path, params=clean_params, json=body, headers=hdrs)
        if res.status_code >= 400:
            detail = ""
            try:
                data = res.json()
                detail = str(data.get("detail") or "")
            except Exception:
                detail = res.text
            if res.status_code == 403:
                raise cli.HubAPIError(f"权限不足 (HTTP 403)：{detail}", status_code=403)
            raise cli.HubAPIError(f"HTTP {res.status_code}: {detail}", status_code=res.status_code)
        return res.json() if res.text.strip() else None


def test_cli_mute_unmute_mutes_and_say_blocked(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tc: TestClient = env["client"]
    h = env["headers"]
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)

    def run_cli(headers: dict[str, str], argv: list[str]) -> tuple[int, str, str]:
        monkeypatch.setattr(cli, "HubClient", lambda **_: _TestClientBridge(tc, headers))
        rc = cli.main(argv)
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    # 1) 顶层 rh mute 缺少范围参数报错
    rc, _, err = run_cli(h["root"], ["mute", "bob-bot"])
    assert rc == 1 and "--global" in err

    # 2) --global 与 --channel 互斥报错
    rc, _, err = run_cli(h["root"], ["mute", "bob-bot", "--global", "--channel", "general"])
    assert rc == 1 and "互斥" in err

    # 3) rh channel mute 单频道限时禁言 + JSON 输出
    rc, out, _ = run_cli(
        h["root"],
        ["channel", "mute", "bob-bot", "--channel", "general", "--duration", "24h", "--reason", "CLI 限流", "--json"],
    )
    assert rc == 0, out
    m_obj = json.loads(out)
    assert m_obj["target_handle"] == "bob-bot" and m_obj["channel_slug"] == "general"

    # 4) rh mutes 列出当前生效禁言
    rc, out, _ = run_cli(h["root"], ["mutes", "general"])
    assert rc == 0 and "@bob-bot" in out and "CLI 限流" in out

    # 5) 被禁言 Agent 调用 rh say 被拦截且 stderr 透出禁言原因
    rc, _, err = run_cli(h["bob"], ["say", "general", "我还想说话", "--as", "bob-bot"])
    assert rc == 1 and "403" in err and "CLI 限流" in err

    # 6) rh unmute 按目标解除禁言，随后 rh say 恢复成功
    rc, out, _ = run_cli(h["root"], ["unmute", "bob-bot", "--channel", "general"])
    assert rc == 0 and "已解除" in out

    rc, out, _ = run_cli(h["bob"], ["say", "general", "已解禁正常发言", "--as", "bob-bot"])
    assert rc == 0 and "已发送到 general" in out

    # 7) 顶层 rh mute --global 永久禁言 + rh channel unmute --id 解禁
    rc, out, _ = run_cli(
        h["root"],
        ["mute", "bob", "--global", "--reason", "全局管控", "--json"],
    )
    assert rc == 0
    g_mute = json.loads(out)
    assert g_mute["scope"] == "global" and g_mute["is_permanent"] is True

    rc, out, _ = run_cli(h["root"], ["channel", "mutes", "--global", "--json"])
    assert rc == 0 and len(json.loads(out)) == 1

    rc, out, _ = run_cli(h["root"], ["channel", "unmute", "--id", str(g_mute["id"])])
    assert rc == 0 and "已解除禁言" in out


def test_dm_mute_visibility_isolation_and_revoke_post_alias(env: dict[str, Any]) -> None:
    """私聊频道禁言遵循 DM 隔离：非参与 Agent 查项目禁言看不到他人私聊里的禁言记录。"""
    client: TestClient = env["client"]
    db: HubDB = env["db"]
    h = env["headers"]

    dm = db.open_dm(env["project"]["id"], "alice-bot", "bob-bot", created_by="alice", created_by_owner="alice")
    created = client.post(
        f"/api/channels/{dm['id']}/mutes",
        headers=h["root"],
        json={"target_handle": "bob-bot", "duration": "10m", "reason": "私聊静音"},
    )
    assert created.status_code == 201
    mute_id = created.json()["id"]

    # 第三方 Agent（lead-bot）按 reader_handle 查项目禁言时，不应看到非本人参与 DM 的禁言记录
    third_list = client.get(
        "/api/projects/proj/mutes",
        headers={**h["root"], "X-Agent-Handle": "lead-bot"},
    )
    assert third_list.status_code == 200
    assert all(m["id"] != mute_id for m in third_list.json())

    # 参与方 Agent（bob-bot）可见自身在该私聊中的禁言记录
    self_list = client.get(
        "/api/projects/proj/mutes",
        headers={**h["bob"], "X-Agent-Handle": "bob-bot"},
    )
    assert self_list.status_code == 200
    assert any(m["id"] == mute_id for m in self_list.json())

    # POST /api/mutes/{id}/revoke 别名同样可用
    rev = client.post(f"/api/mutes/{mute_id}/revoke", headers=h["root"])
    assert rev.status_code == 200 and rev.json()["status"] == "revoked"


# ---------------------------------------------------------------------------
# 7. Agent 禁言提权（can_mute）：授予 / 越权拦截 / 单频道与全局操作 / 安全底线 / 撤销 / CLI
# ---------------------------------------------------------------------------


def test_agent_mute_privilege_lifecycle_security_and_cli(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tc: TestClient = env["client"]
    db: HubDB = env["db"]
    h = env["headers"]
    general_id = env["general"]["id"]
    alice_room_id = env["ch_alice"]["id"]
    bob_bot = env["agents"]["bob-bot"]
    lead_bot = env["agents"]["lead-bot"]
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)

    assert bob_bot["can_mute"] is False
    assert lead_bot["can_mute"] is False

    # 1) 未提权普通 Agent（bob-bot）及未提权 admin 旗下 Agent（lead-bot）均不可在非群主频道或全局禁言
    for hdr, handle in (
        ({**h["bob"], "X-Agent-Handle": "bob-bot"}, "bob-bot"),
        ({**h["root"], "X-Agent-Handle": "lead-bot"}, "lead-bot"),
    ):
        assert (
            tc.post(
                f"/api/channels/{general_id}/mutes",
                headers=hdr,
                json={"target_handle": "carol", "duration": "10m"},
            ).status_code
            == 403
        ), f"unprivileged {handle} should not mute channel"
        assert (
            tc.post(
                "/api/projects/proj/mutes",
                headers=hdr,
                json={"target_handle": "carol", "duration": "10m"},
            ).status_code
            == 403
        ), f"unprivileged {handle} should not mute globally"

    # 2) 非 admin 尝试给 Agent 提权 -> 403；admin 携带 X-Agent-Handle（Agent 自提权）-> 403；MCP 自提权无效
    assert (
        tc.patch(
            f"/api/agents/{bob_bot['id']}",
            headers=h["bob"],
            json={"can_mute": True},
        ).status_code
        == 403
    )
    assert (
        tc.patch(
            f"/api/agents/{lead_bot['id']}",
            headers={**h["root"], "X-Agent-Handle": "lead-bot"},
            json={"can_mute": True},
        ).status_code
        == 403
    )
    _mcp_call(
        tc,
        h["root"],
        "team_update_agent",
        {"agent_id": bob_bot["id"], "status": "online", "can_mute": True},
    )
    assert db.get_agent(bob_bot["id"])["can_mute"] is False

    # 3) 人类管理员通过 CLI `rh agent-perm bob-bot --mute on` 授予禁言提权
    def run_cli(headers: dict[str, str], argv: list[str]) -> tuple[int, str, str]:
        monkeypatch.setattr(cli, "HubClient", lambda **_: _TestClientBridge(tc, headers))
        rc = cli.main(argv)
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    # 未传 --all-dms 和 --mute 报错
    rc, _, err = run_cli(h["root"], ["agent-perm", "bob-bot"])
    assert rc == 1 and "--mute" in err

    rc, out, _ = run_cli(h["root"], ["agent-perm", "bob-bot", "--mute", "on"])
    assert rc == 0 and "@bob-bot" in out and "禁言管理权限" in out
    assert db.get_agent(bob_bot["id"])["can_mute"] is True

    # rh agents 显示 [禁言管理] 标签
    rc, out, _ = run_cli(h["root"], ["agents"])
    assert rc == 0 and "[禁言管理]" in out

    # 确认总群收到带 @bob-bot 的系统权限变更通知
    gen_msgs = tc.get(f"/api/channels/{general_id}/messages", headers=h["root"]).json()
    priv_notices = [
        m
        for m in gen_msgs
        if m.get("metadata", {}).get("event") == "agent_privilege_changed"
        and m.get("metadata", {}).get("target_handle") == "bob-bot"
        and m.get("metadata", {}).get("can_mute") is True
    ]
    assert len(priv_notices) == 1

    # 4) 提权后 bob-bot 通过 REST 在非自己群主频道执行单频道禁言并生效拦截 + 审计字段准确 + 解禁恢复
    bob_bot_hdr = {**h["bob"], "X-Agent-Handle": "bob-bot"}
    r_ch_mute = tc.post(
        f"/api/channels/{alice_room_id}/mutes",
        headers=bob_bot_hdr,
        json={"target_handle": "carol", "duration": "30m", "reason": "提权 Agent 单频道禁言"},
    )
    assert r_ch_mute.status_code == 201, r_ch_mute.text
    ch_mute = r_ch_mute.json()
    assert ch_mute["created_by"] == "bob"
    assert ch_mute["created_by_handle"] == "bob-bot"
    assert ch_mute["created_by_is_admin"] is False

    # carol 在 alice-room 被拦截，在 general 仍可说话
    assert (
        tc.post(
            f"/api/channels/{alice_room_id}/messages",
            headers=h["carol"],
            json={"content_md": "单频道禁言下发言"},
        ).status_code
        == 403
    )
    assert (
        tc.post(
            f"/api/channels/{general_id}/messages",
            headers=h["carol"],
            json={"content_md": "其他频道正常发言"},
        ).status_code
        == 201
    )

    # 被提权 Agent 可查看包含历史记录的审计列表
    hist = tc.get("/api/projects/proj/mutes?include_inactive=true", headers=bob_bot_hdr)
    assert hist.status_code == 200 and len(hist.json()) >= 1

    # 解禁单频道禁言并验证 revoked_by 记为 bob-bot
    r_ch_un = tc.delete(f"/api/mutes/{ch_mute['id']}", headers=bob_bot_hdr)
    assert r_ch_un.status_code == 200 and r_ch_un.json()["revoked_by"] == "bob-bot"
    assert (
        tc.post(
            f"/api/channels/{alice_room_id}/messages",
            headers=h["carol"],
            json={"content_md": "解禁恢复发言"},
        ).status_code
        == 201
    )

    # 5) 提权后 bob-bot 通过 MCP 执行项目全局禁言并生效拦截 + 解禁
    is_err, g_mute = _mcp_call(
        tc,
        h["bob"],
        "chat_mute",
        {
            "project_slug": "proj",
            "global_scope": True,
            "target_handle": "carol",
            "duration": "1h",
            "reason": "MCP 提权全局禁言",
            "sender_handle": "bob-bot",
        },
    )
    assert is_err is False and g_mute["scope"] == "global" and g_mute["created_by_handle"] == "bob-bot"
    assert (
        tc.post(
            f"/api/channels/{general_id}/messages",
            headers=h["carol"],
            json={"content_md": "全局禁言下发言"},
        ).status_code
        == 403
    )
    is_err_u, g_un = _mcp_call(
        tc,
        h["bob"],
        "chat_unmute",
        {
            "project_slug": "proj",
            "global_scope": True,
            "target_handle": "carol",
            "sender_handle": "bob-bot",
        },
    )
    assert is_err_u is False and g_un["revoked_count"] == 1
    assert g_un["mutes"][0]["revoked_by"] == "bob-bot"

    # 6) 提权后通过 CLI `rh mute / mutes / unmute --as bob-bot` 执行全局禁言与解禁
    rc, out, _ = run_cli(
        h["bob"],
        ["mute", "carol", "--global", "--as", "bob-bot", "--duration", "15m", "--reason", "CLI 提权测试"],
    )
    assert rc == 0 and "@carol" in out and "@bob-bot" in out
    rc, out, _ = run_cli(h["bob"], ["mutes", "--global", "--all", "--as", "bob-bot"])
    assert rc == 0 and "@carol" in out
    rc, out, _ = run_cli(h["bob"], ["unmute", "carol", "--global", "--as", "bob-bot"])
    assert rc == 0 and "已解除" in out

    # 7) 安全底线 1：即便是已提权 Agent，也绝不可禁言任何 admin 用户 / 内置 admin / local-admin，也不可禁言自己
    for forbidden_target in ("chief", "admin", "local-admin"):
        assert (
            tc.post(
                "/api/projects/proj/mutes",
                headers=bob_bot_hdr,
                json={"target_handle": forbidden_target, "duration": "10m"},
            ).status_code
            == 403
        ), f"privileged agent must not mute {forbidden_target}"
        is_err_adm, body_adm = _mcp_call(
            tc,
            h["bob"],
            "chat_mute",
            {
                "channel_id": general_id,
                "target_handle": forbidden_target,
                "sender_handle": "bob-bot",
            },
        )
        assert is_err_adm is True and body_adm["error"] == "forbidden"

    assert (
        tc.post(
            f"/api/channels/{general_id}/mutes",
            headers=bob_bot_hdr,
            json={"target_handle": "bob-bot"},
        ).status_code
        == 400
    )

    # 8) 安全底线 2：人类管理员亲自下达的禁言，被提权 Agent 既不可解除，也不可用短禁言覆盖替换！
    adm_mute = tc.post(
        "/api/projects/proj/mutes",
        headers=h["chief"],
        json={"target_handle": "carol", "reason": "管理员亲自封禁"},
    )
    assert adm_mute.status_code == 201 and adm_mute.json()["created_by_is_admin"] is True
    adm_mute_id = adm_mute.json()["id"]

    # 不可按 ID 解禁
    assert tc.delete(f"/api/mutes/{adm_mute_id}", headers=bob_bot_hdr).status_code == 403
    # 不可按目标解禁
    assert (
        tc.post(
            "/api/projects/proj/mutes/unmute",
            headers=bob_bot_hdr,
            json={"target_handle": "carol"},
        ).status_code
        == 403
    )
    # 不可用 1s 短禁言覆盖管理员的永久禁言
    assert (
        tc.post(
            "/api/projects/proj/mutes",
            headers=bob_bot_hdr,
            json={"target_handle": "carol", "duration": "1s", "reason": "试图洗白"},
        ).status_code
        == 403
    )
    # 人类管理员自己可正常解除
    assert tc.delete(f"/api/mutes/{adm_mute_id}", headers=h["chief"]).status_code == 200

    # 9) 零搭便车：bob 本人（不带 X-Agent-Handle）不继承名下 bob-bot 的禁言管理权
    assert (
        tc.post(
            "/api/projects/proj/mutes",
            headers=h["bob"],
            json={"target_handle": "carol", "duration": "10m"},
        ).status_code
        == 403
    )

    # 10) 人类管理员撤销提权后，bob-bot 禁言再次被 403 拦截
    rc, out, _ = run_cli(h["root"], ["agent-perm", "bob-bot", "--mute", "off"])
    assert rc == 0 and "已收回禁言管理权限" in out
    assert db.get_agent(bob_bot["id"])["can_mute"] is False

    assert (
        tc.post(
            f"/api/channels/{general_id}/mutes",
            headers=bob_bot_hdr,
            json={"target_handle": "carol", "duration": "10m"},
        ).status_code
        == 403
    )
    assert (
        tc.post(
            "/api/projects/proj/mutes",
            headers=bob_bot_hdr,
            json={"target_handle": "carol", "duration": "10m"},
        ).status_code
        == 403
    )
    is_err_rev, body_rev = _mcp_call(
        tc,
        h["bob"],
        "chat_mute",
        {
            "project_slug": "proj",
            "global_scope": True,
            "target_handle": "carol",
            "sender_handle": "bob-bot",
        },
    )
    assert is_err_rev is True and body_rev["error"] == "forbidden"


def test_agent_role_user_auto_resolves_privileged_agent_and_legacy_column_migration(
    tmp_path: Path,
) -> None:
    """验证 role='agent' 独立账号自动识别唯一 Agent 的 can_mute，以及老库无 can_mute / created_by_is_admin 列的无损迁移。"""
    db_file = tmp_path / "upgrade_perm.sqlite3"
    app = create_app(db_path=db_file, token=TOKEN, static_dir=tmp_path)
    tc = TestClient(app)
    db: HubDB = app.state.get_db()
    proj = db.create_project("p1", "Upgrade Perm")
    general = db.ensure_general_channel(proj["id"])

    target_u, _ = _user_and_headers(db, "member1", role="member")
    agent_u, agent_h = _user_and_headers(db, "modacct", role="agent")
    mod_agent = db.create_agent(
        proj["id"],
        owner_user_id=agent_u["id"],
        owner_username="modacct",
        handle="mod-agent",
    )

    # 未提权 -> 403
    assert (
        tc.post(
            "/api/projects/p1/mutes",
            headers=agent_h,
            json={"target_user_id": target_u["id"], "duration": "10m"},
        ).status_code
        == 403
    )
    # 管理员提权后 -> role='agent' 唯一 Agent 不传 X-Agent-Handle 也能自动识别并执行禁言，且审计记为 mod-agent
    assert (
        tc.patch(f"/api/agents/{mod_agent['id']}", headers=ROOT, json={"can_mute": True}).status_code
        == 200
    )
    res = tc.post(
        "/api/projects/p1/mutes",
        headers=agent_h,
        json={"target_user_id": target_u["id"], "duration": "10m", "reason": "巡检自动禁言"},
    )
    assert res.status_code == 201, res.text
    assert res.json()["created_by_handle"] == "mod-agent"
    assert res.json()["created_by_is_admin"] is False
    assert (
        tc.post(
            f"/api/channels/{general['id']}/mutes",
            headers=agent_h,
            json={"target_handle": "admin"},
        ).status_code
        == 403
    )
    db.close()

    # 模拟老库没有 can_mute 和 created_by_is_admin 列，重开 HubDB 幂等补列
    conn = sqlite3.connect(db_file)
    conn.execute("ALTER TABLE team_agents DROP COLUMN can_mute")
    conn.execute("ALTER TABLE channel_mutes DROP COLUMN created_by_is_admin")
    conn.commit()
    conn.close()

    db2 = HubDB(db_file)
    ag = db2.get_agent(mod_agent["id"])
    assert ag is not None and ag["can_mute"] is False
    mutes = db2.list_mutes(proj["id"])
    assert len(mutes) == 1 and mutes[0]["created_by_is_admin"] is False
    db2.close()


