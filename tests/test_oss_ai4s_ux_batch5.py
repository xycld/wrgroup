"""开源优化 Batch 5 回归测试：tracker wandb 风格接口 / 断线落盘 / GPU 采样、频道慢速模式与消息软撤回。"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import uvicorn
from fastapi.testclient import TestClient

from research_hub import tracker
from research_hub.app import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_app_client(tmp_path: Path):
    token = "test-admin-token-batch5"
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=token, static_dir=tmp_path)
    db = app.state.get_db()
    client = TestClient(app)
    proj = db.create_project("demo", "Demo Lab")
    return client, db, token, proj


def _hdr(token: str, **extra: str) -> dict[str, str]:
    out = {"Authorization": f"Bearer {token}"}
    out.update(extra)
    return out


# ---------------------------------------------------------------------------
# 1. tracker.py: wandb-style init/log/finish, spool_path fallback, GPU parser
# ---------------------------------------------------------------------------


def test_tracker_wandb_dropin_end_to_end(tmp_path: Path) -> None:
    token = "tracker-live-token"
    app = create_app(db_path=tmp_path / "hub.sqlite3", token=token, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("lab", "AI4S Lab")
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 5.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started

        tr = tracker.init(
            project=proj["slug"],
            name="exp-dropin",
            group="sweep-a",
            config={"lr": 1e-3, "epochs": 3},
            job_id=77,
            url=base_url,
            token=token,
            flush_interval=0.2,
            fail_silent=False,
        )
        assert tr.run_id > 0
        # 未传 step 时自动递增 (0, 1)，传入显式 step 时推进游标
        tracker.log({"train/loss": 2.5, "lr": 1e-3})
        tracker.log({"train/loss": 1.8}, epoch=1.0)
        tracker.log({"val/acc": 0.91}, step=10)
        tracker.finish(status="succeeded")

        run = db.get_run(tr.run_id)
        assert run is not None
        assert run["status"] == "succeeded"
        assert run["exp_group"] == "sweep-a"
        assert run["gpuhub_job_id"] == 77
        assert run["external_job_id"] == 77
        assert run["config"] == {"lr": 1e-3, "epochs": 3}
        assert run["metrics"]["train/loss"] == pytest.approx(1.8)
        assert run["metrics"]["val/acc"] == pytest.approx(0.91)

        series_resp = db.get_run_series(proj["id"], [tr.run_id])
        loss_steps = [p[0] for p in series_resp["series"]["train/loss"][0]["points"]]
        acc_steps = [p[0] for p in series_resp["series"]["val/acc"][0]["points"]]
        assert 0 in loss_steps
        assert 1 in loss_steps
        assert 10 in acc_steps
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)
        db.close()


def test_tracker_spool_fallback_when_offline(tmp_path: Path) -> None:
    spool = tmp_path / "offline" / "metrics.jsonl"
    dead_port = _free_port()
    with tracker.RunTracker(
        run_id=99,
        url=f"http://127.0.0.1:{dead_port}",
        token="offline-tok",
        flush_interval=3600.0,
        timeout=1.0,
        fail_silent=True,
        spool_path=spool,
    ) as tr:
        tr.log(step=5, loss=1.23, acc=0.55)
        tr.log(step=10, loss=0.98, acc=0.72)

    assert spool.is_file()
    lines = [ln for ln in spool.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    parsed = [tracker.parse_jsonl_record(ln) for ln in lines]
    assert parsed[0] is not None and parsed[0]["step"] == 5
    assert parsed[0]["metrics"]["loss"] == pytest.approx(1.23)
    assert parsed[1] is not None and parsed[1]["step"] == 10
    assert parsed[1]["metrics"]["acc"] == pytest.approx(0.72)


def test_tracker_sample_nvidia_gpu_parses_csv() -> None:
    fake_out = "0, 87, 24512, 68\n1, 42, 12000, 61\n"
    with patch(
        "research_hub.tracker.subprocess.run",
        return_value=SimpleNamespace(returncode=0, stdout=fake_out),
    ):
        metrics = tracker._sample_nvidia_gpu()
    assert metrics == {
        "sys/gpu0_util_pct": 87.0,
        "sys/gpu0_vram_mb": 24512.0,
        "sys/gpu0_temp_c": 68.0,
        "sys/gpu1_util_pct": 42.0,
        "sys/gpu1_vram_mb": 12000.0,
        "sys/gpu1_temp_c": 61.0,
    }


# ---------------------------------------------------------------------------
# 2. Channel slow_mode_seconds (Agent 频控，人类豁免)
# ---------------------------------------------------------------------------


def test_channel_slow_mode_rate_limits_agent_and_exempts_human(tmp_path: Path) -> None:
    client, db, admin_tok, proj = _make_app_client(tmp_path)
    try:
        alice = db.create_user("alice", display_name="Alice", role="member")
        alice_tok = db.issue_user_token(alice["id"])["token"]
        agent = db.create_agent(
            proj["id"],
            handle="alice-bot",
            owner_user_id=alice["id"],
            owner_username="alice",
            display_name="Alice Bot",
        )
        rha_tok = db.issue_agent_token(
            agent["id"], label="bot", actor_username="alice", actor_is_admin=False
        )["token"]

        ch = db.ensure_general_channel(proj["id"])
        # 开启 60 秒慢速模式
        r = client.patch(
            f"/api/channels/{ch['id']}",
            headers=_hdr(admin_tok),
            json={"slow_mode_seconds": 60},
        )
        assert r.status_code == 200
        assert r.json()["slow_mode_seconds"] == 60

        # Agent 第 1 条消息成功
        r1 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(rha_tok),
            json={"content_md": "first update"},
        )
        assert r1.status_code == 201

        # Agent 紧接着发第 2 条被 429 频控拦下
        r2 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(rha_tok),
            json={"content_md": "spam immediately"},
        )
        assert r2.status_code == 429
        assert "慢速模式" in r2.json()["detail"]

        # 人类成员连发两条不受慢速模式限制
        h1 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(alice_tok),
            json={"content_md": "human msg 1"},
        )
        h2 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(alice_tok),
            json={"content_md": "human msg 2"},
        )
        assert h1.status_code == 201
        assert h2.status_code == 201

        # 关闭慢速模式后 Agent 可立即恢复发言
        r_off = client.patch(
            f"/api/channels/{ch['id']}",
            headers=_hdr(admin_tok),
            json={"slow_mode_seconds": 0},
        )
        assert r_off.status_code == 200
        assert r_off.json()["slow_mode_seconds"] == 0

        r3 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(rha_tok),
            json={"content_md": "back online"},
        )
        assert r3.status_code == 201
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Message soft-retract (权限校验 + 内容清空 + FTS 同步清除)
# ---------------------------------------------------------------------------


def test_message_soft_retract_permissions_and_fts_cleanup(tmp_path: Path) -> None:
    client, db, admin_tok, proj = _make_app_client(tmp_path)
    try:
        alice = db.create_user("alice", display_name="Alice", role="member")
        alice_tok = db.issue_user_token(alice["id"])["token"]
        bob = db.create_user("bob", display_name="Bob", role="member")
        bob_tok = db.issue_user_token(bob["id"])["token"]
        agent = db.create_agent(
            proj["id"],
            handle="alice-worker",
            owner_user_id=alice["id"],
            owner_username="alice",
            display_name="Worker",
        )
        rha_tok = db.issue_agent_token(
            agent["id"], label="worker", actor_username="alice", actor_is_admin=False
        )["token"]

        ch = db.ensure_general_channel(proj["id"])
        # Agent 发一条包含特定关键词和 @bob 的消息
        sent = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(rha_tok),
            json={"content_md": "绝密调试错发字段XYZ987 @bob", "metadata": {"media_ids": [1]}},
        )
        assert sent.status_code == 201
        msg_id = sent.json()["id"]

        # 撤回前 FTS 可搜到
        before = db.search_messages(proj["id"], "XYZ987")
        assert before["count"] == 1

        # 无关成员 bob 试图撤回 -> 403
        deny = client.delete(f"/api/messages/{msg_id}", headers=_hdr(bob_tok))
        assert deny.status_code == 403

        # Agent 本人可撤回（也可由所属人类 alice 或管理员撤回）
        ok = client.delete(f"/api/messages/{msg_id}", headers=_hdr(rha_tok))
        assert ok.status_code == 200
        body = ok.json()
        assert body["content_md"] == "*(该消息已撤回)*"
        assert body["mentions"] == []
        assert body["is_pinned"] is False
        assert body["metadata"]["retracted"] is True
        assert body["metadata"]["retracted_by"] == "alice-worker"
        assert "media_ids" not in body["metadata"]

        # 撤回后 FTS 索引同步清除旧敏感内容
        after = db.search_messages(proj["id"], "XYZ987")
        assert after["count"] == 0

        # 所属人类也可撤回自己名下 Agent 的消息
        sent2 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(rha_tok),
            json={"content_md": "agent mistake 2"},
        )
        assert sent2.status_code == 201
        ok_owner = client.delete(f"/api/messages/{sent2.json()['id']}", headers=_hdr(alice_tok))
        assert ok_owner.status_code == 200
        assert ok_owner.json()["metadata"]["retracted"] is True

        # MCP compact chat_channels(action="retract") 同样可用
        sent3 = client.post(
            f"/api/channels/{ch['id']}/messages",
            headers=_hdr(rha_tok),
            json={"content_md": "mcp retract target"},
        )
        assert sent3.status_code == 201
        mcp_res = client.post(
            "/mcp",
            headers=_hdr(rha_tok),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "chat_channels",
                    "arguments": {"action": "retract", "message_id": sent3.json()["id"]},
                },
            },
        )
        assert mcp_res.status_code == 200
        res_payload = mcp_res.json()["result"]
        assert not res_payload.get("isError")
        data = json.loads(res_payload["content"][0]["text"])
        assert data["metadata"]["retracted"] is True
    finally:
        db.close()
