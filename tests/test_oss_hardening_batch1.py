"""批次 1 安全加固与打包修复回归测试。"""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_hub import api_playground, api_repos, app as app_mod, auth, cli, tracker
from research_hub.app import create_app

ROOT_TOKEN = "rh-batch1-root-secret-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ROOT_TOKEN}"}


def test_gzip_bomb_rejected_without_full_decompression() -> None:
    """流式限流解压：超过上限时立即中断抛出异常，绝不完整解压大炸弹。"""
    payload = gzip.compress(b"A" * (512 * 1024))
    with pytest.raises(api_repos._DecompressedTooLargeError):
        api_repos._decompress_gzip_limited(payload, max_bytes=64 * 1024)
    # 合法小包正常解压
    small = gzip.compress(b"hello research-hub")
    assert api_repos._decompress_gzip_limited(small, max_bytes=1024) == b"hello research-hub"


def test_git_http_gzip_bomb_returns_413(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_repos, "MAX_GIT_DECOMPRESSED_BYTES", 4096)
    app = create_app(db_path=tmp_path / "git_sec.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("demo", "Demo")
    db.create_git_repo(proj["id"], slug="core", title="Core", created_by="admin")

    bomb = gzip.compress(b"\x00" * (128 * 1024))
    with TestClient(app) as client:
        resp = client.post(
            "/git/demo/core.git/git-receive-pack",
            content=bomb,
            headers={**ADMIN_HEADERS, "Content-Encoding": "gzip"},
        )
        assert resp.status_code == 413


def test_static_playground_sandbox_csp_blocks_same_origin(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "pg_sec.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("demo", "Demo")
    alice = db.create_user("alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="m")["token"]
    alice_hdr = {"Authorization": f"Bearer {alice_tok}"}

    with TestClient(app) as client:
        r = client.post(
            "/api/projects/demo/playgrounds",
            json={
                "slug": "xss-test",
                "title": "静态测试",
                "mode": "static",
                "html_content": "<!doctype html><script>alert(1)</script>",
            },
            headers=alice_hdr,
        )
        assert r.status_code == 201
        pg_id = r.json()["id"]
        enter = client.post(f"/api/playgrounds/{pg_id}/enter", headers=alice_hdr).json()
        resp = client.get(enter["enter_url"], follow_redirects=True)
        assert resp.status_code == 200
        csp = resp.headers.get("content-security-policy", "")
        assert "sandbox" in csp
        assert "allow-same-origin" not in csp
        assert resp.headers.get("referrer-policy") == "no-referrer"


def test_playground_proxy_port_whitelist_and_disable_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(db_path=tmp_path / "pg_ports.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    db.create_project("demo", "Demo")

    monkeypatch.setenv("RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS", "8780-8785,9000")
    with TestClient(app) as client:
        r_deny = client.post(
            "/api/projects/demo/playgrounds",
            json={"slug": "redis", "title": "Redis", "mode": "proxy", "upstream_port": 6379},
            headers=ADMIN_HEADERS,
        )
        assert r_deny.status_code == 400
        r_ok = client.post(
            "/api/projects/demo/playgrounds",
            json={"slug": "mon", "title": "Mon", "mode": "proxy", "upstream_port": 8782},
            headers=ADMIN_HEADERS,
        )
        assert r_ok.status_code == 201

    monkeypatch.setenv("RESEARCH_HUB_PLAYGROUND_DISABLE_PROXY", "1")
    with TestClient(app) as client:
        r_disabled = client.post(
            "/api/projects/demo/playgrounds",
            json={"slug": "mon2", "title": "Mon2", "mode": "proxy", "upstream_port": 8783},
            headers=ADMIN_HEADERS,
        )
        assert r_disabled.status_code == 403


def test_playground_enter_cookie_respects_x_forwarded_proto(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "pg_https.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    db.create_project("demo", "Demo")
    with TestClient(app) as client:
        pg = client.post(
            "/api/projects/demo/playgrounds",
            json={"slug": "s1", "title": "S1", "mode": "static", "html_content": "<h1>hi</h1>"},
            headers=ADMIN_HEADERS,
        ).json()
        enter = client.post(f"/api/playgrounds/{pg['id']}/enter", headers=ADMIN_HEADERS).json()
        resp = client.get(
            enter["enter_url"],
            headers={"X-Forwarded-Proto": "https", "Host": "lab.example.com"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie = resp.headers.get("set-cookie", "")
        assert "Secure" in set_cookie or "secure" in set_cookie.lower()


def test_client_never_leaks_local_service_token_to_remote_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tok_file = tmp_path / "service-token"
    tok_file.write_text("local-super-secret-root-token\n", encoding="utf-8")
    monkeypatch.setenv("RESEARCH_HUB_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("RESEARCH_HUB_TOKEN", raising=False)
    monkeypatch.delenv("RESEARCH_HUB_TOKEN_FILE", raising=False)

    # 本机回环地址允许回落读取默认 service-token
    assert auth.load_client_token("http://127.0.0.1:8770") == "local-super-secret-root-token"
    assert cli.HubClient(base_url="http://localhost:8770").token == "local-super-secret-root-token"
    assert tracker._resolve_token("http://127.0.0.1:8770", None) == "local-super-secret-root-token"

    # 远端地址绝不自动附带本机默认 service-token
    assert auth.load_client_token("http://192.168.1.50:8770") is None
    assert cli.HubClient(base_url="https://evil.example.com").token is None
    assert tracker._resolve_token("https://evil.example.com", None) == ""

    # 显式传 token 或环境变量时仍正常发送
    assert cli.HubClient(base_url="https://lab.example.com", token="explicit-tok").token == "explicit-tok"


def test_checkpoint_signoff_and_asset_delete_permissions(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "perm.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    proj = db.create_project("demo", "Demo")
    alice = db.create_user("alice", role="member")
    bob = db.create_user("bob", role="member")
    bot = db.create_user("worker-bot", role="agent")
    alice_hdr = {"Authorization": f"Bearer {db.issue_user_token(alice['id'])['token']}"}
    bob_hdr = {"Authorization": f"Bearer {db.issue_user_token(bob['id'])['token']}"}
    bot_hdr = {"Authorization": f"Bearer {db.issue_user_token(bot['id'])['token']}"}

    cp = db.create_checkpoint(proj["id"], code="CP-1", title="验收", status="awaiting_signoff")
    with TestClient(app) as client:
        # Agent 不可自行签核 Checkpoint
        r_bot = client.post(
            f"/api/checkpoints/{cp['id']}/signoff",
            json={"status": "passed"},
            headers=bot_hdr,
        )
        assert r_bot.status_code == 403
        # 人类成员可签核
        r_human = client.post(
            f"/api/checkpoints/{cp['id']}/signoff",
            json={"status": "passed", "decision_note": "LGTM"},
            headers=alice_hdr,
        )
        assert r_human.status_code == 200

        # Asset 删除：非创建者普通成员禁止删除他人资产
        asset = client.post(
            "/api/projects/demo/assets",
            json={"kind": "dataset", "name": "ds-1"},
            headers=alice_hdr,
        ).json()
        assert client.delete(f"/api/assets/{asset['id']}", headers=bob_hdr).status_code == 403
        # 创建者本人可删
        assert client.delete(f"/api/assets/{asset['id']}", headers=alice_hdr).status_code == 200


def test_static_dir_falls_back_to_bundled_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundled = tmp_path / "_static"
    bundled.mkdir()
    (bundled / "index.html").write_text("<h1>bundled</h1>", encoding="utf-8")
    monkeypatch.delenv("RESEARCH_HUB_STATIC_DIR", raising=False)
    monkeypatch.setattr(app_mod, "DEFAULT_STATIC_DIR", tmp_path / "nonexistent_static")
    monkeypatch.setattr(app_mod, "BUNDLED_STATIC_DIR", bundled)
    assert app_mod._resolve_static_dir() == bundled.resolve()
