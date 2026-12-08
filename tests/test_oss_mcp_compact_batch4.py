"""批次 4 MCP 精简模式（53→19 工具）、lab_brief 分层裁剪、tool_feedback 开关与 Finding 勘正回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_hub.app import create_app

ROOT_TOKEN = "rh-batch4-root-secret-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ROOT_TOKEN}"}


def _rpc(client: TestClient, method: str, params: dict | None = None, *, headers: dict | None = None, path: str = "/mcp"):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    resp = client.post(path, json=body, headers=headers or ADMIN_HEADERS)
    assert resp.status_code == 200
    return resp.json()["result"]


def _call(client: TestClient, name: str, args: dict, *, headers: dict | None = None, path: str = "/mcp"):
    res = _rpc(client, "tools/call", {"name": name, "arguments": args}, headers=headers, path=path)
    return res, json.loads(res["content"][0]["text"])


def test_mcp_compact_profile_reduces_tools_and_preserves_legacy_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(db_path=tmp_path / "compact.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("demo", "Demo")
    alice = db.create_user("alice", role="member")
    ag = db.create_agent(proj["id"], owner_user_id=alice["id"], owner_username="alice", handle="bot-1")
    ag_tok = db.issue_agent_token(ag["id"], actor_username="alice", actor_is_admin=False)["token"]
    bot_hdr = {"Authorization": f"Bearer {ag_tok}"}

    monkeypatch.setenv("RESEARCH_HUB_ENABLE_DEV_FEEDBACK", "0")
    with TestClient(app) as client:
        full_tools = _rpc(client, "tools/list", headers=ADMIN_HEADERS)["tools"]
        compact_tools_bot = _rpc(client, "tools/list", headers=bot_hdr, path="/mcp?profile=compact")["tools"]
        compact_tools_admin = _rpc(client, "tools/list", headers=ADMIN_HEADERS, path="/mcp?profile=compact")["tools"]

        # tool_feedback* 在开关关闭时被隐藏
        assert not any(t["name"].startswith("tool_feedback") for t in full_tools)
        assert not any(t["name"].startswith("tool_feedback") for t in compact_tools_bot)
        # 普通独立 Agent 在 compact 模式下仅看到 19 个高内聚工具（不含 chat_moderation），Schema 体积大幅缩减
        assert len(compact_tools_bot) == 19
        assert len(compact_tools_admin) == 20  # 管理员额外可见 chat_moderation
        assert len(json.dumps(compact_tools_bot, ensure_ascii=False)) < len(json.dumps(full_tools, ensure_ascii=False)) * 0.45

        # 新合并工具全链路可用（含 finding_manage list/add/update、doc_manage list、task_manage list、chat_channels pin）
        r1, f_added = _call(
            client,
            "finding_manage",
            {"action": "add", "project_slug": "demo", "title": "初版结论", "summary_md": "原始数据"},
            headers=ADMIN_HEADERS,
            path="/mcp?profile=compact",
        )
        assert r1["isError"] is False
        r2, f_upd = _call(
            client,
            "finding_manage",
            {"action": "update", "finding_id": f_added["id"], "title": "勘正后结论", "summary_md": "已校对"},
            headers=ADMIN_HEADERS,
            path="/mcp?profile=compact",
        )
        assert r2["isError"] is False and f_upd["title"] == "勘正后结论"
        r3, f_list = _call(
            client,
            "finding_manage",
            {"action": "list", "project_slug": "demo"},
            headers=ADMIN_HEADERS,
            path="/mcp?profile=compact",
        )
        assert r3["isError"] is False and len(f_list) == 1

        # 旧工具名在 compact 模式下依然 100% 向后兼容调用
        r_old, rq = _call(
            client,
            "rq_create",
            {"project_slug": "demo", "code": "RQ-1", "title": "兼容性验证"},
            headers=ADMIN_HEADERS,
            path="/mcp?profile=compact",
        )
        assert r_old["isError"] is False and rq["code"] == "RQ-1"

        # 报错在关闭 dev feedback 时不再带 tool_feedback hint
        r_err, err_body = _call(
            client, "doc_manage", {"action": "unknown"}, headers=ADMIN_HEADERS, path="/mcp?profile=compact"
        )
        assert r_err["isError"] is True
        assert "hint" not in err_body


def test_lab_brief_compact_prunes_sparse_metrics_and_long_program(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "brief.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("demo", "Demo")
    db.upsert_doc(proj["id"], slug="program", title="宪章", content_md="长宪章正文\n" * 400, updated_by="admin")

    # 制造 40 个一次性噪音指标 + 3 个高频核心指标
    for i in range(6):
        metrics = {"val_loss": 0.5 - i * 0.01, "val_acc": 0.7 + i * 0.02, "steps": (i + 1) * 1000}
        for j in range(7):
            metrics[f"one_off_r{i}_m{j}"] = float(j)
        db.create_run(
            proj["id"],
            name=f"run-{i}",
            config={"huge": "x" * 500},
            metrics=metrics,
            status="succeeded",
            created_by="admin",
        )

    with TestClient(app) as client:
        full = client.get("/api/projects/demo/brief", headers=ADMIN_HEADERS).json()
        compact = client.get(
            "/api/projects/demo/brief?compact=true&max_best_metrics=5", headers=ADMIN_HEADERS
        ).json()

        assert compact["compact"] is True
        assert compact["program_doc"]["truncated"] is True
        assert len(compact["runs_compare"]["metric_keys"]) == 5
        assert set(["val_loss", "val_acc", "steps"]).issubset(set(compact["runs_compare"]["metric_keys"]))
        assert compact["runs_compare"]["omitted_metric_keys"] > 30
        assert len(compact["recent_runs"]) == 5
        assert "config" not in compact["recent_runs"][0]
        assert len(json.dumps(compact, ensure_ascii=False)) < len(json.dumps(full, ensure_ascii=False)) * 0.35


def test_finding_patch_rest_permission(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "find.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    db.create_project("demo", "Demo")
    alice = db.create_user("alice", role="member")
    bob = db.create_user("bob", role="member")
    alice_hdr = {"Authorization": f"Bearer {db.issue_user_token(alice['id'])['token']}"}
    bob_hdr = {"Authorization": f"Bearer {db.issue_user_token(bob['id'])['token']}"}

    with TestClient(app) as client:
        f = client.post(
            "/api/projects/demo/findings",
            json={"title": "发现 A", "summary_md": "初稿"},
            headers=alice_hdr,
        ).json()
        assert client.patch(f"/api/findings/{f['id']}", json={"title": "篡改"}, headers=bob_hdr).status_code == 403
        upd = client.patch(
            f"/api/findings/{f['id']}",
            json={"title": "发现 A（已勘正）", "summary_md": "补全误差区间"},
            headers=alice_hdr,
        )
        assert upd.status_code == 200
        assert upd.json()["title"] == "发现 A（已勘正）"
