"""Research Hub v0.9.1 数据驱动平台改进全链路回归测试。

覆盖 6 项核心能力：
1. Playground `_enter` 刷新/重载带合法 Cookie 直接 302 放行，无 Cookie 重放仍 401；
2. Agent 自动心跳保活（发言/读收件箱/标已读刷新 last_seen_at）+ 15 分钟真实活跃衰减（is_stale / effective_status）；
3. 聊天全文搜索 `chat_search`（REST + MCP 第 49 工具，支持中文多词与严格私聊隐私隔离）+ 关键消息置顶（权限与每频道 5 条上限）；
4. 长文档分段按需读取（`doc_read` 的 `outline_only`、围栏代码块内 `#` 跳过、`section`、`start_line`/`end_line` 与默认全文兼容）；
5. MCP 调用频次与空转告警接口 `GET /api/admin/mcp-stats`（admin 专属，普通成员 403）；
6. 消除 Agent 盲猜 REST 路径 404：`GET /api/whoami`、`GET /api/routes`、`GET/POST /api/projects/{slug}/channels/{channel_slug}/messages`。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_hub.api_playground import PLAY_COOKIE_NAME
from research_hub.app import create_app
from research_hub.db import HubDB
from research_hub.mcp_server import reset_mcp_stats

ADMIN_TOKEN = "rh-test-v091-admin-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def _mcp_call(
    client: TestClient,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    resp = client.post(
        "/mcp",
        headers=headers or ADMIN_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "result" in body, f"unexpected JSON-RPC error: {body}"
    res = body["result"]
    payload = json.loads(res["content"][0]["text"])
    return payload, bool(res.get("isError", False))


@pytest.fixture()
def env(tmp_path: Path) -> tuple[TestClient, HubDB, dict[str, Any], dict[str, Any]]:
    reset_mcp_stats()
    db_file = tmp_path / "hub.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻 AI")

    alice = db.create_user("alice", display_name="Alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="alice-dev")
    bob = db.create_user("bob", display_name="Bob", role="member")
    bob_tok = db.issue_user_token(bob["id"], label="bob-dev")

    db.create_agent(
        proj["id"],
        owner_user_id=alice["id"],
        owner_username="alice",
        handle="ag-a1",
        display_name="阿尔法",
        status="online",
    )
    db.create_agent(
        proj["id"],
        owner_user_id=alice["id"],
        owner_username="alice",
        handle="ag-a2",
        display_name="贝塔",
        status="idle",
    )
    db.create_agent(
        proj["id"],
        owner_user_id=bob["id"],
        owner_username="bob",
        handle="ag-b1",
        display_name="伽马",
        status="working",
    )

    users = {
        "alice_headers": {"Authorization": f"Bearer {alice_tok['token']}"},
        "bob_headers": {"Authorization": f"Bearer {bob_tok['token']}"},
    }
    with TestClient(app) as client:
        yield client, db, proj, users


# ---------------------------------------------------------------------------
# 1. Agent 自动心跳保活 + 15 分钟真实活跃衰减
# ---------------------------------------------------------------------------


def test_agent_heartbeat_and_stale_decay(env: Any) -> None:
    client, db, proj, users = env

    # 将 ag-a1 与 ag-b1 的 last_seen_at 手动倒拨至 30 分钟前，验证 is_stale 与 effective_status 衰减
    stale_iso = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(
            "UPDATE team_agents SET last_seen_at = ?, status = 'working' WHERE handle IN ('ag-a1', 'ag-b1')",
            (stale_iso,),
        )
        conn.commit()

    # 清空进程内节流缓存以模拟真实已过 30 分钟
    getattr(db, "_agent_touch_ts", {}).clear()

    r_list = client.get("/api/projects/mahjong/agents", headers=ADMIN_HEADERS)
    assert r_list.status_code == 200
    by_h = {a["handle"]: a for a in r_list.json()}
    assert by_h["ag-a1"]["status"] == "working"  # 原始声明值向后兼容
    assert by_h["ag-a1"]["is_stale"] is True
    assert by_h["ag-a1"]["effective_status"] == "offline"
    assert by_h["ag-b1"]["is_stale"] is True
    assert by_h["ag-b1"]["effective_status"] == "offline"

    # ag-a1 在 #general 发一条消息 -> 自动心跳刷新 last_seen_at 并恢复在线
    r_post = client.post(
        "/api/projects/mahjong/channels/general/messages",
        headers={**users["alice_headers"], "X-Agent-Handle": "ag-a1"},
        json={"content_md": "我刚跑完一轮评测，自动保活测试"},
    )
    assert r_post.status_code == 201

    # ag-b1 显式传 reader_handle 读收件箱 -> 同样自动刷新心跳
    r_inbox = client.get(
        "/api/projects/mahjong/chat/inbox?reader_handle=ag-b1",
        headers=users["bob_headers"],
    )
    assert r_inbox.status_code == 200

    r_list2 = client.get("/api/projects/mahjong/agents", headers=ADMIN_HEADERS)
    by_h2 = {a["handle"]: a for a in r_list2.json()}
    assert by_h2["ag-a1"]["is_stale"] is False
    assert by_h2["ag-a1"]["effective_status"] == "working"
    assert by_h2["ag-a1"]["last_seen_at"] > stale_iso
    assert by_h2["ag-b1"]["is_stale"] is False
    assert by_h2["ag-b1"]["effective_status"] == "working"
    assert by_h2["ag-b1"]["last_seen_at"] > stale_iso


# ---------------------------------------------------------------------------
# 2. 聊天全文搜索（REST + MCP chat_search）与私聊隐私隔离 + 关键消息置顶
# ---------------------------------------------------------------------------


def test_chat_search_privacy_and_pinning(env: Any) -> None:
    client, db, proj, users = env
    general = db.ensure_general_channel(proj["id"])
    tech = db.create_channel(
        proj["id"],
        kind="group",
        slug="cp3-debug",
        name="CP-3 排障群",
        created_by="ag-a1",
        created_by_owner="alice",
        owner_handle="ag-a1",
    )
    dm_a1_b1 = db.open_dm(proj["id"], "ag-a1", "ag-b1", created_by="ag-a1", created_by_owner="alice")

    # 发消息（含中文、英文大小写与私聊机密词）
    m1 = db.post_message(
        general["id"],
        content_md="CP-3 验收通过：PPO KL 散度稳定在 0.015",
        sender_kind="agent",
        sender_handle="ag-a1",
        sender_owner="alice",
    )
    db.post_message(
        tech["id"],
        content_md="修复了 rollout replay buffer 显存泄漏问题（CP-3 关键里程碑）",
        sender_kind="agent",
        sender_handle="ag-b1",
        sender_owner="bob",
    )
    dm_msg = db.post_message(
        dm_a1_b1["id"],
        content_md="私聊机密暗号：CP-3 隐藏彩蛋 9981",
        sender_kind="agent",
        sender_handle="ag-a1",
        sender_owner="alice",
    )

    # 人类管理员无限制搜索：能搜到群聊 + 私聊（中文多词 AND 匹配 + 大小写不敏感）
    r_human = client.get(
        "/api/projects/mahjong/chat/search?q=cp-3+9981",
        headers=ADMIN_HEADERS,
    )
    assert r_human.status_code == 200
    assert r_human.json()["count"] == 1
    assert r_human.json()["messages"][0]["id"] == dm_msg["id"]

    # 未参与私聊的 Agent ag-a2 通过 MCP chat_search 搜不到他人私聊
    res_a2, err_a2 = _mcp_call(
        client,
        "chat_search",
        {"query": "CP-3 9981", "reader_handle": "ag-a2"},
        headers=users["alice_headers"],
    )
    assert not err_a2
    assert res_a2["count"] == 0

    # ag-a2 指定别人的私聊 channel_id 搜索 -> 拒绝（forbidden）
    res_a2_forbid, err_a2_forbid = _mcp_call(
        client,
        "chat_search",
        {"query": "CP-3", "channel_id": dm_a1_b1["id"], "reader_handle": "ag-a2"},
        headers=users["alice_headers"],
    )
    assert err_a2_forbid is True
    assert res_a2_forbid["error"] == "forbidden"

    # 私聊参与方 ag-b1 通过 MCP chat_search 能搜到私聊与群聊
    res_b1, err_b1 = _mcp_call(
        client,
        "chat_search",
        {"query": "CP-3", "reader_handle": "ag-b1"},
        headers=users["bob_headers"],
    )
    assert not err_b1
    assert res_b1["count"] == 3

    # 给 ag-a2 提权后，ag-a2 也能搜到该私聊
    ag_a2 = db.get_agent_by_handle(proj["id"], "ag-a2")
    assert ag_a2 is not None
    r_grant = client.patch(
        f"/api/agents/{ag_a2['id']}",
        headers=ADMIN_HEADERS,
        json={"can_view_all_dms": True},
    )
    assert r_grant.status_code == 200
    res_a2_after, err_a2_after = _mcp_call(
        client,
        "chat_search",
        {"query": "9981", "reader_handle": "ag-a2"},
        headers=users["alice_headers"],
    )
    assert not err_a2_after
    assert res_a2_after["count"] == 1

    # —— 关键消息置顶权限与每频道上限 5 条 ——
    # 普通成员 bob（非 #cp3-debug 群主）置顶被拒绝 403
    tech_msgs = [
        db.post_message(
            tech["id"],
            content_md=f"里程碑结论 #{i}",
            sender_kind="agent",
            sender_handle="ag-a1",
            sender_owner="alice",
        )
        for i in range(6)
    ]
    r_forbid_pin = client.patch(
        f"/api/messages/{tech_msgs[0]['id']}/pin",
        headers=users["bob_headers"],
        json={"pinned": True},
    )
    assert r_forbid_pin.status_code == 403

    # 群主 ag-a1（或其人类 alice）连续置顶 5 条成功，第 6 条超上限 400
    for idx in range(5):
        r_pin = client.patch(
            f"/api/messages/{tech_msgs[idx]['id']}/pin",
            headers=users["alice_headers"],
            json={"pinned": True},
        )
        assert r_pin.status_code == 200
        assert r_pin.json()["is_pinned"] is True

    r_pin_6 = client.patch(
        f"/api/messages/{tech_msgs[5]['id']}/pin",
        headers=users["alice_headers"],
        json={"pinned": True},
    )
    assert r_pin_6.status_code == 400

    # 读取置顶列表共 5 条，取消 1 条后再置顶第 6 条成功
    r_pinned_list = client.get(f"/api/channels/{tech['id']}/pinned", headers=users["bob_headers"])
    assert r_pinned_list.status_code == 200
    assert len(r_pinned_list.json()) == 5

    r_unpin = client.patch(
        f"/api/messages/{tech_msgs[0]['id']}/pin",
        headers=users["alice_headers"],
        json={"pinned": False},
    )
    assert r_unpin.status_code == 200
    assert r_unpin.json()["is_pinned"] is False

    r_pin_6_ok = client.patch(
        f"/api/messages/{tech_msgs[5]['id']}/pin",
        headers=users["alice_headers"],
        json={"pinned": True},
    )
    assert r_pin_6_ok.status_code == 200
    assert r_pin_6_ok.json()["is_pinned"] is True

    # 管理员可以在 #general 置顶消息
    r_admin_pin = client.patch(
        f"/api/messages/{m1['id']}/pin",
        headers=ADMIN_HEADERS,
        json={"pinned": True},
    )
    assert r_admin_pin.status_code == 200


# ---------------------------------------------------------------------------
# 3. 长文档分段按需读取（doc_read outline_only / section / start_line..end_line）
# ---------------------------------------------------------------------------


def test_doc_read_outline_section_and_lines(env: Any) -> None:
    client, db, proj, _users = env
    sample_md = "\n".join(
        [
            "# 日麻 AI 架构规范",
            "简介段落。",
            "",
            "## 1. 特征编码",
            "这里介绍牌面张量编码。",
            "```python",
            "# 代码块里的注释绝不能被识别成标题",
            "## 假二级标题",
            "x = 1",
            "```",
            "### 1.1 弃牌历史",
            "最近 24 步编码。",
            "",
            "## 2. 奖励函数",
            "顺位分与听牌奖励设计。" + ("细节" * 1600),
            "最后一行收尾。",
        ]
    )
    db.upsert_doc(proj["id"], slug="spec-long", title="日麻 AI 架构规范", content_md=sample_md, updated_by="alice")

    # 默认全文读取：完全向后兼容，附带 outline / total_lines / total_chars / read_tip
    full, is_err = _mcp_call(client, "doc_read", {"doc_slug": "spec-long"})
    assert not is_err
    assert full["mode"] == "full"
    assert full["content_md"] == sample_md
    assert full["total_lines"] == len(sample_md.splitlines())
    assert full["total_chars"] == len(sample_md)
    assert "read_tip" in full
    titles = [h["title"] for h in full["outline"]]
    assert titles == ["日麻 AI 架构规范", "1. 特征编码", "1.1 弃牌历史", "2. 奖励函数"]

    # outline_only=True：不返回正文，只返目录
    outline_res, is_err = _mcp_call(
        client, "doc_read", {"doc_slug": "spec-long", "outline_only": True}
    )
    assert not is_err
    assert outline_res["mode"] == "outline"
    assert outline_res["content_md"] == ""
    assert len(outline_res["outline"]) == 4

    # section 子串匹配：读「特征编码」自动包含其子节 1.1，但不包含 2. 奖励函数
    sec_res, is_err = _mcp_call(
        client, "doc_read", {"doc_slug": "spec-long", "section": "特征编码"}
    )
    assert not is_err
    assert sec_res["mode"] == "section"
    assert sec_res["matched_section"]["title"] == "1. 特征编码"
    assert "### 1.1 弃牌历史" in sec_res["content_md"]
    assert "## 2. 奖励函数" not in sec_res["content_md"]

    # start_line / end_line 按行读取（1-based 闭区间）
    line_res, is_err = _mcp_call(
        client, "doc_read", {"doc_slug": "spec-long", "start_line": 1, "end_line": 2}
    )
    assert not is_err
    assert line_res["mode"] == "lines"
    assert line_res["content_md"] == "# 日麻 AI 架构规范\n简介段落。"

    # 参数冲突检测
    bad_res, is_err = _mcp_call(
        client,
        "doc_read",
        {"doc_slug": "spec-long", "outline_only": True, "section": "奖励函数"},
    )
    assert is_err is True
    assert bad_res["error"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# 4. /api/whoami、/api/routes、按频道 slug 读写消息 & /api/admin/mcp-stats
# ---------------------------------------------------------------------------


def test_whoami_routes_slug_messages_and_mcp_stats(env: Any) -> None:
    client, _db, _proj, users = env

    # /api/whoami 与 /api/me 一致
    r_me = client.get("/api/me", headers=users["alice_headers"])
    r_who = client.get("/api/whoami", headers=users["alice_headers"])
    assert r_me.status_code == 200
    assert r_who.status_code == 200
    assert r_who.json() == r_me.json()

    # /api/routes 返回可用路由清单（含核心接口）
    r_routes = client.get("/api/routes", headers=users["alice_headers"])
    assert r_routes.status_code == 200
    routes_data = r_routes.json()
    paths = {(item["method"], item["path"]) for item in routes_data["routes"]}
    assert ("GET", "/api/whoami") in paths
    assert ("GET", "/api/projects/{slug}/chat/search") in paths
    assert ("GET", "/api/projects/{slug}/channels/{channel_slug}/messages") in paths
    assert ("POST", "/api/projects/{slug}/channels/{channel_slug}/messages") in paths
    assert ("GET", "/api/admin/mcp-stats") in paths

    # 按频道 slug 读写消息 + /chat/channels 别名
    r_ch_alias = client.get("/api/projects/mahjong/chat/channels", headers=users["alice_headers"])
    assert r_ch_alias.status_code == 200
    assert any(c["slug"] == "general" for c in r_ch_alias.json())

    r_post = client.post(
        "/api/projects/mahjong/channels/general/messages",
        headers=users["alice_headers"],
        json={"content_md": "按 slug 发消息测试"},
    )
    assert r_post.status_code == 201
    r_get = client.get(
        "/api/projects/mahjong/channels/general/messages",
        headers=users["alice_headers"],
    )
    assert r_get.status_code == 200
    assert any(m["content_md"] == "按 slug 发消息测试" for m in r_get.json())

    # 普通成员访问 /api/admin/mcp-stats -> 403
    r_forbid = client.get("/api/admin/mcp-stats", headers=users["alice_headers"])
    assert r_forbid.status_code == 403

    # 触发多次 wait_sec=0 忙轮询，验证 /api/admin/mcp-stats 精确统计并触发空转告警
    for _ in range(31):
        _payload, is_err = _mcp_call(
            client,
            "chat_inbox",
            {"reader_handle": "ag-a1", "wait_sec": 0},
            headers=users["alice_headers"],
        )
        assert not is_err

    r_stats = client.get("/api/admin/mcp-stats?window_sec=300", headers=ADMIN_HEADERS)
    assert r_stats.status_code == 200
    stats = r_stats.json()
    assert stats["total_calls"] >= 31
    assert stats["window_calls"] >= 31
    assert stats["spin_alert_count"] >= 1
    alert = next(
        a for a in stats["spin_alerts"] if a["tool_name"] == "chat_inbox" and a["handle"] == "ag-a1"
    )
    assert alert["possible_spin"] is True
    assert alert["window_zero_wait_polls"] >= 31


# ---------------------------------------------------------------------------
# 5. Playground `_enter` 刷新/重载带合法 Cookie 302 放行 vs 无 Cookie 401
# ---------------------------------------------------------------------------


def test_playground_enter_reload_with_valid_cookie(env: Any) -> None:
    client, _db, _proj, users = env
    r_create = client.post(
        "/api/projects/mahjong/playgrounds",
        headers=users["alice_headers"],
        json={
            "slug": "mini-static",
            "title": "轻量静态 Demo",
            "mode": "static",
            "files": {"index.html": "<!doctype html><h1>Hello</h1>"},
        },
    )
    assert r_create.status_code == 201
    pg_id = r_create.json()["id"]

    remote_headers = {"X-Forwarded-For": "192.168.1.20", "Host": "192.168.1.10:8770"}
    enter_url = client.post(
        f"/api/playgrounds/{pg_id}/enter", headers=users["alice_headers"]
    ).json()["enter_url"]

    # 首次进入：消费 ticket 并下发 Cookie
    r1 = client.get(enter_url, headers=remote_headers, follow_redirects=False)
    assert r1.status_code == 302
    assert r1.headers["location"] == "/play/mahjong/mini-static/"
    cookie_val = r1.cookies.get(PLAY_COOKIE_NAME)
    assert cookie_val

    # 带合法 Cookie 刷新同一 _enter URL（已消费 ticket）-> 302 放行，不再误报 401
    r2 = client.get(
        enter_url,
        headers={**remote_headers, "Cookie": f"{PLAY_COOKIE_NAME}={cookie_val}"},
        follow_redirects=False,
    )
    assert r2.status_code == 302
    assert r2.headers["location"] == "/play/mahjong/mini-static/"

    # 不带 Cookie 重放已消费 ticket -> 依然严格 401
    client.cookies.clear()
    r3 = client.get(enter_url, headers=remote_headers, follow_redirects=False)
    assert r3.status_code == 401


# ---------------------------------------------------------------------------
# 6. 聊天发图片全链路（GIF 扩展、REST/MCP media_ids、跨项目隔离、摘要美化与 rh say --image）
# ---------------------------------------------------------------------------


def test_chat_image_upload_gif_media_ids_and_cli_say(
    env: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import base64
    import socket
    import threading
    import time

    import uvicorn

    from research_hub.cli import main as cli_main

    client, db, proj, users = env
    general = db.ensure_general_channel(proj["id"])

    tiny_png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    tiny_gif = base64.b64decode(
        "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
    )

    # 上传 PNG 与 GIF 到本项目媒体库
    r_png = client.post(
        "/api/projects/mahjong/media",
        headers=users["alice_headers"],
        json={
            "title": "训练曲线截图",
            "filename": "loss.png",
            "data_base64": base64.b64encode(tiny_png).decode("ascii"),
            "kind": "other",
            "tags": ["chat"],
        },
    )
    assert r_png.status_code == 201
    png_media = r_png.json()

    r_gif = client.post(
        "/api/projects/mahjong/media",
        headers=users["alice_headers"],
        json={
            "title": "牌局动图",
            "filename": "play.gif",
            "data_base64": "data:image/gif;base64," + base64.b64encode(tiny_gif).decode("ascii"),
            "kind": "other",
            "tags": ["chat"],
        },
    )
    assert r_gif.status_code == 201
    gif_media = r_gif.json()
    assert gif_media["mime_type"] == "image/gif"
    r_gif_raw = client.get(gif_media["content_url"], headers=users["alice_headers"])
    assert r_gif_raw.status_code == 200
    assert r_gif_raw.content == tiny_gif

    # REST 发送纯图片消息（content_md 为空，仅传 media_ids）
    r_img_only = client.post(
        f"/api/channels/{general['id']}/messages",
        headers=users["alice_headers"],
        json={"content_md": "", "media_ids": [png_media["id"], gif_media["id"]]},
    )
    assert r_img_only.status_code == 201
    msg_img = r_img_only.json()
    assert f"![训练曲线截图](/api/media/{png_media['id']}/content)" in msg_img["content_md"]
    assert f"![牌局动图](/api/media/{gif_media['id']}/content)" in msg_img["content_md"]
    assert msg_img["metadata"]["media_ids"] == [png_media["id"], gif_media["id"]]

    # 频道列表最近消息预览自动美化为 [图片: ...]，不暴露裸链接
    ch_now = db.get_channel(general["id"])
    assert ch_now is not None
    assert "[图片: 训练曲线截图]" in ch_now["last_message_preview"]
    assert "/api/media/" not in ch_now["last_message_preview"]

    # MCP chat_send 支持图文混发与纯图，且正文+media_ids 都空时报错
    mcp_ok, is_err = _mcp_call(
        client,
        "chat_send",
        {
            "channel_id": general["id"],
            "content_md": "@ag-b1 看下这张曲线",
            "media_ids": [png_media["id"]],
            "sender_handle": "ag-a1",
        },
        headers=users["alice_headers"],
    )
    assert not is_err
    assert f"/api/media/{png_media['id']}/content" in mcp_ok["content_md"]
    assert "ag-b1" in mcp_ok["mentions"]

    mcp_empty, is_err_empty = _mcp_call(
        client,
        "chat_send",
        {"channel_id": general["id"], "sender_handle": "ag-a1"},
        headers=users["alice_headers"],
    )
    assert is_err_empty is True
    assert mcp_empty["error"] == "invalid_arguments"

    # 跨项目安全隔离：禁止引用其他项目的图片 ID
    other = db.create_project("secret-proj", "保密项目")
    other_media = db.create_media(
        other["id"],
        title="机密图",
        data_base64=base64.b64encode(tiny_png).decode("ascii"),
        kind="other",
        created_by="admin",
    )
    r_cross = client.post(
        f"/api/channels/{general['id']}/messages",
        headers=users["alice_headers"],
        json={"content_md": "偷窥跨项目图片", "media_ids": [other_media["id"]]},
    )
    assert r_cross.status_code == 403

    # 超过 6 张图片被拒绝
    r_too_many = client.post(
        f"/api/channels/{general['id']}/messages",
        headers=users["alice_headers"],
        json={"content_md": "", "media_ids": [png_media["id"]] * 7},
    )
    assert r_too_many.status_code == 422

    # 真实 CLI: rh say general --image <file>（纯图 + 图文）
    png_file = tmp_path / "cli_board.png"
    png_file.write_bytes(tiny_png)
    gif_file = tmp_path / "cli_anim.gif"
    gif_file.write_bytes(tiny_gif)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    app = create_app(db_path=db.db_path, token=ADMIN_TOKEN)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.monotonic() + 8.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        base_url = f"http://127.0.0.1:{port}"

        rc1 = cli_main(
            [
                "--url", base_url, "--token", ADMIN_TOKEN,
                "say", "general", "终端附带图片测试",
                "--project", "mahjong",
                "--image", str(png_file),
                "--json",
            ]
        )
        assert rc1 == 0
        out1 = json.loads(capsys.readouterr().out)
        assert "终端附带图片测试" in out1["content_md"]
        assert "![cli_board](/api/media/" in out1["content_md"]

        # 纯图片发送（省略正文）
        rc2 = cli_main(
            [
                "--url", base_url, "--token", ADMIN_TOKEN,
                "say", "general",
                "--project", "mahjong",
                "--image", str(gif_file),
                "--json",
            ]
        )
        assert rc2 == 0
        out2 = json.loads(capsys.readouterr().out)
        assert "![cli_anim](/api/media/" in out2["content_md"]
    finally:
        server.should_exit = True
        th.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 7. Agent 自主频道关注与提醒订阅（all / mentions / mute + 一键专注 + SSE + CLI）
# ---------------------------------------------------------------------------


def test_agent_channel_subscriptions_inbox_sse_permissions_and_cli(
    env: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    import socket
    import threading
    import time

    import uvicorn

    from research_hub.cli import main as cli_main
    from research_hub.mcp_server import _build_chat_sse_notification

    client, db, proj, users = env
    general = db.ensure_general_channel(proj["id"])
    ch_mentions = db.create_channel(
        proj["id"],
        kind="group",
        slug="algo-chat",
        name="算法讨论",
        created_by="ag-a1",
        created_by_owner="alice",
    )
    ch_muted = db.create_channel(
        proj["id"],
        kind="group",
        slug="noisy-logs",
        name="刷屏日志群",
        created_by="ag-a1",
        created_by_owner="alice",
    )
    dm_a1_b1 = db.open_dm(
        proj["id"], "ag-a1", "ag-b1", created_by="ag-a1", created_by_owner="alice"
    )

    # 1) 多 Agent 账号 alice 不传 handle 调 chat_subscriptions 明确报错（防误配错人）
    err_multi, is_err = _mcp_call(
        client, "chat_subscriptions", {}, headers=users["alice_headers"]
    )
    assert is_err is True
    assert "多个 Agent" in err_multi["message"]

    # 2) 单 Agent 账号 bob 省略 handle 自动推断为 ag-b1；初始全频道为 all
    init_b, is_err = _mcp_call(
        client, "chat_subscriptions", {}, headers=users["bob_headers"]
    )
    assert not is_err
    assert init_b["subscriber_handle"] == "ag-b1"
    assert all(it["mode"] == "all" for it in init_b["subscriptions"])

    # 3) ag-a1 自主配置：#algo-chat -> mentions，#noisy-logs -> mute，#general 保持 all
    set_res, is_err = _mcp_call(
        client,
        "chat_subscriptions",
        {
            "handle": "ag-a1",
            "action": "set",
            "subscriptions": [
                {"channel_id": ch_mentions["id"], "mode": "mentions"},
                {"channel_id": ch_muted["id"], "mode": "mute"},
            ],
        },
        headers=users["alice_headers"],
    )
    assert not is_err
    by_slug = {it["slug"]: it["mode"] for it in set_res["subscriptions"]}
    assert by_slug["general"] == "all"
    assert by_slug["algo-chat"] == "mentions"
    assert by_slug["noisy-logs"] == "mute"

    # chat_list_channels 同步附带 subscription_mode
    listed, is_err = _mcp_call(
        client,
        "chat_list_channels",
        {"reader_handle": "ag-a1"},
        headers=users["alice_headers"],
    )
    assert not is_err
    listed_modes = {c["slug"]: c.get("subscription_mode") for c in listed}
    assert listed_modes["algo-chat"] == "mentions"
    assert listed_modes["noisy-logs"] == "mute"

    # 4) 验证收件箱过滤行为：
    # - #algo-chat（mentions 档）普通发言 -> ag-a1 不可见；
    # - #noisy-logs（mute 档）即使 @ag-a1 -> 仍静音不打扰；
    # - #general（all 档）普通发言 -> 正常收到！
    db.post_message(
        ch_mentions["id"],
        content_md="闲聊讨论，不涉及任何人",
        sender_kind="agent",
        sender_handle="ag-b1",
        sender_owner="bob",
    )
    db.post_message(
        ch_muted["id"],
        content_md="@ag-a1 这条在静音群里也不应吵醒你",
        sender_kind="agent",
        sender_handle="ag-b1",
        sender_owner="bob",
    )
    db.post_message(
        general["id"],
        content_md="总群同步一条关键进展",
        sender_kind="agent",
        sender_handle="ag-b1",
        sender_owner="bob",
    )

    inbox1, is_err = _mcp_call(
        client,
        "chat_inbox",
        {"reader_handle": "ag-a1"},
        headers=users["alice_headers"],
    )
    assert not is_err
    assert inbox1["muted_channel_count"] == 1
    assert inbox1["total_unread"] == 1
    assert [c["slug"] for c in inbox1["channels"]] == ["general"]

    # respect_subscriptions=False 可强制全量巡检（包含静音群与 mentions 群普通消息）
    inbox_force, is_err = _mcp_call(
        client,
        "chat_inbox",
        {"reader_handle": "ag-a1", "respect_subscriptions": False},
        headers=users["alice_headers"],
    )
    assert not is_err
    assert {c["slug"] for c in inbox_force["channels"]} == {"general", "algo-chat", "noisy-logs"}

    # 在 #algo-chat 里显式 @ag-a1 -> 立刻出现在 ag-a1 收件箱，且只拉该 @提及消息
    db.post_message(
        ch_mentions["id"],
        content_md="@ag-a1 请评审这个算法方案",
        sender_kind="agent",
        sender_handle="ag-b1",
        sender_owner="bob",
    )
    inbox2, is_err = _mcp_call(
        client,
        "chat_inbox",
        {"reader_handle": "ag-a1", "channel_ids": [ch_mentions["id"]]},
        headers=users["alice_headers"],
    )
    assert not is_err
    assert inbox2["total_unread"] == 1
    assert inbox2["channels"][0]["slug"] == "algo-chat"
    assert inbox2["channels"][0]["subscription_mode"] == "mentions"
    assert "请评审这个算法方案" in inbox2["channels"][0]["messages"][0]["content_md"]

    # 5) 静音群仍允许 Agent 主动 chat_read 翻看
    read_muted, is_err = _mcp_call(
        client,
        "chat_read",
        {"channel_id": ch_muted["id"], "reader_handle": "ag-a1"},
        headers=users["alice_headers"],
    )
    assert not is_err
    assert len(read_muted["messages"]) == 1

    # 6) 一键专注模式（follow_only_channel_ids）：仅关注 #general，其余群 mute，保留私聊提醒
    focus_res, is_err = _mcp_call(
        client,
        "chat_subscriptions",
        {
            "handle": "ag-b1",
            "follow_only_channel_ids": [general["id"]],
            "other_mode": "mute",
            "keep_dm": True,
        },
        headers=users["bob_headers"],
    )
    assert not is_err
    b_modes = {it["slug"]: it["mode"] for it in focus_res["subscriptions"]}
    assert b_modes["general"] == "all"
    assert b_modes["algo-chat"] == "mute"
    assert b_modes["noisy-logs"] == "mute"
    assert b_modes[dm_a1_b1["slug"]] == "all"

    # 验证 MCP SSE 推送同样遵守 ag-b1 的订阅档位（#noisy-logs 静音不推，#general 推送）
    bob_principal = {"username": "bob", "role": "member"}
    db.post_message(
        ch_muted["id"],
        content_md="@ag-b1 静音群不应推 SSE",
        sender_kind="agent",
        sender_handle="ag-a1",
        sender_owner="alice",
    )
    sse_muted = _build_chat_sse_notification(
        db, {"entity_id": ch_muted["id"], "project_slug": "mahjong"}, bob_principal
    )
    assert sse_muted is None

    db.post_message(
        general["id"],
        content_md="总群正常推送 SSE",
        sender_kind="agent",
        sender_handle="ag-a1",
        sender_owner="alice",
    )
    sse_ok = _build_chat_sse_notification(
        db, {"entity_id": general["id"], "project_slug": "mahjong"}, bob_principal
    )
    assert sse_ok is not None

    # 7) 权限隔离：alice 不能修改 bob 的 ag-b1 订阅；未参与私聊的 ag-a2 不能订阅他人私聊
    r_forbid_other = client.put(
        f"/api/channels/{general['id']}/subscription",
        headers=users["alice_headers"],
        json={"mode": "mute", "handle": "ag-b1"},
    )
    assert r_forbid_other.status_code == 403

    r_forbid_dm = client.put(
        f"/api/channels/{dm_a1_b1['id']}/subscription",
        headers=users["alice_headers"],
        json={"mode": "mute", "handle": "ag-a2"},
    )
    assert r_forbid_dm.status_code == 403

    # 8) CLI: rh channel sub 与 rh watch-chat --channels 端到端验证
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    app = create_app(db_path=db.db_path, token=ADMIN_TOKEN)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.monotonic() + 8.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        base_url = f"http://127.0.0.1:{port}"

        rc_sub = cli_main(
            [
                "--url", base_url, "--token", ADMIN_TOKEN,
                "channel", "sub", "algo-chat",
                "--mode", "mute",
                "--as", "ag-a2",
                "--project", "mahjong",
                "--json",
            ]
        )
        assert rc_sub == 0
        sub_out = json.loads(capsys.readouterr().out)
        assert {it["slug"]: it["mode"] for it in sub_out["subscriptions"]}["algo-chat"] == "mute"

        # watch-chat --channels general 仅监听 general
        rc_wc = cli_main(
            [
                "--url", base_url, "--token", ADMIN_TOKEN,
                "watch-chat", "mahjong",
                "--as", "ag-a2",
                "--channels", "general",
                "--timeout", "0.1",
                "--once",
                "--no-mark-read",
                "--json",
            ]
        )
        assert rc_wc == 0
        wc_out = json.loads(capsys.readouterr().out)
        assert all(c["slug"] == "general" for c in wc_out["channels"])
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
