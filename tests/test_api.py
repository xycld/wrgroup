"""Research Hub 后端存储层、鉴权与 REST API 全覆盖单元测试。"""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from research_hub import cli
from research_hub.app import create_app
from research_hub.auth import ensure_token_file, make_bearer_dependency
from research_hub.db import HubDB, TaskBlockedError, VersionConflictError

TEST_TOKEN = "rh-test-secret-token-0123456789"


@pytest.fixture()
def client_and_db(tmp_path: Path):
    db_file = tmp_path / "hub.sqlite3"
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html><body>Research Hub UI</body></html>", encoding="utf-8")
    (static_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

    app = create_app(db_path=db_file, token=TEST_TOKEN, static_dir=static_dir)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    return client, headers, app.state.get_db(), db_file


# ---------- 1. Health / Static / Auth ----------


def test_health_and_static_are_public(client_and_db):
    client, _, _, _ = client_and_db

    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok" and body["version"] == "0.1.0"
    assert isinstance(body["build_id"], str) and body["build_id"]

    root = client.get("/")
    assert root.status_code == 200
    assert "Research Hub UI" in root.text

    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "console.log('ok')" in js.text

    # 路径穿越防护
    traversal = client.get("/static/../hub.sqlite3")
    assert traversal.status_code in (400, 404)


def test_index_fallback_when_static_missing(tmp_path: Path):
    app = create_app(
        db_path=tmp_path / "hub.sqlite3",
        token=TEST_TOKEN,
        static_dir=tmp_path / "not_created_yet",
    )
    client = TestClient(app)
    res = client.get("/")
    assert res.status_code == 200
    assert "Research Hub" in res.text


def test_bearer_auth_enforcement(client_and_db):
    client, headers, _, _ = client_and_db

    # 无 Header
    r1 = client.get("/api/projects")
    assert r1.status_code == 401
    assert r1.headers.get("www-authenticate") == "Bearer"

    # 错误 Token
    r2 = client.get("/api/projects", headers={"Authorization": "Bearer wrong-token"})
    assert r2.status_code == 401

    # 非 Bearer scheme 或格式错误
    r3 = client.get("/api/projects", headers={"Authorization": f"Basic {TEST_TOKEN}"})
    assert r3.status_code == 401

    r4 = client.get("/api/projects", headers={"Authorization": "Bearer"})
    assert r4.status_code == 401

    r5 = client.get("/api/projects", headers={"Authorization": f"Bearer {TEST_TOKEN} extra"})
    assert r5.status_code == 401

    # 正确 Token（大小写 scheme 兼容）
    r6 = client.get("/api/projects", headers=headers)
    assert r6.status_code == 200
    assert r6.json() == []

    r7 = client.get("/api/projects", headers={"Authorization": f"bearer {TEST_TOKEN}"})
    assert r7.status_code == 200


def test_auth_token_file_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RESEARCH_HUB_TOKEN", raising=False)
    missing_file = tmp_path / "missing-token"
    monkeypatch.setenv("RESEARCH_HUB_TOKEN_FILE", str(missing_file))

    app = create_app(db_path=tmp_path / "hub.sqlite3", static_dir=tmp_path / "static")
    client = TestClient(app)

    # 未配置任何 Token 时 fail-closed，绝不放行空 Token
    assert client.get("/api/projects").status_code == 401
    assert client.get("/api/projects", headers={"Authorization": "Bearer "}).status_code == 401

    # 生成 Token 文件后自动生效
    token_path, generated = ensure_token_file(missing_file)
    assert token_path == missing_file
    assert (token_path.stat().st_mode & 0o777) == 0o600

    ok = client.get("/api/projects", headers={"Authorization": f"Bearer {generated}"})
    assert ok.status_code == 200


# ---------- 2. SQLite WAL & Foreign Keys ----------


def test_sqlite_wal_and_foreign_keys(client_and_db):
    _, _, db, db_file = client_and_db
    # 触发 DB 初始化
    assert db.list_projects() == []

    conn = sqlite3.connect(str(db_file))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()

    with db._connection(write=False) as c:
        fk = c.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert fk == 1


# ---------- 3. Projects, RQs & Hypotheses ----------


def test_projects_rqs_and_hypotheses_lifecycle(client_and_db):
    client, headers, _, _ = client_and_db

    # 创建项目
    p1 = client.post(
        "/api/projects",
        headers=headers,
        json={
            "slug": "mahjong",
            "name": "Mahjong AI",
            "description": "立直麻将研究项目",
            "repo_path": "/workspace/projects/demo-lab",
        },
    )
    assert p1.status_code == 201
    assert p1.json()["slug"] == "mahjong"

    # 重复 slug 409
    dup = client.post(
        "/api/projects",
        headers=headers,
        json={"slug": "mahjong", "name": "Dup"},
    )
    assert dup.status_code == 409

    # 创建第二个项目检验跨项目隔离
    p2 = client.post(
        "/api/projects",
        headers=headers,
        json={"slug": "other", "name": "Other"},
    )
    assert p2.status_code == 201

    # 创建 RQ
    rq = client.post(
        "/api/projects/mahjong/rqs",
        headers=headers,
        json={
            "code": "RQ-1",
            "title": "显式事件序列建模是否优于扁平特征？",
            "description": "比较 Transformer 序列建模与 CNN 基线",
            "status": "active",
            "created_by": "lead",
        },
    )
    assert rq.status_code == 201
    rq_id = rq.json()["id"]

    # 更新 RQ
    rq_patched = client.patch(
        f"/api/rqs/{rq_id}",
        headers=headers,
        json={"status": "answered", "title": "显式事件序列建模显著优于扁平特征"},
    )
    assert rq_patched.status_code == 200
    assert rq_patched.json()["status"] == "answered"

    # 跨项目挂接 RQ 应被拒绝 (404)
    bad_hyp = client.post(
        "/api/projects/other/hypotheses",
        headers=headers,
        json={
            "rq_id": rq_id,
            "code": "H-X",
            "statement": "不应跨项目创建",
        },
    )
    assert bad_hyp.status_code == 404

    # 正常创建 Hypothesis
    hyp = client.post(
        "/api/projects/mahjong/hypotheses",
        headers=headers,
        json={
            "rq_id": rq_id,
            "code": "H-1.1",
            "statement": "加入完整牌河时序注意力可提升立直决策 Top-1 准确率",
            "prediction": "val_top1 >= 0.65 且 deal_in_rate 下降 >= 1.5%",
            "status": "testing",
            "updated_by": "researcher",
        },
    )
    assert hyp.status_code == 201
    hyp_id = hyp.json()["id"]
    assert hyp.json()["evidence_run_ids"] == []

    # 更新 Hypothesis
    hyp_upd = client.patch(
        f"/api/hypotheses/{hyp_id}",
        headers=headers,
        json={
            "status": "supported",
            "evidence_summary": "Exp C 在 2009 分片上领先基线 3.2%",
            "evidence_run_ids": [1, 2],
            "updated_by": "lead",
        },
    )
    assert hyp_upd.status_code == 200
    assert hyp_upd.json()["status"] == "supported"
    assert hyp_upd.json()["evidence_run_ids"] == [1, 2]

    # GET /rqs 返回带 hypotheses 的树结构
    rqs_list = client.get("/api/projects/mahjong/rqs", headers=headers)
    assert rqs_list.status_code == 200
    data = rqs_list.json()
    assert len(data) == 1
    assert len(data[0]["hypotheses"]) == 1
    assert data[0]["hypotheses"][0]["code"] == "H-1.1"


# ---------- 4. Experiment Runs & Compare ----------


def test_runs_and_compare_matrix(client_and_db):
    client, headers, _, _ = client_and_db
    client.post("/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"})
    rq_id = client.post(
        "/api/projects/mahjong/rqs",
        headers=headers,
        json={"code": "RQ-1", "title": "Architecture"},
    ).json()["id"]
    hyp_id = client.post(
        "/api/projects/mahjong/hypotheses",
        headers=headers,
        json={"rq_id": rq_id, "code": "H-1.1", "statement": "Transformer wins"},
    ).json()["id"]

    r1 = client.post(
        "/api/projects/mahjong/runs",
        headers=headers,
        json={
            "name": "exp-a-baseline",
            "exp_group": "Exp A",
            "hypothesis_id": hyp_id,
            "config": {"lr": 1e-3, "batch_size": 256},
            "git_commit": "abc1234",
            "gpuhub_job_id": 101,
            "status": "succeeded",
            "metrics": {"val_loss": 1.42, "top1_acc": 0.61, "note_str": "cnn"},
            "artifact_paths": ["/workspace/out/a.pt"],
        },
    )
    assert r1.status_code == 201
    r1_data = r1.json()
    assert r1_data["config"] == {"lr": 1e-3, "batch_size": 256}
    assert "config_json" not in r1_data
    assert r1_data["gpuhub_job_id"] == 101

    r2 = client.post(
        "/api/projects/mahjong/runs",
        headers=headers,
        json={
            "name": "exp-c-transformer",
            "exp_group": "Exp C",
            "hypothesis_id": hyp_id,
            "status": "running",
            "gpuhub_job_id": 102,
            "metrics": {"val_loss": 1.18, "top1_acc": 0.68},
        },
    )
    assert r2.status_code == 201
    r2_id = r2.json()["id"]

    # 更新 r2 状态和指标，不影响已有字段
    r2_upd = client.patch(
        f"/api/runs/{r2_id}",
        headers=headers,
        json={
            "status": "succeeded",
            "metrics": {"val_loss": 1.15, "top1_acc": 0.69, "deal_in_rate": 0.112},
            "notes": "收敛良好",
        },
    )
    assert r2_upd.status_code == 200
    assert r2_upd.json()["gpuhub_job_id"] == 102
    assert r2_upd.json()["metrics"]["val_loss"] == 1.15

    # 按过滤条件查询 runs
    filtered = client.get(
        "/api/projects/mahjong/runs",
        headers=headers,
        params={"exp_group": "Exp C", "status": "succeeded", "hypothesis_id": hyp_id},
    )
    assert filtered.status_code == 200
    assert [x["id"] for x in filtered.json()] == [r2_id]

    # 对照矩阵 compare
    cmp_res = client.get(
        "/api/projects/mahjong/runs/compare",
        headers=headers,
        params={"hypothesis_id": hyp_id},
    )
    assert cmp_res.status_code == 200
    cmp_data = cmp_res.json()
    assert len(cmp_data["runs"]) == 2
    assert cmp_data["metric_keys"] == ["deal_in_rate", "note_str", "top1_acc", "val_loss"]
    best = cmp_data["best_by_metric"]
    assert best["val_loss"]["run_id"] == r2_id
    assert best["val_loss"]["direction"] == "min"
    assert best["val_loss"]["value"] == 1.15
    assert best["top1_acc"]["run_id"] == r2_id
    assert best["top1_acc"]["direction"] == "max"
    assert best["top1_acc"]["value"] == 0.69
    assert best["deal_in_rate"]["direction"] == "min"
    assert "note_str" not in best


# ---------- 5. Tasks Dependencies, Ready Filter & Claim ----------


def test_tasks_dependencies_ready_and_claim(client_and_db):
    client, headers, db, _ = client_and_db
    client.post("/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"})

    t1 = client.post(
        "/api/projects/mahjong/tasks",
        headers=headers,
        json={
            "title": "冻结 Schema v1.0",
            "priority": "p0",
            "files": ["docs/spec.md"],
        },
    ).json()
    t2 = client.post(
        "/api/projects/mahjong/tasks",
        headers=headers,
        json={
            "title": "实现数据管线",
            "priority": "p0",
            "depends_on": [t1["id"]],
            "files": ["src/dataset.py"],
        },
    ).json()
    t3 = client.post(
        "/api/projects/mahjong/tasks",
        headers=headers,
        json={"title": "人工冻结项", "status": "blocked"},
    ).json()

    assert t1["is_blocked"] is False
    assert t1["unmet_deps"] == []
    assert t2["is_blocked"] is True
    assert t2["unmet_deps"] == [t1["id"]]
    assert t3["is_blocked"] is True

    # ready_only=true 仅返回 t1
    ready = client.get(
        "/api/projects/mahjong/tasks",
        headers=headers,
        params={"ready_only": "true"},
    )
    assert ready.status_code == 200
    assert [t["id"] for t in ready.json()] == [t1["id"]]

    # 认领被阻塞任务 t2：DB 抛 TaskBlockedError(ValueError("task_blocked"))，API 返回 409 且带 unmet_deps
    with pytest.raises(TaskBlockedError, match="task_blocked") as blocked_exc:
        db.claim_task(t2["id"], "agent-a")
    assert blocked_exc.value.unmet_deps == [t1["id"]]

    blocked_claim = client.post(
        f"/api/tasks/{t2['id']}/claim",
        headers=headers,
        json={"assignee": "agent-a"},
    )
    assert blocked_claim.status_code == 409
    assert blocked_claim.json()["detail"] == "task_blocked"
    assert blocked_claim.json()["unmet_deps"] == [t1["id"]]

    # 认领 t1 成功并变为 doing
    c1 = client.post(
        f"/api/tasks/{t1['id']}/claim",
        headers=headers,
        json={"assignee": "backend"},
    )
    assert c1.status_code == 200
    assert c1.json()["status"] == "doing"
    assert c1.json()["assignee"] == "backend"

    # 重复认领 t1 失败 (409)
    c1_again = client.post(
        f"/api/tasks/{t1['id']}/claim",
        headers=headers,
        json={"assignee": "other"},
    )
    assert c1_again.status_code == 409

    # 自依赖校验
    self_dep = client.patch(
        f"/api/tasks/{t1['id']}",
        headers=headers,
        json={"depends_on": [t1["id"]]},
    )
    assert self_dep.status_code == 400

    # 完成 t1 后，t2 自动解锁并出现在 ready_only 中
    done_t1 = client.patch(
        f"/api/tasks/{t1['id']}",
        headers=headers,
        json={"status": "done", "reviewer": "lead", "review_note": "LGTM"},
    )
    assert done_t1.status_code == 200
    assert done_t1.json()["review_note"] == "LGTM"

    ready_after = client.get(
        "/api/projects/mahjong/tasks",
        headers=headers,
        params={"ready_only": "true"},
    ).json()
    assert [t["id"] for t in ready_after] == [t2["id"]]
    assert ready_after[0]["is_blocked"] is False
    assert ready_after[0]["unmet_deps"] == []

    # 现在可以认领 t2
    c2 = client.post(
        f"/api/tasks/{t2['id']}/claim",
        headers=headers,
        json={"assignee": "data-eng"},
    )
    assert c2.status_code == 200
    assert c2.json()["status"] == "doing"


# ---------- 6. Docs Optimistic Locking (409) & Comments ----------


def test_docs_optimistic_locking_and_comments(client_and_db):
    client, headers, db, _ = client_and_db
    project = client.post(
        "/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"}
    ).json()

    # 首次 PUT 创建 version=1
    d1 = client.put(
        "/api/projects/mahjong/docs/spec",
        headers=headers,
        json={
            "title": "Schema v1.0",
            "content_md": "# Spec\nInitial content",
            "updated_by": "lead",
        },
    )
    assert d1.status_code == 200
    assert d1.json()["version"] == 1
    doc_id = d1.json()["id"]

    # 带正确 expected_version=1 更新 -> version=2
    d2 = client.put(
        "/api/projects/mahjong/docs/spec",
        headers=headers,
        json={
            "title": "Schema v1.0 (Revised)",
            "content_md": "# Spec\nRevised content",
            "expected_version": 1,
            "updated_by": "backend",
        },
    )
    assert d2.status_code == 200
    assert d2.json()["version"] == 2

    # 过时 expected_version=1 冲突 -> 409 且内容保持 version=2
    conflict = client.put(
        "/api/projects/mahjong/docs/spec",
        headers=headers,
        json={
            "title": "Stale Edit",
            "content_md": "Should not overwrite",
            "expected_version": 1,
            "updated_by": "stale-agent",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "version_conflict"
    assert conflict.json()["current_version"] == 2

    # DB 层同样抛出 VersionConflictError
    with pytest.raises(VersionConflictError) as exc_info:
        db.upsert_doc(project["id"], "spec", "Stale", "x", expected_version=1)
    assert exc_info.value.current_version == 2

    # 添加批注
    cm = client.post(
        f"/api/docs/{doc_id}/comments",
        headers=headers,
        json={
            "anchor_quote": "Revised content",
            "body": "建议补充张量 shape 表格",
            "author": "reviewer",
        },
    )
    assert cm.status_code == 201
    comment_id = cm.json()["id"]
    assert cm.json()["status"] == "open"
    assert cm.json()["resolved_at"] is None

    # 读取文档包含 comments；文档列表含 open_comments_count
    doc_detail = client.get("/api/projects/mahjong/docs/spec", headers=headers).json()
    assert doc_detail["version"] == 2
    assert len(doc_detail["comments"]) == 1

    docs_list = client.get("/api/projects/mahjong/docs", headers=headers).json()
    assert docs_list[0]["open_comments_count"] == 1

    # Resolve & Reopen
    resolved = client.patch(
        f"/api/comments/{comment_id}",
        headers=headers,
        json={"status": "resolved"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["resolved_at"] is not None

    docs_list_after = client.get("/api/projects/mahjong/docs", headers=headers).json()
    assert docs_list_after[0]["open_comments_count"] == 0

    reopened = client.patch(
        f"/api/comments/{comment_id}",
        headers=headers,
        json={"status": "open"},
    )
    assert reopened.status_code == 200
    assert reopened.json()["resolved_at"] is None


# ---------- 7. Findings & Lab Brief ----------


def test_findings_and_lab_brief(client_and_db):
    client, headers, _, _ = client_and_db
    client.post("/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"})
    rq_id = client.post(
        "/api/projects/mahjong/rqs",
        headers=headers,
        json={"code": "RQ-1", "title": "Tokenization"},
    ).json()["id"]

    # 创建 12 条发现，验证 brief 仅返回最新 10 条
    for i in range(12):
        res = client.post(
            "/api/projects/mahjong/findings",
            headers=headers,
            json={
                "title": f"发现 #{i}",
                "summary_md": f"实测结论 {i}",
                "author": "researcher",
                "rq_id": rq_id if i % 2 == 0 else None,
                "source_ref": f"shard-2009-{i}",
                "tags": ["2009", f"tag-{i}"],
            },
        )
        assert res.status_code == 201

    all_findings = client.get("/api/projects/mahjong/findings", headers=headers).json()
    assert len(all_findings) == 12
    assert all_findings[0]["title"] == "发现 #11"

    rq_findings = client.get(
        "/api/projects/mahjong/findings", headers=headers, params={"rq_id": rq_id}
    ).json()
    assert len(rq_findings) == 6

    # 创建一个 review 状态任务 + 一个 ready 任务 + 一份文档带批注
    client.post(
        "/api/projects/mahjong/tasks",
        headers=headers,
        json={"title": "Ready Task", "status": "todo"},
    )
    client.post(
        "/api/projects/mahjong/tasks",
        headers=headers,
        json={"title": "Review Task", "status": "review", "assignee": "dev"},
    )
    doc = client.put(
        "/api/projects/mahjong/docs/spec",
        headers=headers,
        json={"title": "Spec", "content_md": "hello"},
    ).json()
    client.post(
        f"/api/docs/{doc['id']}/comments",
        headers=headers,
        json={"body": "check this", "author": "lead"},
    )

    brief = client.get("/api/projects/mahjong/brief", headers=headers)
    assert brief.status_code == 200
    b = brief.json()
    assert b["project"]["slug"] == "mahjong"
    assert b["counts"]["rqs"] == 1
    assert b["counts"]["findings"] == 12
    assert b["counts"]["tasks_ready"] == 1
    assert b["counts"]["tasks_review"] == 1
    assert b["counts"]["open_comments"] == 1
    assert len(b["ready_tasks"]) == 1
    assert len(b["review_tasks"]) == 1
    assert len(b["docs"]) == 1
    assert b["docs"][0]["open_comments_count"] == 1
    assert len(b["recent_findings"]) == 10
    assert b["recent_findings"][0]["title"] == "发现 #11"


# ---------- 8. MCP Router Mounting & Auth Compatibility ----------


def test_mcp_mount_pattern_supports_with_and_without_trailing_slash(tmp_path: Path):
    """验证 app.py 与 CONTRACT.md 约定的 MCP router 挂载方式同时兼容 /mcp 与 /mcp/ 且受鉴权保护。"""
    db = HubDB(tmp_path / "mcp_mount.sqlite3")
    auth_dep = make_bearer_dependency(explicit_token=TEST_TOKEN)

    mcp_router = APIRouter()

    @mcp_router.post("")
    @mcp_router.post("/")
    def fake_mcp(payload: dict):
        return {"jsonrpc": "2.0", "id": payload.get("id"), "result": {"projects": len(db.list_projects())}}

    app = FastAPI()
    app.include_router(mcp_router, prefix="/mcp", dependencies=[Depends(auth_dep)])
    client = TestClient(app)

    # 未鉴权均 401
    assert client.post("/mcp", json={"id": 1}, follow_redirects=False).status_code == 401
    assert client.post("/mcp/", json={"id": 1}, follow_redirects=False).status_code == 401

    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    # 带鉴权均直接 200，无 307 重定向
    r_no_slash = client.post("/mcp", headers=headers, json={"id": 1}, follow_redirects=False)
    r_slash = client.post("/mcp/", headers=headers, json={"id": 2}, follow_redirects=False)
    assert r_no_slash.status_code == 200
    assert r_slash.status_code == 200
    assert r_no_slash.json()["id"] == 1
    assert r_slash.json()["id"] == 2


def test_env_driven_create_app_and_error_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证环境变量驱动的 create_app()、边界 404/400 以及 compare run_ids 过滤与并列最优。"""
    db_file = tmp_path / "env_hub.sqlite3"
    monkeypatch.setenv("RESEARCH_HUB_DB", str(db_file))
    monkeypatch.setenv("RESEARCH_HUB_TOKEN", "env-secret-tok")

    app = create_app(static_dir=tmp_path / "empty_static")
    client = TestClient(app)
    headers = {"Authorization": "Bearer env-secret-tok"}

    # 不存在资源的 404 边界
    assert client.get("/api/projects/missing/brief", headers=headers).status_code == 404
    assert client.patch("/api/rqs/9999", headers=headers, json={"status": "active"}).status_code == 404
    assert client.patch("/api/hypotheses/9999", headers=headers, json={"status": "testing"}).status_code == 404
    assert client.patch("/api/runs/9999", headers=headers, json={"status": "failed"}).status_code == 404
    assert client.patch("/api/tasks/9999", headers=headers, json={"status": "done"}).status_code == 404
    assert client.post("/api/tasks/9999/claim", headers=headers, json={"assignee": "a"}).status_code == 404
    assert client.post("/api/docs/9999/comments", headers=headers, json={"body": "x", "author": "a"}).status_code == 404
    assert client.patch("/api/comments/9999", headers=headers, json={"status": "resolved"}).status_code == 404

    client.post("/api/projects", headers=headers, json={"slug": "p1", "name": "P1"})
    assert client.get("/api/projects/p1/docs/missing", headers=headers).status_code == 404

    # 并列最优值与 run_ids 参数过滤
    r1 = client.post(
        "/api/projects/p1/runs",
        headers=headers,
        json={"name": "r1", "metrics": {"top1": 0.70, "val_loss": 1.2}},
    ).json()["id"]
    r2 = client.post(
        "/api/projects/p1/runs",
        headers=headers,
        json={"name": "r2", "metrics": {"top1": 0.70, "val_loss": 1.1}},
    ).json()["id"]
    r3 = client.post(
        "/api/projects/p1/runs",
        headers=headers,
        json={"name": "r3", "metrics": {"top1": 0.90, "val_loss": 0.8}},
    ).json()["id"]

    cmp_sub = client.get(
        "/api/projects/p1/runs/compare",
        headers=headers,
        params={"run_ids": f"{r1},{r2}"},
    )
    assert cmp_sub.status_code == 200
    data = cmp_sub.json()
    assert [r["id"] for r in data["runs"]] == [r1, r2]
    assert data["best_by_metric"]["top1"]["run_ids"] == [r1, r2]
    assert data["best_by_metric"]["val_loss"]["run_id"] == r2
    assert r3 not in [r["id"] for r in data["runs"]]

    bad_ids = client.get(
        "/api/projects/p1/runs/compare",
        headers=headers,
        params={"run_ids": "1,notanint"},
    )
    assert bad_ids.status_code == 400


def test_optional_real_mcp_mount_if_present(client_and_db):
    """若 mcp_server.py 已落盘，验证 app.py 自动将其挂到 /mcp 与 /mcp/ 并启用 Bearer 鉴权。"""
    client, headers, _, _ = client_and_db
    try:
        import research_hub.mcp_server  # noqa: F401
    except ImportError:
        pytest.skip("mcp_server.py 尚未落盘，跳过真实 MCP 挂载断言")

    ping_req = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    assert client.post("/mcp", json=ping_req, follow_redirects=False).status_code == 401
    assert client.post("/mcp/", json=ping_req, follow_redirects=False).status_code == 401

    r1 = client.post("/mcp", headers=headers, json=ping_req, follow_redirects=False)
    r2 = client.post("/mcp/", headers=headers, json=ping_req, follow_redirects=False)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["result"] == {}
    assert r2.json()["result"] == {}


# ---------- 9. Security Surface, Nullable Field Clearing & NaN/Inf Rejection ----------


def test_openapi_docs_disabled_by_default(client_and_db):
    """默认关闭 /docs、/redoc、/openapi.json，收口暴露面。"""
    client, headers, _, _ = client_and_db
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
        assert client.get(path, headers=headers).status_code == 404


def test_clear_nullable_fields_on_run_and_task(client_and_db):
    """验证 update_run / update_task 支持显式传 null 清空可空列，且省略时保留原值。"""
    client, headers, _, _ = client_and_db
    client.post("/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"})
    rq_id = client.post(
        "/api/projects/mahjong/rqs",
        headers=headers,
        json={"code": "RQ-1", "title": "Architecture"},
    ).json()["id"]
    hyp_id = client.post(
        "/api/projects/mahjong/hypotheses",
        headers=headers,
        json={"rq_id": rq_id, "code": "H-1.1", "statement": "Transformer wins"},
    ).json()["id"]

    run_id = client.post(
        "/api/projects/mahjong/runs",
        headers=headers,
        json={
            "name": "exp-nullable",
            "hypothesis_id": hyp_id,
            "gpuhub_job_id": 777,
        },
    ).json()["id"]

    # 未传 hypothesis_id / gpuhub_job_id 时保持原值
    keep_run = client.patch(
        f"/api/runs/{run_id}",
        headers=headers,
        json={"notes": "keep links"},
    )
    assert keep_run.status_code == 200
    assert keep_run.json()["hypothesis_id"] == hyp_id
    assert keep_run.json()["gpuhub_job_id"] == 777

    # 显式传 null 时清空可空列
    cleared_run = client.patch(
        f"/api/runs/{run_id}",
        headers=headers,
        json={"hypothesis_id": None, "gpuhub_job_id": None},
    )
    assert cleared_run.status_code == 200
    assert cleared_run.json()["hypothesis_id"] is None
    assert cleared_run.json()["gpuhub_job_id"] is None

    # 再次读取确认落盘，且赋无效 hypothesis_id 仍拦截 404
    runs = client.get("/api/projects/mahjong/runs", headers=headers).json()
    assert runs[0]["hypothesis_id"] is None
    assert runs[0]["gpuhub_job_id"] is None
    assert (
        client.patch(
            f"/api/runs/{run_id}",
            headers=headers,
            json={"hypothesis_id": 99999},
        ).status_code
        == 404
    )

    task_id = client.post(
        "/api/projects/mahjong/tasks",
        headers=headers,
        json={"title": "Linked task", "rq_id": rq_id},
    ).json()["id"]

    # 未传 rq_id 时保持原值
    keep_task = client.patch(
        f"/api/tasks/{task_id}",
        headers=headers,
        json={"priority": "p0"},
    )
    assert keep_task.status_code == 200
    assert keep_task.json()["rq_id"] == rq_id

    # 显式传 null 清空 rq_id
    cleared_task = client.patch(
        f"/api/tasks/{task_id}",
        headers=headers,
        json={"rq_id": None},
    )
    assert cleared_task.status_code == 200
    assert cleared_task.json()["rq_id"] is None

    tasks = client.get("/api/projects/mahjong/tasks", headers=headers).json()
    assert tasks[0]["rq_id"] is None
    assert (
        client.patch(
            f"/api/tasks/{task_id}",
            headers=headers,
            json={"rq_id": 99999},
        ).status_code
        == 404
    )


def test_reject_nan_and_inf_in_json_fields(client_and_db):
    """验证 db._json_dumps(allow_nan=False) 拒收 NaN/Inf：DB 抛 ValueError，REST API 返回 400。"""
    client, headers, db, _ = client_and_db
    project = client.post(
        "/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"}
    ).json()

    # DB 层直接拒收 NaN / Inf
    with pytest.raises(ValueError):
        db.create_run(project["id"], name="nan-run", metrics={"val_loss": float("nan")})
    with pytest.raises(ValueError):
        db.create_run(project["id"], name="inf-run", config={"lr": float("inf")})

    # REST API POST 传非标准 JSON NaN / Infinity -> 400，且不落库
    json_headers = {**headers, "Content-Type": "application/json"}
    bad_post_nan = client.post(
        "/api/projects/mahjong/runs",
        headers=json_headers,
        content='{"name": "bad-nan", "metrics": {"val_loss": NaN}}',
    )
    assert bad_post_nan.status_code == 400

    bad_post_inf = client.post(
        "/api/projects/mahjong/runs",
        headers=json_headers,
        content='{"name": "bad-inf", "config": {"nested": {"x": Infinity}}}',
    )
    assert bad_post_inf.status_code == 400
    assert client.get("/api/projects/mahjong/runs", headers=headers).json() == []

    # REST API PATCH 与 DB update_run 传 -Infinity -> 拒绝且原值不被破坏
    valid_run = client.post(
        "/api/projects/mahjong/runs",
        headers=headers,
        json={"name": "good-run", "metrics": {"val_loss": 1.25}},
    ).json()
    with pytest.raises(ValueError):
        db.update_run(valid_run["id"], metrics={"val_loss": float("-inf")})

    bad_patch = client.patch(
        f"/api/runs/{valid_run['id']}",
        headers=json_headers,
        content='{"metrics": {"val_loss": -Infinity}}',
    )
    assert bad_patch.status_code == 400
    after = client.get("/api/projects/mahjong/runs", headers=headers).json()
    assert after[0]["metrics"] == {"val_loss": 1.25}


# ---------- 10. v0.2 Default Project, Merge Metrics, Tool Feedback & rh CLI ----------


def test_resolve_project_slug_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """验证默认项目解析优先级：显式入参 > RESEARCH_HUB_DEFAULT_PROJECT > 单项目自动推断。"""
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)
    db = HubDB(tmp_path / "resolve.sqlite3")

    # 无项目且未指定 -> ValueError
    with pytest.raises(ValueError, match="可用项目"):
        db.resolve_project_slug()

    # 单项目 -> 自动推断，且 get_lab_brief() 零参直出
    db.create_project("mahjong", "Mahjong AI")
    assert db.resolve_project_slug() == "mahjong"
    assert db.resolve_project_slug("   ") == "mahjong"
    assert db.get_lab_brief()["project"]["slug"] == "mahjong"

    # 多项目且无环境变量 -> ValueError 并列出全部可用 slug
    db.create_project("vision", "Vision Lab")
    with pytest.raises(ValueError) as exc_info:
        db.resolve_project_slug()
    assert "mahjong" in str(exc_info.value)
    assert "vision" in str(exc_info.value)

    # 环境变量生效，且显式入参优先级更高
    monkeypatch.setenv("RESEARCH_HUB_DEFAULT_PROJECT", "vision")
    assert db.resolve_project_slug() == "vision"
    assert db.resolve_project_slug("mahjong") == "mahjong"


def test_update_run_merge_metrics_default_and_replace(client_and_db):
    """验证 update_run 默认增量合并 metrics，显式 merge_metrics=False 时全量替换。"""
    client, headers, _, _ = client_and_db
    client.post("/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"})
    run_id = client.post(
        "/api/projects/mahjong/runs",
        headers=headers,
        json={
            "name": "exp-merge",
            "metrics": {"val_loss": 1.50, "top1_acc": 0.60},
        },
    ).json()["id"]

    # 默认 merge_metrics=True：更新 val_loss、新增 deal_in_rate、保留 top1_acc
    merged = client.patch(
        f"/api/runs/{run_id}",
        headers=headers,
        json={"metrics": {"val_loss": 1.18, "deal_in_rate": 0.11}},
    )
    assert merged.status_code == 200
    assert merged.json()["metrics"] == {
        "val_loss": 1.18,
        "top1_acc": 0.60,
        "deal_in_rate": 0.11,
    }

    # 显式 merge_metrics=False：全量替换为新字典
    replaced = client.patch(
        f"/api/runs/{run_id}",
        headers=headers,
        json={"metrics": {"final_score": 99.5}, "merge_metrics": False},
    )
    assert replaced.status_code == 200
    assert replaced.json()["metrics"] == {"final_score": 99.5}

    # 仅传 merge_metrics=False 不传 metrics 时保留现状
    noop = client.patch(
        f"/api/runs/{run_id}",
        headers=headers,
        json={"merge_metrics": False, "notes": "keep metrics"},
    )
    assert noop.status_code == 200
    assert noop.json()["metrics"] == {"final_score": 99.5}


def test_tool_feedback_crud_auth_and_brief_counts(client_and_db):
    """验证 /api/feedback* 全套路由鉴权、排序、过滤、状态流转与 brief 计数。"""
    client, headers, _, _ = client_and_db
    client.post("/api/projects", headers=headers, json={"slug": "mahjong", "name": "Mahjong"})
    client.post("/api/projects", headers=headers, json={"slug": "other", "name": "Other"})

    # 未鉴权一律 401
    assert client.get("/api/feedback").status_code == 401
    assert client.post("/api/feedback", json={"title": "x"}).status_code == 401
    assert client.get("/api/feedback/next?timeout=0").status_code == 401
    assert client.patch("/api/feedback/1", json={"status": "fixing"}).status_code == 401

    # 仅传 title 的最低门槛上报（全局反馈 project_slug=""）
    fb1 = client.post(
        "/api/feedback",
        headers=headers,
        json={"title": "exp_update_run 希望默认增量合并指标"},
    )
    assert fb1.status_code == 201
    fb1_data = fb1.json()
    assert fb1_data["status"] == "open"
    assert fb1_data["severity"] == "bug"
    assert fb1_data["reporter"] == "admin"
    assert fb1_data["repro_payload"] == {}
    assert fb1_data["resolved_at"] is None

    # 带项目与 blocker 级别上报
    fb2 = client.post(
        "/api/feedback",
        headers=headers,
        json={
            "title": "lab_brief 无默认项目时不够省事",
            "tool_name": "lab_brief",
            "description": "希望零参调用直接读取 mahjong",
            "severity": "blocker",
            "repro_payload": {"arguments": {}},
            "reporter": "researcher",
            "project_slug": "mahjong",
        },
    )
    assert fb2.status_code == 201
    fb2_id = fb2.json()["id"]

    # 另一项目反馈不应计入 mahjong 的 brief
    client.post(
        "/api/feedback",
        headers=headers,
        json={"title": "other 项目问题", "project_slug": "other"},
    )

    # NaN repro_payload 拒收 400
    bad_fb = client.post(
        "/api/feedback",
        headers={**headers, "Content-Type": "application/json"},
        content='{"title": "nan", "repro_payload": {"x": NaN}}',
    )
    assert bad_fb.status_code == 400

    # 列表排序：open 优先，同状态 blocker 排在 bug 前
    all_fb = client.get("/api/feedback", headers=headers).json()
    assert len(all_fb) == 3
    assert all_fb[0]["id"] == fb2_id

    # 条件过滤
    mahjong_fb = client.get(
        "/api/feedback",
        headers=headers,
        params={"project_slug": "mahjong", "severity": "blocker"},
    ).json()
    assert [x["id"] for x in mahjong_fb] == [fb2_id]

    # brief 中的 open_feedback 计数（包含全局 "" + "mahjong" 共 2 条）
    brief = client.get("/api/projects/mahjong/brief", headers=headers).json()
    assert brief["counts"]["open_feedback"] == 2
    assert brief["counts"]["unresolved_feedback"] == 2

    # 接单 fixing -> resolved_at 仍为 None，open_feedback 降为 1，unresolved_feedback 仍为 2
    fixing = client.patch(
        f"/api/feedback/{fb2_id}",
        headers=headers,
        json={"status": "fixing", "assigned_to": "oncall"},
    )
    assert fixing.status_code == 200
    assert fixing.json()["status"] == "fixing"
    assert fixing.json()["assigned_to"] == "oncall"
    assert fixing.json()["resolved_at"] is None

    brief_mid = client.get("/api/projects/mahjong/brief", headers=headers).json()
    assert brief_mid["counts"]["open_feedback"] == 1
    assert brief_mid["counts"]["fixing_feedback"] == 1
    assert brief_mid["counts"]["unresolved_feedback"] == 2

    # 结单 fixed -> 自动填 resolved_at
    fixed = client.patch(
        f"/api/feedback/{fb2_id}",
        headers=headers,
        json={
            "status": "fixed",
            "fix_commit": "abc1234",
            "resolution_note": "已支持默认项目推断并补回归单测",
        },
    )
    assert fixed.status_code == 200
    assert fixed.json()["status"] == "fixed"
    assert fixed.json()["fix_commit"] == "abc1234"
    assert fixed.json()["resolved_at"] is not None

    # 重开为 open -> 清空 resolved_at
    reopened = client.patch(
        f"/api/feedback/{fb2_id}",
        headers=headers,
        json={"status": "open"},
    )
    assert reopened.status_code == 200
    assert reopened.json()["resolved_at"] is None

    # 不存在 ID 返回 404
    assert client.get("/api/feedback/99999", headers=headers).status_code == 404
    assert (
        client.patch(
            "/api/feedback/99999", headers=headers, json={"status": "fixed"}
        ).status_code
        == 404
    )


def test_feedback_long_poll_immediate_and_millisecond_wakeup(client_and_db):
    """验证 /api/feedback/next 与 HubDB.wait_for_open_feedback 的即时返回、毫秒唤醒与优雅退出。"""
    client, headers, db, _ = client_and_db

    # 无 open 反馈时超时返回 {"feedback": None}
    empty = client.get("/api/feedback/next", headers=headers, params={"timeout": 0.05})
    assert empty.status_code == 200
    assert empty.json() == {"feedback": None}

    # 后台线程等待 5s，主线程 60ms 后通过 REST API 写入新反馈 -> 毫秒级唤醒
    holder: dict[str, object] = {}

    def waiter() -> None:
        t0 = time.monotonic()
        holder["item"] = db.wait_for_open_feedback(timeout_sec=5.0)
        holder["elapsed"] = time.monotonic() - t0

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    time.sleep(0.06)

    created = client.post(
        "/api/feedback",
        headers=headers,
        json={"title": "实时唤醒测试", "tool_name": "rh"},
    ).json()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert holder["item"] is not None
    assert holder["item"]["id"] == created["id"]  # type: ignore[index]
    assert float(holder["elapsed"]) < 1.0  # type: ignore[arg-type]

    # 多条 open 反馈存在时，/api/feedback/next 立即返回最早一条（id ASC）
    client.post("/api/feedback", headers=headers, json={"title": "第二条反馈"})
    nxt = client.get("/api/feedback/next", headers=headers, params={"timeout": 5})
    assert nxt.status_code == 200
    assert nxt.json()["feedback"]["id"] == created["id"]

    # 全部关闭后，验证 shutdown_waiters 可立即唤醒等待者避免停机卡死
    for item in db.list_feedback(status="open"):
        db.update_feedback(item["id"], status="fixed")

    stop_holder: dict[str, object] = {}

    def stop_waiter() -> None:
        t0 = time.monotonic()
        stop_holder["item"] = db.wait_for_open_feedback(timeout_sec=5.0)
        stop_holder["elapsed"] = time.monotonic() - t0

    t2 = threading.Thread(target=stop_waiter, daemon=True)
    t2.start()
    time.sleep(0.05)
    db.shutdown_waiters()
    t2.join(timeout=2.0)
    assert not t2.is_alive()
    assert stop_holder["item"] is None
    assert float(stop_holder["elapsed"]) < 1.0  # type: ignore[arg-type]
    db.resume_waiters()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_rh_cli_end_to_end_with_live_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """启动真实本地 uvicorn 服务，端到端验证 rh brief / tasks / feedback / watch-feedback / fix-done。"""
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)
    db_file = tmp_path / "cli_live.sqlite3"
    app = create_app(db_path=db_file, token=TEST_TOKEN, static_dir=tmp_path / "static")
    db = app.state.get_db()
    proj = db.create_project("mahjong", "Mahjong Research", description="立直麻将实验")
    db.create_task(proj["id"], title="准备训练分片", priority="p0", files=["src/data.py"])

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "测试 uvicorn 服务未能在 5s 内启动"

    try:
        base_args = ["--url", base_url, "--token", TEST_TOKEN]

        # 1) rh brief（省略 slug，单项目自动推断）
        assert cli.main([*base_args, "brief"]) == 0
        out = capsys.readouterr().out
        assert "mahjong" in out
        assert "准备训练分片" in out

        # 2) rh tasks --ready --json
        assert cli.main([*base_args, "tasks", "--ready", "--json"]) == 0
        tasks_json = json.loads(capsys.readouterr().out)
        assert len(tasks_json) == 1
        assert tasks_json[0]["title"] == "准备训练分片"

        # 3) 先挂起 watch-feedback，再用另一个线程提交 feedback 验证毫秒唤醒
        watch_result: dict[str, Any] = {}

        def run_watch() -> None:
            t0 = time.monotonic()
            # 直接通过 HubClient 调 /api/feedback/next 验证长轮询并发唤醒
            client = cli.HubClient(base_url=base_url, token=TEST_TOKEN)
            watch_result["resp"] = client.request(
                "GET", "/api/feedback/next", params={"timeout": 5}, timeout=10
            )
            watch_result["elapsed"] = time.monotonic() - t0

        w_thread = threading.Thread(target=run_watch, daemon=True)
        w_thread.start()
        time.sleep(0.08)

        assert (
            cli.main(
                [
                    *base_args,
                    "feedback",
                    "CLI 一行反馈测试",
                    "--tool",
                    "rh",
                    "--detail",
                    "测试复现细节",
                    "--severity",
                    "ux",
                    "--reporter",
                    "tester",
                    "--json",
                ]
            )
            == 0
        )
        fb_created = json.loads(capsys.readouterr().out)
        fb_id = fb_created["id"]
        assert fb_created["severity"] == "ux"

        w_thread.join(timeout=3.0)
        assert not w_thread.is_alive()
        assert watch_result["resp"]["feedback"]["id"] == fb_id
        assert watch_result["elapsed"] < 1.5

        # 4) rh watch-feedback --once 命中当前 open 反馈并打印 JSON 退出 0
        assert cli.main([*base_args, "watch-feedback", "--timeout", "2", "--once"]) == 0
        watched_fb = json.loads(capsys.readouterr().out)
        assert watched_fb["id"] == fb_id
        assert watched_fb["title"] == "CLI 一行反馈测试"

        # 5) rh fix-done 结单
        assert (
            cli.main(
                [
                    *base_args,
                    "fix-done",
                    str(fb_id),
                    "--note",
                    "已完成修复并回归验证",
                    "--commit",
                    "deadbeef",
                    "--json",
                ]
            )
            == 0
        )
        fb_done = json.loads(capsys.readouterr().out)
        assert fb_done["status"] == "fixed"
        assert fb_done["fix_commit"] == "deadbeef"
        assert fb_done["resolved_at"] is not None

        # 6) 结单后无 open 反馈，watch-feedback --timeout 0.05 --once 返回 {"feedback": null}
        assert cli.main([*base_args, "watch-feedback", "--timeout", "0.05", "--once"]) == 0
        assert json.loads(capsys.readouterr().out) == {"feedback": None}
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5.0)


# ---------- 11. v0.3 Multi-User Personal Tokens, RBAC & Identity Binding ----------


def test_multi_user_tokens_storage_security_and_admin_rbac(client_and_db):
    """验证多用户 Token 哈希落库（绝无明文）、双轨鉴权、admin RBAC 403、吊销与启禁用即时生效。"""
    client, root_headers, _, db_file = client_and_db

    # Root Token 的 /api/me 身份
    me_root = client.get("/api/me", headers=root_headers)
    assert me_root.status_code == 200
    assert me_root.json() == {
        "user_id": None,
        "username": "admin",
        "display_name": "管理员",
        "role": "admin",
        "auth_type": "root_token",
        "token_id": None,
        "token_label": "service-token",
    }

    # 创建 member 用户并自动签发首枚个人 Token
    created = client.post(
        "/api/admin/users",
        headers=root_headers,
        json={
            "username": "alice",
            "display_name": "爱丽丝",
            "role": "member",
            "issue_token": True,
            "token_label": "laptop",
        },
    )
    assert created.status_code == 201
    body = created.json()
    alice = body["user"]
    tok_meta = body["token"]
    raw_token = tok_meta["token"]
    assert raw_token.startswith("rh_")
    assert tok_meta["token_prefix"] == raw_token[:12]
    assert "token_hash" not in tok_meta
    assert len(alice["tokens"]) == 1
    assert "token" not in alice["tokens"][0]
    assert "token_hash" not in alice["tokens"][0]

    # 校验 SQLite 底层落盘：严禁出现明文，且 token_hash 为精确 SHA-256
    expected_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute("SELECT token_prefix, token_hash FROM api_tokens").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == raw_token[:12]
        assert rows[0][1] == expected_hash
        assert raw_token not in str(rows)
    finally:
        conn.close()

    # 重复用户名返回 409
    dup = client.post(
        "/api/admin/users",
        headers=root_headers,
        json={"username": "alice", "role": "member"},
    )
    assert dup.status_code == 409

    # 个人 Token 访问 /api/me 并更新 last_used_at
    alice_headers = {"Authorization": f"Bearer {raw_token}"}
    me_alice = client.get("/api/me", headers=alice_headers)
    assert me_alice.status_code == 200
    assert me_alice.json() == {
        "user_id": alice["id"],
        "username": "alice",
        "display_name": "爱丽丝",
        "role": "member",
        "auth_type": "user_token",
        "token_id": tok_meta["id"],
        "token_label": "laptop",
    }

    users_list = client.get("/api/admin/users", headers=root_headers).json()
    assert len(users_list) == 1
    assert users_list[0]["tokens"][0]["last_used_at"] is not None
    assert "token_hash" not in users_list[0]["tokens"][0]

    # 非管理员调用全部 /api/admin/* 必须 403
    assert client.get("/api/admin/users", headers=alice_headers).status_code == 403
    assert (
        client.post(
            "/api/admin/users",
            headers=alice_headers,
            json={"username": "hacker"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/admin/users/{alice['id']}",
            headers=alice_headers,
            json={"role": "admin"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/admin/users/{alice['id']}/tokens",
            headers=alice_headers,
            json={"label": "self"},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/admin/tokens/{tok_meta['id']}",
            headers=alice_headers,
        ).status_code
        == 403
    )

    # 个人 admin 角色 Token 可正常管理用户
    boss_res = client.post(
        "/api/admin/users",
        headers=root_headers,
        json={"username": "lead", "display_name": "总控", "role": "admin"},
    ).json()
    boss_headers = {"Authorization": f"Bearer {boss_res['token']['token']}"}
    assert client.get("/api/admin/users", headers=boss_headers).status_code == 200

    # 吊销 Token 后立刻 401
    revoked = client.delete(
        f"/api/admin/tokens/{tok_meta['id']}",
        headers=boss_headers,
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None
    assert "token_hash" not in revoked.json()
    assert client.get("/api/me", headers=alice_headers).status_code == 401
    assert client.get("/api/projects", headers=alice_headers).status_code == 401

    # 增发新 Token 后恢复登录
    tok2 = client.post(
        f"/api/admin/users/{alice['id']}/tokens",
        headers=boss_headers,
        json={"label": "desktop"},
    )
    assert tok2.status_code == 201
    alice_headers_2 = {"Authorization": f"Bearer {tok2.json()['token']}"}
    assert client.get("/api/me", headers=alice_headers_2).status_code == 200

    # 禁用用户后其全部未吊销 Token 立刻 401，重新启用后恢复
    disabled = client.patch(
        f"/api/admin/users/{alice['id']}",
        headers=boss_headers,
        json={"is_active": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["is_active"] is False
    assert client.get("/api/me", headers=alice_headers_2).status_code == 401

    reenabled = client.patch(
        f"/api/admin/users/{alice['id']}",
        headers=boss_headers,
        json={"is_active": True, "display_name": "Alice Chen"},
    )
    assert reenabled.status_code == 200
    assert reenabled.json()["is_active"] is True
    assert client.get("/api/me", headers=alice_headers_2).json()["display_name"] == "Alice Chen"


def test_server_side_identity_binding_prevents_spoofing(client_and_db):
    """验证普通成员/Agent 所有写操作服务端强制绑定署名防冒充，管理员允许代录或省略自动填自己。"""
    client, root_headers, _, _ = client_and_db
    client.post("/api/projects", headers=root_headers, json={"slug": "mahjong", "name": "Mahjong"})

    alice_tok = client.post(
        "/api/admin/users",
        headers=root_headers,
        json={"username": "alice", "role": "member"},
    ).json()["token"]["token"]
    bot_tok = client.post(
        "/api/admin/users",
        headers=root_headers,
        json={"username": "mahjong-bot", "role": "agent"},
    ).json()["token"]["token"]
    alice_h = {"Authorization": f"Bearer {alice_tok}"}
    bot_h = {"Authorization": f"Bearer {bot_tok}"}

    # 1. RQ created_by 防冒充
    rq = client.post(
        "/api/projects/mahjong/rqs",
        headers=alice_h,
        json={"code": "RQ-1", "title": "测试身份绑定", "created_by": "admin"},
    ).json()
    assert rq["created_by"] == "alice"

    # 2. Hypothesis create & patch updated_by 防冒充
    hyp = client.post(
        "/api/projects/mahjong/hypotheses",
        headers=alice_h,
        json={
            "rq_id": rq["id"],
            "code": "H-1.1",
            "statement": "假设",
            "updated_by": "lead",
        },
    ).json()
    assert hyp["updated_by"] == "alice"

    hyp_patch = client.patch(
        f"/api/hypotheses/{hyp['id']}",
        headers=bot_h,
        json={"status": "testing", "updated_by": "alice"},
    ).json()
    assert hyp_patch["updated_by"] == "mahjong-bot"

    # 3. Run created_by 防冒充
    run = client.post(
        "/api/projects/mahjong/runs",
        headers=bot_h,
        json={"name": "bot-run", "created_by": "alice"},
    ).json()
    assert run["created_by"] == "mahjong-bot"

    # 4. Task create & claim（含空 body 省略 assignee 与冒充 assignee）
    t1 = client.post(
        "/api/projects/mahjong/tasks",
        headers=alice_h,
        json={"title": "任务1", "created_by": "admin"},
    ).json()
    assert t1["created_by"] == "alice"

    c1 = client.post(
        f"/api/tasks/{t1['id']}/claim",
        headers=alice_h,
        json={"assignee": "admin"},
    )
    assert c1.status_code == 200
    assert c1.json()["assignee"] == "alice"

    t2 = client.post(
        "/api/projects/mahjong/tasks",
        headers=bot_h,
        json={"title": "任务2"},
    ).json()
    c2 = client.post(f"/api/tasks/{t2['id']}/claim", headers=bot_h, json={})
    assert c2.status_code == 200
    assert c2.json()["assignee"] == "mahjong-bot"

    # 5. Doc updated_by & Doc comment author（省略/冒充均绑定）
    doc = client.put(
        "/api/projects/mahjong/docs/spec",
        headers=alice_h,
        json={"title": "Spec", "content_md": "# hi", "updated_by": "lead"},
    ).json()
    assert doc["updated_by"] == "alice"

    cm1 = client.post(
        f"/api/docs/{doc['id']}/comments",
        headers=alice_h,
        json={"body": "批注1", "author": "boss"},
    ).json()
    assert cm1["author"] == "alice"

    cm2 = client.post(
        f"/api/docs/{doc['id']}/comments",
        headers=bot_h,
        json={"body": "批注2"},
    ).json()
    assert cm2["author"] == "mahjong-bot"

    # 6. Finding author 防冒充与省略补齐
    f1 = client.post(
        "/api/projects/mahjong/findings",
        headers=alice_h,
        json={"title": "发现1", "summary_md": "内容", "author": "boss"},
    ).json()
    assert f1["author"] == "alice"

    f2 = client.post(
        "/api/projects/mahjong/findings",
        headers=bot_h,
        json={"title": "发现2", "summary_md": "内容"},
    ).json()
    assert f2["author"] == "mahjong-bot"

    # 7. Feedback reporter 防冒充与省略补齐
    fb1 = client.post(
        "/api/feedback",
        headers=alice_h,
        json={"title": "反馈1", "reporter": "admin"},
    ).json()
    assert fb1["reporter"] == "alice"

    fb2 = client.post(
        "/api/feedback",
        headers=bot_h,
        json={"title": "反馈2"},
    ).json()
    assert fb2["reporter"] == "mahjong-bot"

    # 8. 管理员代录与省略默认填自己
    t_admin_default = client.post(
        "/api/projects/mahjong/tasks",
        headers=root_headers,
        json={"title": "管理员默认任务"},
    ).json()
    assert t_admin_default["created_by"] == "admin"

    c_admin_default = client.post(
        f"/api/tasks/{t_admin_default['id']}/claim",
        headers=root_headers,
        json={},
    ).json()
    assert c_admin_default["assignee"] == "admin"

    f_admin_proxy = client.post(
        "/api/projects/mahjong/findings",
        headers=root_headers,
        json={"title": "代录发现", "summary_md": "ok", "author": "researcher"},
    ).json()
    assert f_admin_proxy["author"] == "researcher"


def test_rh_cli_whoami_and_token_management_live(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    """端到端验证 rh whoami 与 rh token issue / list / revoke。"""
    db_file = tmp_path / "cli_v03.sqlite3"
    app = create_app(db_path=db_file, token=TEST_TOKEN, static_dir=tmp_path / "static")

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started

    try:
        root_args = ["--url", base_url, "--token", TEST_TOKEN]

        # 1) Root Token 执行 rh whoami --json
        assert cli.main([*root_args, "whoami", "--json"]) == 0
        me_root = json.loads(capsys.readouterr().out)
        assert me_root["username"] == "admin"
        assert me_root["auth_type"] == "root_token"

        # 2) rh token issue 创建用户并签发 Token（含登录链接与 MCP 配置）
        assert (
            cli.main(
                [
                    *root_args,
                    "token",
                    "issue",
                    "alice",
                    "--name",
                    "爱丽丝",
                    "--role",
                    "member",
                    "--label",
                    "macbook",
                    "--json",
                ]
            )
            == 0
        )
        issued = json.loads(capsys.readouterr().out)
        assert issued["created_user"] is True
        alice_token = issued["token"]["token"]
        tok1_id = issued["token"]["id"]
        assert alice_token.startswith("rh_")
        assert f"/?token={alice_token}" in issued["login_url"]
        assert (
            issued["mcp_config"]["mcpServers"]["research-hub"]["headers"]["Authorization"]
            == f"Bearer {alice_token}"
        )

        # 3) 使用个人 Token 执行 rh whoami，且执行 rh token list 被 403 拒绝
        alice_args = ["--url", base_url, "--token", alice_token]
        assert cli.main([*alice_args, "whoami"]) == 0
        whoami_text = capsys.readouterr().out
        assert "@alice" in whoami_text
        assert "member" in whoami_text

        assert cli.main([*alice_args, "token", "list"]) == 1
        assert "403" in capsys.readouterr().err

        # 4) 再次对已存在用户 alice 执行 rh token issue -> 增发第二枚 Token
        assert (
            cli.main(
                [*root_args, "token", "issue", "alice", "--label", "ipad", "--json"]
            )
            == 0
        )
        issued2 = json.loads(capsys.readouterr().out)
        assert issued2["created_user"] is False
        assert issued2["token"]["label"] == "ipad"

        # 5) rh token list 展示两枚 Token 且不含明文
        assert cli.main([*root_args, "token", "list"]) == 0
        list_out = capsys.readouterr().out
        assert "@alice" in list_out
        assert "macbook" in list_out
        assert "ipad" in list_out
        assert alice_token not in list_out

        # 6) rh token revoke 吊销首枚 Token 后，该 Token 调 whoami 立刻失败 (401)
        assert cli.main([*root_args, "token", "revoke", str(tok1_id)]) == 0
        assert "已吊销" in capsys.readouterr().out

        assert cli.main([*alice_args, "whoami"]) == 1
        assert "401" in capsys.readouterr().err
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5.0)





# ---------- v0.4（CONTRACT.md 第 8 节）----------


def _loopback_client(app: FastAPI, host: str = "127.0.0.1") -> TestClient:
    # 连接对端为回环地址，Host 头为本机地址（模拟浏览器 / CLI 直连 http://127.0.0.1:8770）
    return TestClient(app, base_url="http://127.0.0.1:8770", client=(host, 51234))


def test_v04_localhost_bypass_auth_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", raising=False)
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TEST_TOKEN)

    # 127.0.0.1 / ::1 / ::ffff:127.0.0.1 无 Authorization 头 -> 本机管理员
    for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        c = _loopback_client(app, host)
        me = c.get("/api/me")
        assert me.status_code == 200, host
        assert me.json() == {
            "user_id": None,
            "username": "local-admin",
            "display_name": "本机管理员",
            "role": "admin",
            "auth_type": "localhost_bypass",
            "token_id": None,
            "token_label": "localhost",
        }
        # MCP 同样生效（两种路径）
        for path in ("/mcp", "/mcp/"):
            r = c.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert r.status_code == 200, (host, path)

    local = _loopback_client(app)
    # 本机身份为 admin：可访问管理接口，写操作署名绑定为 local-admin
    assert local.get("/api/admin/users").status_code == 200
    local.post("/api/projects", json={"slug": "p", "name": "P"})
    rq = local.post("/api/projects/p/rqs", json={"code": "RQ-1", "title": "t"}).json()
    assert rq["created_by"] == "local-admin"

    # 带任意反代头一律拒绝（防 Nginx / Tunnel 冒充本机）
    for header in ("X-Forwarded-For", "Forwarded", "X-Real-IP"):
        r = local.get("/api/me", headers={header: "203.0.113.9"})
        assert r.status_code == 401, header
        assert r.headers.get("www-authenticate") == "Bearer"
        r = local.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={header: "127.0.0.1"},
        )
        assert r.status_code == 401, header

    # 其余反代 / 隧道痕迹同样拒绝
    for header in ("Via", "X-Forwarded-Host", "X-Forwarded-Proto", "CF-Connecting-IP", "True-Client-IP"):
        assert local.get("/api/me", headers={header: "x"}).status_code == 401, header

    # DNS 重绑定：恶意域名解析到 127.0.0.1 时 Host 为恶意域名 -> 拒绝
    for bad_host in ("rebind.evil.example", "rebind.evil.example:8770", "127.0.0.1.evil.example", "[::2]:8770", "127.0.0.1:notaport"):
        assert local.get("/api/me", headers={"Host": bad_host}).status_code == 401, bad_host
    for ok_host in ("127.0.0.1", "localhost:8770", "LOCALHOST", "[::1]:8770"):
        assert local.get("/api/me", headers={"Host": ok_host}).status_code == 200, ok_host

    # 跨站请求伪造：浏览器里任意网页向本机 /mcp 发 text/plain 简单请求 -> 拒绝
    csrf_body = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"whoami","arguments":{}}}'
    for hdrs in (
        {"Origin": "https://evil.example", "Content-Type": "text/plain"},
        {"Origin": "null", "Content-Type": "text/plain"},
        {"Sec-Fetch-Site": "cross-site", "Content-Type": "text/plain"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "http://127.0.0.1:8770", "Sec-Fetch-Site": "cross-site"},
    ):
        assert local.post("/mcp", content=csrf_body, headers=hdrs).status_code == 401, hdrs
        assert local.get("/api/me", headers=hdrs).status_code == 401, hdrs
    # 同源前端（Origin 为本机、Sec-Fetch-Site same-origin / none）照常放行
    for hdrs in (
        {"Origin": "http://127.0.0.1:8770", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://localhost:8770"},
        {"Sec-Fetch-Site": "none"},
    ):
        assert local.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=hdrs
        ).status_code == 200, hdrs

    # 伪造 Host 头无效：判定只看连接对端
    remote = TestClient(app, client=("192.168.1.50", 40000))
    assert remote.get("/api/me", headers={"Host": "127.0.0.1"}).status_code == 401
    assert remote.get("/api/me", headers={"Host": "localhost:8770"}).status_code == 401
    # 默认 testclient 主机同样不放行（含回环对端 + Host 为 testserver 的情形）
    assert TestClient(app).get("/api/me").status_code == 401
    assert TestClient(app, client=("127.0.0.1", 1)).get("/api/me").status_code == 401

    # 本机显式带坏 / 畸形 Token 仍 401（绝不降级），带好 Token 按 Token 身份
    assert local.get("/api/me", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert local.get("/api/me", headers={"Authorization": "Basic abc"}).status_code == 401
    assert local.get("/api/me", headers={"Authorization": ""}).status_code == 401
    good = local.get("/api/me", headers={"Authorization": f"Bearer {TEST_TOKEN}"})
    assert good.status_code == 200
    assert good.json()["auth_type"] == "root_token"

    # 本机可用个人 Token 测试身份与吊销 401
    issued = local.post(
        "/api/admin/users", json={"username": "alice", "role": "member"}
    ).json()
    alice_token = issued["token"]["token"]
    alice_hdr = {"Authorization": f"Bearer {alice_token}"}
    me = local.get("/api/me", headers=alice_hdr).json()
    assert me["username"] == "alice" and me["auth_type"] == "user_token"
    assert local.get("/api/admin/users", headers=alice_hdr).status_code == 403
    local.delete(f"/api/admin/tokens/{issued['token']['id']}")
    assert local.get("/api/me", headers=alice_hdr).status_code == 401

    # 开关关闭
    for off in ("0", "false", "off", "OFF"):
        monkeypatch.setenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", off)
        assert local.get("/api/me").status_code == 401, off
        assert local.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
        ).status_code == 401
    monkeypatch.setenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", "1")
    assert local.get("/api/me").status_code == 200


def test_v04_cli_without_token_on_live_loopback_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    monkeypatch.delenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", raising=False)
    monkeypatch.delenv("RESEARCH_HUB_DEFAULT_PROJECT", raising=False)
    app = create_app(db_path=tmp_path / "live.sqlite3", token=TEST_TOKEN, static_dir=tmp_path / "s")
    db = app.state.get_db()
    proj = db.create_project("mahjong", "Mahjong")
    db.create_checkpoint(
        proj["id"], code="CP-1", title="数据闸门", status="active",
        gate_criteria=[{"item": "零泄漏", "passed": True, "evidence_ref": "tests/test_replay.py"}, "回填一致"],
    )

    port = _find_free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    try:
        base = ["--url", f"http://127.0.0.1:{port}", "--token", ""]
        assert cli.HubClient(base_url=f"http://127.0.0.1:{port}", token="").token is None

        assert cli.main([*base, "whoami"]) == 0
        assert "local-admin" in capsys.readouterr().out

        assert cli.main([*base, "checkpoints"]) == 0
        out = capsys.readouterr().out
        assert "CP-1" in out and "验收 1/2" in out and "tests/test_replay.py" in out

        assert cli.main([*base, "checkpoints", "--json", "--status", "active"]) == 0
        cps = json.loads(capsys.readouterr().out)
        assert [c["code"] for c in cps] == ["CP-1"]

        assert cli.main([*base, "brief"]) == 0
        assert "科研闸门" in capsys.readouterr().out

        # 关闭本机免鉴权后，无 Token 的 CLI 得到友好 401 提示
        monkeypatch.setenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", "0")
        assert cli.main([*base, "whoami"]) == 1
        assert "未配置 Token" in capsys.readouterr().err
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _make_v03_legacy_db(path: Path) -> None:
    """按 v0.3 表结构（无 v0.4 新列 / 新表）构造老库并写入数据。"""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE projects (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', repo_path TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL);
        CREATE TABLE research_questions (id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, code TEXT NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            created_by TEXT NOT NULL DEFAULT 'agent', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE hypotheses (id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            rq_id INTEGER NOT NULL REFERENCES research_questions(id) ON DELETE CASCADE,
            code TEXT NOT NULL, statement TEXT NOT NULL, prediction TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open', evidence_summary TEXT NOT NULL DEFAULT '',
            evidence_run_ids TEXT NOT NULL DEFAULT '[]', updated_by TEXT NOT NULL DEFAULT 'agent',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE experiment_runs (id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            hypothesis_id INTEGER NULL REFERENCES hypotheses(id) ON DELETE SET NULL,
            name TEXT NOT NULL, exp_group TEXT NOT NULL DEFAULT '', config_json TEXT NOT NULL DEFAULT '{}',
            git_commit TEXT NOT NULL DEFAULT '', gpuhub_job_id INTEGER NULL,
            status TEXT NOT NULL DEFAULT 'planned', metrics_json TEXT NOT NULL DEFAULT '{}',
            artifact_paths_json TEXT NOT NULL DEFAULT '[]', notes TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT 'agent', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE findings (id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            rq_id INTEGER NULL REFERENCES research_questions(id) ON DELETE SET NULL,
            title TEXT NOT NULL, summary_md TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]', author TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO projects VALUES (1, 'legacy', 'Legacy', '', '', '2026-01-01T00:00:00Z');
        INSERT INTO research_questions VALUES (1, 1, 'RQ-1', '老问题', '', 'open', 'lead', 't', 't');
        INSERT INTO hypotheses VALUES (1, 1, 1, 'H-1', '老假设', '', 'testing', '证据', '[1]', 'lead', 't', 't');
        INSERT INTO experiment_runs VALUES (1, 1, 1, 'old_run', 'Exp C', '{"lr": 0.001}', 'abc', 42,
            'succeeded', '{"acc": 0.8}', '["outputs/a"]', '老备注', 'lead', 't', 't');
        INSERT INTO findings VALUES (1, 1, 1, '老发现', '内容', 'ref', '["x"]', 'lead', 't');
        """
    )
    conn.commit()
    conn.close()


def test_v04_legacy_db_migrates_in_place_without_data_loss(tmp_path: Path):
    path = tmp_path / "legacy.sqlite3"
    _make_v03_legacy_db(path)

    db = HubDB(path)
    db.init_schema()  # 重复初始化保持幂等
    HubDB(path)

    cols = lambda t: {r[1] for r in sqlite3.connect(path).execute(f"PRAGMA table_info({t})")}  # noqa: E731
    assert {"parent_run_id", "delta_summary", "seed", "verdict", "verdict_reason"} <= cols("experiment_runs")
    assert {"falsification_criteria", "confidence", "critique"} <= cols("hypotheses")
    assert "kind" in cols("findings")
    assert "gate_criteria_json" in cols("checkpoints")

    run = db.list_runs(1)[0]
    assert run["name"] == "old_run" and run["metrics"] == {"acc": 0.8} and run["gpuhub_job_id"] == 42
    assert run["config"] == {"lr": 0.001} and run["notes"] == "老备注"
    assert (run["parent_run_id"], run["delta_summary"], run["seed"], run["verdict"], run["verdict_reason"]) == (
        None, "", None, "pending", ""
    )
    hyp = db.list_rqs(1)[0]["hypotheses"][0]
    assert hyp["statement"] == "老假设" and hyp["evidence_run_ids"] == [1]
    assert (hyp["falsification_criteria"], hyp["confidence"], hyp["critique"]) == ("", 50, "")
    finding = db.list_findings(1)[0]
    assert finding["title"] == "老发现" and finding["kind"] == "observation"

    # 迁移后新列可写，且父 run 外键生效
    child = db.create_run(1, "child", exp_group="Exp C", parent_run_id=1, seed=1, verdict="keep")
    assert child["parent_run_id"] == 1
    brief = db.get_lab_brief("legacy")
    assert brief["checkpoints"] == [] and brief["active_checkpoint"] is None
    assert brief["program_doc"] is None
    assert brief["counts"]["checkpoints_total"] == 0


def test_v04_checkpoints_rest_lifecycle(client_and_db):
    client, headers, db, _ = client_and_db
    client.post("/api/projects", json={"slug": "mj", "name": "MJ"}, headers=headers)
    client.post("/api/projects", json={"slug": "other", "name": "O"}, headers=headers)
    rq = client.post("/api/projects/mj/rqs", json={"code": "RQ-1", "title": "q"}, headers=headers).json()
    run = client.post("/api/projects/mj/runs", json={"name": "r1"}, headers=headers).json()
    other_run = client.post("/api/projects/other/runs", json={"name": "x"}, headers=headers).json()

    created = client.post(
        "/api/projects/mj/checkpoints",
        json={
            "code": "CP-1",
            "title": "数据闸门",
            "stage": "数据",
            "gate_criteria": [
                {"item": "零泄漏"},
                {"id": "c9", "item": "回填一致", "passed": True, "evidence_ref": "run#1"},
            ],
            "status": "active",
            "linked_rq_ids": [rq["id"]],
            "linked_run_ids": [run["id"]],
            "created_by": "lead",
        },
        headers=headers,
    )
    assert created.status_code == 201
    cp = created.json()
    assert cp["gate_criteria"] == [
        {"id": "c1", "item": "零泄漏", "passed": False, "evidence_ref": ""},
        {"id": "c9", "item": "回填一致", "passed": True, "evidence_ref": "run#1"},
    ]
    assert (cp["passed_count"], cp["total_count"]) == (1, 2)
    assert cp["status"] == "active" and cp["created_by"] == "lead"
    assert cp["linked_rq_ids"] == [rq["id"]] and cp["linked_run_ids"] == [run["id"]]
    assert cp["signed_off_at"] is None and cp["signed_off_by"] == ""

    # 重复 code -> 409；跨项目关联 -> 404；非法状态 / 空 item -> 422
    dup = client.post("/api/projects/mj/checkpoints", json={"code": "CP-1", "title": "x"}, headers=headers)
    assert dup.status_code == 409
    bad_link = client.post(
        "/api/projects/mj/checkpoints",
        json={"code": "CP-9", "title": "x", "linked_run_ids": [other_run["id"]]},
        headers=headers,
    )
    assert bad_link.status_code == 404
    assert client.post(
        "/api/projects/mj/checkpoints", json={"code": "CP-8", "title": "x", "status": "done"}, headers=headers
    ).status_code == 422
    assert client.post(
        "/api/projects/mj/checkpoints", json={"code": "CP-8", "title": "x", "gate_criteria": [{"item": ""}]},
        headers=headers,
    ).status_code == 422
    client.post("/api/projects/mj/checkpoints", json={"code": "CP-2", "title": "基线"}, headers=headers)

    # 列表与状态过滤
    all_cps = client.get("/api/projects/mj/checkpoints", headers=headers).json()
    assert [c["code"] for c in all_cps] == ["CP-1", "CP-2"]
    active = client.get("/api/projects/mj/checkpoints?status=active", headers=headers).json()
    assert [c["code"] for c in active] == ["CP-1"]
    assert client.get("/api/projects/mj/checkpoints?status=nope", headers=headers).status_code == 400
    assert client.get("/api/projects/none/checkpoints", headers=headers).status_code == 404

    # 勾选验收项 + 挂证据 + 推进状态
    patched = client.patch(
        f"/api/checkpoints/{cp['id']}",
        json={
            "gate_criteria": [
                {"id": "c1", "item": "零泄漏", "passed": True, "evidence_ref": "tests/test_replay.py"},
                {"id": "c9", "item": "回填一致", "passed": True, "evidence_ref": "run#1"},
            ],
            "status": "awaiting_signoff",
            "description": "全部达成",
        },
        headers=headers,
    )
    assert patched.status_code == 200
    p = patched.json()
    assert (p["passed_count"], p["total_count"], p["status"]) == (2, 2, "awaiting_signoff")
    # passed / pivoted 终态只能经 signoff 拍板
    assert client.patch(
        f"/api/checkpoints/{cp['id']}", json={"status": "passed"}, headers=headers
    ).status_code == 409
    # 新建时不允许直接写终态
    assert client.post(
        "/api/projects/mj/checkpoints", json={"code": "CP-7", "title": "x", "status": "passed"}, headers=headers
    ).status_code == 409
    assert client.patch(
        f"/api/checkpoints/{cp['id']}", json={"code": "CP-2"}, headers=headers
    ).status_code == 409
    assert client.patch("/api/checkpoints/99999", json={"title": "x"}, headers=headers).status_code == 404

    # 拍板 Go
    signed = client.post(
        f"/api/checkpoints/{cp['id']}/signoff",
        json={"status": "passed", "decision_note": "数据管线达标，进入 CP-2", "signed_off_by": "human"},
        headers=headers,
    )
    assert signed.status_code == 200
    s = signed.json()
    assert s["status"] == "passed" and s["signed_off_by"] == "human"
    assert s["decision_note"] == "数据管线达标，进入 CP-2" and s["signed_off_at"]
    # 同值回写终态视为无操作（编辑已通过闸门的标题不受影响）
    same = client.patch(
        f"/api/checkpoints/{cp['id']}", json={"status": "passed", "title": "数据闸门 v2"}, headers=headers
    )
    assert same.status_code == 200 and same.json()["title"] == "数据闸门 v2"
    # 已拍板闸门：验收项与决策说明冻结（同值回写允许）
    assert client.patch(
        f"/api/checkpoints/{cp['id']}", json={"decision_note": "改写决策"}, headers=headers
    ).status_code == 409
    assert client.patch(
        f"/api/checkpoints/{cp['id']}",
        json={"gate_criteria": [{"id": "c1", "item": "零泄漏", "passed": False}]},
        headers=headers,
    ).status_code == 409
    assert client.patch(
        f"/api/checkpoints/{cp['id']}",
        json={"gate_criteria": s["gate_criteria"], "decision_note": s["decision_note"]},
        headers=headers,
    ).status_code == 200
    assert client.post(
        f"/api/checkpoints/{cp['id']}/signoff", json={"status": "active"}, headers=headers
    ).status_code == 422
    assert client.post(
        "/api/checkpoints/99999/signoff", json={"status": "pivoted"}, headers=headers
    ).status_code == 404

    # brief：active_checkpoint 取首个 active/awaiting_signoff；计数
    cp2 = all_cps[1]
    client.patch(f"/api/checkpoints/{cp2['id']}", json={"status": "active"}, headers=headers)
    brief = client.get("/api/projects/mj/brief", headers=headers).json()
    assert brief["active_checkpoint"]["code"] == "CP-2"
    assert [c["code"] for c in brief["checkpoints"]] == ["CP-1", "CP-2"]
    assert brief["counts"]["checkpoints_total"] == 2
    assert brief["counts"]["checkpoints_passed"] == 1
    assert brief["program_doc"] is None

    client.put(
        "/api/projects/mj/docs/program",
        json={"title": "研究宪章", "content_md": "# 宪章", "updated_by": "lead"},
        headers=headers,
    )
    brief = client.get("/api/projects/mj/brief", headers=headers).json()
    assert set(brief["program_doc"]) == {
        "id", "slug", "title", "version", "updated_by", "updated_at", "content_md"
    }
    assert brief["program_doc"]["content_md"] == "# 宪章"


def test_v04_checkpoint_identity_binding_for_members(client_and_db):
    client, headers, _, _ = client_and_db
    client.post("/api/projects", json={"slug": "mj", "name": "MJ"}, headers=headers)
    issued = client.post("/api/admin/users", json={"username": "bob", "role": "member"}, headers=headers).json()
    bob = {"Authorization": f"Bearer {issued['token']['token']}"}
    cp = client.post(
        "/api/projects/mj/checkpoints", json={"code": "CP-1", "title": "t", "created_by": "lead"}, headers=bob
    ).json()
    assert cp["created_by"] == "bob"
    signed = client.post(
        f"/api/checkpoints/{cp['id']}/signoff",
        json={"status": "pivoted", "signed_off_by": "lead"},
        headers=bob,
    ).json()
    assert signed["signed_off_by"] == "bob" and signed["status"] == "pivoted"
    # agent 角色不可自行 signoff 放行
    bot_issued = client.post("/api/admin/users", json={"username": "bot1", "role": "agent"}, headers=headers).json()
    bot_hdr = {"Authorization": f"Bearer {bot_issued['token']['token']}"}
    assert (
        client.post(
            f"/api/checkpoints/{cp['id']}/signoff",
            json={"status": "passed"},
            headers=bot_hdr,
        ).status_code
        == 403
    )
    # admin 省略署名时默认当前用户名
    cp2 = client.post("/api/projects/mj/checkpoints", json={"code": "CP-2", "title": "t"}, headers=headers).json()
    signed2 = client.post(f"/api/checkpoints/{cp2['id']}/signoff", json={"status": "passed"}, headers=headers).json()
    assert signed2["signed_off_by"] == "admin"


def test_v04_run_tree_and_grouped_compare(client_and_db):
    client, headers, _, _ = client_and_db
    client.post("/api/projects", json={"slug": "mj", "name": "MJ"}, headers=headers)
    client.post("/api/projects", json={"slug": "other", "name": "O"}, headers=headers)
    other = client.post("/api/projects/other/runs", json={"name": "x"}, headers=headers).json()

    base = client.post(
        "/api/projects/mj/runs",
        json={"name": "c-s0", "exp_group": "Exp C", "seed": 0, "metrics": {"acc": 0.70, "val_loss": 1.0}},
        headers=headers,
    ).json()
    assert (base["parent_run_id"], base["seed"], base["verdict"], base["delta_summary"]) == (None, 0, "pending", "")
    runs = [base]
    for seed, acc, loss, verdict in [(1, 0.72, 0.9, "keep"), (2, 0.74, 0.8, "keep")]:
        runs.append(
            client.post(
                "/api/projects/mj/runs",
                json={
                    "name": f"c-s{seed}", "exp_group": "Exp C", "seed": seed,
                    "parent_run_id": base["id"], "delta_summary": f"仅改 seed={seed}",
                    "verdict": verdict, "verdict_reason": "复现稳定",
                    "metrics": {"acc": acc, "val_loss": loss, "note": "str-ignored"},
                },
                headers=headers,
            ).json()
        )
    d = client.post(
        "/api/projects/mj/runs",
        json={"name": "d-s0", "exp_group": "Exp D", "seed": 0, "verdict": "crash", "metrics": {"acc": 0.5}},
        headers=headers,
    ).json()
    client.post("/api/projects/mj/runs", json={"name": "ungrouped", "metrics": {"acc": 0.99}}, headers=headers)
    assert runs[1]["parent_run_id"] == base["id"] and runs[1]["delta_summary"] == "仅改 seed=1"

    # 非法 verdict / 跨项目父 run / 不存在父 run
    assert client.post(
        "/api/projects/mj/runs", json={"name": "bad", "verdict": "great"}, headers=headers
    ).status_code == 422
    assert client.post(
        "/api/projects/mj/runs", json={"name": "bad", "parent_run_id": other["id"]}, headers=headers
    ).status_code == 404
    assert client.post(
        "/api/projects/mj/runs", json={"name": "bad", "parent_run_id": 99999}, headers=headers
    ).status_code == 404

    # PATCH：自引用 400、成环 400、跨项目 404、显式 null 清空
    assert client.patch(f"/api/runs/{base['id']}", json={"parent_run_id": base["id"]}, headers=headers).status_code == 400
    assert client.patch(
        f"/api/runs/{base['id']}", json={"parent_run_id": runs[1]["id"]}, headers=headers
    ).status_code == 400
    assert client.patch(f"/api/runs/{base['id']}", json={"parent_run_id": other["id"]}, headers=headers).status_code == 404
    assert client.patch(f"/api/runs/{d['id']}", json={"verdict": "nope"}, headers=headers).status_code == 422
    upd = client.patch(
        f"/api/runs/{d['id']}",
        json={"parent_run_id": base["id"], "verdict": "discard", "verdict_reason": "OOM", "delta_summary": "加辅助头"},
        headers=headers,
    ).json()
    assert (upd["parent_run_id"], upd["verdict"], upd["verdict_reason"], upd["delta_summary"]) == (
        base["id"], "discard", "OOM", "加辅助头"
    )
    cleared = client.patch(f"/api/runs/{d['id']}", json={"parent_run_id": None, "seed": None}, headers=headers).json()
    assert cleared["parent_run_id"] is None and cleared["seed"] is None
    assert cleared["verdict"] == "discard"  # 未提及字段保持不变

    cmp = client.get("/api/projects/mj/runs/compare", headers=headers).json()
    assert {"runs", "metric_keys", "best_by_metric", "grouped_by_exp_group"} <= set(cmp)
    groups = {g["exp_group"]: g for g in cmp["grouped_by_exp_group"]}
    assert set(groups) == {"Exp C", "Exp D"}  # 空 exp_group 不参与聚合
    gc = groups["Exp C"]
    assert gc["run_ids"] == [r["id"] for r in runs] and gc["n_runs"] == 3
    assert gc["seeds"] == [0, 1, 2]
    assert gc["verdicts"] == {"pending": 1, "keep": 2}
    acc = gc["metrics_summary"]["acc"]
    assert acc["n"] == 3
    assert acc["mean"] == pytest.approx(0.72)
    assert acc["std"] == pytest.approx(0.02)  # 样本标准差
    assert (acc["min"], acc["max"]) == (pytest.approx(0.70), pytest.approx(0.74))
    assert "note" not in gc["metrics_summary"]
    gd = groups["Exp D"]
    assert gd["seeds"] == [] and gd["verdicts"] == {"discard": 1}
    assert gd["metrics_summary"]["acc"] == {"n": 1, "mean": 0.5, "std": 0.0, "min": 0.5, "max": 0.5}


def test_v04_hypothesis_preregistration_and_finding_kinds(client_and_db):
    client, headers, _, _ = client_and_db
    client.post("/api/projects", json={"slug": "mj", "name": "MJ"}, headers=headers)
    rq = client.post("/api/projects/mj/rqs", json={"code": "RQ-1", "title": "q"}, headers=headers).json()

    h = client.post(
        "/api/projects/mj/hypotheses",
        json={"rq_id": rq["id"], "code": "H-1", "statement": "s",
              "falsification_criteria": "F1 差距 < 1 std 即证伪", "confidence": 70, "critique": "样本量混杂"},
        headers=headers,
    )
    assert h.status_code == 201
    hyp = h.json()
    assert (hyp["falsification_criteria"], hyp["confidence"], hyp["critique"]) == (
        "F1 差距 < 1 std 即证伪", 70, "样本量混杂"
    )
    default = client.post(
        "/api/projects/mj/hypotheses", json={"rq_id": rq["id"], "code": "H-2", "statement": "s"}, headers=headers
    ).json()
    assert (default["falsification_criteria"], default["confidence"], default["critique"]) == ("", 50, "")

    for bad in (-1, 101):
        assert client.post(
            "/api/projects/mj/hypotheses",
            json={"rq_id": rq["id"], "code": "H-x", "statement": "s", "confidence": bad},
            headers=headers,
        ).status_code == 400
        assert client.patch(
            f"/api/hypotheses/{hyp['id']}", json={"confidence": bad}, headers=headers
        ).status_code == 400
    upd = client.patch(
        f"/api/hypotheses/{hyp['id']}", json={"confidence": 0, "critique": "新质疑"}, headers=headers
    ).json()
    assert (upd["confidence"], upd["critique"], upd["falsification_criteria"]) == (0, "新质疑", "F1 差距 < 1 std 即证伪")
    rqs = client.get("/api/projects/mj/rqs", headers=headers).json()
    assert rqs[0]["hypotheses"][0]["confidence"] == 0

    # 发现录分类
    for kind in ("observation", "postmortem", "pivot", "literature"):
        r = client.post(
            "/api/projects/mj/findings",
            json={"title": f"f-{kind}", "summary_md": "x", "kind": kind},
            headers=headers,
        )
        assert r.status_code == 201 and r.json()["kind"] == kind
    plain = client.post("/api/projects/mj/findings", json={"title": "plain", "summary_md": "x"}, headers=headers).json()
    assert plain["kind"] == "observation"
    assert client.post(
        "/api/projects/mj/findings", json={"title": "b", "summary_md": "x", "kind": "rumor"}, headers=headers
    ).status_code == 422
    pivots = client.get("/api/projects/mj/findings?kind=pivot", headers=headers).json()
    assert [f["title"] for f in pivots] == ["f-pivot"]
    assert len(client.get("/api/projects/mj/findings?kind=observation", headers=headers).json()) == 2
    assert len(client.get("/api/projects/mj/findings", headers=headers).json()) == 5
    assert client.get("/api/projects/mj/findings?kind=rumor", headers=headers).status_code == 400


def test_v04_checkpoint_reopen_clears_signoff(client_and_db):
    client, headers, db, _ = client_and_db
    client.post("/api/projects", json={"slug": "mj", "name": "MJ"}, headers=headers)
    cp = client.post("/api/projects/mj/checkpoints", json={"code": "CP-1", "title": "t"}, headers=headers).json()
    client.post(
        f"/api/checkpoints/{cp['id']}/signoff", json={"status": "pivoted", "decision_note": "转向"}, headers=headers
    )
    reopened = client.patch(f"/api/checkpoints/{cp['id']}", json={"status": "active"}, headers=headers).json()
    assert reopened["status"] == "active"
    assert (reopened["signed_off_by"], reopened["signed_off_at"], reopened["decision_note"]) == ("", None, "")
    # 重新打开后验收项可再编辑
    upd = client.patch(
        f"/api/checkpoints/{cp['id']}", json={"gate_criteria": [{"item": "新标准"}]}, headers=headers
    ).json()
    assert upd["total_count"] == 1


def test_v04_concurrent_migration_of_legacy_db(tmp_path: Path):
    """服务 / seed / stdio 多进程同时启动迁移老库时不得出现 duplicate column 崩溃。"""
    import multiprocessing as mp

    for round_idx in range(5):
        path = tmp_path / f"race{round_idx}.sqlite3"
        _make_v03_legacy_db(path)
        ctx = mp.get_context("spawn")
        with ctx.Pool(4) as pool:
            results = pool.map(_open_hubdb_worker, [str(path)] * 4)
        assert results == ["ok"] * 4, results
        cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(experiment_runs)")}
        assert "verdict" in cols


def _open_hubdb_worker(path: str) -> str:
    try:
        HubDB(path)
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return repr(exc)


def test_v04_compare_overflow_and_int_bounds(client_and_db):
    client, headers, _, _ = client_and_db
    client.post("/api/projects", json={"slug": "mj", "name": "MJ"}, headers=headers)
    for v in (1.7e308, 1.7e308, -1.7e308):
        client.post(
            "/api/projects/mj/runs",
            json={"name": "big", "exp_group": "G", "metrics": {"huge": v, "acc": 0.5}},
            headers=headers,
        )
    cmp = client.get("/api/projects/mj/runs/compare", headers=headers)
    assert cmp.status_code == 200
    summary = cmp.json()["grouped_by_exp_group"][0]["metrics_summary"]
    assert summary["acc"]["mean"] == pytest.approx(0.5)
    for stats in summary.values():
        assert all(isinstance(stats[k], (int, float)) for k in ("mean", "std", "min", "max"))

    for body in ({"name": "x", "seed": 2**63}, {"name": "x", "parent_run_id": 2**64}, {"name": "x", "parent_run_id": 0}):
        assert client.post("/api/projects/mj/runs", json=body, headers=headers).status_code == 422, body
