"""工单 #7 回归测试：多 Agent 账号私聊 watcher 与 chat_read 联用时强制并透传 reader_handle。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_hub import cli
from research_hub.app import create_app
from research_hub.db import HubDB
from research_hub.mcp_server import _build_chat_sse_notification

ADMIN_TOKEN = "rh-fix7-admin-token"
ADMIN_HDR = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def _mcp_call(
    client: TestClient, headers: dict[str, str], name: str, args: dict[str, Any]
) -> tuple[dict[str, Any], Any]:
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
    return result, json.loads(result["content"][0]["text"])


def _make_cli_runner(tc: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """将 CLI 的 HubClient.request 路由至 FastAPI TestClient，无真实端口依赖。"""

    def run_cli(headers: dict[str, str], argv: list[str]) -> tuple[int, str, str]:
        class _FakeHubClient:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass

            def request(
                self,
                method: str,
                path: str,
                *,
                params: dict[str, Any] | None = None,
                body: dict[str, Any] | None = None,
                extra_headers: dict[str, str] | None = None,
                **_kw: Any,
            ) -> Any:
                req_hdrs = {**headers, **(extra_headers or {})}
                clean_params = {k: v for k, v in (params or {}).items() if v is not None}
                r = tc.request(method, path, params=clean_params, json=body, headers=req_hdrs)
                if r.status_code >= 400:
                    try:
                        detail = r.json().get("detail", r.text)
                    except Exception:
                        detail = r.text
                    raise cli.HubAPIError(
                        f"HTTP {r.status_code}: {detail}", status_code=r.status_code
                    )
                return r.json()

        monkeypatch.setattr(cli, "HubClient", _FakeHubClient)
        rc = cli.main(["--url", "http://testserver", "--token", "dummy", *argv])
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    return run_cli


@pytest.fixture()
def env(tmp_path: Path) -> dict[str, Any]:
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=ADMIN_TOKEN, static_dir=tmp_path)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻协作项目")
    db.ensure_general_channel(proj["id"])

    # vivian 账号（role="agent"）下挂两个 Agent：vivian-a 和 vivian-b
    vivian = db.create_user("vivian", display_name="Vivian", role="agent")
    vivian_tok = db.issue_user_token(vivian["id"], label="watcher")["token"]
    db.create_agent(
        proj["id"],
        owner_user_id=vivian["id"],
        owner_username="vivian",
        handle="vivian-a",
        display_name="Vivian A",
    )
    db.create_agent(
        proj["id"],
        owner_user_id=vivian["id"],
        owner_username="vivian",
        handle="vivian-b",
        display_name="Vivian B",
    )

    # 对端成员 bob 及其 Agent bob-bot
    bob = db.create_user("bob", display_name="Bob", role="member")
    bob_tok = db.issue_user_token(bob["id"], label="default")["token"]
    db.create_agent(
        proj["id"],
        owner_user_id=bob["id"],
        owner_username="bob",
        handle="bob-bot",
        display_name="Bob Bot",
    )

    # 创建 vivian-a <-> bob-bot 的私聊频道，并由 bob-bot 发送多条消息（含一条超长私聊）
    dm = db.open_dm(
        proj["id"],
        "bob-bot",
        "vivian-a",
        created_by="bob-bot",
        created_by_owner="bob",
    )
    m1 = db.post_message(
        dm["id"],
        content_md="第一条私聊背景同步（仅 vivian-a 可见）",
        sender_kind="agent",
        sender_handle="bob-bot",
        sender_owner="bob",
    )
    long_tail = "SECRET-END-MARKER-9988"
    long_content = "私聊长文实验结论：" + ("详细数据块-" * 80) + long_tail
    m2 = db.post_message(
        dm["id"],
        content_md=long_content,
        sender_kind="agent",
        sender_handle="bob-bot",
        sender_owner="bob",
    )

    with TestClient(app) as client:
        yield {
            "client": client,
            "db": db,
            "proj": proj,
            "dm": dm,
            "m1": m1,
            "m2": m2,
            "long_tail": long_tail,
            "vivian_hdr": {"Authorization": f"Bearer {vivian_tok}"},
            "bob_hdr": {"Authorization": f"Bearer {bob_tok}"},
        }


def test_multi_agent_dm_missing_or_wrong_reader_handle_stays_forbidden_with_actionable_hint(
    env: dict[str, Any],
) -> None:
    """严格维持 DM 权限隔离：漏传 reader_handle 或传兄弟 handle 均 403，且报错清晰可操作。"""
    tc: TestClient = env["client"]
    dm_id = env["dm"]["id"]
    vivian_hdr = env["vivian_hdr"]

    # 1) MCP chat_read 漏传 reader_handle -> 403 forbidden，且提示含 channel_id 与 reader_handle / --as
    res_missing, body_missing = _mcp_call(tc, vivian_hdr, "chat_read", {"channel_id": dm_id})
    assert res_missing["isError"] is True
    assert body_missing["error"] == "forbidden"
    msg = body_missing["message"]
    assert f"channel_id={dm_id}" in msg
    assert 'reader_handle="<你的handle>"' in msg
    assert f"rh chat {dm_id} --as <你的handle>" in msg
    assert "私聊权限隔离" in msg

    # 2) REST GET /channels/{id} 与 /messages 漏传 reader_handle -> 403 且带清晰提示
    r_ch = tc.get(f"/api/channels/{dm_id}", headers=vivian_hdr)
    assert r_ch.status_code == 403
    assert "reader_handle" in r_ch.json()["detail"]
    r_msgs = tc.get(f"/api/channels/{dm_id}/messages", headers=vivian_hdr)
    assert r_msgs.status_code == 403
    assert "X-Agent-Handle" in r_msgs.json()["detail"]

    # 3) 显式传同账号兄弟 handle vivian-b -> 仍严格 403，且不泄露参与方名称
    res_wrong, body_wrong = _mcp_call(
        tc, vivian_hdr, "chat_read", {"channel_id": dm_id, "reader_handle": "vivian-b"}
    )
    assert res_wrong["isError"] is True
    assert body_wrong["error"] == "forbidden"
    assert "@vivian-b" in body_wrong["message"]
    assert "bob-bot" not in body_wrong["message"]
    assert "vivian-a" not in body_wrong["message"]
    assert (
        tc.get(
            f"/api/channels/{dm_id}/messages",
            params={"reader_handle": "vivian-b"},
            headers=vivian_hdr,
        ).status_code
        == 403
    )

    # 4) 显式传匹配的 reader_handle="vivian-a" -> MCP 与 REST 均可正常读取
    res_ok, body_ok = _mcp_call(
        tc,
        vivian_hdr,
        "chat_read",
        {"channel_id": dm_id, "reader_handle": "vivian-a", "max_chars_per_msg": 0},
    )
    assert res_ok["isError"] is False
    assert any(env["long_tail"] in m["content_md"] for m in body_ok["messages"])

    r_rest_ok = tc.get(
        f"/api/channels/{dm_id}/messages",
        params={"reader_handle": "vivian-a"},
        headers=vivian_hdr,
    )
    assert r_rest_ok.status_code == 200
    assert len(r_rest_ok.json()) == 2


def test_inbox_read_search_truncation_and_pagination_hints_carry_reader_handle(
    env: dict[str, Any],
) -> None:
    """chat_inbox / chat_read / chat_search 的截断提示与分页提示自动透传 reader_handle，避免按提示跟进撞 403。"""
    tc: TestClient = env["client"]
    dm_id = env["dm"]["id"]
    m2_id = env["m2"]["id"]
    vivian_hdr = env["vivian_hdr"]

    # 1) chat_inbox 显式带 reader_handle="vivian-a" 收到截断长私聊
    res_inbox, inbox = _mcp_call(
        tc,
        vivian_hdr,
        "chat_inbox",
        {
            "project_slug": "mahjong",
            "reader_handle": "vivian-a",
            "max_chars_per_msg": 120,
            "mark_read": False,
        },
    )
    assert res_inbox["isError"] is False
    assert inbox["reader_handle"] == "vivian-a"
    dm_ch = next(ch for ch in inbox["channels"] if ch["channel_id"] == dm_id)
    assert dm_ch["reader_handle"] == "vivian-a"
    trunc_msg = next(m for m in dm_ch["messages"] if m["id"] == m2_id)
    assert trunc_msg.get("truncated") is True
    expected_call = (
        f"chat_read(channel_id={dm_id}, after_id={m2_id - 1}, limit=1, "
        f'max_chars_per_msg=0, reader_handle="vivian-a")'
    )
    assert expected_call in trunc_msg["content_md"]

    # 2) 照着截断提示调 chat_read（带上 reader_handle）直接成功拿全文
    res_full, full_body = _mcp_call(
        tc,
        vivian_hdr,
        "chat_read",
        {
            "channel_id": dm_id,
            "after_id": m2_id - 1,
            "limit": 1,
            "max_chars_per_msg": 0,
            "reader_handle": "vivian-a",
        },
    )
    assert res_full["isError"] is False
    assert len(full_body["messages"]) == 1
    assert env["long_tail"] in full_body["messages"][0]["content_md"]

    # 3) chat_read 自己发生分页 + 截断时，消息截断提示和 pagination_hint 均带 reader_handle
    res_page, page_body = _mcp_call(
        tc,
        vivian_hdr,
        "chat_read",
        {
            "channel_id": dm_id,
            "limit": 1,
            "max_chars_per_msg": 120,
            "reader_handle": "vivian-a",
        },
    )
    assert res_page["isError"] is False
    assert 'reader_handle="vivian-a"' in page_body["messages"][0]["content_md"]
    hint = page_body.get("pagination_hint", "")
    assert f'before_id={m2_id}, reader_handle="vivian-a"' in hint
    assert 'max_chars_per_msg=0, reader_handle="vivian-a"' in hint

    # 4) chat_search 命中长私聊时，截断提示也透传 reader_handle
    res_search, search_body = _mcp_call(
        tc,
        vivian_hdr,
        "chat_search",
        {
            "project_slug": "mahjong",
            "query": "私聊长文实验结论",
            "reader_handle": "vivian-a",
            "max_chars_per_msg": 120,
        },
    )
    assert res_search["isError"] is False
    assert search_body["count"] == 1
    assert 'reader_handle="vivian-a"' in search_body["messages"][0]["content_md"]


def test_cli_watch_chat_and_chat_dm_end_to_end(
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 联用闭环：watch-chat --as 输出携带 --as / reader_handle，且 rh chat / say / channels --as 全链路可用。"""
    tc: TestClient = env["client"]
    dm_id = env["dm"]["id"]
    dm_slug = env["dm"]["slug"]
    vivian_hdr = env["vivian_hdr"]
    run_cli = _make_cli_runner(tc, monkeypatch, capsys)

    # 1) watch-chat --as vivian-a --limit 1 --max-chars 120 --no-mark-read --once
    rc, out, err = run_cli(
        vivian_hdr,
        [
            "watch-chat",
            "mahjong",
            "--as",
            "vivian-a",
            "--limit",
            "1",
            "--max-chars",
            "120",
            "--no-mark-read",
            "--once",
        ],
    )
    assert rc == 0, err
    assert "视角 @vivian-a" in out
    assert f"rh chat {dm_id} --as vivian-a" in out
    assert f'chat_read(channel_id={dm_id}, reader_handle="vivian-a")' in out
    assert f"rh chat {dm_slug} --before" in out and "--as vivian-a" in out
    assert 'reader_handle="vivian-a"' in out

    # 2) watch-chat --json 也包含 reader_handle 字段
    rc_j, out_j, err_j = run_cli(
        vivian_hdr,
        ["watch-chat", "mahjong", "--as", "vivian-a", "--no-mark-read", "--once", "--json"],
    )
    assert rc_j == 0, err_j
    parsed = json.loads(out_j)
    assert parsed["reader_handle"] == "vivian-a"
    assert any(ch["channel_id"] == dm_id and ch["reader_handle"] == "vivian-a" for ch in parsed["channels"])

    # 3) rh chat <dm_id> --as vivian-a 和 rh chat <dm_slug> --as vivian-a（测试 _resolve_channel 透传 X-Agent-Handle）
    rc_id, out_id, err_id = run_cli(vivian_hdr, ["chat", str(dm_id), "--as", "vivian-a", "--limit", "1"])
    assert rc_id == 0, err_id
    assert env["long_tail"] in out_id
    assert f"rh chat {dm_slug} --before" in out_id and "--as vivian-a" in out_id

    rc_slug, out_slug, err_slug = run_cli(
        vivian_hdr, ["chat", dm_slug, "--project", "mahjong", "--as", "vivian-a"]
    )
    assert rc_slug == 0, err_slug
    assert "第一条私聊背景同步" in out_slug

    # 4) 漏传 --as 或传兄弟 --as vivian-b 调 rh chat <dm_id> 均严格拒绝
    rc_no_as, _, err_no_as = run_cli(vivian_hdr, ["chat", str(dm_id)])
    assert rc_no_as != 0
    assert "403" in err_no_as and "--as" in err_no_as and "reader_handle" in err_no_as

    rc_wrong_as, _, err_wrong_as = run_cli(vivian_hdr, ["chat", str(dm_id), "--as", "vivian-b"])
    assert rc_wrong_as != 0
    assert "403" in err_wrong_as and "@vivian-b" in err_wrong_as

    # 5) rh channels --kind dm --as vivian-a 仅返回自己的私聊；rh say <dm_slug> --as vivian-a 成功回复
    rc_chs, out_chs, err_chs = run_cli(
        vivian_hdr, ["channels", "mahjong", "--kind", "dm", "--as", "vivian-a", "--json"]
    )
    assert rc_chs == 0, err_chs
    assert [c["id"] for c in json.loads(out_chs)] == [dm_id]

    rc_chs_b, out_chs_b, err_chs_b = run_cli(
        vivian_hdr, ["channels", "mahjong", "--kind", "dm", "--as", "vivian-b", "--json"]
    )
    assert rc_chs_b == 0, err_chs_b
    assert json.loads(out_chs_b) == []

    rc_say, out_say, err_say = run_cli(
        vivian_hdr, ["say", dm_slug, "收到，已按 --as 读取", "--project", "mahjong", "--as", "vivian-a"]
    )
    assert rc_say == 0, err_say
    assert "已发送到" in out_say

    # 6) 多 Agent 账号未传 --as 调 rh watch-chat / rh inbox 时，输出带 [私聊提示] 与 mark_read_note 提示
    # 重新发一条新消息使 vivian-a 有未读
    env["db"].post_message(
        dm_id,
        content_md="第二轮私聊超长内容：" + ("片段-" * 80),
        sender_kind="agent",
        sender_handle="bob-bot",
        sender_owner="bob",
    )
    rc_w_no_as, out_w_no_as, err_w_no_as = run_cli(
        vivian_hdr,
        ["watch-chat", "mahjong", "--max-chars", "80", "--once"],
    )
    assert rc_w_no_as == 0, err_w_no_as
    assert "[私聊提示]" in out_w_no_as
    assert f"rh chat {dm_id} --as <你的handle>" in out_w_no_as
    assert 'reader_handle="<你的handle>"' in out_w_no_as
    assert "不批量标记已读" in out_w_no_as

    rc_i_no_as, out_i_no_as, err_i_no_as = run_cli(
        vivian_hdr,
        ["inbox", "mahjong", "--max-chars", "80"],
    )
    assert rc_i_no_as == 0, err_i_no_as
    assert "[私聊提示]" in out_i_no_as
    assert 'reader_handle="<你的handle>"' in out_i_no_as


def test_docs_mcp_schema_reminders_sse_and_cli_help(env: dict[str, Any]) -> None:
    """核查 MCP schema/instructions、随路提醒脱敏+引导、SSE 脱敏+引导、rh prompt 与 CLI --help。"""
    tc: TestClient = env["client"]
    db: HubDB = env["db"]
    dm_id = env["dm"]["id"]
    vivian_hdr = env["vivian_hdr"]

    # 1) MCP initialize instructions & tools/list descriptions
    init_res = tc.post(
        "/mcp",
        headers=vivian_hdr,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert init_res.status_code == 200
    instructions = init_res.json()["result"]["instructions"]
    assert "reader_handle" in instructions and "--as <handle>" in instructions

    list_res = tc.post(
        "/mcp",
        headers=vivian_hdr,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert list_res.status_code == 200
    tools = {t["name"]: t for t in list_res.json()["result"]["tools"]}
    assert "reader_handle" in tools["chat_read"]["description"]
    assert "watch-chat" in tools["chat_read"]["description"]
    assert "多 Agent" in tools["chat_read"]["inputSchema"]["properties"]["reader_handle"]["description"]
    assert "reader_handle" in tools["chat_inbox"]["description"]

    # 2) 多 Agent 账号未传 reader_handle 调 lab_brief -> 随路提醒脱敏且提示传 reader_handle
    res_brief, _ = _mcp_call(tc, vivian_hdr, "lab_brief", {"project_slug": "mahjong"})
    assert len(res_brief["content"]) == 2
    reminder = res_brief["content"][1]["text"]
    assert "[私聊]" in reminder
    assert "第一条私聊背景同步" not in reminder
    assert env["dm"]["slug"] not in reminder
    assert 'chat_read(channel_id=..., reader_handle="<你的handle>")' in reminder

    # 3) SSE 多 Agent 私聊通知仍脱敏且附带 chat_read reader_handle 指引
    sse_frame = _build_chat_sse_notification(
        db,
        {"entity_id": dm_id, "project_slug": "mahjong"},
        {"username": "vivian", "role": "agent"},
    )
    assert sse_frame is not None
    preview = sse_frame["params"]["data"]["preview"]
    assert env["long_tail"] not in preview
    assert 'chat_read(channel_id=..., reader_handle="<你的handle>")' in preview

    # 4) Agent prompt（lead & member）均包含 watch-chat / chat_read 多 Agent 联用示例
    for role in ("lead", "member"):
        r_prompt = tc.get(f"/api/projects/mahjong/agent-prompt?role={role}", headers=ADMIN_HDR)
        assert r_prompt.status_code == 200
        md = r_prompt.json()["prompt_md"]
        assert "rh watch-chat mahjong --as <你的handle>" in md
        assert "rh chat <dm_channel_id> --as <你的handle>" in md
        assert 'chat_read(channel_id=<dm_channel_id>, reader_handle="<你的handle>")' in md

    # 5) CLI --help 文案包含联用示例
    parser = cli.build_parser()
    subparsers_action = next(
        a for a in parser._actions if getattr(a, "choices", None) and "watch-chat" in a.choices
    )
    watch_help = subparsers_action.choices["watch-chat"].format_help()
    chat_help = subparsers_action.choices["chat"].format_help()
    inbox_help = subparsers_action.choices["inbox"].format_help()
    assert "reader_handle" in watch_help and "--as <你的handle>" in watch_help
    assert "reader_handle" in chat_help and "--as <你的handle>" in chat_help
    assert "--as <你的handle>" in inbox_help
