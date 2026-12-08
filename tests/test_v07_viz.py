"""Research Hub v0.7 科研可视化与训练监控全链路测试（DB / REST / SSE / MCP / CLI / SDK / 安全边界）。"""

from __future__ import annotations

import base64
import json
import socket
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
from research_hub.tracker import RunTracker, import_jsonl, parse_jsonl_record

TEST_TOKEN = "rh-test-v07-admin-token"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}

# 合法最小 1x1 透明 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
# 合法最小 JPEG 头
TINY_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
# 合法最小 WebP 头
TINY_WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00\x30\x01\x00\x9d\x01\x2a\x01\x00\x01\x00"
SAFE_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="#6c8cff"/></svg>'


@pytest.fixture()
def viz_env(tmp_path: Path) -> tuple[TestClient, HubDB, dict[str, Any], dict[str, Any]]:
    db_file = tmp_path / "hub.sqlite3"
    app = create_app(db_path=db_file, token=TEST_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻 Transformer 实验")
    r1 = db.create_run(proj["id"], name="exp_c_s42", exp_group="Exp C", status="running", seed=42)
    r2 = db.create_run(
        proj["id"],
        name="exp_d_s42",
        exp_group="Exp D",
        parent_run_id=r1["id"],
        delta_summary="+合法性辅助头",
        status="succeeded",
        verdict="keep",
        seed=42,
    )
    with TestClient(app) as client:
        yield client, db, proj, {"r1": r1, "r2": r2}


def _mcp_call(
    client: TestClient,
    name: str,
    arguments: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], Any]:
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers or AUTH_HEADERS,
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    body = json.loads(result["content"][0]["text"])
    return result, body


# ---------------------------------------------------------------------------
# 1. Step 级训练时序指标：批量写入、幂等覆盖、乱序不覆盖最新摘要、保极值降采样
# ---------------------------------------------------------------------------


def test_run_metrics_batch_idempotent_out_of_order_and_downsample(viz_env: Any) -> None:
    client, db, proj, runs = viz_env
    r1_id = runs["r1"]["id"]
    r2_id = runs["r2"]["id"]

    # 单步快捷上报
    resp = client.post(
        f"/api/runs/{r1_id}/metrics",
        json={"step": 100, "metrics": {"train/loss": 2.4, "val/acc": 0.35}, "epoch": 1.0},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["inserted"] == 2
    assert data["max_step"] == 100
    assert data["latest_metrics"]["train/loss"] == pytest.approx(2.4)

    # 幂等覆盖同 step=100，并追加 step=200
    resp2 = client.post(
        f"/api/runs/{r1_id}/metrics",
        json={
            "points": [
                {"step": 100, "metrics": {"train/loss": 2.3}, "wall_time": 1000.0},
                {"step": 200, "metrics": {"train/loss": 1.8, "val/acc": 0.48}, "wall_time": 1060.0},
            ]
        },
        headers=AUTH_HEADERS,
    )
    assert resp2.status_code == 201

    # 乱序补传历史 step=50：不得覆盖 experiment_runs.metrics 中 step=200 的最新值！
    resp3 = client.post(
        f"/api/runs/{r1_id}/metrics",
        json={"step": 50, "metrics": {"train/loss": 3.9}, "wall_time": 970.0},
        headers=AUTH_HEADERS,
    )
    assert resp3.status_code == 201
    run_after = db.get_run(r1_id)
    assert run_after is not None
    assert run_after["metrics"]["train/loss"] == pytest.approx(1.8)
    assert run_after["metrics"]["val/acc"] == pytest.approx(0.48)

    # 非法值拒绝（bool / 负 step / NaN / 空 points）
    assert (
        client.post(f"/api/runs/{r1_id}/metrics", json={"step": 300, "metrics": {"loss": True}}, headers=AUTH_HEADERS).status_code
        == 400
    )
    assert (
        client.post(f"/api/runs/{r1_id}/metrics", json={"points": []}, headers=AUTH_HEADERS).status_code
        == 400
    )

    # 保极值降采样验证：向 r2 写入 1000 个点并在 step=437 埋入 loss spike = 99.5
    pts = []
    for s in range(1000):
        val = 99.5 if s == 437 else (2.0 - s * 0.001)
        pts.append({"step": s, "metrics": {"train/loss": val}, "wall_time": 2000.0 + s})
    r_bulk = client.post(f"/api/runs/{r2_id}/metrics", json={"points": pts}, headers=AUTH_HEADERS)
    assert r_bulk.status_code == 201
    assert r_bulk.json()["inserted"] == 1000

    # 查询 r2 降采样到 60 点：必须保留首点(0)、尾点(999)、尖峰(437, 99.5) 且 step 严格递增
    s_resp = client.get(f"/api/runs/{r2_id}/metrics?max_points=60", headers=AUTH_HEADERS)
    assert s_resp.status_code == 200
    s_data = s_resp.json()
    entry = s_data["series"]["train/loss"][0]
    assert entry["total_points"] == 1000
    assert entry["downsampled"] is True
    sampled = entry["points"]
    assert len(sampled) <= 60
    assert sampled[0][0] == 0
    assert sampled[-1][0] == 999
    assert any(p[0] == 437 and p[1] == pytest.approx(99.5) for p in sampled)
    steps = [p[0] for p in sampled]
    assert steps == sorted(steps) and len(steps) == len(set(steps))

    # 多 Run 对比与项目 summary 接口
    sum_resp = client.get("/api/projects/mahjong/metrics/summary", headers=AUTH_HEADERS)
    assert sum_resp.status_code == 200
    assert set(sum_resp.json()["keys"]) == {"train/loss", "val/acc"}
    assert len(sum_resp.json()["runs"]) == 2

    multi_resp = client.get(
        f"/api/projects/mahjong/metrics/series?run_ids={r1_id},{r2_id}&keys=train/loss",
        headers=AUTH_HEADERS,
    )
    assert multi_resp.status_code == 200
    assert len(multi_resp.json()["series"]["train/loss"]) == 2


# ---------------------------------------------------------------------------
# 2. 科研图表制品库：上传、鉴权、Magic Bytes 强校验、SVG 消毒、去重与权限删除
# ---------------------------------------------------------------------------


def test_media_upload_security_etag_and_permissions(viz_env: Any) -> None:
    client, db, proj, runs = viz_env
    r1_id = runs["r1"]["id"]

    # 创建普通用户 alice 与 bob
    alice = db.create_user("alice", display_name="Alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="cli")["token"]
    bob = db.create_user("bob", display_name="Bob", role="member")
    bob_tok = db.issue_user_token(bob["id"], label="cli")["token"]

    # Alice 上传 PNG（尝试伪造 created_by="admin"，必须被强制绑定为 alice）
    up = client.post(
        "/api/projects/mahjong/media",
        json={
            "title": "Exp C 混淆矩阵",
            "filename": "../../evil/confusion.png",
            "data_base64": "data:image/png;base64," + base64.b64encode(TINY_PNG).decode(),
            "run_id": r1_id,
            "kind": "confusion",
            "step": 200,
            "caption": "立直阶段切牌分布",
            "tags": ["riichi", "confusion"],
            "created_by": "admin",
        },
        headers={"Authorization": f"Bearer {alice_tok}"},
    )
    assert up.status_code == 201
    media = up.json()
    assert media["created_by"] == "alice"
    assert media["mime_type"] == "image/png"
    assert "/" not in media["filename"] and ".." not in media["filename"]
    assert media["content_url"] == f"/api/media/{media['id']}/content"
    assert media["markdown"] == f"![Exp C 混淆矩阵](/api/media/{media['id']}/content)"

    # 读取内容：带有效 Token 成功且 ETag 304 + nosniff
    c_ok = client.get(media["content_url"], headers={"Authorization": f"Bearer {bob_tok}"})
    assert c_ok.status_code == 200
    assert c_ok.content == TINY_PNG
    assert c_ok.headers["x-content-type-options"] == "nosniff"
    etag = c_ok.headers["etag"]
    c_304 = client.get(
        media["content_url"],
        headers={"Authorization": f"Bearer {bob_tok}", "If-None-Match": etag},
    )
    assert c_304.status_code == 304

    # 伪装未鉴权远程访问（带 X-Forwarded-For 绕不过本机免密）：必须 401
    c_unauth = client.get(media["content_url"], headers={"X-Forwarded-For": "192.168.1.99"})
    assert c_unauth.status_code == 401

    # 上传安全 SVG（带 CSP sandbox 头）与 JPEG/WebP
    up_svg = client.post(
        "/api/projects/mahjong/media",
        json={"title": "架构图", "kind": "architecture", "data_base64": base64.b64encode(SAFE_SVG).decode()},
        headers=AUTH_HEADERS,
    )
    assert up_svg.status_code == 201
    svg_resp = client.get(up_svg.json()["content_url"], headers=AUTH_HEADERS)
    assert svg_resp.status_code == 200
    assert svg_resp.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in svg_resp.headers["content-security-policy"]

    for raw_img, mime in ((TINY_JPEG, "image/jpeg"), (TINY_WEBP, "image/webp")):
        r = client.post(
            "/api/projects/mahjong/media",
            json={"title": mime, "data_base64": base64.b64encode(raw_img).decode()},
            headers=AUTH_HEADERS,
        )
        assert r.status_code == 201 and r.json()["mime_type"] == mime

    # 恶意内容拦截：纯文本伪装 PNG、SVG 含 <script> / onload= / 外链 href、MIME 不符
    for bad_payload in (
        {"title": "fake", "data_base64": base64.b64encode(b"not-a-png").decode()},
        {
            "title": "xss1",
            "data_base64": base64.b64encode(b"<svg><script>alert(1)</script></svg>").decode(),
        },
        {
            "title": "xss2",
            "data_base64": base64.b64encode(b'<svg onload="alert(1)"></svg>').decode(),
        },
        {
            "title": "ssrf",
            "data_base64": base64.b64encode(b'<svg><image href="https://evil.example/x.png"/></svg>').decode(),
        },
        {
            "title": "mismatch",
            "content_type": "image/png",
            "data_base64": base64.b64encode(SAFE_SVG).decode(),
        },
    ):
        bad_r = client.post("/api/projects/mahjong/media", json=bad_payload, headers=AUTH_HEADERS)
        assert bad_r.status_code == 400, f"应拒绝恶意载荷: {bad_payload['title']}"

    # 权限删除：Bob 不可删 Alice 的图（403）；Alice 可删自己的图（200）
    del_forbidden = client.delete(
        f"/api/media/{media['id']}",
        headers={"Authorization": f"Bearer {bob_tok}"},
    )
    assert del_forbidden.status_code == 403

    # 再上传一份相同字节的 PNG（验证内容去重引用计数：删第一份后第二份仍可读）
    up_dup = client.post(
        "/api/projects/mahjong/media",
        json={"title": "副本图", "data_base64": base64.b64encode(TINY_PNG).decode()},
        headers=AUTH_HEADERS,
    )
    assert up_dup.status_code == 201
    dup_id = up_dup.json()["id"]

    del_ok = client.delete(
        f"/api/media/{media['id']}",
        headers={"Authorization": f"Bearer {alice_tok}"},
    )
    assert del_ok.status_code == 200
    # 第一份已删 404，第二份共享物理文件仍完好 200
    assert client.get(media["content_url"], headers=AUTH_HEADERS).status_code == 404
    assert client.get(f"/api/media/{dup_id}/content", headers=AUTH_HEADERS).status_code == 200


# ---------------------------------------------------------------------------
# 3. SSE 事件广播与 MCP 4 个新工具端到端
# ---------------------------------------------------------------------------


def test_viz_events_and_mcp_tools(viz_env: Any) -> None:
    client, db, proj, runs = viz_env
    r1_id = runs["r1"]["id"]

    events: list[tuple[str, str, Any]] = []
    db.add_change_listener(
        lambda scope, *, project_slug, entity_id, action: events.append((scope, project_slug, action))
    )

    # MCP exp_log_metrics
    res, logged = _mcp_call(
        client,
        "exp_log_metrics",
        {"run_id": r1_id, "step": 10, "metrics": {"train/loss": 1.95, "lr": 0.0003}},
    )
    assert res["isError"] is False
    assert logged["inserted"] == 2

    # MCP exp_get_series（省略 project_slug 自动单项目推断）
    res, series = _mcp_call(client, "exp_get_series", {"run_ids": [r1_id]})
    assert res["isError"] is False
    assert "train/loss" in series["series"]
    assert series["series"]["train/loss"][0]["points"] == [[10, pytest.approx(1.95), 0.0]]

    # MCP media_upload + media_list
    res, uploaded = _mcp_call(
        client,
        "media_upload",
        {
            "title": "Attention 热力图",
            "data_base64": base64.b64encode(TINY_PNG).decode(),
            "run_id": r1_id,
            "kind": "attention",
            "step": 10,
            "tags": ["layer4"],
        },
    )
    assert res["isError"] is False
    assert uploaded["markdown"].startswith("![Attention 热力图](/api/media/")

    res, listed = _mcp_call(client, "media_list", {"run_id": r1_id, "kind": "attention"})
    assert res["isError"] is False
    assert len(listed) == 1 and listed[0]["id"] == uploaded["id"]

    # 确认 SSE 广播涵盖 run_metrics 与 media 且带正确 project_slug
    assert ("run_metrics", "mahjong", "logged") in events
    assert ("media", "mahjong", "created") in events

    # GET /api/sdk/tracker.py 可下载有效 Python 源码
    sdk_resp = client.get("/api/sdk/tracker.py", headers=AUTH_HEADERS)
    assert sdk_resp.status_code == 200
    assert "class RunTracker" in sdk_resp.text


# ---------------------------------------------------------------------------
# 4. CLI（rh metrics / rh media）+ 零依赖 Python SDK（RunTracker / import_jsonl）
# ---------------------------------------------------------------------------


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_cli_and_tracker_sdk_live_http(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_file = tmp_path / "live.sqlite3"
    app = create_app(db_path=db_file, token=TEST_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻实验")
    run = db.create_run(proj["id"], name="exp_sdk", exp_group="Exp A")
    run_id = run["id"]

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 10.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started
        base_url = f"http://127.0.0.1:{port}"

        # 1) CLI: rh metrics log
        rc = cli_main(
            ["--url", base_url, "--token", TEST_TOKEN, "metrics", "log", str(run_id), "--step", "10", "train/loss=2.1", "val/acc=0.41"]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "step=10" in out

        # 2) CLI: rh metrics import（模拟 gpuhub progress.jsonl）
        jsonl_file = tmp_path / "progress.jsonl"
        jsonl_file.write_text(
            "\n".join(
                [
                    json.dumps({"step": 20, "ts": 1700000010.0, "loss": 1.85, "eval": {"acc": 0.46}}),
                    json.dumps({"step": 30, "ts": 1700000020.0, "loss": 1.62, "eval": {"acc": 0.51}, "epoch": 1.5}),
                    "not-json-line",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        assert parse_jsonl_record('{"step": 5, "loss": 1.1}') is not None
        rc = cli_main(
            ["--url", base_url, "--token", TEST_TOKEN, "metrics", "import", str(run_id), str(jsonl_file)]
        )
        assert rc == 0
        assert "max_step=30" in capsys.readouterr().out

        # 3) CLI: rh media upload & list
        png_path = tmp_path / "loss_curve.png"
        png_path.write_bytes(TINY_PNG)
        rc = cli_main(
            [
                "--url", base_url, "--token", TEST_TOKEN,
                "media", "upload", str(png_path),
                "--run", str(run_id),
                "--title", "CLI 图表",
                "--kind", "plot",
                "--step", "30",
            ]
        )
        assert rc == 0
        assert "![CLI 图表](/api/media/" in capsys.readouterr().out

        rc = cli_main(["--url", base_url, "--token", TEST_TOKEN, "media", "list", "--run", str(run_id)])
        assert rc == 0
        assert "CLI 图表" in capsys.readouterr().out

        # 4) Python SDK: RunTracker 上下文非阻塞批量上报 + log_image + import_jsonl
        with RunTracker(
            run_id,
            project_slug="mahjong",
            url=base_url,
            token=TEST_TOKEN,
            flush_interval=0.5,
            batch_size=2,
            fail_silent=False,
        ) as tr:
            tr.log(step=40, loss=1.40, lr=1e-4)
            tr.log(50, {"eval/acc": 0.55})
            uploaded = tr.log_image(TINY_PNG, title="SDK 上传图", kind="confusion", step=50)
            assert uploaded is not None and uploaded["mime_type"] == "image/png"

        imp_res = import_jsonl(run_id, jsonl_file, url=base_url, token=TEST_TOKEN, prefix="reimport")
        assert imp_res["records"] == 2
        assert "reimport/loss" in imp_res["keys"]

        series = db.get_run_series(proj["id"], [run_id])
        assert {"train/loss", "val/acc", "loss", "eval/acc", "lr", "reimport/loss"} <= set(series["keys"])
        media_all = db.list_media(proj["id"], run_id=run_id)
        assert len(media_all) == 2

        # 5) 静默容错验证：不可达地址下 fail_silent=True 绝不抛异常中断训练
        with RunTracker(run_id, url="http://127.0.0.1:1", token=TEST_TOKEN, timeout=1.0, fail_silent=True) as tr_bad:
            tr_bad.log(step=1, loss=1.0)
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
