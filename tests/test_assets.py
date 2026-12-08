"""v0.6（CONTRACT.md 10.3）：科研资产库 assets —— 数据层、REST、EventBus 广播、MCP 工具与 rh assets CLI。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_hub import cli
from research_hub.app import create_app
from research_hub.db import HubDB

TOKEN = "rh-assets-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def env(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html><body>RH</body></html>", encoding="utf-8")
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=TOKEN, static_dir=static_dir)
    db: HubDB = app.state.get_db()
    with TestClient(app) as client:
        for slug in ("mj", "other"):
            resp = client.post("/api/projects", json={"slug": slug, "name": slug}, headers=AUTH)
            assert resp.status_code == 201, resp.text
        yield app, client, db


def _pid(db: HubDB, slug: str) -> int:
    project = db.get_project_by_slug(slug)
    assert project is not None
    return int(project["id"])


def _call_tool(client: TestClient, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    return bool(result["isError"]), json.loads(result["content"][0]["text"])


# ---------------------------------------------------------------------------
# REST CRUD / 过滤 / 校验
# ---------------------------------------------------------------------------


def test_rest_crud_filters_and_metadata_roundtrip(env) -> None:
    _, client, db = env
    run = db.create_run(_pid(db, "mj"), name="exp_c")

    meta = {"games": 6897, "split": [0.8, 0.1, 0.1], "nested": {"中文": True}}
    resp = client.post(
        "/api/projects/mj/assets",
        json={"kind": "dataset", "name": "tenhou-2009", "version": "v1", "storage_uri": "/workspace/data/t",
              "size_human": "1.2 GB", "metadata": meta, "created_by": "alice"},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    ds = resp.json()
    assert ds["status"] == "ready" and ds["metadata"] == meta and ds["created_by"] == "alice"
    assert "metadata_json" not in ds and ds["source_run_id"] is None

    w = client.post(
        "/api/projects/mj/assets",
        json={"kind": "weight", "name": "exp_c-best", "status": "candidate", "source_run_id": run["id"]},
        headers=AUTH,
    ).json()
    assert w["source_run_id"] == run["id"] and w["source_run_name"] == "exp_c"
    repo = client.post(
        "/api/projects/mj/assets", json={"kind": "repo", "name": "mahjong", "sha256_or_commit": "abc123"}, headers=AUTH
    ).json()

    all_assets = client.get("/api/projects/mj/assets", headers=AUTH).json()
    assert [a["id"] for a in all_assets] == [ds["id"], w["id"], repo["id"]]
    assert [a["name"] for a in client.get("/api/projects/mj/assets?kind=weight", headers=AUTH).json()] == ["exp_c-best"]
    assert [a["kind"] for a in client.get("/api/projects/mj/assets?status=ready", headers=AUTH).json()] == ["dataset", "repo"]
    assert client.get("/api/projects/mj/assets?kind=repo&status=candidate", headers=AUTH).json() == []
    assert client.get("/api/projects/other/assets", headers=AUTH).json() == []
    assert client.get("/api/projects/nope/assets", headers=AUTH).status_code == 404

    # PATCH：部分更新、metadata 整体替换、source_run_id 显式 null 清空
    patched = client.patch(
        f"/api/assets/{w['id']}", json={"status": "best", "metadata": {"step": 2000}}, headers=AUTH
    ).json()
    assert patched["status"] == "best" and patched["metadata"] == {"step": 2000}
    assert patched["source_run_id"] == run["id"] and patched["name"] == "exp_c-best"
    cleared = client.patch(f"/api/assets/{w['id']}", json={"source_run_id": None}, headers=AUTH).json()
    assert cleared["source_run_id"] is None and cleared["source_run_name"] is None and cleared["status"] == "best"
    assert db.get_asset(w["id"])["metadata"] == {"step": 2000}

    # DELETE 返回被删记录；再次操作 404
    deleted = client.delete(f"/api/assets/{repo['id']}", headers=AUTH)
    assert deleted.status_code == 200 and deleted.json()["id"] == repo["id"]
    assert db.get_asset(repo["id"]) is None
    assert client.delete(f"/api/assets/{repo['id']}", headers=AUTH).status_code == 404
    assert client.patch(f"/api/assets/{repo['id']}", json={"status": "ready"}, headers=AUTH).status_code == 404


def test_rest_validation_errors(env) -> None:
    _, client, db = env
    url = "/api/projects/mj/assets"
    assert client.post(url, json={"kind": "model", "name": "x"}, headers=AUTH).status_code == 400
    assert client.post(url, json={"kind": "repo", "name": "x", "status": "done"}, headers=AUTH).status_code == 400
    assert client.get(f"{url}?kind=model", headers=AUTH).status_code == 400
    assert client.get(f"{url}?status=done", headers=AUTH).status_code == 400
    assert client.post(url, json={"kind": "repo", "name": "x", "bogus": 1}, headers=AUTH).status_code == 422
    assert client.post(url, json={"kind": "repo", "name": ""}, headers=AUTH).status_code == 422
    nan_body = '{"kind": "repo", "name": "x", "metadata": {"loss": NaN}}'
    resp = client.post(url, content=nan_body, headers={**AUTH, "Content-Type": "application/json"})
    assert resp.status_code == 400 and "NaN" in resp.json()["detail"]

    a = client.post(url, json={"kind": "repo", "name": "x"}, headers=AUTH).json()
    assert client.patch(f"/api/assets/{a['id']}", json={"status": "done"}, headers=AUTH).status_code == 400
    assert client.patch(f"/api/assets/{a['id']}", json={"kind": "model"}, headers=AUTH).status_code == 400
    assert client.patch(f"/api/assets/{a['id']}", json={"created_by": "x"}, headers=AUTH).status_code == 422

    # 来源 Run 必须属于同项目
    foreign_run = db.create_run(_pid(db, "other"), name="foreign")
    resp = client.post(url, json={"kind": "weight", "name": "w", "source_run_id": foreign_run["id"]}, headers=AUTH)
    assert resp.status_code == 400 and "source_run_id" in resp.json()["detail"]
    assert client.post(url, json={"kind": "weight", "name": "w", "source_run_id": 99999}, headers=AUTH).status_code == 400
    resp = client.patch(f"/api/assets/{a['id']}", json={"source_run_id": foreign_run["id"]}, headers=AUTH)
    assert resp.status_code == 400
    assert db.list_assets(_pid(db, "mj"))[0]["source_run_id"] is None

    # 数据层直接校验
    with pytest.raises(ValueError):
        db.create_asset(_pid(db, "mj"), kind="repo", name="y", metadata={"x": float("inf")})
    with pytest.raises(ValueError):
        db.update_asset(a["id"], unknown_field="1")


def test_member_created_by_bound_to_principal(env) -> None:
    _, client, db = env
    user = db.create_user("bob", role="member")
    token = db.issue_user_token(user["id"])["token"]
    resp = client.post(
        "/api/projects/mj/assets",
        json={"kind": "repo", "name": "r", "created_by": "mallory"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201 and resp.json()["created_by"] == "bob"


def test_run_deletion_sets_source_run_null(env) -> None:
    _, _, db = env
    run = db.create_run(_pid(db, "mj"), name="tmp-run")
    w = db.create_asset(_pid(db, "mj"), kind="weight", name="w", source_run_id=run["id"])
    assert w["source_run_id"] == run["id"]
    # HubDB 暂无删除 Run 的接口：直接用 SQL 验证外键 ON DELETE SET NULL
    conn = sqlite3.connect(db.db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM experiment_runs WHERE id = ?", (run["id"],))
        conn.commit()
    finally:
        conn.close()
    after = db.get_asset(w["id"])
    assert after is not None and after["source_run_id"] is None


# ---------------------------------------------------------------------------
# EventBus 广播
# ---------------------------------------------------------------------------


def test_write_ops_publish_assets_events(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app, client, db = env
    bus = app.state.event_bus
    events: list[dict[str, Any]] = []
    original = bus.publish

    def recorder(scope: str, **kwargs: Any) -> dict[str, Any]:
        event = original(scope, **kwargs)
        events.append(event)
        return event

    monkeypatch.setattr(bus, "publish", recorder)

    a = client.post("/api/projects/mj/assets", json={"kind": "dataset", "name": "d"}, headers=AUTH).json()
    client.patch(f"/api/assets/{a['id']}", json={"status": "staged"}, headers=AUTH)
    client.get("/api/projects/mj/assets", headers=AUTH)  # 读操作不广播
    client.delete(f"/api/assets/{a['id']}", headers=AUTH)
    # 失败的写操作不广播
    client.post("/api/projects/mj/assets", json={"kind": "bad", "name": "d"}, headers=AUTH)

    asset_events = [e for e in events if e["scope"] == "assets"]
    assert [(e["action"], e["entity_id"], e["project_slug"]) for e in asset_events] == [
        ("created", a["id"], "mj"),
        ("updated", a["id"], "mj"),
        ("deleted", a["id"], "mj"),
    ]


# ---------------------------------------------------------------------------
# MCP 工具
# ---------------------------------------------------------------------------


def test_mcp_asset_tools(env) -> None:
    _, client, db = env
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=AUTH).json()
    names = {t["name"] for t in tools["result"]["tools"]}
    assert {"asset_list", "asset_register", "asset_update"} <= names

    run = db.create_run(_pid(db, "mj"), name="exp_d")
    err, w = _call_tool(
        client,
        "asset_register",
        {"project_slug": "mj", "kind": "weight", "name": "exp_d-ckpt", "status": "candidate",
         "source_run_id": run["id"], "metadata": {"step": 100}, "created_by": "agent-x"},
    )
    assert not err and w["source_run_id"] == run["id"] and w["metadata"] == {"step": 100}
    assert w["created_by"] == "agent-x"  # Root Token 为 admin，可代录署名
    err, _ = _call_tool(client, "asset_register", {"project_slug": "mj", "kind": "repo", "name": "code"})
    assert not err

    err, listed = _call_tool(client, "asset_list", {"project_slug": "mj", "kind": "weight"})
    assert not err and [a["name"] for a in listed] == ["exp_d-ckpt"]
    err, listed = _call_tool(client, "asset_list", {"project_slug": "mj"})
    assert not err and len(listed) == 2

    err, updated = _call_tool(client, "asset_update", {"asset_id": w["id"], "status": "best", "version": "v2"})
    assert not err and (updated["status"], updated["version"]) == ("best", "v2")
    assert updated["source_run_id"] == run["id"]
    err, updated = _call_tool(client, "asset_update", {"asset_id": w["id"], "source_run_id": None})
    assert not err and updated["source_run_id"] is None

    # 错误路径
    err, payload = _call_tool(client, "asset_register", {"project_slug": "mj", "kind": "model", "name": "x"})
    assert err and "kind" in payload["message"]
    foreign = db.create_run(_pid(db, "other"), name="f")
    err, payload = _call_tool(
        client, "asset_register", {"project_slug": "mj", "kind": "weight", "name": "x", "source_run_id": foreign["id"]}
    )
    assert err and "source_run_id" in payload["message"]
    err, payload = _call_tool(client, "asset_update", {"asset_id": 9999, "status": "ready"})
    assert err
    err, payload = _call_tool(client, "asset_register", {"project_slug": "mj", "kind": "repo"})
    assert err and payload["error"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# CLI：rh assets
# ---------------------------------------------------------------------------


def _route_cli_to(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_request(self: cli.HubClient, method: str, path: str, *, params=None, body=None, timeout=15.0):
        params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        resp = client.request(method, path, params=params, json=body, headers=AUTH)
        if resp.status_code >= 400:
            raise cli.HubAPIError(f"HTTP {resp.status_code}: {resp.text}", status_code=resp.status_code)
        return resp.json()

    monkeypatch.setattr(cli.HubClient, "request", fake_request)


def test_cli_assets_table_and_filters(env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _, client, db = env
    pid = _pid(db, "mj")
    run = db.create_run(pid, name="exp_c_masked")
    db.create_asset(pid, kind="dataset", name="天凤-2009", version="2009", size_human="3.1 GB",
                    storage_uri="/workspace/data/tenhou")
    db.create_asset(pid, kind="weight", name="exp_c-best", status="best", source_run_id=run["id"],
                    storage_uri="outputs/exp_c_masked")
    db.create_asset(pid, kind="repo", name="demo-lab", storage_uri="/workspace/projects/demo-lab")
    _route_cli_to(client, monkeypatch)

    assert cli.main(["assets", "mj"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0] == "# 科研资产库 · mj"
    assert lines[1].split()[:6] == ["kind", "name", "version", "status", "size", "storage_uri"]
    assert "run" in lines[1].split()
    assert any("天凤-2009" in ln and "3.1 GB" in ln and "/workspace/data/tenhou" in ln for ln in lines)
    assert any("exp_c-best" in ln and f"#{run['id']} exp_c_masked" in ln for ln in lines)
    assert len(lines) == 5

    assert cli.main(["assets", "mj", "--kind", "weight"]) == 0
    out = capsys.readouterr().out
    assert "exp_c-best" in out and "demo-lab" not in out and "天凤" not in out

    assert cli.main(["assets", "mj", "--kind", "repo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [a["name"] for a in data] == ["demo-lab"]
    # 无来源 Run 时省略 run 列
    assert cli.main(["assets", "mj", "--kind", "dataset"]) == 0
    assert "run" not in capsys.readouterr().out.splitlines()[1].split()

    assert cli.main(["assets", "other"]) == 0
    assert "（暂无资产）" in capsys.readouterr().out
    assert cli.main(["assets", "missing"]) == 1


# ---------------------------------------------------------------------------
# seed_demo 演示资产幂等
# ---------------------------------------------------------------------------


def test_seed_demo_assets_idempotent(tmp_path: Path) -> None:
    from research_hub.seed_demo import seed_demo

    db = HubDB(tmp_path / "seed.sqlite3")
    first = seed_demo(db)
    assert first["created"] is True
    assert len(db.list_assets(first["project_id"])) == 2
    second = seed_demo(db)
    assert second["created"] is False
    assert len(db.list_assets(first["project_id"])) == 2
    weights = db.list_assets(first["project_id"], kind="weight")
    assert len(weights) == 1 and weights[0]["source_run_name"] == "ablation-rope-swiglu-125m-s42"
