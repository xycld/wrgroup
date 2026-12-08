"""v0.5（CONTRACT.md 第 9 节）：EventBus、SSE、MCP listChanged、静态资源防缓存、CLI 重试与 deploy.sh。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from research_hub import cli
from research_hub.app import create_app
from research_hub.db import HubDB
from research_hub.events import EventBus, compute_build_id, format_sse

TEST_TOKEN = "rh-v05-test-token"
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}
REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = REPO_ROOT / "scripts" / "deploy.sh"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveServer:
    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _LiveServer:
        self.thread.start()
        deadline = time.monotonic() + 5
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.server.started
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class _SSEReader:
    """在后台线程逐帧读取 SSE（标准库 urllib，独立于被测前端实现）。"""

    def __init__(self, url: str, headers: dict[str, str] | None = None) -> None:
        req = urllib.request.Request(url, headers=headers or {})
        self.resp = urllib.request.urlopen(req, timeout=15)
        self.frames: list[dict[str, Any]] = []
        self.closed = threading.Event()
        self._cv = threading.Condition()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        frame: dict[str, Any] = {"data": []}
        try:
            for raw in self.resp:
                line = raw.decode("utf-8").rstrip("\r\n")
                if line == "":
                    with self._cv:
                        self.frames.append(frame)
                        self._cv.notify_all()
                    frame = {"data": []}
                elif line.startswith(":"):
                    frame.setdefault("comments", []).append(line[1:].strip())
                else:
                    key, _, value = line.partition(":")
                    value = value[1:] if value.startswith(" ") else value
                    if key == "data":
                        frame["data"].append(value)
                    else:
                        frame[key] = value
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.closed.set()
            with self._cv:
                self._cv.notify_all()

    def wait_for(self, predicate: Any, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                for f in self.frames:
                    if predicate(f):
                        return f
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self.closed.is_set():
                    raise AssertionError(f"未等到期望帧，已收到: {self.frames}")
                self._cv.wait(remaining)

    def close(self) -> None:
        try:
            self.resp.close()
        except Exception:  # noqa: BLE001
            pass


def _parse_once(text: str) -> list[dict[str, Any]]:
    frames = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, Any] = {"data": [], "comments": []}
        for line in block.split("\n"):
            if line.startswith(":"):
                frame["comments"].append(line[1:].strip())
            else:
                key, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if key == "data":
                    frame["data"].append(value)
                else:
                    frame[key] = value
        frames.append(frame)
    return frames


@pytest.fixture()
def app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RESEARCH_HUB_BUILD_ID", "build-test-1")
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        '<html><head><link rel="stylesheet" href="/static/styles.css">'
        '<script src="/static/app.js?v=old" defer></script></head><body>RH</body></html>',
        encoding="utf-8",
    )
    (static_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (static_dir / "styles.css").write_text("body{}", encoding="utf-8")
    app = create_app(
        db_path=tmp_path / "hub.sqlite3", token=TEST_TOKEN, static_dir=static_dir
    )
    return app, TestClient(app)


# ---------------------------------------------------------------------------
# 9.1 EventBus 与 build_id
# ---------------------------------------------------------------------------


def test_event_bus_publish_overflow_and_shutdown() -> None:
    async def scenario() -> None:
        bus = EventBus(build_id="b1", max_queue=3, heartbeat_sec=0.05)
        sub = bus.subscribe()
        assert bus.subscriber_count == 1
        for i in range(5):
            bus.publish("runs", project_slug="mj", entity_id=i)
        await asyncio.sleep(0)
        got = [await sub.get(timeout=0.5) for _ in range(3)]
        # 队列上限 3：丢弃最旧的 2 条，保留最新 3 条
        assert [e["entity_id"] for e in got] == [2, 3, 4]
        assert [e["seq"] for e in got] == [3, 4, 5]
        assert got[0] == {
            "seq": 3,
            "scope": "runs",
            "project_slug": "mj",
            "entity_id": 2,
            "action": "changed",
            "build_id": "b1",
        }
        assert sub.dropped == 2
        # 心跳：无事件时 iter_events 产出空 dict
        it = bus.iter_events(sub)
        assert await it.__anext__() == {}

        # 跨线程投递
        t = threading.Thread(target=lambda: bus.publish("tasks", action="created"))
        t.start()
        t.join()
        evt = await sub.get(timeout=1)
        assert evt["scope"] == "tasks" and evt["action"] == "created"

        # shutdown 立即唤醒阻塞中的订阅者
        waiter = asyncio.create_task(sub.get(timeout=30))
        await asyncio.sleep(0.01)
        t0 = time.monotonic()
        bus.shutdown()
        assert await asyncio.wait_for(waiter, 1) is None
        assert time.monotonic() - t0 < 0.5
        assert bus.subscriber_count == 0 and bus.closed
        # 关闭后的新订阅立即结束；publish 不再投递但 seq 仍递增
        late = bus.subscribe()
        assert await late.get(timeout=1) is None
        assert bus.publish("x")["seq"] == 7
        bus.shutdown()  # 幂等

    asyncio.run(scenario())


def test_build_id_env_override_and_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RESEARCH_HUB_BUILD_ID", "rel-123")
    assert compute_build_id(tmp_path) == "rel-123"
    monkeypatch.delenv("RESEARCH_HUB_BUILD_ID")
    (tmp_path / "app.js").write_text("a", encoding="utf-8")
    first = compute_build_id(tmp_path)
    assert len(first) == 12 and first == compute_build_id(tmp_path)
    (tmp_path / "app.js").write_text("b", encoding="utf-8")
    assert compute_build_id(tmp_path) != first


def test_format_sse_multiline_data() -> None:
    assert (
        format_sse({"a": 1}, event="hello", event_id="7")
        == 'id: 7\nevent: hello\ndata: {"a":1}\n\n'
    )
    assert format_sse("l1\nl2") == "data: l1\ndata: l2\n\n"


def test_hubdb_change_hooks_scopes_and_isolation(tmp_path: Path) -> None:
    db = HubDB(tmp_path / "hooks.sqlite3")
    events: list[tuple[str, dict[str, Any]]] = []
    db.add_change_listener(lambda scope, **kw: events.append((scope, kw)))

    proj = db.create_project("mj", "MJ")
    rq = db.create_rq(proj["id"], "RQ-1", "q")
    db.update_rq(rq["id"], title="q2")
    hyp = db.create_hypothesis(proj["id"], rq["id"], "H-1", "s")
    db.update_hypothesis(hyp["id"], confidence=60)
    cp = db.create_checkpoint(proj["id"], "CP-1", "gate")
    db.update_checkpoint(cp["id"], title="gate2")
    db.signoff_checkpoint(cp["id"], "passed")
    run = db.create_run(proj["id"], "r1")
    db.update_run(run["id"], verdict="keep")
    task = db.create_task(proj["id"], "t1")
    db.claim_task(task["id"], "me")
    db.update_task(task["id"], status="review")
    doc = db.upsert_doc(proj["id"], "spec", "Spec", "v1")
    db.upsert_doc(proj["id"], "spec", "Spec", "v2", expected_version=1)
    comment = db.add_doc_comment(doc["id"], "body", "me")
    db.resolve_doc_comment(comment["id"])
    db.create_finding(proj["id"], "f", "s", "me")
    fb = db.create_feedback(title="bug", project_slug="mj")
    db.update_feedback(fb["id"], status="fixing")
    user = db.create_user("alice")
    db.update_user(user["id"], display_name="Alice")
    token = db.issue_user_token(user["id"])
    db.revoke_user_token(token["id"])
    db.authenticate_user_token("nope")  # 鉴权不广播

    scopes = [(s, kw["action"]) for s, kw in events]
    assert scopes == [
        ("projects", "created"),
        ("rqs", "created"),
        ("rqs", "updated"),
        ("hypotheses", "created"),
        ("hypotheses", "updated"),
        ("checkpoints", "created"),
        ("checkpoints", "updated"),
        ("checkpoints", "signed_off"),
        ("runs", "created"),
        ("runs", "updated"),
        ("tasks", "created"),
        ("tasks", "claimed"),
        ("tasks", "updated"),
        ("docs", "created"),
        ("docs", "updated"),
        ("comments", "created"),
        ("comments", "updated"),
        ("findings", "created"),
        ("feedback", "created"),
        ("feedback", "updated"),
        ("users", "created"),
        ("users", "updated"),
        ("tokens", "created"),
        ("tokens", "revoked"),
    ]
    by_scope = {s: kw for s, kw in events}
    for scope in (
        "projects",
        "rqs",
        "hypotheses",
        "checkpoints",
        "runs",
        "tasks",
        "docs",
        "comments",
        "findings",
        "feedback",
    ):
        assert by_scope[scope]["project_slug"] == "mj", scope
    assert (
        by_scope["users"]["project_slug"] == ""
        and by_scope["tokens"]["project_slug"] == ""
    )
    assert by_scope["comments"]["entity_id"] == comment["id"]
    # 明文 Token 绝不进入事件
    assert all(token["token"] not in json.dumps(kw) for _, kw in events)

    # 失败的写操作不广播；回调异常不影响写入
    n = len(events)
    with pytest.raises(Exception):
        db.create_project("mj", "dup")
    assert len(events) == n

    def boom(scope: str, **kw: Any) -> None:
        raise RuntimeError("listener failure")

    db.add_change_listener(boom)
    assert db.create_rq(proj["id"], "RQ-2", "ok")["code"] == "RQ-2"
    assert events[-1][0] == "rqs"


# ---------------------------------------------------------------------------
# 9.1.3 /health 与静态资源防缓存
# ---------------------------------------------------------------------------


def test_health_static_no_cache_and_versioned_assets(app_client) -> None:
    _, client = app_client
    health = client.get("/health").json()
    assert health == {"status": "ok", "version": "0.1.0", "build_id": "build-test-1"}

    index = client.get("/")
    assert index.status_code == 200
    assert index.headers["cache-control"] == "no-cache, must-revalidate"
    assert index.headers["x-research-hub-build"] == "build-test-1"
    assert 'href="/static/styles.css?v=build-test-1"' in index.text
    assert 'src="/static/app.js?v=build-test-1"' in index.text
    assert "?v=old" not in index.text

    js = client.get("/static/app.js?v=build-test-1")
    assert js.status_code == 200 and "console.log" in js.text
    assert js.headers["cache-control"] == "no-cache, must-revalidate"
    assert js.headers["x-research-hub-build"] == "build-test-1"
    assert client.get("/static/missing.js").status_code == 404


# ---------------------------------------------------------------------------
# 9.2 GET /api/events
# ---------------------------------------------------------------------------


def test_api_events_once_auth_and_hello(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = app_client
    monkeypatch.delenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", raising=False)
    assert client.get("/api/events?once=true").status_code == 401
    assert (
        client.get(
            "/api/events?once=true", headers={"Authorization": "Bearer bad"}
        ).status_code
        == 401
    )

    res = client.get("/api/events?once=true", headers=AUTH)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    assert res.headers["cache-control"] == "no-cache"
    assert res.headers["x-accel-buffering"] == "no"
    frames = _parse_once(res.text)
    assert len(frames) == 1 and frames[0]["event"] == "hello"
    hello = json.loads(frames[0]["data"][0])
    assert hello == {"build_id": "build-test-1", "seq": 0, "version": "0.1.0"}

    # 本机免密直连
    local = TestClient(
        app, base_url="http://127.0.0.1:8770", client=("127.0.0.1", 50000)
    )
    assert local.get("/api/events?once=true").status_code == 200
    # 带反代头的本机连接不放行
    assert (
        local.get(
            "/api/events?once=true", headers={"X-Forwarded-For": "1.2.3.4"}
        ).status_code
        == 401
    )


def test_api_events_live_data_changed_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RESEARCH_HUB_BUILD_ID", "live-build")
    app = create_app(
        db_path=tmp_path / "live.sqlite3", token=TEST_TOKEN, static_dir=tmp_path / "s"
    )
    bus: EventBus = app.state.event_bus
    with _LiveServer(app) as srv:
        reader = _SSEReader(f"{srv.url}/api/events", AUTH)
        hello = reader.wait_for(lambda f: f.get("event") == "hello")
        assert json.loads(hello["data"][0])["build_id"] == "live-build"
        deadline = time.monotonic() + 2
        while bus.subscriber_count < 1 and time.monotonic() < deadline:
            time.sleep(0.01)

        t0 = time.monotonic()
        urllib.request.urlopen(
            urllib.request.Request(
                f"{srv.url}/api/projects",
                data=json.dumps({"slug": "mj", "name": "MJ"}).encode(),
                headers={**AUTH, "Content-Type": "application/json"},
                method="POST",
            ),
            timeout=5,
        ).read()
        frame = reader.wait_for(lambda f: f.get("event") == "data_changed")
        assert time.monotonic() - t0 < 1.0
        payload = json.loads(frame["data"][0])
        assert payload["scope"] == "projects" and payload["project_slug"] == "mj"
        assert payload["action"] == "created" and payload["build_id"] == "live-build"
        assert frame["id"] == str(payload["seq"])

        # 心跳（缩短间隔便于测试）
        bus.heartbeat_sec = 0.1
        bus.publish("noop")  # 唤醒当前等待以套用新间隔
        reader.wait_for(lambda f: "ping" in f.get("comments", []), timeout=3)

        # EventBus 停机：流被服务端立刻结束
        t1 = time.monotonic()
        bus.shutdown()
        assert reader.closed.wait(2), "SSE 流未在停机后结束"
        assert time.monotonic() - t1 < 0.5
        reader.close()


def test_sigterm_closes_open_sse_streams_fast(tmp_path: Path) -> None:
    """真实 uvicorn 子进程：持有 SSE 长连接时 SIGTERM 也能快速退出（不被长连接挂住）。"""
    port = _free_port()
    env = {
        **os.environ,
        "RESEARCH_HUB_DB": str(tmp_path / "sig.sqlite3"),
        "RESEARCH_HUB_TOKEN": TEST_TOKEN,
        "RESEARCH_HUB_BUILD_ID": "sig-build",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "research_hub.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "error",
        ],
        env=env,
        cwd=str(tmp_path),
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/health", timeout=1
                ).read()
                break
            except OSError:
                time.sleep(0.1)
        web = _SSEReader(f"http://127.0.0.1:{port}/api/events", AUTH)
        web.wait_for(lambda f: f.get("event") == "hello")
        mcp = _SSEReader(f"http://127.0.0.1:{port}/mcp", AUTH)
        mcp.wait_for(lambda f: "connected build=sig-build" in f.get("comments", []))

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        # uvicorn 优雅停机后会重新投递捕获到的信号，故以 -SIGTERM 退出属正常
        assert proc.wait(timeout=5) in (0, -signal.SIGTERM)
        elapsed = time.monotonic() - t0
        assert web.closed.wait(1) and mcp.closed.wait(1)
        assert elapsed < 2.0, f"SIGTERM 后 {elapsed:.2f}s 才退出"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# ---------------------------------------------------------------------------
# 9.3 MCP listChanged 与 GET /mcp
# ---------------------------------------------------------------------------


def test_mcp_initialize_declares_list_changed(app_client) -> None:
    _, client = app_client
    res = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
        headers=AUTH,
    )
    assert res.json()["result"]["capabilities"]["tools"] == {"listChanged": True}


def test_mcp_get_stream_once_and_list_changed(app_client) -> None:
    _, client = app_client
    assert client.get("/mcp?once=true").status_code == 401

    for path in ("/mcp?once=true", "/mcp/?once=true"):
        res = client.get(path, headers=AUTH)
        assert res.status_code == 200, path
        assert res.headers["content-type"].startswith("text/event-stream")
        assert res.headers["x-research-hub-build"] == "build-test-1"
        frames = _parse_once(res.text)
        assert frames[0]["comments"] == ["connected build=build-test-1"]
        assert frames[0]["id"] == "build-test-1"
        assert len(frames) == 1  # 无旧 build -> 不推送 list_changed

    for header in ("Last-Event-ID", "X-Research-Hub-Build"):
        same = _parse_once(
            client.get("/mcp?once=true", headers={**AUTH, header: "build-test-1"}).text
        )
        assert len(same) == 1, header
        stale = _parse_once(
            client.get("/mcp?once=true", headers={**AUTH, header: "build-old"}).text
        )
        assert len(stale) == 2, header
        assert stale[1]["id"] == "build-test-1"
        assert json.loads(stale[1]["data"][0]) == {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
        }

    # POST /mcp 无状态 JSON-RPC 保持不变
    ping = client.post(
        "/mcp/", json={"jsonrpc": "2.0", "id": 9, "method": "ping"}, headers=AUTH
    )
    assert ping.json() == {"jsonrpc": "2.0", "id": 9, "result": {}}


# ---------------------------------------------------------------------------
# 9.3.2 rh CLI GET 重试
# ---------------------------------------------------------------------------


def test_cli_get_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    client = cli.HubClient(base_url="http://127.0.0.1:1", token="t")
    sleeps: list[float] = []
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleeps.append(s))

    def flaky(failures: list[Exception]):
        calls = {"n": 0}

        def fake(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if failures:
                raise failures.pop(0)
            return {"ok": True}

        return fake, calls

    refused = lambda: cli.HubAPIError("refused", retryable=True)  # noqa: E731
    unavailable = lambda: cli.HubAPIError("503", status_code=503, retryable=True)  # noqa: E731

    fake, calls = flaky([refused(), unavailable()])
    monkeypatch.setattr(client, "_request_once", fake)
    assert client.request("GET", "/api/me") == {"ok": True}
    assert calls["n"] == 3 and sleeps == [0.2, 0.5]

    # 最多重试 3 次（共 4 次尝试）后抛出
    sleeps.clear()
    fake, calls = flaky([refused() for _ in range(4)])
    monkeypatch.setattr(client, "_request_once", fake)
    with pytest.raises(cli.HubAPIError):
        client.request("GET", "/api/me")
    assert calls["n"] == 4 and sleeps == [0.2, 0.5, 1.0]

    # 写请求、超时、4xx 一律不重试
    for method, err in (
        ("POST", refused()),
        ("GET", cli.HubAPIError("timeout", retryable=True, timed_out=True)),
        ("GET", cli.HubAPIError("404", status_code=404)),
        ("GET", cli.HubAPIError("401", status_code=401)),
    ):
        sleeps.clear()
        fake, calls = flaky([err])
        monkeypatch.setattr(client, "_request_once", fake)
        with pytest.raises(cli.HubAPIError):
            client.request(method, "/x")
        assert calls["n"] == 1 and sleeps == [], (method, err)


def test_cli_get_retry_survives_restart_window(tmp_path: Path) -> None:
    """服务尚未就绪（连接拒绝）时 GET 自动等到服务起来。"""
    app = create_app(
        db_path=tmp_path / "cli.sqlite3", token=TEST_TOKEN, static_dir=tmp_path / "s"
    )
    srv = _LiveServer(app)
    client = cli.HubClient(base_url=srv.url, token=TEST_TOKEN)

    def start_later() -> None:
        time.sleep(0.3)
        srv.__enter__()

    starter = threading.Thread(target=start_later)
    starter.start()
    try:
        assert client.request("GET", "/api/me")["username"] == "admin"
    finally:
        starter.join()
        srv.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 9.4 scripts/deploy.sh
# ---------------------------------------------------------------------------


def _deploy(
    root: Path, *args: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "RH_DEPLOY_ROOT": str(root), **(extra_env or {})}
    return subprocess.run(
        ["bash", str(DEPLOY_SH), *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_deploy_script_syntax_help_and_dry_run(tmp_path: Path) -> None:
    assert os.access(DEPLOY_SH, os.X_OK)
    assert (
        subprocess.run(["bash", "-n", str(DEPLOY_SH)], capture_output=True).returncode
        == 0
    )
    help_res = _deploy(tmp_path / "root", "--help")
    assert help_res.returncode == 0 and "--rollback" in help_res.stdout
    assert _deploy(tmp_path / "root", "--bogus").returncode == 2

    dry = _deploy(tmp_path / "root", "--dry-run", "--skip-checks", "--no-restart")
    assert dry.returncode == 0, dry.stderr
    assert "[dry-run] uv sync" not in dry.stdout  # 走的是打印分支
    assert "[dry-run] ln -sfn" in dry.stdout
    # CONTRACT 9.4：发布流程严禁自动灌入种子数据
    assert "seed" not in dry.stdout.lower()
    script = DEPLOY_SH.read_text(encoding="utf-8")
    assert "seed_mahjong" not in script and "research_hub.seed" not in script
    assert _deploy(tmp_path / "root", "--no-seed").returncode == 2
    assert not (tmp_path / "root").exists(), "dry-run 不得产生任何文件"


def test_deploy_script_release_slots_rotation_and_rollback(tmp_path: Path) -> None:
    root = tmp_path / "root"
    names = []
    for _ in range(4):
        res = _deploy(root, "--skip-checks", "--no-sync", "--no-restart")
        assert res.returncode == 0, res.stderr
        names.append(res.stdout.strip().splitlines()[-1].split("live -> ")[-1])
    releases = sorted(p.name for p in (root / "releases").iterdir())
    assert releases == names[1:], "只保留最近 3 个发布槽"
    live = root / "live"
    assert live.is_symlink() and Path(os.readlink(live)).name == names[-1]
    assert not (root / "live.tmp").exists()
    env = dict(
        line.split("=", 1) for line in (root / "live.env").read_text().splitlines()
    )
    assert env["RESEARCH_HUB_BUILD_ID"] == names[-1]
    # 静态目录钉在发布槽绝对路径上（不经 live 软链），切换后旧进程不会混版
    assert env["RESEARCH_HUB_STATIC_DIR"] == str(
        root / "releases" / names[-1] / "static"
    )
    rel = live.resolve()
    assert (rel / "src" / "research_hub" / "events.py").is_file()
    assert (rel / "static" / "app.js").is_file()
    assert not (rel / ".git").exists() and not (rel / ".venv").exists()

    rb = _deploy(root, "--rollback", "--no-restart")
    assert rb.returncode == 0, rb.stderr
    assert Path(os.readlink(live)).name == names[-2]
    rb_env = dict(
        line.split("=", 1) for line in (root / "live.env").read_text().splitlines()
    )
    assert rb_env["RESEARCH_HUB_BUILD_ID"] == names[-2]


def test_deploy_script_refuses_restart_when_unit_not_on_live_slot(
    tmp_path: Path,
) -> None:
    res = _deploy(
        tmp_path / "root",
        "--skip-checks",
        "--no-sync",
        extra_env={
            "RH_SERVICE": "research-hub-nonexistent-test-unit.service",
            "PATH": os.environ["PATH"],
        },
    )
    assert res.returncode == 3
    assert not (tmp_path / "root").exists(), "预检失败时不得创建发布槽"


def _deploy_n(root: Path, n: int) -> list[str]:
    names = []
    for _ in range(n):
        res = _deploy(root, "--skip-checks", "--no-sync", "--no-restart")
        assert res.returncode == 0, res.stderr
        names.append(res.stdout.strip().splitlines()[-1].split("live -> ")[-1])
    return names


def _live_name(root: Path) -> str:
    return Path(os.readlink(root / "live")).name


def test_deploy_rollback_walks_back_and_skips_failed_or_incomplete(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    a, b, c = _deploy_n(root, 3)
    # 夹在 B 与 C 之间的失败槽、半成品槽（无 release.env）都不可成为回滚目标
    failed = root / "releases" / f"{b}-x.failed"
    failed.mkdir()
    (failed / "release.env").write_text("RESEARCH_HUB_BUILD_ID=bad\n")
    (root / "releases" / f"{b}-half").mkdir()

    assert _deploy(root, "--rollback", "--no-restart").returncode == 0
    assert _live_name(root) == b
    # 再次回滚继续往前走，而不是「前进」回 C
    assert _deploy(root, "--rollback", "--no-restart").returncode == 0
    assert _live_name(root) == a
    res = _deploy(root, "--rollback", "--no-restart")
    assert res.returncode != 0 and _live_name(root) == a


def test_deploy_rollback_prefers_last_healthy_slot(tmp_path: Path) -> None:
    root = tmp_path / "root"
    a, _b, _c = _deploy_n(root, 3)
    (root / "releases" / a / ".healthy").touch()
    assert _deploy(root, "--rollback", "--no-restart").returncode == 0
    assert _live_name(root) == a


def test_deploy_prune_keeps_previous_good_slot(tmp_path: Path) -> None:
    root = tmp_path / "root"
    a = _deploy_n(root, 1)[0]
    (root / "releases" / a / ".healthy").touch()
    names = _deploy_n(root, 4)
    remaining = sorted(p.name for p in (root / "releases").iterdir())
    assert a in remaining, "唯一健康槽（回滚目标）不得被清理"
    assert names[-1] in remaining and len(remaining) == 3


def test_deploy_gates_run_on_snapshot_and_failure_leaves_nothing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "gate.log"
    for tool in ("uv", "node"):
        script = fake_bin / tool
        script.write_text(
            f'#!/bin/sh\necho "{tool} $PWD $*" >> "{log}"\nexit "${{FAKE_RC:-0}}"\n'
        )
        script.chmod(0o755)
    env = {"PATH": f"{fake_bin}:{os.environ['PATH']}"}

    ok = _deploy(root, "--no-sync", "--no-restart", extra_env=env)
    assert ok.returncode == 0, ok.stderr
    slot = root / "releases" / _live_name(root)
    lines = log.read_text().splitlines()
    assert any(line.startswith(f"uv {slot} run") and "pytest" in line for line in lines)
    assert any(line.startswith(f"node {slot} --check static/app.js") for line in lines)

    bad = _deploy(
        root,
        "--no-sync",
        "--no-restart",
        extra_env={**env, "FAKE_RC": "1"},
    )
    assert bad.returncode != 0 and "pytest 未通过" in bad.stderr
    assert sorted(p.name for p in (root / "releases").iterdir()) == [slot.name]
    assert _live_name(root) == slot.name


def test_index_and_static_pinned_to_startup_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slots = {}
    for name in ("A", "B"):
        d = tmp_path / name / "static"
        d.mkdir(parents=True)
        (d / "index.html").write_text(
            f'<script src="/static/app.js"></script>INDEX-{name}'
        )
        (d / "app.js").write_text(f"APP-{name}")
        slots[name] = d
    link = tmp_path / "live"
    link.symlink_to(tmp_path / "A")
    monkeypatch.setenv("RESEARCH_HUB_STATIC_DIR", str(link / "static"))
    monkeypatch.setenv("RESEARCH_HUB_BUILD_ID", "build-A")
    client = TestClient(create_app(db_path=tmp_path / "pin.sqlite3", token=TEST_TOKEN))
    assert "INDEX-A" in client.get("/").text
    tmp_link = tmp_path / "live.tmp"
    tmp_link.symlink_to(tmp_path / "B")
    os.replace(tmp_link, link)
    assert "INDEX-A" in client.get("/").text
    assert client.get("/static/app.js").text == "APP-A"


def test_sse_streams_close_when_personal_token_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", raising=False)
    monkeypatch.setenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", "0")
    app = create_app(
        db_path=tmp_path / "rv.sqlite3", token=TEST_TOKEN, static_dir=tmp_path / "s"
    )
    db = app.state.get_db()
    user = db.create_user("bob")
    tok = db.issue_user_token(user["id"])
    headers = {"Authorization": f"Bearer {tok['token']}"}
    with _LiveServer(app) as srv:
        web = _SSEReader(f"{srv.url}/api/events", headers)
        web.wait_for(lambda f: f.get("event") == "hello")
        mcp = _SSEReader(f"{srv.url}/mcp", headers)
        mcp.wait_for(lambda f: any("connected" in c for c in f.get("comments", [])))
        deadline = time.monotonic() + 2
        while app.state.event_bus.subscriber_count < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        db.revoke_user_token(tok["id"])
        assert web.closed.wait(2), "吊销后网页事件流未关闭"
        assert mcp.closed.wait(2), "吊销后 MCP 事件流未关闭"
        # 吊销事件本身不应推送给已吊销的连接
        assert not any(
            f.get("event") == "data_changed" and '"tokens"' in "".join(f["data"])
            for f in web.frames
        )
        web.close()
        mcp.close()


def test_event_bus_per_subscriber_seq_strictly_increasing() -> None:
    async def scenario() -> None:
        bus = EventBus(build_id="b", max_queue=100000)
        sub = bus.subscribe()
        threads = [
            threading.Thread(target=lambda: [bus.publish("x") for _ in range(2000)])
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        seqs = []
        while len(seqs) < 8000:
            seqs.append((await sub.get(timeout=2))["seq"])
        assert seqs == sorted(seqs) and len(set(seqs)) == 8000

    asyncio.run(scenario())
