"""Research Hub v0.9 内置轻量 Git 仓库托管全链路集成测试（真实 git clone/pull/push + 鉴权 + 浏览 API + MCP + CLI）。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import uvicorn
from fastapi.testclient import TestClient

from research_hub.app import create_app
from research_hub.cli import main as cli_main
from research_hub.db import HubDB

ADMIN_TOKEN = "rh-v09-admin-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_git_cmd(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        timeout=30.0,
        env=env,
    )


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


def test_real_git_smart_http_push_clone_browse_and_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 关闭本机免密，确保端到端严格验证 Basic Auth / Bearer Token 与未鉴权 401
    monkeypatch.setenv("RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH", "0")

    db_file = tmp_path / "hub.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻 AI")

    alice = db.create_user("alice", display_name="Alice", role="member")
    alice_tok = db.issue_user_token(alice["id"], label="git")["token"]
    alice_hdr = {"Authorization": f"Bearer {alice_tok}"}

    bob = db.create_user("bob", display_name="Bob", role="member")
    bob_tok = db.issue_user_token(bob["id"], label="git")["token"]
    bob_hdr = {"Authorization": f"Bearer {bob_tok}"}

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    try:
        base_url = f"http://127.0.0.1:{port}"
        with TestClient(app) as client:
            # 1) Alice 创建内置托管仓库 -> 自动联动数据与模型资产
            r_new = client.post(
                "/api/projects/mahjong/repos",
                headers=alice_hdr,
                json={
                    "slug": "mahjong-core",
                    "title": "日麻核心训练代码",
                    "description": "团队共享训练与评估源码",
                    "default_branch": "main",
                },
            )
            assert r_new.status_code == 201, r_new.text
            repo = r_new.json()
            assert repo["git_path"] == "/git/mahjong/mahjong-core.git"
            assert repo["asset_id"] is not None

            assets = client.get("/api/projects/mahjong/assets", headers=alice_hdr).json()
            linked = next(a for a in assets if a["id"] == repo["asset_id"])
            assert linked["kind"] == "repo"
            assert linked["metadata"]["hosted"] is True
            assert linked["metadata"]["repo_slug"] == "mahjong-core"

            # 2) 未鉴权访问 Smart HTTP -> 401 + WWW-Authenticate: Basic；非法子路径 /config -> 403
            r_unauth = client.get("/git/mahjong/mahjong-core.git/info/refs?service=git-upload-pack")
            assert r_unauth.status_code == 401
            assert "Basic" in r_unauth.headers.get("www-authenticate", "")

            r_forbid_path = client.get("/git/mahjong/mahjong-core.git/config", headers=alice_hdr)
            assert r_forbid_path.status_code == 403

            # 3) 真实 git 客户端用 Alice Basic Auth 推送 main 与 feat-rl 分支
            work_a = tmp_path / "work_alice"
            work_a.mkdir()
            _run_git_cmd(["init", "-b", "main"], cwd=work_a)
            (work_a / "README.md").write_text("# Mahjong AI\n初始版本\n", encoding="utf-8")
            (work_a / "src").mkdir()
            (work_a / "src" / "model.py").write_text("def forward(x):\n    return x * 2\n", encoding="utf-8")
            (work_a / "bin").mkdir()
            (work_a / "bin" / "weights.bin").write_bytes(b"\x00\x01\x02\x03binary")
            _run_git_cmd(["add", "."], cwd=work_a)
            _run_git_cmd(["commit", "-m", "init mahjong training repo"], cwd=work_a)
            first_hash = _run_git_cmd(["rev-parse", "HEAD"], cwd=work_a).stdout.strip()

            alice_basic_url = f"http://alice:{quote(alice_tok, safe='')}@127.0.0.1:{port}/git/mahjong/mahjong-core.git"
            _run_git_cmd(["remote", "add", "hub", alice_basic_url], cwd=work_a)
            _run_git_cmd(["push", "-u", "hub", "main"], cwd=work_a)

            # 创建并推送第二个分支
            _run_git_cmd(["checkout", "-b", "feat-rl"], cwd=work_a)
            (work_a / "src" / "model.py").write_text("def forward(x):\n    return x * 3\n", encoding="utf-8")
            _run_git_cmd(["commit", "-am", "feat: scale output by 3"], cwd=work_a)
            _run_git_cmd(["push", "-u", "hub", "feat-rl"], cwd=work_a)

            # 4) 验证服务端已自动同步最新 head_commit 与联动资产卡片
            r_repo = client.get("/api/projects/mahjong/repos/mahjong-core", headers=alice_hdr)
            assert r_repo.status_code == 200
            info = r_repo.json()
            assert info["head_commit"] == first_hash
            assert info["last_pushed_by"] == "alice"
            branch_names = {b["name"] for b in info["branches"]}
            assert {"main", "feat-rl"} <= branch_names

            # 5) 真实 git 客户端用 Bob 的 Bearer Header 克隆、修改并推送到 main
            work_b = tmp_path / "work_bob"
            plain_url = f"{base_url}/git/mahjong/mahjong-core.git"
            _run_git_cmd(
                [
                    "-c",
                    f"http.extraHeader=Authorization: Bearer {bob_tok}",
                    "clone",
                    plain_url,
                    str(work_b),
                ],
                cwd=tmp_path,
            )
            assert (work_b / "src" / "model.py").read_text(encoding="utf-8").startswith("def forward")
            (work_b / "README.md").write_text("# Mahjong AI\nBob 追加说明\n", encoding="utf-8")
            _run_git_cmd(["commit", "-am", "docs: update readme by bob"], cwd=work_b)
            bob_hash = _run_git_cmd(["rev-parse", "HEAD"], cwd=work_b).stdout.strip()
            _run_git_cmd(
                ["-c", f"http.extraHeader=Authorization: Bearer {bob_tok}", "push", "origin", "main"],
                cwd=work_b,
            )

            # 6) 验证只读代码/提交/Diff 浏览器 API
            commits_data = client.get(
                "/api/projects/mahjong/repos/mahjong-core/commits?ref=main", headers=alice_hdr
            ).json()
            assert commits_data["commits"][0]["hash"] == bob_hash
            assert commits_data["commits"][0]["subject"] == "docs: update readme by bob"

            detail = client.get(
                f"/api/projects/mahjong/repos/mahjong-core/commits/{bob_hash}", headers=alice_hdr
            ).json()
            assert "Bob 追加说明" in detail["diff"]
            assert "README.md" in detail["stats"]

            root_tree = client.get(
                "/api/projects/mahjong/repos/mahjong-core/tree?ref=main", headers=alice_hdr
            ).json()
            entry_names = [e["name"] for e in root_tree["entries"]]
            assert "src" in entry_names and "README.md" in entry_names

            py_blob = client.get(
                "/api/projects/mahjong/repos/mahjong-core/blob?ref=feat-rl&path=src/model.py",
                headers=alice_hdr,
            ).json()
            assert py_blob["is_binary"] is False
            assert "return x * 3" in py_blob["content"]

            bin_blob = client.get(
                "/api/projects/mahjong/repos/mahjong-core/blob?ref=main&path=bin/weights.bin",
                headers=alice_hdr,
            ).json()
            assert bin_blob["is_binary"] is True

            # 路径与 ref 注入防护
            assert (
                client.get(
                    "/api/projects/mahjong/repos/mahjong-core/blob?path=../config", headers=alice_hdr
                ).status_code
                == 400
            )
            assert (
                client.get(
                    "/api/projects/mahjong/repos/mahjong-core/commits?ref=--exec=evil",
                    headers=alice_hdr,
                ).status_code
                == 400
            )

            # 7) 删除权限校验：Bob 删 Alice 的仓库 -> 403；Alice 删除 -> 200 且清盘
            assert (
                client.delete(
                    "/api/projects/mahjong/repos/mahjong-core", headers=bob_hdr
                ).status_code
                == 403
            )
            bare_dir = db.get_bare_repo_dir(proj["id"], "mahjong-core")
            assert bare_dir.is_dir()
            assert (
                client.delete(
                    "/api/projects/mahjong/repos/mahjong-core", headers=alice_hdr
                ).status_code
                == 200
            )
            assert not bare_dir.exists()
    finally:
        server.should_exit = True
        th.join(timeout=5.0)


def test_mcp_and_cli_repo_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_file = tmp_path / "mcp_cli_repo.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    db.create_project("mahjong", "日麻")

    # MCP repo_create / repo_list / repo_log
    with TestClient(app) as client:
        res_c, created = _mcp_call(
            client, "repo_create", {"slug": "mcp-repo", "title": "MCP 仓库", "description": "demo"}
        )
        assert res_c["isError"] is False
        assert created["git_path"] == "/git/mahjong/mcp-repo.git"

        res_l, listed = _mcp_call(client, "repo_list", {})
        assert res_l["isError"] is False
        assert any(r["slug"] == "mcp-repo" for r in listed)

        res_log, log_data = _mcp_call(client, "repo_log", {"repo_slug": "mcp-repo"})
        assert res_log["isError"] is False
        assert log_data["commits"] == []

    # CLI rh repo create | list | log | delete
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    try:
        base_url = f"http://127.0.0.1:{port}"
        rc = cli_main(
            ["--url", base_url, "--token", ADMIN_TOKEN, "repo", "create", "cli-repo", "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["slug"] == "cli-repo"

        rc = cli_main(["--url", base_url, "--token", ADMIN_TOKEN, "repo", "list", "--json"])
        assert rc == 0
        slugs = {r["slug"] for r in json.loads(capsys.readouterr().out)}
        assert {"mcp-repo", "cli-repo"} <= slugs

        rc = cli_main(["--url", base_url, "--token", ADMIN_TOKEN, "repo", "log", "cli-repo", "--json"])
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["commits"] == []

        rc = cli_main(["--url", base_url, "--token", ADMIN_TOKEN, "repo", "delete", "cli-repo", "--json"])
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["deleted"] is True
    finally:
        server.should_exit = True
        th.join(timeout=5.0)


def test_git_smart_http_uvloop_info_refs_and_branch_fetch_no_500(tmp_path: Path) -> None:
    """工单 #3 回归测试：uvloop 下高频 GET info/refs 与 git fetch 含斜杠特性分支绝不触发 500 竞态。"""
    import urllib.request

    db_file = tmp_path / "uvloop_git.sqlite3"
    app = create_app(db_path=db_file, token=ADMIN_TOKEN)
    db: HubDB = app.state.get_db()
    proj = db.create_project("mahjong", "日麻")
    db.create_git_repo(proj["id"], slug="mahjong", title="主仓", created_by="alice")

    port = _free_port()
    # 生产环境使用 uvicorn 默认事件循环（Linux 装有 uvloop 时即为 uvloop）
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started

    try:
        repo_url = f"http://127.0.0.1:{port}/git/mahjong/mahjong.git"
        work_a = tmp_path / "work_a"
        work_a.mkdir()
        _run_git_cmd(["init", "-b", "main"], cwd=work_a)
        (work_a / "README.md").write_text("base\n", encoding="utf-8")
        _run_git_cmd(["add", "README.md"], cwd=work_a)
        _run_git_cmd(["commit", "-m", "init"], cwd=work_a)
        _run_git_cmd(["remote", "add", "origin", repo_url], cwd=work_a)
        _run_git_cmd(["push", "-u", "origin", "main"], cwd=work_a)

        # 另一份已有克隆
        work_b = tmp_path / "work_b"
        _run_git_cmd(["clone", repo_url, str(work_b)], cwd=tmp_path)

        # 推送带斜杠的特性分支 refs/heads/feat/t9-riichienv-arena
        _run_git_cmd(["checkout", "-b", "feat/t9-riichienv-arena"], cwd=work_a)
        (work_a / "arena.py").write_text("print('arena')\n", encoding="utf-8")
        _run_git_cmd(["add", "arena.py"], cwd=work_a)
        _run_git_cmd(["commit", "-m", "feat: add arena"], cwd=work_a)
        expected_sha = _run_git_cmd(["rev-parse", "HEAD"], cwd=work_a).stdout.strip()
        _run_git_cmd(["push", "origin", "feat/t9-riichienv-arena"], cwd=work_a)

        # 高频连发 40 次 GET info/refs（此前 uvloop 竞态极易在此触发 500）
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for svc in ("git-upload-pack", "git-receive-pack"):
            for _ in range(20):
                url = f"{repo_url}/info/refs?service={svc}"
                with opener.open(url, timeout=10) as resp:
                    assert resp.status == 200
                    data = resp.read()
                    assert f"service={svc}".encode() in data

        # 在已有克隆中显式 fetch 该特性分支并校验提交对象完全一致
        _run_git_cmd(["fetch", "origin", "refs/heads/feat/t9-riichienv-arena"], cwd=work_b)
        fetched_sha = _run_git_cmd(["rev-parse", "FETCH_HEAD"], cwd=work_b).stdout.strip()
        assert fetched_sha == expected_sha
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
