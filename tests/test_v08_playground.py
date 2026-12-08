"""Research Hub v0.8 Playground 应用广场与受控反代/WebSocket 网关全链路测试。"""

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
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.testclient import TestClient

from research_hub.api_playground import PLAY_COOKIE_NAME
from research_hub.app import create_app
from research_hub.cli import main as cli_main
from research_hub.db import HubDB

ADMIN_TOKEN = "rh-test-v08-admin-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_mock_mahjong_app() -> FastAPI:
    """模拟 Agent 在本机启动的在线打麻将服务（含 HTTP + 重定向 + Set-Cookie + WebSocket）。"""
    upstream = FastAPI()

    @upstream.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "game": "riichi-mahjong"}

    @upstream.get("/")
    def index(request: Request) -> dict[str, Any]:
        return {
            "page": "lobby",
            "user": request.headers.get("x-research-hub-user"),
            "prefix": request.headers.get("x-forwarded-prefix"),
            "has_auth": "authorization" in request.headers,
            "has_cookie": "cookie" in request.headers,
            "query": dict(request.query_params),
        }

    @upstream.post("/api/discard")
    async def discard(request: Request) -> JSONResponse:
        body = await request.json()
        resp = JSONResponse(
            {
                "action": "discard",
                "tile": body.get("tile"),
                "player": request.headers.get("x-research-hub-user"),
                "has_auth": "authorization" in request.headers,
                "has_cookie": "cookie" in request.headers,
            }
        )
        resp.headers["Set-Cookie"] = "room_seat=east; Path=/; HttpOnly"
        return resp

    @upstream.get("/go-room")
    def go_room() -> RedirectResponse:
        return RedirectResponse(url="/table/42", status_code=302)

    @upstream.websocket("/ws/table")
    async def ws_table(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_json(
            {
                "type": "welcome",
                "user": ws.headers.get("x-research-hub-user"),
                "prefix": ws.headers.get("x-forwarded-prefix"),
                "has_auth": "authorization" in ws.headers,
                "has_cookie": "cookie" in ws.headers,
            }
        )
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("text") is not None:
                    await ws.send_text(f"echo:{msg['text']}")
                elif msg.get("bytes") is not None:
                    await ws.send_bytes(b"bin:" + msg["bytes"])
        except Exception:  # noqa: BLE001
            pass

    return upstream


@pytest.fixture(scope="module")
def mock_mahjong_server() -> int:
    port = _free_port()
    config = uvicorn.Config(
        _build_mock_mahjong_app(),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "模拟麻将上游服务未能及时启动"
    yield port
    server.should_exit = True
    thread.join(timeout=5.0)


@pytest.fixture()
def pg_env(tmp_path: Path) -> tuple[TestClient, HubDB, dict[str, Any], dict[str, Any]]:
    db_file = tmp_path / "hub.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻 AI")
    run = db.create_run(proj["id"], name="ppo-v3", status="succeeded")
    asset = db.create_asset(proj["id"], kind="weight", name="ppo-v3-best.pt", status="best")

    alice = db.create_user("alice", display_name="Alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="desktop")
    bob = db.create_user("bob", display_name="Bob", role="member")
    bob_tok = db.issue_user_token(bob["id"], label="laptop")

    users = {
        "alice": alice,
        "alice_token": alice_tok["token"],
        "alice_token_id": alice_tok["id"],
        "alice_headers": {"Authorization": f"Bearer {alice_tok['token']}"},
        "bob": bob,
        "bob_token": bob_tok["token"],
        "bob_headers": {"Authorization": f"Bearer {bob_tok['token']}"},
    }
    with TestClient(app) as client:
        yield client, db, proj, {"run": run, "asset": asset, "users": users}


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
        headers=headers or ADMIN_HEADERS,
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    body = json.loads(result["content"][0]["text"])
    return result, body


# ---------------------------------------------------------------------------
# 1. Proxy 模式端到端：SSRF 防护 + Ticket/Cookie 鉴权 + HTTP & WS 全双工 + 吊销复核
# ---------------------------------------------------------------------------


def test_proxy_end_to_end_http_ws_security_and_revocation(
    pg_env: Any, mock_mahjong_server: int
) -> None:
    client, db, proj, ctx = pg_env
    users = ctx["users"]
    upstream_port = mock_mahjong_server

    # 非管理员尝试注册 proxy 必须 403（防远端 SSRF）
    r_forbid = client.post(
        "/api/projects/mahjong/playgrounds",
        json={
            "slug": "ssrf-probe",
            "title": "越权探端口",
            "mode": "proxy",
            "upstream_port": upstream_port,
        },
        headers=users["alice_headers"],
    )
    assert r_forbid.status_code == 403

    # 管理员注册低端口或 8770 自身端口必须被拦截（400）
    for bad_port in (80, 443, 8770):
        r_bad = client.post(
            "/api/projects/mahjong/playgrounds",
            json={
                "slug": f"bad-{bad_port}",
                "title": "非法端口",
                "mode": "proxy",
                "upstream_port": bad_port,
            },
            headers=ADMIN_HEADERS,
        )
        assert r_bad.status_code == 400

    # 管理员注册真实模拟麻将反代应用（关联 Run 与模型权重）
    r_create = client.post(
        "/api/projects/mahjong/playgrounds",
        json={
            "slug": "mahjong-arena",
            "title": "在线人机麻将",
            "mode": "proxy",
            "description": "和最新 PPO 模型打一局东场",
            "upstream_port": upstream_port,
            "health_path": "/health",
            "source_run_id": ctx["run"]["id"],
            "source_asset_id": ctx["asset"]["id"],
            "tags": ["arena", "rl"],
            "owner_handle": "local-admin-lead",
        },
        headers=ADMIN_HEADERS,
    )
    assert r_create.status_code == 201
    pg = r_create.json()
    assert pg["play_url"] == "/play/mahjong/mahjong-arena/"
    assert pg["source_run_name"] == "ppo-v3"
    assert pg["source_asset_name"] == "ppo-v3-best.pt"

    # 模拟远端请求（带 X-Forwarded-For 绕不过 localhost bypass）无 Cookie 访问 /play -> 401
    remote_headers = {"X-Forwarded-For": "192.168.1.20", "Host": "192.168.1.10:8770"}
    r_unauth = client.get("/play/mahjong/mahjong-arena/", headers=remote_headers)
    assert r_unauth.status_code == 401

    # 远端成员 Alice 通过 Bearer 换取单次 ticket
    r_enter = client.post(
        f"/api/playgrounds/{pg['id']}/enter",
        headers=users["alice_headers"],
    )
    assert r_enter.status_code == 200
    enter_url = r_enter.json()["enter_url"]
    assert enter_url.startswith("/play/mahjong/mahjong-arena/_enter?ticket=")

    # 消费 ticket：302 跳转并下发路径限定的 HttpOnly Cookie
    r_consume = client.get(enter_url, headers=remote_headers, follow_redirects=False)
    assert r_consume.status_code == 302
    assert r_consume.headers["location"] == "/play/mahjong/mahjong-arena/"
    set_cookie = r_consume.headers.get("set-cookie", "")
    assert f"{PLAY_COOKIE_NAME}=" in set_cookie
    assert "Path=/play/mahjong/mahjong-arena/" in set_cookie
    assert "HttpOnly" in set_cookie

    # v0.9.1：同一已认证会话刷新/重放 _enter（携带刚签发的合法 Cookie）直接 302 放行，避免 iframe 刷新误杀 401
    r_same_sess = client.get(enter_url, headers=remote_headers, follow_redirects=False)
    assert r_same_sess.status_code == 302
    assert r_same_sess.headers["location"] == "/play/mahjong/mahjong-arena/"

    cookie_val = r_consume.cookies.get(PLAY_COOKIE_NAME)
    assert cookie_val

    # 无 Cookie（第三方截获泄露 URL）重放已消费的单次 ticket 必须失败（401）
    client.cookies.clear()
    r_replay = client.get(enter_url, headers=remote_headers, follow_redirects=False)
    assert r_replay.status_code == 401

    # 凭 Cookie 发起 HTTP GET 反代（即使携带伪造 Authorization，上游绝不可见主站凭证/Cookie）
    authed_remote = {
        **remote_headers,
        "Cookie": f"{PLAY_COOKIE_NAME}={cookie_val}",
        "Authorization": f"Bearer {users['alice_token']}",
    }
    r_lobby = client.get("/play/mahjong/mahjong-arena/?seat=south", headers=authed_remote)
    assert r_lobby.status_code == 200
    lobby = r_lobby.json()
    assert lobby["page"] == "lobby"
    assert lobby["user"] == "alice"
    assert lobby["prefix"] == "/play/mahjong/mahjong-arena"
    assert lobby["has_auth"] is False
    assert lobby["has_cookie"] is False
    assert lobby["query"] == {"seat": "south"}

    # POST JSON + 验证上游 Set-Cookie 作用域被收束到应用前缀
    r_post = client.post(
        "/play/mahjong/mahjong-arena/api/discard",
        json={"tile": "5m"},
        headers=authed_remote,
    )
    assert r_post.status_code == 200
    assert r_post.json()["tile"] == "5m"
    assert r_post.json()["player"] == "alice"
    assert r_post.json()["has_auth"] is False
    assert r_post.json()["has_cookie"] is False
    assert "Path=/play/mahjong/mahjong-arena/" in r_post.headers.get("set-cookie", "")

    # 上游相对 Location 重定向自动补全 /play/{project}/{slug} 前缀
    r_redir = client.get(
        "/play/mahjong/mahjong-arena/go-room",
        headers=authed_remote,
        follow_redirects=False,
    )
    assert r_redir.status_code == 302
    assert r_redir.headers["location"] == "/play/mahjong/mahjong-arena/table/42"

    # WebSocket 全双工代理：双向文本与二进制帧 + 头部透传与凭据剥离
    with client.websocket_connect(
        "/play/mahjong/mahjong-arena/ws/table",
        headers=authed_remote,
    ) as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["user"] == "alice"
        assert welcome["prefix"] == "/play/mahjong/mahjong-arena"
        assert welcome["has_auth"] is False
        assert welcome["has_cookie"] is False

        ws.send_text("riichi:1p")
        assert ws.receive_text() == "echo:riichi:1p"
        ws.send_bytes(b"\x01\x02\x03")
        assert ws.receive_bytes() == b"bin:\x01\x02\x03"

    # 探活接口：返回在线与毫秒延迟
    r_health = client.get(f"/api/playgrounds/{pg['id']}/health", headers=ADMIN_HEADERS)
    assert r_health.status_code == 200
    h = r_health.json()
    assert h["online"] is True
    assert h["status_code"] == 200
    assert isinstance(h["latency_ms"], int)

    # 吊销 Alice 的个人 Token 后，旧的 Playground Cookie 立刻失效（HTTP 与 WS 均被拒绝）
    db.revoke_user_token(users["alice_token_id"])
    r_after_revoke = client.get("/play/mahjong/mahjong-arena/", headers=authed_remote)
    assert r_after_revoke.status_code == 401
    with pytest.raises(Exception):
        with client.websocket_connect(
            "/play/mahjong/mahjong-arena/ws/table",
            headers=authed_remote,
        ):
            pass


def test_proxy_unreachable_returns_502(pg_env: Any) -> None:
    client, _db, _proj, _ctx = pg_env
    dead_port = _free_port()
    r = client.post(
        "/api/projects/mahjong/playgrounds",
        json={
            "slug": "offline-demo",
            "title": "未启动服务",
            "mode": "proxy",
            "upstream_port": dead_port,
        },
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 201
    pg_id = r.json()["id"]

    # 探活离线
    r_h = client.get(f"/api/playgrounds/{pg_id}/health", headers=ADMIN_HEADERS)
    assert r_h.status_code == 200
    assert r_h.json()["online"] is False

    # 本机访问（用 ticket 换 Cookie）上游不可达 -> 502
    enter_url = client.post(f"/api/playgrounds/{pg_id}/enter", headers=ADMIN_HEADERS).json()[
        "enter_url"
    ]
    r_c = client.get(enter_url, follow_redirects=False)
    cookie = r_c.cookies.get(PLAY_COOKIE_NAME)
    r_502 = client.get(
        "/play/mahjong/offline-demo/",
        headers={"Cookie": f"{PLAY_COOKIE_NAME}={cookie}", "Accept": "text/html"},
    )
    assert r_502.status_code == 502
    assert "未运行" in r_502.text


# ---------------------------------------------------------------------------
# 2. Static 模式托管、防穿越、原子覆盖与权限隔离 + External 模式
# ---------------------------------------------------------------------------


def test_static_bundle_security_permissions_and_external(pg_env: Any) -> None:
    client, db, proj, ctx = pg_env
    users = ctx["users"]

    # 普通成员 Alice 可以上传多文件静态应用（含 base64 二进制资源）
    r_create = client.post(
        "/api/projects/mahjong/playgrounds",
        json={
            "slug": "replay-viewer",
            "title": "牌谱复盘器",
            "mode": "static",
            "files": {
                "index.html": "<!doctype html><h1>Replay v1</h1><img src='img/tile.png'>",
                "app.js": "console.log('ok');",
                "img/tile.png": "base64:" + base64.b64encode(TINY_PNG).decode("ascii"),
            },
        },
        headers=users["alice_headers"],
    )
    assert r_create.status_code == 201
    pg = r_create.json()

    # 路径穿越与隐藏文件上传必须被拒绝
    for bad_path in ("../escape.html", "/etc/passwd", ".env", "sub/../../x.js"):
        r_bad = client.post(
            "/api/projects/mahjong/playgrounds",
            json={
                "slug": "bad-static",
                "title": "Bad",
                "mode": "static",
                "files": {"index.html": "<h1>ok</h1>", bad_path: "evil"},
            },
            headers=users["alice_headers"],
        )
        assert r_bad.status_code == 400

    # Alice 签发 ticket 打开静态首页、JS 与 PNG
    enter_url = client.post(
        f"/api/playgrounds/{pg['id']}/enter", headers=users["alice_headers"]
    ).json()["enter_url"]
    r_c = client.get(enter_url, follow_redirects=False)
    cookie = r_c.cookies.get(PLAY_COOKIE_NAME)
    headers = {"Cookie": f"{PLAY_COOKIE_NAME}={cookie}"}

    r_html = client.get("/play/mahjong/replay-viewer/", headers=headers)
    assert r_html.status_code == 200
    assert "Replay v1" in r_html.text
    assert r_html.headers.get("x-content-type-options") == "nosniff"

    r_png = client.get("/play/mahjong/replay-viewer/img/tile.png", headers=headers)
    assert r_png.status_code == 200
    assert r_png.content == TINY_PNG
    assert r_png.headers["content-type"].startswith("image/png")

    # Bob 不能修改或删除 Alice 的应用（403）
    assert (
        client.patch(
            f"/api/playgrounds/{pg['id']}",
            json={"title": "抢占"},
            headers=users["bob_headers"],
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/playgrounds/{pg['id']}",
            headers=users["bob_headers"],
        ).status_code
        == 403
    )

    # Alice 覆盖更新静态包（原子替换）
    r_upd = client.patch(
        f"/api/playgrounds/{pg['id']}",
        json={"html_content": "<!doctype html><h1>Replay v2</h1>"},
        headers=users["alice_headers"],
    )
    assert r_upd.status_code == 200
    assert "Replay v2" in client.get("/play/mahjong/replay-viewer/", headers=headers).text

    # 删除应用后磁盘目录彻底清除
    app_dir = db._static_app_dir(proj["id"], "replay-viewer")
    assert app_dir.is_dir()
    assert (
        client.delete(
            f"/api/playgrounds/{pg['id']}", headers=users["alice_headers"]
        ).status_code
        == 200
    )
    assert not app_dir.exists()

    # External 模式：拒绝 javascript:，接受 https://，探活返回 online=None
    assert (
        client.post(
            "/api/projects/mahjong/playgrounds",
            json={
                "slug": "xss-ext",
                "title": "Bad URL",
                "mode": "external",
                "external_url": "javascript:alert(1)",
            },
            headers=users["bob_headers"],
        ).status_code
        == 400
    )
    r_ext = client.post(
        "/api/projects/mahjong/playgrounds",
        json={
            "slug": "bob-demo",
            "title": "Bob 本地评测",
            "mode": "external",
            "external_url": "http://192.168.1.20:7860",
        },
        headers=users["bob_headers"],
    )
    assert r_ext.status_code == 201
    ext_pg = r_ext.json()
    assert ext_pg["play_url"] == "http://192.168.1.20:7860"
    r_list = client.get(
        "/api/projects/mahjong/playgrounds?probe=true", headers=users["bob_headers"]
    )
    assert r_list.status_code == 200
    found = [x for x in r_list.json() if x["id"] == ext_pg["id"]][0]
    assert found["health"]["online"] is None
    assert found["health"]["status"] == "external"


# ---------------------------------------------------------------------------
# 3. MCP 工具与 CLI 全链路测试
# ---------------------------------------------------------------------------


def test_mcp_playground_tools(pg_env: Any, mock_mahjong_server: int) -> None:
    client, _db, _proj, ctx = pg_env
    users = ctx["users"]

    # 普通成员通过 MCP 注册 proxy 也必须被拦（isError=true, forbidden）
    res_err, body_err = _mcp_call(
        client,
        "playground_register",
        {
            "slug": "mcp-forbid",
            "title": "Forbidden",
            "mode": "proxy",
            "upstream_port": mock_mahjong_server,
        },
        headers=users["alice_headers"],
    )
    assert res_err["isError"] is True
    assert body_err["error"] == "forbidden"

    # 管理员（本机 Agent）通过 MCP 注册 proxy 应用（省略 project_slug 自动推断）
    res_reg, created = _mcp_call(
        client,
        "playground_register",
        {
            "slug": "mcp-mahjong",
            "title": "MCP 麻将服务",
            "mode": "proxy",
            "upstream_port": mock_mahjong_server,
            "tags": ["mcp"],
        },
    )
    assert res_reg["isError"] is False
    assert created["play_url"] == "/play/mahjong/mcp-mahjong/"

    # playground_list
    res_ls, listed = _mcp_call(client, "playground_list", {"mode": "proxy"})
    assert res_ls["isError"] is False
    assert any(it["slug"] == "mcp-mahjong" for it in listed)

    # playground_update
    res_upd, updated = _mcp_call(
        client,
        "playground_update",
        {"playground_id": created["id"], "title": "MCP 麻将服务 v2"},
    )
    assert res_upd["isError"] is False
    assert updated["title"] == "MCP 麻将服务 v2"

    # playground_delete
    res_del, deleted = _mcp_call(
        client,
        "playground_delete",
        {"playground_id": created["id"]},
    )
    assert res_del["isError"] is False
    assert deleted["deleted"] is True


def test_cli_playground_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_file = tmp_path / "cli_pg.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    db.create_project("mahjong", "日麻")

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    try:
        base_url = f"http://127.0.0.1:{port}"
        site_dir = tmp_path / "demo_site"
        site_dir.mkdir()
        (site_dir / "index.html").write_text("<h1>CLI Static Demo</h1>", encoding="utf-8")
        (site_dir / "icon.png").write_bytes(TINY_PNG)

        # rh playground add --mode static --dir ...
        rc = cli_main(
            [
                "--url",
                base_url,
                "--token",
                ADMIN_TOKEN,
                "playground",
                "add",
                "cli-demo",
                "--title",
                "CLI 静态演示",
                "--mode",
                "static",
                "--dir",
                str(site_dir),
                "--json",
            ]
        )
        assert rc == 0
        added = json.loads(capsys.readouterr().out)
        assert added["slug"] == "cli-demo"

        # rh playground list --probe --json
        rc = cli_main(
            [
                "--url",
                base_url,
                "--token",
                ADMIN_TOKEN,
                "playground",
                "list",
                "--probe",
                "--json",
            ]
        )
        assert rc == 0
        items = json.loads(capsys.readouterr().out)
        assert len(items) == 1
        assert items[0]["health"]["online"] is True

        # rh playground remove <id>
        rc = cli_main(
            [
                "--url",
                base_url,
                "--token",
                ADMIN_TOKEN,
                "playground",
                "remove",
                str(added["id"]),
                "--json",
            ]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["deleted"] is True
    finally:
        server.should_exit = True
        t.join(timeout=5.0)
