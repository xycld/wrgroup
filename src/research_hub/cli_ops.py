"""一键部署与本地运维子命令：rh init / rh serve / rh backup / rh restore。"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from .auth import ENV_ALLOW_LOCALHOST, ENV_DATA_DIR, ensure_token_file, get_data_dir, is_loopback_url
from .db import HubDB

LOCAL_OPS_COMMANDS = frozenset({"init", "serve", "backup", "restore"})
_BACKUP_SUBDIRS = ("media", "repos", "playgrounds")


def _resolve_ops_data_dir(explicit: str | None) -> Path:
    if explicit and explicit.strip():
        return Path(explicit.strip()).expanduser().resolve()
    return get_data_dir().resolve()


def _init_data_dir(
    data_dir: Path,
    *,
    project_slug: str | None = None,
    project_name: str | None = None,
    with_demo: bool = False,
) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "hub.sqlite3"
    token_path = data_dir / "service-token"
    tok_file, _token = ensure_token_file(token_path)
    db = HubDB(db_path)

    created_project: dict[str, Any] | None = None
    if project_slug and project_slug.strip():
        slug = project_slug.strip().lower()
        existing = db.get_project_by_slug(slug)
        if existing is None:
            created_project = db.create_project(
                slug, (project_name or slug).strip(), description=""
            )
        else:
            created_project = existing

    demo_summary: dict[str, Any] | None = None
    if with_demo:
        from .seed_demo import seed_demo

        demo_summary = seed_demo(db)

    return {
        "data_dir": str(data_dir),
        "db_path": str(db_path),
        "token_file": str(tok_file),
        "project": created_project,
        "demo": demo_summary,
    }


def _cmd_init(args: argparse.Namespace) -> int:
    data_dir = _resolve_ops_data_dir(args.data_dir)
    info = _init_data_dir(
        data_dir,
        project_slug=args.project,
        project_name=args.project_name,
        with_demo=bool(args.demo),
    )
    print(f"Research Hub 数据目录已就绪: {info['data_dir']}")
    print(f"  数据库:     {info['db_path']}")
    print(f"  Root Token: {info['token_file']} (0600)")
    if info["project"]:
        print(f"  项目:       {info['project']['slug']} ({info['project']['name']})")
    if info["demo"]:
        print(f"  演示项目:   {info['demo']['project_slug']} (已幂等导入)")
    print("\n下一步启动服务：")
    print(f"  RESEARCH_HUB_DATA_DIR={info['data_dir']} rh serve")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    data_dir = _resolve_ops_data_dir(args.data_dir)
    info = _init_data_dir(data_dir, with_demo=bool(args.demo))

    host = (args.host or os.environ.get("RESEARCH_HUB_HOST") or "127.0.0.1").strip()
    port = int(args.port if args.port is not None else os.environ.get("RESEARCH_HUB_PORT") or 8770)

    os.environ[ENV_DATA_DIR] = str(data_dir)
    os.environ.setdefault("RESEARCH_HUB_DB", info["db_path"])
    os.environ.setdefault("RESEARCH_HUB_TOKEN_FILE", info["token_file"])
    os.environ["RESEARCH_HUB_PORT"] = str(port)

    # 安全基线：仅绑定回环地址时默认开启本机免密；绑定 0.0.0.0/网卡地址时除非显式开启，否则默认关闭
    host_is_loopback = is_loopback_url(f"http://{host}:{port}")
    if args.allow_localhost_no_auth is True:
        os.environ[ENV_ALLOW_LOCALHOST] = "1"
    elif args.allow_localhost_no_auth is False:
        os.environ[ENV_ALLOW_LOCALHOST] = "0"
    elif ENV_ALLOW_LOCALHOST not in os.environ:
        os.environ[ENV_ALLOW_LOCALHOST] = "1" if host_is_loopback else "0"

    allow_local = os.environ.get(ENV_ALLOW_LOCALHOST, "0") not in {"0", "false", "off", "no"}
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    base_url = f"http://{display_host}:{port}"

    print("=" * 60)
    print("Research Hub 启动中")
    print(f"  监听地址:   http://{host}:{port}")
    print(f"  Web 看板:   {base_url}")
    print(f"  MCP 端点:   {base_url}/mcp")
    print(f"  数据目录:   {data_dir}")
    print(f"  本机免密:   {'开启（仅 127.0.0.1 直连）' if allow_local else '关闭（全员 Bearer Token）'}")
    if not host_is_loopback and allow_local:
        print(
            "  [安全提示] 当前监听非回环地址且开启了本机免密；如经容器/反代暴露，请加 --no-allow-localhost-no-auth",
            file=sys.stderr,
        )
    print(f"  签发成员:   rh token issue alice --name \"研究员\" --role member")
    print("=" * 60)

    import uvicorn

    uvicorn.run(
        "research_hub.app:app",
        host=host,
        port=port,
        reload=bool(args.reload),
        timeout_graceful_shutdown=5,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    return 0


def backup_data_dir(data_dir: Path, output_path: Path) -> dict[str, Any]:
    """使用 SQLite Online Backup API 原子热快照数据库，连同媒体/仓库/Playground 打包为 tar.gz。"""
    db_path = data_dir / "hub.sqlite3"
    if not db_path.is_file():
        raise FileNotFoundError(f"未找到数据库文件: {db_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    included: list[str] = ["hub.sqlite3"]

    with tempfile.TemporaryDirectory(prefix="rh-backup-") as tmp:
        snap_db = Path(tmp) / "hub.sqlite3"
        src_conn = sqlite3.connect(str(db_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(snap_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        tmp_archive = output_path.with_suffix(output_path.suffix + ".tmp")
        try:
            with tarfile.open(tmp_archive, "w:gz") as tf:
                tf.add(snap_db, arcname="hub.sqlite3")
                for sub in _BACKUP_SUBDIRS:
                    sub_path = data_dir / sub
                    if sub_path.is_dir():
                        tf.add(sub_path, arcname=sub)
                        included.append(sub)
            os.replace(tmp_archive, output_path)
        finally:
            if tmp_archive.exists():
                tmp_archive.unlink(missing_ok=True)

    return {
        "archive": str(output_path),
        "size_bytes": output_path.stat().st_size,
        "included": included,
    }


def _is_safe_tar_member(member: tarfile.TarInfo) -> bool:
    if member.issym() or member.islnk() or member.isdev():
        return False
    p = Path(member.name)
    if p.is_absolute() or ".." in p.parts:
        return False
    top = p.parts[0] if p.parts else ""
    return top in ("hub.sqlite3", *_BACKUP_SUBDIRS)


def restore_data_dir(archive_path: Path, data_dir: Path, *, force: bool = False) -> dict[str, Any]:
    """安全校验 tar.gz 并恢复至目标数据目录（拒绝路径穿越与符号链接）。"""
    if not archive_path.is_file():
        raise FileNotFoundError(f"备份文件不存在: {archive_path}")
    target_db = data_dir / "hub.sqlite3"
    if target_db.exists() and not force:
        raise FileExistsError(
            f"目标数据目录已存在数据库 {target_db}；请先停止服务并传入 --force 覆盖恢复"
        )

    with tempfile.TemporaryDirectory(prefix="rh-restore-") as tmp:
        stage = Path(tmp)
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            for m in members:
                if not _is_safe_tar_member(m):
                    raise ValueError(f"备份包包含不安全条目，已拒绝恢复: {m.name}")
            if not any(m.name == "hub.sqlite3" for m in members):
                raise ValueError("备份包缺少 hub.sqlite3")
            tf.extractall(stage, members=members, filter="data")

        data_dir.mkdir(parents=True, exist_ok=True)
        # 清理旧 WAL/SHM 边车文件避免与恢复后的主库错配
        for suffix in ("-wal", "-shm"):
            Path(f"{target_db}{suffix}").unlink(missing_ok=True)
        shutil.copy2(stage / "hub.sqlite3", target_db)

        restored = ["hub.sqlite3"]
        for sub in _BACKUP_SUBDIRS:
            src_sub = stage / sub
            if src_sub.is_dir():
                dst_sub = data_dir / sub
                if dst_sub.exists():
                    shutil.rmtree(dst_sub)
                shutil.copytree(src_sub, dst_sub)
                restored.append(sub)

    return {"data_dir": str(data_dir), "restored": restored}


def _cmd_backup(args: argparse.Namespace) -> int:
    data_dir = _resolve_ops_data_dir(args.data_dir)
    out = Path(args.output).expanduser().resolve()
    res = backup_data_dir(data_dir, out)
    print(f"备份完成: {res['archive']} ({res['size_bytes']} bytes, 包含 {', '.join(res['included'])})")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    data_dir = _resolve_ops_data_dir(args.data_dir)
    arc = Path(args.archive).expanduser().resolve()
    res = restore_data_dir(arc, data_dir, force=bool(args.force))
    print(f"恢复完成: {res['data_dir']} (已恢复 {', '.join(res['restored'])})")
    return 0


def register(subparsers: argparse._SubParsersAction[Any]) -> None:
    p_init = subparsers.add_parser("init", help="初始化本地数据目录、Root Token 与可选演示项目")
    p_init.add_argument("--data-dir", default=None, help="数据目录（默认读 RESEARCH_HUB_DATA_DIR）")
    p_init.add_argument("--project", default=None, help="同时创建的首个项目 slug")
    p_init.add_argument("--project-name", default=None, help="首个项目名称")
    p_init.add_argument("--demo", action="store_true", help="导入通用 AI4S 演示项目（llm-scaling-demo）")
    p_init.set_defaults(ops_func=_cmd_init)

    p_serve = subparsers.add_parser("serve", help="一键启动 Research Hub 服务（Web + REST + MCP + Git）")
    p_serve.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1；对外开放请传 0.0.0.0）")
    p_serve.add_argument("--port", type=int, default=None, help="监听端口（默认 8770）")
    p_serve.add_argument("--data-dir", default=None, help="数据目录（默认读 RESEARCH_HUB_DATA_DIR）")
    p_serve.add_argument("--demo", action="store_true", help="首次启动时同时导入通用演示项目")
    p_serve.add_argument("--reload", action="store_true", help="开发模式代码热重载")
    p_serve.add_argument(
        "--allow-localhost-no-auth",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="显式开启或关闭本机 127.0.0.1 免密直连（默认仅绑定回环地址时开启）",
    )
    p_serve.set_defaults(ops_func=_cmd_serve)

    p_bak = subparsers.add_parser("backup", help="原子热备份数据库、媒体文件、托管 Git 仓库与 Playground")
    p_bak.add_argument("output", help="输出备份归档路径（如 backup-2026.tar.gz）")
    p_bak.add_argument("--data-dir", default=None, help="数据目录（默认读 RESEARCH_HUB_DATA_DIR）")
    p_bak.set_defaults(ops_func=_cmd_backup)

    p_res = subparsers.add_parser("restore", help="从备份归档安全恢复 Research Hub 数据目录")
    p_res.add_argument("archive", help="备份归档 .tar.gz 路径")
    p_res.add_argument("--data-dir", default=None, help="目标数据目录（默认读 RESEARCH_HUB_DATA_DIR）")
    p_res.add_argument("--force", action="store_true", help="覆盖目标目录中已有的数据库")
    p_res.set_defaults(ops_func=_cmd_restore)
