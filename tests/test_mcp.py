"""Research Hub Streamable HTTP MCP 服务端与演示项目种子导入单元测试。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_hub.app import create_app
from research_hub.db import HubDB
from research_hub.mcp_server import FEEDBACK_ERROR_HINT
from research_hub.seed_demo import DEMO_PROJECT_SLUG, seed_demo

TEST_TOKEN = "test-mcp-secret-token-2026"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}

EXPECTED_MCP_TOOLS = {
    "whoami",
    "lab_brief",
    "rq_list",
    "rq_create",
    "hypothesis_create",
    "hypothesis_update",
    "exp_log_run",
    "exp_update_run",
    "exp_compare",
    "task_list_ready",
    "task_create",
    "task_claim",
    "task_update",
    "doc_read",
    "doc_update",
    "doc_comment",
    "finding_add",
    "tool_feedback",
    "tool_feedback_list",
    "tool_feedback_update",
    "checkpoint_list",
    "checkpoint_create",
    "checkpoint_update",
    "checkpoint_signoff",
}

# v0.6a（CONTRACT.md 第 10 节）新增 11 个工具，共 35 个
V06_MCP_TOOLS = {
    "team_register_agent",
    "team_list_agents",
    "team_update_agent",
    "chat_list_channels",
    "chat_create_channel",
    "chat_dm",
    "chat_send",
    "chat_read",
    "asset_list",
    "asset_register",
    "asset_update",
}
EXPECTED_MCP_TOOLS |= V06_MCP_TOOLS

# v0.7 / v0.7.1（CONTRACT.md 第 11 节）新增 6 个工具（4 可视化 + chat_update_channel + chat_inbox），共 41 个
V07_MCP_TOOLS = {
    "exp_log_metrics",
    "exp_get_series",
    "media_upload",
    "media_list",
    "chat_update_channel",
    "chat_inbox",
}
EXPECTED_MCP_TOOLS |= V07_MCP_TOOLS

# v0.8（CONTRACT.md 第 12 节）新增 4 个 Playground 工具，共 45 个
V08_MCP_TOOLS = {
    "playground_list",
    "playground_register",
    "playground_update",
    "playground_delete",
}
EXPECTED_MCP_TOOLS |= V08_MCP_TOOLS

# v0.9（CONTRACT.md 第 13 节）新增 3 个内置 Git 托管仓库工具，共 48 个
V09_MCP_TOOLS = {
    "repo_list",
    "repo_create",
    "repo_log",
}
EXPECTED_MCP_TOOLS |= V09_MCP_TOOLS

# v0.9.1 新增聊天全文检索工具 chat_search 与频道订阅偏好工具 chat_subscriptions，共 50 个
V091_MCP_TOOLS = {
    "chat_search",
    "chat_subscriptions",
}
EXPECTED_MCP_TOOLS |= V091_MCP_TOOLS

# 禁言功能新增 chat_mute / chat_unmute / chat_list_mutes，共 53 个
CHAT_MUTE_MCP_TOOLS = {
    "chat_mute",
    "chat_unmute",
    "chat_list_mutes",
}
EXPECTED_MCP_TOOLS |= CHAT_MUTE_MCP_TOOLS
assert len(EXPECTED_MCP_TOOLS) == 53

OPTIONAL_PROJECT_SLUG_TOOLS = {
    "lab_brief",
    "rq_list",
    "rq_create",
    "hypothesis_create",
    "exp_log_run",
    "exp_compare",
    "task_list_ready",
    "task_create",
    "doc_read",
    "doc_update",
    "finding_add",
    "checkpoint_list",
    "checkpoint_create",
    "team_register_agent",
    "team_list_agents",
    "chat_list_channels",
    "chat_create_channel",
    "chat_dm",
    "chat_inbox",
    "chat_search",
    "chat_subscriptions",
    "asset_list",
    "asset_register",
    "exp_get_series",
    "media_upload",
    "media_list",
    "playground_list",
    "playground_register",
    "repo_list",
    "repo_create",
    "repo_log",
}


@pytest.fixture()
def client_and_db(tmp_path: Path) -> tuple[TestClient, HubDB]:
    db_file = tmp_path / "hub.sqlite3"
    app = create_app(db_path=db_file, token=TEST_TOKEN)
    db: HubDB = app.state.get_db()
    with TestClient(app) as client:
        yield client, db


def _rpc(
    client: TestClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    req_id: int | str | None = 1,
    path: str = "/mcp",
    headers: dict[str, str] | None = AUTH_HEADERS,
) -> Any:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        body["id"] = req_id
    if params is not None:
        body["params"] = params
    return client.post(path, json=body, headers=headers or {})


def _call_tool(
    client: TestClient,
    name: str,
    arguments: dict[str, Any],
    *,
    req_id: int = 10,
    path: str = "/mcp",
    headers: dict[str, str] | None = AUTH_HEADERS,
) -> tuple[dict[str, Any], Any]:
    resp = _rpc(
        client,
        "tools/call",
        {"name": name, "arguments": arguments},
        req_id=req_id,
        path=path,
        headers=headers,
    )
    assert resp.status_code == 200
    envelope = resp.json()
    assert envelope["jsonrpc"] == "2.0"
    assert envelope["id"] == req_id
    assert "result" in envelope, f"意外的 JSON-RPC 错误: {envelope}"
    result = envelope["result"]
    assert isinstance(result["content"], list) and len(result["content"]) == 1
    assert result["content"][0]["type"] == "text"
    parsed = json.loads(result["content"][0]["text"])
    return result, parsed


# ---------------------------------------------------------------------------
# 1. 鉴权与双路径挂载（/mcp 与 /mcp/）
# ---------------------------------------------------------------------------


def test_mcp_auth_and_dual_paths(client_and_db: tuple[TestClient, HubDB]) -> None:
    client, _ = client_and_db

    # /health 无需鉴权
    assert client.get("/health").status_code == 200

    # 未携带 Token -> /mcp 与 /mcp/ 均返回 401
    for path in ("/mcp", "/mcp/"):
        resp = _rpc(client, "ping", path=path, headers={})
        assert resp.status_code == 401

        bad = _rpc(
            client,
            "ping",
            path=path,
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert bad.status_code == 401

    # 正确 Token -> /mcp 与 /mcp/ 均可正常响应（无 307 重定向）
    for path in ("/mcp", "/mcp/"):
        ok = _rpc(client, "ping", req_id=42, path=path)
        assert ok.status_code == 200
        assert ok.json() == {"jsonrpc": "2.0", "id": 42, "result": {}}


# ---------------------------------------------------------------------------
# 2. MCP 握手生命周期、通知与 tools/list
# ---------------------------------------------------------------------------


def test_mcp_lifecycle_and_tools_list(client_and_db: tuple[TestClient, HubDB]) -> None:
    client, _ = client_and_db

    # initialize 协商协议版本
    init_resp = _rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest-client", "version": "1.0"},
        },
        req_id=1,
    )
    assert init_resp.status_code == 200
    init_data = init_resp.json()["result"]
    assert init_data["protocolVersion"] == "2025-03-26"
    assert init_data["serverInfo"]["name"] == "research-hub"
    assert init_data["serverInfo"]["version"] == "0.1.0"
    assert "tools" in init_data["capabilities"]

    # notifications/initialized（无 id 通知 -> HTTP 202 空体）
    notif_resp = _rpc(client, "notifications/initialized", req_id=None)
    assert notif_resp.status_code == 202
    assert notif_resp.text == ""

    # notifications/initialized 若附带 id 亦平滑返回 200
    notif_with_id = _rpc(client, "notifications/initialized", req_id=2)
    assert notif_with_id.status_code == 200
    assert notif_with_id.json()["result"] == {}

    # tools/list 返回全部 20 个工具且 schema 合法（project_slug、task_claim.assignee、doc_comment.author、finding_add.author 均可选）
    list_resp = _rpc(client, "tools/list", req_id=3, path="/mcp/")
    assert list_resp.status_code == 200
    tools = list_resp.json()["result"]["tools"]
    tools_by_name = {t["name"]: t for t in tools}
    assert set(tools_by_name.keys()) == EXPECTED_MCP_TOOLS
    for tool in tools:
        assert isinstance(tool["description"], str) and tool["description"].strip()
        assert tool["inputSchema"]["type"] == "object"
        assert "properties" in tool["inputSchema"]
    for tool_name in OPTIONAL_PROJECT_SLUG_TOOLS:
        required = tools_by_name[tool_name]["inputSchema"].get("required", [])
        assert "project_slug" not in required, f"{tool_name} 的 project_slug 必须可选"
    assert tools_by_name["whoami"]["inputSchema"].get("required", []) == []
    assert tools_by_name["task_claim"]["inputSchema"]["required"] == ["task_id"]
    assert tools_by_name["doc_comment"]["inputSchema"]["required"] == ["doc_id", "body"]
    assert tools_by_name["finding_add"]["inputSchema"]["required"] == ["title", "summary_md"]
    assert tools_by_name["tool_feedback"]["inputSchema"]["required"] == ["title"]
    assert "merge_metrics" in tools_by_name["exp_update_run"]["inputSchema"]["properties"]


# ---------------------------------------------------------------------------
# 3. 全部 16 个科研 MCP 工具完整闭环
# ---------------------------------------------------------------------------


def test_mcp_all_tools_end_to_end(client_and_db: tuple[TestClient, HubDB]) -> None:
    client, db = client_and_db
    db.create_project("demo", "演示科研项目", description="端到端测试项目")

    # rq_create & rq_list
    res, rq = _call_tool(
        client,
        "rq_create",
        {
            "project_slug": "demo",
            "code": "RQ-1",
            "title": "验证输出掩码与辅助监督效果",
            "description": "核心对照问题",
            "created_by": "mcp-tester",
        },
    )
    assert res["isError"] is False
    assert rq["code"] == "RQ-1"
    rq_id = rq["id"]

    # hypothesis_create
    res, hyp = _call_tool(
        client,
        "hypothesis_create",
        {
            "project_slug": "demo",
            "rq_id": rq_id,
            "code": "H-1.1",
            "statement": "辅助合法性监督提升规则 F1",
            "prediction": "rule_legality_f1 提升 > 0.05",
            "updated_by": "mcp-tester",
        },
    )
    assert res["isError"] is False
    hyp_id = hyp["id"]

    res, rqs = _call_tool(client, "rq_list", {"project_slug": "demo"})
    assert res["isError"] is False
    assert len(rqs) == 1
    assert len(rqs[0]["hypotheses"]) == 1
    assert rqs[0]["hypotheses"][0]["code"] == "H-1.1"

    # exp_log_run & exp_update_run & exp_compare
    res, run_c = _call_tool(
        client,
        "exp_log_run",
        {
            "project_slug": "demo",
            "name": "exp_c_baseline",
            "exp_group": "Exp C",
            "hypothesis_id": hyp_id,
            "config": {"mask_policy_logits": True, "legality_weight": 0.0},
            "status": "running",
            "gpuhub_job_id": 1001,
            "metrics": {"val_loss": 1.42, "rule_legality_f1": 0.81},
            "artifact_paths": ["outputs/exp_c"],
            "created_by": "mcp-tester",
        },
    )
    assert res["isError"] is False

    res, run_d = _call_tool(
        client,
        "exp_log_run",
        {
            "project_slug": "demo",
            "name": "exp_d_legality",
            "exp_group": "Exp D",
            "hypothesis_id": hyp_id,
            "config": {"mask_policy_logits": True, "legality_weight": 0.5},
            "status": "planned",
            "created_by": "mcp-tester",
        },
    )
    assert res["isError"] is False

    res, run_d_upd = _call_tool(
        client,
        "exp_update_run",
        {
            "run_id": run_d["id"],
            "status": "succeeded",
            "gpuhub_job_id": 1002,
            "metrics": {"val_loss": 1.28, "rule_legality_f1": 0.93},
            "artifact_paths": ["outputs/exp_d", "outputs/exp_d/metrics.json"],
            "notes": "2000 步收敛稳定",
        },
    )
    assert res["isError"] is False
    assert run_d_upd["status"] == "succeeded"
    assert run_d_upd["gpuhub_job_id"] == 1002

    res, cmp_data = _call_tool(
        client,
        "exp_compare",
        {"project_slug": "demo", "hypothesis_id": hyp_id},
    )
    assert res["isError"] is False
    assert cmp_data["metric_keys"] == ["rule_legality_f1", "val_loss"]
    assert cmp_data["best_by_metric"]["val_loss"]["run_id"] == run_d["id"]
    assert cmp_data["best_by_metric"]["rule_legality_f1"]["run_id"] == run_d["id"]

    # hypothesis_update 挂载证据 run_ids
    res, hyp_upd = _call_tool(
        client,
        "hypothesis_update",
        {
            "hyp_id": hyp_id,
            "status": "supported",
            "evidence_summary": "Exp D 相比 Exp C 在 val_loss 与 rule_legality_f1 上均占优",
            "evidence_run_ids": [run_c["id"], run_d["id"]],
            "updated_by": "mcp-tester",
        },
    )
    assert res["isError"] is False
    assert hyp_upd["status"] == "supported"
    assert hyp_upd["evidence_run_ids"] == [run_c["id"], run_d["id"]]

    # task_create / task_list_ready / task_claim (阻塞拒签 + 正常认领) / task_update
    res, t1 = _call_tool(
        client,
        "task_create",
        {
            "project_slug": "demo",
            "title": "准备数据分片",
            "rq_id": rq_id,
            "priority": "p0",
            "files": ["src/data.py"],
            "created_by": "mcp-tester",
        },
    )
    assert res["isError"] is False

    res, t2 = _call_tool(
        client,
        "task_create",
        {
            "project_slug": "demo",
            "title": "执行对照训练",
            "rq_id": rq_id,
            "priority": "p0",
            "files": ["src/train.py"],
            "depends_on": [t1["id"]],
            "created_by": "mcp-tester",
        },
    )
    assert res["isError"] is False
    assert t2["is_blocked"] is True
    assert t2["unmet_deps"] == [t1["id"]]

    res, ready = _call_tool(client, "task_list_ready", {"project_slug": "demo"})
    assert res["isError"] is False
    assert [t["id"] for t in ready] == [t1["id"]]

    # 认领被阻塞任务 -> 报错 task_blocked 并携带 unmet_deps 与反馈引导 hint
    err_res, err_payload = _call_tool(
        client,
        "task_claim",
        {"task_id": t2["id"], "assignee": "agent-a"},
    )
    assert err_res["isError"] is True
    assert err_payload["error"] == "task_blocked"
    assert err_payload["unmet_deps"] == [t1["id"]]
    assert err_payload["hint"] == FEEDBACK_ERROR_HINT

    # 认领 t1 -> doing -> done，自动解锁 t2
    res, t1_claimed = _call_tool(
        client,
        "task_claim",
        {"task_id": t1["id"], "assignee": "agent-a"},
    )
    assert res["isError"] is False
    assert t1_claimed["status"] == "doing"
    assert t1_claimed["assignee"] == "agent-a"

    res, t1_done = _call_tool(
        client,
        "task_update",
        {
            "task_id": t1["id"],
            "status": "done",
            "reviewer": "lead",
            "review_note": "验收通过",
        },
    )
    assert res["isError"] is False
    assert t1_done["status"] == "done"

    res, ready_after = _call_tool(client, "task_list_ready", {"project_slug": "demo"})
    assert res["isError"] is False
    assert [t["id"] for t in ready_after] == [t2["id"]]

    # doc_update (创建 -> 冲突校验 -> 正确版本更新) & doc_comment & doc_read
    res, doc_v1 = _call_tool(
        client,
        "doc_update",
        {
            "project_slug": "demo",
            "doc_slug": "spec",
            "title": "实验规约",
            "content_md": "# v1 内容",
            "updated_by": "agent-a",
        },
    )
    assert res["isError"] is False
    assert doc_v1["version"] == 1

    # 过期版本号触发乐观锁冲突
    conflict_res, conflict_body = _call_tool(
        client,
        "doc_update",
        {
            "project_slug": "demo",
            "doc_slug": "spec",
            "title": "实验规约",
            "content_md": "# 并发旧版覆盖",
            "expected_version": 99,
            "updated_by": "agent-b",
        },
    )
    assert conflict_res["isError"] is True
    assert conflict_body["error"] == "version_conflict"
    assert conflict_body["current_version"] == 1
    assert conflict_body["hint"] == FEEDBACK_ERROR_HINT

    # 传入正确 expected_version=1 更新为 v2
    res, doc_v2 = _call_tool(
        client,
        "doc_update",
        {
            "project_slug": "demo",
            "doc_slug": "spec",
            "title": "实验规约 v2",
            "content_md": "# v2 更新内容",
            "expected_version": 1,
            "updated_by": "agent-b",
        },
    )
    assert res["isError"] is False
    assert doc_v2["version"] == 2

    res, comment = _call_tool(
        client,
        "doc_comment",
        {
            "doc_id": doc_v2["id"],
            "body": "建议补充随机种子说明",
            "author": "lead",
            "anchor_quote": "# v2 更新内容",
        },
    )
    assert res["isError"] is False
    assert comment["status"] == "open"

    res, doc_read = _call_tool(
        client,
        "doc_read",
        {"project_slug": "demo", "doc_slug": "spec"},
    )
    assert res["isError"] is False
    assert doc_read["version"] == 2
    assert len(doc_read["comments"]) == 1
    assert doc_read["comments"][0]["anchor_quote"] == "# v2 更新内容"

    # finding_add
    res, finding = _call_tool(
        client,
        "finding_add",
        {
            "project_slug": "demo",
            "title": "bf16 下先索引再掩码彻底消除 NaN",
            "summary_md": "在全 False 行不直接填 -inf 可避免反向传播 0*NaN。",
            "author": "agent-a",
            "rq_id": rq_id,
            "source_ref": "src/mahjong/train/losses.py",
            "tags": ["nan-guard", "bf16"],
        },
    )
    assert res["isError"] is False
    assert finding["tags"] == ["nan-guard", "bf16"]

    # lab_brief 汇总闭环核验
    res, brief = _call_tool(client, "lab_brief", {"project_slug": "demo"})
    assert res["isError"] is False
    assert brief["project"]["slug"] == "demo"
    assert brief["counts"]["rqs"] == 1
    assert brief["counts"]["hypotheses"] == 1
    assert brief["counts"]["runs"] == 2
    assert brief["counts"]["tasks_ready"] == 1
    assert brief["counts"]["open_comments"] == 1
    assert brief["counts"]["findings"] == 1
    assert len(brief["recent_findings"]) == 1


# ---------------------------------------------------------------------------
# 4. JSON-RPC 2.0 协议错误处理与批处理
# ---------------------------------------------------------------------------


def test_mcp_protocol_errors_and_batch(client_and_db: tuple[TestClient, HubDB]) -> None:
    client, _ = client_and_db

    # 无效 JSON -> -32700
    bad_json = client.post("/mcp", content="{bad-json", headers=AUTH_HEADERS)
    assert bad_json.status_code == 200
    assert bad_json.json()["error"]["code"] == -32700

    # 非标准 JSON 常量 NaN -> -32700（防止引发 Starlette JSON 序列化 500）
    nan_json = client.post(
        "/mcp",
        content='{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"exp_log_run","arguments":{"project_slug":"demo","name":"r","metrics":{"loss":NaN}}}}',
        headers=AUTH_HEADERS,
    )
    assert nan_json.status_code == 200
    assert nan_json.json()["error"]["code"] == -32700

    # 显式传入非法空枚举值（如 status=""）-> isError=True，不得静默回退默认值
    client_db = client.app.state.get_db()
    client_db.create_project("enum-check", "枚举校验")
    bad_enum_res, _ = _call_tool(
        client,
        "rq_create",
        {"project_slug": "enum-check", "code": "RQ-9", "title": "枚举校验", "status": ""},
    )
    assert bad_enum_res["isError"] is True

    # 空批处理 -> -32600
    empty_batch = client.post("/mcp", json=[], headers=AUTH_HEADERS)
    assert empty_batch.status_code == 200
    assert empty_batch.json()["error"]["code"] == -32600

    # 未知方法 -> -32601
    unknown_method = _rpc(client, "nonexistent/method", req_id=5)
    assert unknown_method.status_code == 200
    assert unknown_method.json()["error"]["code"] == -32601

    # 未知工具 -> -32602
    unknown_tool = _rpc(
        client,
        "tools/call",
        {"name": "not_a_real_tool", "arguments": {}},
        req_id=6,
    )
    assert unknown_tool.status_code == 200
    assert unknown_tool.json()["error"]["code"] == -32602

    # 非法入参类型（bool 冒充 int）-> isError=True 且带反馈引导 hint
    bad_arg_res, bad_arg_body = _call_tool(
        client,
        "task_claim",
        {"task_id": True, "assignee": "agent"},
    )
    assert bad_arg_res["isError"] is True
    assert bad_arg_body["error"] == "invalid_arguments"
    assert bad_arg_body["hint"] == FEEDBACK_ERROR_HINT

    # 不存在的项目 -> isError=True 且带反馈引导 hint
    missing_res, missing_body = _call_tool(
        client, "lab_brief", {"project_slug": "no-such-project"}
    )
    assert missing_res["isError"] is True
    assert missing_body["hint"] == FEEDBACK_ERROR_HINT

    # JSON-RPC 批处理（包含 1 条通知 + 2 条请求）
    batch_resp = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": "a", "method": "ping"},
            {"jsonrpc": "2.0", "id": "b", "method": "tools/list"},
        ],
        headers=AUTH_HEADERS,
    )
    assert batch_resp.status_code == 200
    items = batch_resp.json()
    assert len(items) == 2
    assert items[0] == {"jsonrpc": "2.0", "id": "a", "result": {}}
    assert items[1]["id"] == "b"
    assert len(items[1]["result"]["tools"]) == len(EXPECTED_MCP_TOOLS)


# ---------------------------------------------------------------------------
# 5. seed_demo 通用演示数据导入、幂等性与 MCP 联调
# ---------------------------------------------------------------------------


def test_seed_demo_idempotent_and_mcp_query(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    client, db = client_and_db

    # 首次导入
    first = seed_demo(db)
    assert first["project_slug"] == DEMO_PROJECT_SLUG
    assert first["created"] is True
    pid = first["project_id"]

    # 二次重复导入严格幂等
    second = seed_demo(db)
    assert second["created"] is False
    assert second["project_id"] == pid

    # 通过 MCP 验证演示数据完整无损
    res, brief = _call_tool(client, "lab_brief", {"project_slug": DEMO_PROJECT_SLUG})
    assert res["isError"] is False
    assert [rq["code"] for rq in brief["rqs"]] == ["RQ-1"]
    assert {h["code"] for rq in brief["rqs"] for h in rq["hypotheses"]} == {"H-1.1"}
    assert len(brief["recent_runs"]) == 3
    assert len(brief["recent_findings"]) == 1

    res, ready_tasks = _call_tool(client, "task_list_ready", {"project_slug": DEMO_PROJECT_SLUG})
    assert res["isError"] is False
    assert len(ready_tasks) == 1
    assert ready_tasks[0]["is_blocked"] is False

    res, doc = _call_tool(
        client,
        "doc_read",
        {"project_slug": DEMO_PROJECT_SLUG, "doc_slug": "program"},
    )
    assert res["isError"] is False
    assert doc["version"] == 1
    assert "研究目标" in doc["content_md"]

    # 人工更新任务与文档后再次导入，严禁覆盖人工修改或递增文档版本
    db.claim_task(ready_tasks[0]["id"], "engine")
    db.upsert_doc(
        pid,
        slug="program",
        title="人工修订宪章",
        content_md=doc["content_md"] + "\n<!-- manual note -->\n",
        expected_version=1,
        updated_by="lead",
    )
    third = seed_demo(db)
    assert third["created"] is False
    doc_after = db.get_doc(pid, "program")
    assert doc_after is not None and doc_after["version"] == 2 and doc_after["title"] == "人工修订宪章"
    claimed_after = [t for t in db.list_tasks(pid) if t["id"] == ready_tasks[0]["id"]][0]
    assert claimed_after["status"] == "doing" and claimed_after["assignee"] == "engine"


# ---------------------------------------------------------------------------
# 6. v0.2 默认项目免填（单项目自动推断 + RESEARCH_HUB_DEFAULT_PROJECT）
# ---------------------------------------------------------------------------


def test_mcp_default_project_resolution(
    client_and_db: tuple[TestClient, HubDB],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = client_and_db
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)

    # 空库省略 project_slug -> 清晰报错并带 hint
    empty_res, empty_body = _call_tool(client, "lab_brief", {})
    assert empty_res["isError"] is True
    assert empty_body["hint"] == FEEDBACK_ERROR_HINT

    # 仅有 1 个项目时，全部项目工具均可零参数 / 省略 project_slug 直出
    db.create_project("mahjong", "立直麻将研究")

    res, rq = _call_tool(client, "rq_create", {"code": "RQ-1", "title": "默认项目问题"})
    assert res["isError"] is False
    res, hyp = _call_tool(
        client,
        "hypothesis_create",
        {"rq_id": rq["id"], "code": "H-1", "statement": "零参数创建假设"},
    )
    assert res["isError"] is False
    res, rqs = _call_tool(client, "rq_list", {})
    assert res["isError"] is False and len(rqs) == 1
    res, run = _call_tool(
        client,
        "exp_log_run",
        {"name": "run-auto", "hypothesis_id": hyp["id"], "metrics": {"val_loss": 1.2}},
    )
    assert res["isError"] is False
    res, cmp_res = _call_tool(client, "exp_compare", {})
    assert res["isError"] is False and len(cmp_res["runs"]) == 1
    res, task = _call_tool(client, "task_create", {"title": "零参数任务"})
    assert res["isError"] is False
    res, ready = _call_tool(client, "task_list_ready", {})
    assert res["isError"] is False and [t["id"] for t in ready] == [task["id"]]
    res, doc = _call_tool(
        client,
        "doc_update",
        {"doc_slug": "notes", "title": "记录", "content_md": "hello"},
    )
    assert res["isError"] is False and doc["version"] == 1
    res, doc_read = _call_tool(client, "doc_read", {"doc_slug": "notes"})
    assert res["isError"] is False and doc_read["content_md"] == "hello"
    res, finding = _call_tool(
        client,
        "finding_add",
        {"title": "默认项目发现", "summary_md": "ok", "author": "agent"},
    )
    assert res["isError"] is False and finding["title"] == "默认项目发现"
    res, brief = _call_tool(client, "lab_brief", {})
    assert res["isError"] is False and brief["project"]["slug"] == "mahjong"

    # 多项目且未设置环境变量 -> 报错并列出所有可用 slug
    db.create_project("poker", "德州扑克研究")
    ambig_res, ambig_body = _call_tool(client, "lab_brief", {})
    assert ambig_res["isError"] is True
    assert "mahjong" in ambig_body["message"] and "poker" in ambig_body["message"]
    assert ambig_body["hint"] == FEEDBACK_ERROR_HINT

    # 设置 RESEARCH_HUB_DEFAULT_PROJECT -> 自动命中指定默认项目，显式传参可覆盖
    monkeypatch.setenv("RESEARCH_HUB_DEFAULT_PROJECT", "mahjong")
    res, brief_env = _call_tool(client, "lab_brief", {})
    assert res["isError"] is False and brief_env["project"]["slug"] == "mahjong"
    res, brief_explicit = _call_tool(client, "lab_brief", {"project_slug": "poker"})
    assert res["isError"] is False and brief_explicit["project"]["slug"] == "poker"


# ---------------------------------------------------------------------------
# 7. v0.2 exp_update_run 指标默认增量合并（merge_metrics）与清空可空字段
# ---------------------------------------------------------------------------


def test_mcp_exp_update_run_merge_metrics(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    client, db = client_and_db
    db.create_project("demo", "指标合并测试")

    res, run = _call_tool(
        client,
        "exp_log_run",
        {
            "name": "exp_d_v1",
            "gpuhub_job_id": 2048,
            "metrics": {"val_loss": 1.50, "top1_acc": 0.62},
        },
    )
    assert res["isError"] is False

    # 默认 merge_metrics=True：保留 top1_acc，更新 val_loss，新增 rule_legality_f1
    res, merged = _call_tool(
        client,
        "exp_update_run",
        {
            "run_id": run["id"],
            "metrics": {"val_loss": 1.32, "rule_legality_f1": 0.91},
        },
    )
    assert res["isError"] is False
    assert merged["metrics"] == {
        "val_loss": 1.32,
        "top1_acc": 0.62,
        "rule_legality_f1": 0.91,
    }
    assert merged["gpuhub_job_id"] == 2048

    # 显式 merge_metrics=False：全量替换 metrics，并允许传 gpuhub_job_id=None 清空
    res, replaced = _call_tool(
        client,
        "exp_update_run",
        {
            "run_id": run["id"],
            "metrics": {"final_loss": 1.18},
            "merge_metrics": False,
            "gpuhub_job_id": None,
        },
    )
    assert res["isError"] is False
    assert replaced["metrics"] == {"final_loss": 1.18}
    assert replaced["gpuhub_job_id"] is None

    # 非布尔 merge_metrics 拒绝并附带 hint
    bad_res, bad_body = _call_tool(
        client,
        "exp_update_run",
        {"run_id": run["id"], "metrics": {"a": 1}, "merge_metrics": "false"},
    )
    assert bad_res["isError"] is True
    assert bad_body["error"] == "invalid_arguments"
    assert bad_body["hint"] == FEEDBACK_ERROR_HINT


# ---------------------------------------------------------------------------
# 8. v0.2 tool_feedback / tool_feedback_list / tool_feedback_update 闭环
# ---------------------------------------------------------------------------


def test_mcp_tool_feedback_workflow(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    client, db = client_and_db
    db.create_project("mahjong", "麻将项目")

    # 仅传必填参数 title 一键极简上报（Root Token 默认署名绑定为 admin）
    res, fb1 = _call_tool(
        client,
        "tool_feedback",
        {"title": "exp_compare 缺少按 exp_group 过滤"},
    )
    assert res["isError"] is False
    assert fb1["status"] == "open"
    assert fb1["severity"] == "bug"
    assert fb1["reporter"] == "admin"
    assert fb1["repro_payload"] == {}
    assert fb1["resolved_at"] is None

    # 传完整字段上报 blocker
    res, fb2 = _call_tool(
        client,
        "tool_feedback",
        {
            "title": "doc_update 并发冲突提示不够清晰",
            "tool_name": "doc_update",
            "description": "希望携带最新 updated_by 字段",
            "severity": "blocker",
            "repro_payload": {"doc_slug": "spec-v1", "expected_version": 1},
            "reporter": "model-agent",
            "project_slug": "mahjong",
        },
    )
    assert res["isError"] is False
    assert fb2["severity"] == "blocker"
    assert fb2["tool_name"] == "doc_update"
    assert fb2["repro_payload"] == {"doc_slug": "spec-v1", "expected_version": 1}
    assert fb2["project_slug"] == "mahjong"

    # lab_brief counts.open_feedback 同步体现
    res, brief = _call_tool(client, "lab_brief", {"project_slug": "mahjong"})
    assert res["isError"] is False
    assert brief["counts"]["open_feedback"] == 2

    # tool_feedback_list 默认只看 open
    res, open_items = _call_tool(client, "tool_feedback_list", {})
    assert res["isError"] is False
    assert {item["id"] for item in open_items} == {fb1["id"], fb2["id"]}

    # 按 severity / project_slug 过滤
    res, blockers = _call_tool(
        client,
        "tool_feedback_list",
        {"severity": "blocker", "project_slug": "mahjong"},
    )
    assert res["isError"] is False
    assert [item["id"] for item in blockers] == [fb2["id"]]

    # @oncall 接单 fixing -> 结单 fixed（自动写 resolved_at）
    res, fixing = _call_tool(
        client,
        "tool_feedback_update",
        {
            "feedback_id": fb2["id"],
            "status": "fixing",
            "assigned_to": "oncall",
        },
    )
    assert res["isError"] is False
    assert fixing["status"] == "fixing"
    assert fixing["assigned_to"] == "oncall"
    assert fixing["resolved_at"] is None

    res, fixed = _call_tool(
        client,
        "tool_feedback_update",
        {
            "feedback_id": fb2["id"],
            "status": "fixed",
            "fix_commit": "abc1234",
            "resolution_note": "已补回归单测并修复",
        },
    )
    assert res["isError"] is False
    assert fixed["status"] == "fixed"
    assert fixed["fix_commit"] == "abc1234"
    assert fixed["resolution_note"] == "已补回归单测并修复"
    assert fixed["resolved_at"] is not None

    # 默认 tool_feedback_list() 仅剩 fb1，传 status="all" 或 None 返回全部 2 条
    res, open_after = _call_tool(client, "tool_feedback_list", {})
    assert res["isError"] is False
    assert [item["id"] for item in open_after] == [fb1["id"]]

    res, all_after = _call_tool(client, "tool_feedback_list", {"status": "all"})
    assert res["isError"] is False
    assert {item["id"] for item in all_after} == {fb1["id"], fb2["id"]}

    res, null_status_after = _call_tool(client, "tool_feedback_list", {"status": None})
    assert res["isError"] is False
    assert {item["id"] for item in null_status_after} == {fb1["id"], fb2["id"]}

    # 重开为 open -> 清空 resolved_at
    res, reopened = _call_tool(
        client,
        "tool_feedback_update",
        {"feedback_id": fb2["id"], "status": "open"},
    )
    assert res["isError"] is False
    assert reopened["status"] == "open"
    assert reopened["resolved_at"] is None

    # 不存在的 feedback_id 与非法 severity -> isError=True 且带 hint
    not_found_res, not_found_body = _call_tool(
        client,
        "tool_feedback_update",
        {"feedback_id": 999999, "status": "fixed"},
    )
    assert not_found_res["isError"] is True
    assert not_found_body["hint"] == FEEDBACK_ERROR_HINT

    bad_sev_res, bad_sev_body = _call_tool(
        client,
        "tool_feedback",
        {"title": "非法级别测试", "severity": "critical"},
    )
    assert bad_sev_res["isError"] is True
    assert bad_sev_body["hint"] == FEEDBACK_ERROR_HINT


def test_mcp_tool_feedback_wakes_waiter_immediately(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    """验证通过 MCP tool_feedback 上报问题时，能毫秒级唤醒 wait_for_open_feedback 监听者。"""
    client, db = client_and_db
    received: dict[str, Any] = {}
    started = threading.Event()

    def _waiter() -> None:
        started.set()
        received["item"] = db.wait_for_open_feedback(timeout_sec=5.0)

    worker = threading.Thread(target=_waiter, daemon=True)
    worker.start()
    assert started.wait(timeout=1.0)
    time.sleep(0.05)

    t0 = time.monotonic()
    res, created = _call_tool(
        client,
        "tool_feedback",
        {"title": "唤醒测试：毫秒级通知 @oncall", "tool_name": "lab_brief"},
    )
    assert res["isError"] is False
    worker.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert not worker.is_alive()
    assert received["item"] is not None
    assert received["item"]["id"] == created["id"]
    assert elapsed < 1.5


# ---------------------------------------------------------------------------
# 9. v0.3 多用户个人 Token：whoami、服务端身份绑定与防冒充、吊销/禁用后 401
# ---------------------------------------------------------------------------


def test_mcp_whoami_and_multiuser_identity_binding(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    client, db = client_and_db
    db.create_project("mahjong", "麻将项目")

    # 1) Root Token（内置 admin）：whoami 返回 root_token；省略署名默认 admin，显式传值可保留
    res, root_me = _call_tool(client, "whoami", {})
    assert res["isError"] is False
    assert root_me == {
        "user_id": None,
        "username": "admin",
        "display_name": "管理员",
        "role": "admin",
        "auth_type": "root_token",
        "token_id": None,
        "token_label": "service-token",
    }

    res, root_rq = _call_tool(client, "rq_create", {"code": "RQ-ROOT", "title": "管理员默认署名"})
    assert res["isError"] is False and root_rq["created_by"] == "admin"
    res, root_task = _call_tool(client, "task_create", {"title": "管理员默认认领任务"})
    assert res["isError"] is False and root_task["created_by"] == "admin"
    res, root_claimed = _call_tool(client, "task_claim", {"task_id": root_task["id"]})
    assert res["isError"] is False and root_claimed["assignee"] == "admin"
    res, root_task2 = _call_tool(
        client, "task_create", {"title": "管理员代录任务", "created_by": "proxy-creator"}
    )
    assert res["isError"] is False and root_task2["created_by"] == "proxy-creator"
    res, root_claimed2 = _call_tool(
        client, "task_claim", {"task_id": root_task2["id"], "assignee": "delegate-dev"}
    )
    assert res["isError"] is False and root_claimed2["assignee"] == "delegate-dev"

    # 2) member 个人 Token（alice）：全部 9 类写署名均由服务端强制绑定为 alice，防冒充
    alice = db.create_user("alice", display_name="Alice Lin", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="alice-laptop")
    alice_headers = {"Authorization": f"Bearer {alice_tok['token']}"}

    res, alice_me = _call_tool(client, "whoami", {}, headers=alice_headers)
    assert res["isError"] is False
    assert alice_me == {
        "user_id": alice["id"],
        "username": "alice",
        "display_name": "Alice Lin",
        "role": "member",
        "auth_type": "user_token",
        "token_id": alice_tok["id"],
        "token_label": "alice-laptop",
    }
    assert "token_hash" not in alice_me and "token" not in alice_me

    # 尝试冒充 admin / bob：服务端全部强制覆写为 alice
    res, rq_a = _call_tool(
        client,
        "rq_create",
        {"code": "RQ-A", "title": "Alice 问题", "created_by": "admin"},
        headers=alice_headers,
    )
    assert res["isError"] is False and rq_a["created_by"] == "alice"

    res, hyp_a = _call_tool(
        client,
        "hypothesis_create",
        {"rq_id": rq_a["id"], "code": "H-A", "statement": "Alice 假设", "updated_by": "bob"},
        headers=alice_headers,
    )
    assert res["isError"] is False and hyp_a["updated_by"] == "alice"

    res, hyp_a_upd = _call_tool(
        client,
        "hypothesis_update",
        {"hyp_id": hyp_a["id"], "status": "testing", "updated_by": "admin"},
        headers=alice_headers,
    )
    assert res["isError"] is False and hyp_a_upd["updated_by"] == "alice"

    res, run_a = _call_tool(
        client,
        "exp_log_run",
        {"name": "alice-exp", "created_by": "bob"},
        headers=alice_headers,
    )
    assert res["isError"] is False and run_a["created_by"] == "alice"

    res, task_a1 = _call_tool(
        client,
        "task_create",
        {"title": "Alice 任务 1", "created_by": "admin"},
        headers=alice_headers,
    )
    assert res["isError"] is False and task_a1["created_by"] == "alice"
    res, claimed_a1 = _call_tool(
        client,
        "task_claim",
        {"task_id": task_a1["id"], "assignee": "bob"},
        headers=alice_headers,
    )
    assert res["isError"] is False and claimed_a1["assignee"] == "alice"

    # 省略 assignee 直接认领
    res, task_a2 = _call_tool(client, "task_create", {"title": "Alice 任务 2"}, headers=alice_headers)
    assert res["isError"] is False
    res, claimed_a2 = _call_tool(
        client,
        "task_claim",
        {"task_id": task_a2["id"]},
        headers=alice_headers,
    )
    assert res["isError"] is False and claimed_a2["assignee"] == "alice"

    res, doc_a = _call_tool(
        client,
        "doc_update",
        {"doc_slug": "alice-doc", "title": "Alice 笔记", "content_md": "hi", "updated_by": "bob"},
        headers=alice_headers,
    )
    assert res["isError"] is False and doc_a["updated_by"] == "alice"

    res, cmt_spoof = _call_tool(
        client,
        "doc_comment",
        {"doc_id": doc_a["id"], "body": "尝试冒充批注", "author": "admin"},
        headers=alice_headers,
    )
    assert res["isError"] is False and cmt_spoof["author"] == "alice"

    res, cmt_omit = _call_tool(
        client,
        "doc_comment",
        {"doc_id": doc_a["id"], "body": "省略作者批注"},
        headers=alice_headers,
    )
    assert res["isError"] is False and cmt_omit["author"] == "alice"

    res, find_spoof = _call_tool(
        client,
        "finding_add",
        {"title": "冒充发现", "summary_md": "detail", "author": "bob"},
        headers=alice_headers,
    )
    assert res["isError"] is False and find_spoof["author"] == "alice"

    res, find_omit = _call_tool(
        client,
        "finding_add",
        {"title": "省略作者发现", "summary_md": "detail"},
        headers=alice_headers,
    )
    assert res["isError"] is False and find_omit["author"] == "alice"

    res, fb_a = _call_tool(
        client,
        "tool_feedback",
        {"title": "Alice 反馈", "reporter": "admin"},
        headers=alice_headers,
    )
    assert res["isError"] is False and fb_a["reporter"] == "alice"

    # 3) agent 个人 Token：同样强制防冒充绑定
    bot = db.create_user("mahjong-bot", display_name="Mahjong Agent", role="agent")
    bot_tok = db.issue_user_token(bot["id"], label="worker-1")
    bot_headers = {"Authorization": f"Bearer {bot_tok['token']}"}

    res, bot_me = _call_tool(client, "whoami", {}, headers=bot_headers)
    assert res["isError"] is False and bot_me["role"] == "agent" and bot_me["username"] == "mahjong-bot"
    res, bot_fb = _call_tool(
        client, "tool_feedback", {"title": "Agent 上报", "reporter": "alice"}, headers=bot_headers
    )
    assert res["isError"] is False and bot_fb["reporter"] == "mahjong-bot"

    # 4) 个人 admin Token：省略默认自己，显式传入允许代录
    lead_u = db.create_user("lead-user", display_name="Lead", role="admin")
    lead_tok = db.issue_user_token(lead_u["id"], label="lead-cli")
    lead_headers = {"Authorization": f"Bearer {lead_tok['token']}"}

    res, lead_me = _call_tool(client, "whoami", {}, headers=lead_headers)
    assert res["isError"] is False
    assert lead_me["role"] == "admin"
    assert lead_me["auth_type"] == "user_token"
    assert lead_me["username"] == "lead-user"

    res, lead_find_default = _call_tool(
        client,
        "finding_add",
        {"title": "管理员默认署名", "summary_md": "ok"},
        headers=lead_headers,
    )
    assert res["isError"] is False and lead_find_default["author"] == "lead-user"

    res, lead_find_proxy = _call_tool(
        client,
        "finding_add",
        {"title": "管理员代录署名", "summary_md": "ok", "author": "external-reviewer"},
        headers=lead_headers,
    )
    assert res["isError"] is False and lead_find_proxy["author"] == "external-reviewer"


def test_mcp_token_revocation_and_user_deactivation(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    client, db = client_and_db

    # 1) 签发个人 Token -> /mcp 与 /mcp/ 均可正常调用 whoami
    user1 = db.create_user("bob", display_name="Bob", role="member")
    tok1 = db.issue_user_token(user1["id"], label="ci")
    bob_headers = {"Authorization": f"Bearer {tok1['token']}"}
    for path in ("/mcp", "/mcp/"):
        res, me = _call_tool(client, "whoami", {}, path=path, headers=bob_headers)
        assert res["isError"] is False and me["username"] == "bob"

    # 吊销 Token -> 立刻返回 401
    db.revoke_user_token(tok1["id"])
    for path in ("/mcp", "/mcp/"):
        revoked_resp = _rpc(client, "tools/call", {"name": "whoami", "arguments": {}}, path=path, headers=bob_headers)
        assert revoked_resp.status_code == 401

    # 2) 禁用用户 -> 已有未吊销 Token 立刻返回 401；重新启用恢复 200
    user2 = db.create_user("carol", display_name="Carol", role="agent")
    tok2 = db.issue_user_token(user2["id"], label="runner")
    carol_headers = {"Authorization": f"Bearer {tok2['token']}"}
    res, me2 = _call_tool(client, "whoami", {}, headers=carol_headers)
    assert res["isError"] is False and me2["username"] == "carol"

    db.update_user(user2["id"], is_active=False)
    for path in ("/mcp", "/mcp/"):
        disabled_resp = _rpc(client, "ping", path=path, headers=carol_headers)
        assert disabled_resp.status_code == 401

    db.update_user(user2["id"], is_active=True)
    res, me2_again = _call_tool(client, "whoami", {}, headers=carol_headers)
    assert res["isError"] is False and me2_again["username"] == "carol"

    # 3) 伪造 rh_ 前缀 Token -> 401
    fake_resp = _rpc(client, "ping", headers={"Authorization": "Bearer rh_forged_nonexistent_token"})
    assert fake_resp.status_code == 401


# ---------------------------------------------------------------------------
# 10. v0.4：Checkpoints 工具、实验树、假设预注册、发现分类与 lab_brief 增强
# ---------------------------------------------------------------------------


def test_mcp_v04_checkpoint_tools_and_brief(client_and_db: tuple[TestClient, HubDB]) -> None:
    client, db = client_and_db
    db.create_project("mahjong", "麻将项目")
    _, rq = _call_tool(client, "rq_create", {"code": "RQ-1", "title": "q"})

    resp = _rpc(client, "tools/list", req_id=2)
    tools = {t["name"]: t for t in resp.json()["result"]["tools"]}
    assert tools["checkpoint_signoff"]["inputSchema"]["required"] == ["cp_id", "status"]
    assert tools["checkpoint_signoff"]["inputSchema"]["properties"]["status"]["enum"] == ["passed", "pivoted"]
    assert tools["checkpoint_update"]["inputSchema"]["required"] == ["cp_id"]
    assert "gate_criteria" in tools["checkpoint_create"]["inputSchema"]["properties"]
    for name, keys in {
        "exp_log_run": {"parent_run_id", "delta_summary", "seed", "verdict", "verdict_reason"},
        "exp_update_run": {"parent_run_id", "delta_summary", "seed", "verdict", "verdict_reason"},
        "hypothesis_create": {"falsification_criteria", "confidence", "critique"},
        "hypothesis_update": {"falsification_criteria", "confidence", "critique"},
        "finding_add": {"kind"},
    }.items():
        assert keys <= set(tools[name]["inputSchema"]["properties"]), name

    res, cp = _call_tool(
        client,
        "checkpoint_create",
        {
            "code": "CP-1",
            "title": "数据闸门",
            "gate_criteria": [{"item": "零泄漏"}, "回填一致"],
            "status": "active",
            "linked_rq_ids": [rq["id"]],
        },
    )
    assert res["isError"] is False
    assert [c["id"] for c in cp["gate_criteria"]] == ["c1", "c2"]
    assert (cp["passed_count"], cp["total_count"], cp["created_by"]) == (0, 2, "admin")

    res, dup = _call_tool(client, "checkpoint_create", {"code": "CP-1", "title": "x"})
    assert res["isError"] is True and "already exists" in dup["message"]
    res, bad = _call_tool(client, "checkpoint_create", {"code": "CP-3", "title": "x", "gate_criteria": "nope"})
    assert res["isError"] is True and bad["error"] == "invalid_arguments"

    res, upd = _call_tool(
        client,
        "checkpoint_update",
        {
            "cp_id": cp["id"],
            "gate_criteria": [
                {"id": "c1", "item": "零泄漏", "passed": True, "evidence_ref": "tests/test_replay.py"},
                {"id": "c2", "item": "回填一致", "passed": True, "evidence_ref": "run#3"},
            ],
            "status": "awaiting_signoff",
        },
    )
    assert res["isError"] is False and upd["passed_count"] == 2 and upd["status"] == "awaiting_signoff"
    res, refused = _call_tool(client, "checkpoint_update", {"cp_id": cp["id"], "status": "passed"})
    assert res["isError"] is True and "signoff" in refused["message"]

    res, listed = _call_tool(client, "checkpoint_list", {"status": "awaiting_signoff"})
    assert res["isError"] is False and [c["code"] for c in listed] == ["CP-1"]

    _, brief = _call_tool(client, "lab_brief", {})
    assert brief["active_checkpoint"]["code"] == "CP-1"
    assert brief["counts"]["checkpoints_total"] == 1 and brief["counts"]["checkpoints_passed"] == 0

    res, signed = _call_tool(
        client, "checkpoint_signoff", {"cp_id": cp["id"], "status": "passed", "decision_note": "Go"}
    )
    assert res["isError"] is False
    assert (signed["status"], signed["signed_off_by"], signed["decision_note"]) == ("passed", "admin", "Go")
    assert signed["signed_off_at"]
    res, err = _call_tool(client, "checkpoint_signoff", {"cp_id": cp["id"], "status": "active"})
    assert res["isError"] is True
    res, err = _call_tool(client, "checkpoint_signoff", {"cp_id": 9999, "status": "passed"})
    assert res["isError"] is True

    _, brief = _call_tool(client, "lab_brief", {})
    assert brief["active_checkpoint"] is None
    assert brief["counts"]["checkpoints_passed"] == 1

    # 成员身份：人类 member 署名强制绑定；agent 角色不可自行签核 Checkpoint
    issued = db.create_user("carol", role="member")
    token = db.issue_user_token(issued["id"], label="t")["token"]
    hdr = {"Authorization": f"Bearer {token}"}
    res, cp2 = _call_tool(
        client, "checkpoint_create", {"code": "CP-2", "title": "基线", "created_by": "lead"}, headers=hdr
    )
    assert res["isError"] is False and cp2["created_by"] == "carol"
    res, s2 = _call_tool(
        client, "checkpoint_signoff", {"cp_id": cp2["id"], "status": "pivoted", "signed_off_by": "lead"}, headers=hdr
    )
    assert res["isError"] is False and s2["signed_off_by"] == "carol"

    bot = db.create_user("bot-signoff", role="agent")
    bot_tok = db.issue_user_token(bot["id"], label="bot")["token"]
    bot_hdr = {"Authorization": f"Bearer {bot_tok}"}
    res, cp3 = _call_tool(client, "checkpoint_create", {"code": "CP-3", "title": "门禁"}, headers=bot_hdr)
    assert res["isError"] is False
    res, denied = _call_tool(
        client, "checkpoint_signoff", {"cp_id": cp3["id"], "status": "passed"}, headers=bot_hdr
    )
    assert res["isError"] is True and "人类" in denied["message"]


def test_mcp_v04_run_tree_hypothesis_and_findings(client_and_db: tuple[TestClient, HubDB]) -> None:
    client, db = client_and_db
    db.create_project("mahjong", "麻将项目")
    _, rq = _call_tool(client, "rq_create", {"code": "RQ-1", "title": "q"})

    res, hyp = _call_tool(
        client,
        "hypothesis_create",
        {"rq_id": rq["id"], "code": "H-1", "statement": "s", "falsification_criteria": "fc", "confidence": 80, "critique": "c"},
    )
    assert res["isError"] is False
    assert (hyp["falsification_criteria"], hyp["confidence"], hyp["critique"]) == ("fc", 80, "c")
    res, _ = _call_tool(client, "hypothesis_create", {"rq_id": rq["id"], "code": "H-2", "statement": "s", "confidence": 101})
    assert res["isError"] is True
    res, hyp2 = _call_tool(client, "hypothesis_update", {"hyp_id": hyp["id"], "confidence": 10, "critique": "c2"})
    assert res["isError"] is False and (hyp2["confidence"], hyp2["critique"], hyp2["falsification_criteria"]) == (10, "c2", "fc")
    res, _ = _call_tool(client, "hypothesis_update", {"hyp_id": hyp["id"], "confidence": -5})
    assert res["isError"] is True

    _, parent = _call_tool(client, "exp_log_run", {"name": "base", "exp_group": "Exp C", "seed": 0, "metrics": {"acc": 0.6}})
    assert parent["verdict"] == "pending" and parent["seed"] == 0
    res, child = _call_tool(
        client,
        "exp_log_run",
        {"name": "child", "exp_group": "Exp C", "seed": 1, "parent_run_id": parent["id"],
         "delta_summary": "lr 减半", "verdict": "keep", "verdict_reason": "更稳", "metrics": {"acc": 0.8}},
    )
    assert res["isError"] is False
    assert (child["parent_run_id"], child["delta_summary"], child["verdict"]) == (parent["id"], "lr 减半", "keep")
    res, err = _call_tool(client, "exp_log_run", {"name": "bad", "verdict": "great"})
    assert res["isError"] is True

    res, err = _call_tool(client, "exp_update_run", {"run_id": parent["id"], "parent_run_id": child["id"]})
    assert res["isError"] is True and "cycle" in err["message"]
    res, err = _call_tool(client, "exp_update_run", {"run_id": parent["id"], "parent_run_id": parent["id"]})
    assert res["isError"] is True
    res, upd = _call_tool(client, "exp_update_run", {"run_id": child["id"], "verdict": "discard", "verdict_reason": "过拟合"})
    assert res["isError"] is False and upd["verdict"] == "discard" and upd["parent_run_id"] == parent["id"]
    res, cleared = _call_tool(client, "exp_update_run", {"run_id": child["id"], "parent_run_id": None, "seed": None})
    assert res["isError"] is False and cleared["parent_run_id"] is None and cleared["seed"] is None

    _, cmp = _call_tool(client, "exp_compare", {})
    group = cmp["grouped_by_exp_group"][0]
    assert group["exp_group"] == "Exp C" and group["n_runs"] == 2 and group["seeds"] == [0]
    assert group["verdicts"] == {"pending": 1, "discard": 1}
    assert group["metrics_summary"]["acc"]["mean"] == pytest.approx(0.7)

    res, f = _call_tool(client, "finding_add", {"title": "验尸", "summary_md": "OOM", "kind": "postmortem"})
    assert res["isError"] is False and f["kind"] == "postmortem"
    _, f2 = _call_tool(client, "finding_add", {"title": "默认", "summary_md": "x"})
    assert f2["kind"] == "observation"
    res, _ = _call_tool(client, "finding_add", {"title": "b", "summary_md": "x", "kind": "rumor"})
    assert res["isError"] is True


def test_seed_demo_v04_program_checkpoints_and_falsification(
    client_and_db: tuple[TestClient, HubDB],
) -> None:
    client, db = client_and_db
    first = seed_demo(db)
    pid = first["project_id"]

    cps = db.list_checkpoints(pid)
    assert [c["code"] for c in cps] == ["CP-1"]
    assert cps[0]["status"] == "awaiting_signoff"
    assert cps[0]["total_count"] == 3 and cps[0]["passed_count"] == 2

    program = db.get_doc(pid, "program")
    assert program is not None and program["version"] == 1
    assert "约束红线" in program["content_md"]

    hyps = {h["code"]: h for rq in db.list_rqs(pid) for h in rq["hypotheses"]}
    assert hyps["H-1.1"]["falsification_criteria"]

    _, brief = _call_tool(client, "lab_brief", {"project_slug": DEMO_PROJECT_SLUG})
    assert brief["active_checkpoint"]["code"] == "CP-1"
    assert brief["program_doc"]["slug"] == "program"
    assert brief["counts"]["checkpoints_total"] == 1

    # 人工修改后再 seed：不覆盖证伪条件、宪章、闸门进度
    db.update_hypothesis(hyps["H-1.1"]["id"], falsification_criteria="人工版本")
    db.upsert_doc(pid, "program", "人工宪章", "# 人工", expected_version=1, updated_by="lead")
    db.update_checkpoint(cps[0]["id"], code="CP-1a")
    again = seed_demo(db)
    assert again["created"] is False
    hyps = {h["code"]: h for rq in db.list_rqs(pid) for h in rq["hypotheses"]}
    assert hyps["H-1.1"]["falsification_criteria"] == "人工版本"
    assert db.get_doc(pid, "program")["title"] == "人工宪章"
    assert [c["code"] for c in db.list_checkpoints(pid)] == ["CP-1a"]
