"""v0.8 rh 子命令（Playground 应用广场：列出、注册/上传与删除）。

- `rh playground list [slug] [--mode proxy|static|external] [--probe] [--json]`
- `rh playground add <slug> --title "..." --mode proxy|static|external [选项]`
- `rh playground remove <playground_id> [--json]`
"""

from __future__ import annotations

import argparse
import base64
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from .db_playground import (
    DEFAULT_ENTRY_FILE,
    DEFAULT_HEALTH_PATH,
    MAX_STATIC_FILES,
    MAX_STATIC_TOTAL_BYTES,
    VALID_PLAYGROUND_MODES,
)

_SKIP_DIR_NAMES = frozenset({".git", "__pycache__", "node_modules", ".venv"})


def _pack_static_dir(root_dir: Path) -> dict[str, str]:
    """将本地静态应用目录打包为 {相对路径: 文本或 base64:...} 字典。"""
    if not root_dir.is_dir():
        raise ValueError(f"找不到静态目录: {root_dir}")
    root = root_dir.resolve()
    files: dict[str, str] = {}
    total_bytes = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(p.startswith(".") or p in _SKIP_DIR_NAMES for p in rel_parts):
            continue
        if len(files) >= MAX_STATIC_FILES:
            raise ValueError(f"目录文件数超过上限（最多 {MAX_STATIC_FILES} 个）")
        raw = path.read_bytes()
        total_bytes += len(raw)
        if total_bytes > MAX_STATIC_TOTAL_BYTES:
            raise ValueError(
                f"目录总大小超过上限（最大 {MAX_STATIC_TOTAL_BYTES // (1024 * 1024)} MiB）"
            )
        rel = "/".join(rel_parts)
        try:
            text = raw.decode("utf-8")
            if text.startswith("base64:"):
                files[rel] = "base64:" + base64.b64encode(raw).decode("ascii")
            else:
                files[rel] = text
        except UnicodeDecodeError:
            files[rel] = "base64:" + base64.b64encode(raw).decode("ascii")
    if not files:
        raise ValueError(f"目录 {root_dir} 中没有可上传的静态文件")
    return files


def _cmd_playground_list(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params: dict[str, Any] = {}
    if args.mode:
        params["mode"] = args.mode
    if args.probe:
        params["probe"] = "true"
    items = client.request("GET", f"/api/projects/{encoded}/playgrounds", params=params)
    if args.json:
        core._print_json(items)
        return 0
    print(f"# Playground 应用广场 · {slug}（共 {len(items)} 个）")
    if not items:
        print("（暂无挂载应用）")
        return 0
    for it in items:
        h = it.get("health")
        if isinstance(h, dict):
            st = "在线" if h.get("online") is True else ("外部" if h.get("online") is None else "离线")
            health_txt = f" [{st}]"
        else:
            health_txt = ""
        target = (
            f"127.0.0.1:{it['upstream_port']}{it.get('upstream_path') or ''}"
            if it["mode"] == "proxy"
            else (it["external_url"] if it["mode"] == "external" else f"static/{it['entry_file']}")
        )
        print(
            f"  #{it['id']} [{it['mode']}]{health_txt} {it['title']} ({it['slug']}) "
            f"-> {it['play_url']}  ({target})"
        )
    return 0


def _cmd_playground_add(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.project)
    encoded = urllib.parse.quote(slug, safe="")
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]

    body: dict[str, Any] = {
        "slug": args.app_slug,
        "title": args.title,
        "mode": args.mode,
        "description": args.desc or "",
        "tags": tags,
    }
    if args.owner:
        body["owner_handle"] = args.owner
    if args.run is not None:
        body["source_run_id"] = args.run
    if args.asset is not None:
        body["source_asset_id"] = args.asset

    if args.mode == "proxy":
        if args.port is None:
            print("错误: proxy 模式必须通过 --port 指定本机端口", file=sys.stderr)
            return 2
        body["upstream_port"] = args.port
        body["upstream_path"] = args.upstream_path or ""
        body["health_path"] = args.health_path or DEFAULT_HEALTH_PATH
    elif args.mode == "external":
        if not args.external_url:
            print("错误: external 模式必须通过 --external-url 指定链接", file=sys.stderr)
            return 2
        body["external_url"] = args.external_url
    elif args.mode == "static":
        body["entry_file"] = args.entry or DEFAULT_ENTRY_FILE
        if args.dir:
            try:
                body["files"] = _pack_static_dir(Path(args.dir).expanduser())
            except ValueError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 2
        elif args.html:
            html_path = Path(args.html).expanduser()
            if not html_path.is_file():
                print(f"错误: 找不到 HTML 文件 {html_path}", file=sys.stderr)
                return 1
            body["html_content"] = html_path.read_text(encoding="utf-8")
        else:
            print("错误: static 模式必须提供 --html <文件> 或 --dir <目录>", file=sys.stderr)
            return 2

    created = client.request("POST", f"/api/projects/{encoded}/playgrounds", body=body)
    if args.json:
        core._print_json(created)
    else:
        print(
            f"已挂载 Playground #{created['id']} [{created['mode']}] "
            f"{created['title']} ({created['slug']}) -> {created['play_url']}"
        )
    return 0


def _cmd_playground_remove(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    res = client.request("DELETE", f"/api/playgrounds/{args.playground_id}")
    if args.json:
        core._print_json(res)
    else:
        print(f"已删除 Playground #{res['id']} ({res['slug']})")
    return 0


def register(subparsers: Any) -> None:
    p_pg = subparsers.add_parser(
        "playground", help="管理项目 Playground 交互式应用（本地反代 / 静态托管 / 外部链接）"
    )
    pg_sub = p_pg.add_subparsers(dest="playground_command", required=True)

    p_ls = pg_sub.add_parser("list", help="列出项目内所有 Playground 应用")
    p_ls.add_argument("slug", nargs="?", default=None, help="项目 slug（单项目可省）")
    p_ls.add_argument("--mode", choices=VALID_PLAYGROUND_MODES, default=None, help="按模式过滤")
    p_ls.add_argument("--probe", action="store_true", help="实时探测每个应用的在线状态")
    p_ls.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ls.set_defaults(func=_cmd_playground_list)

    p_add = pg_sub.add_parser("add", help="注册本地服务反代、上传静态应用或添加外部链接")
    p_add.add_argument("app_slug", help="应用短标识（如 demo-arena）")
    p_add.add_argument("--title", required=True, help="应用标题")
    p_add.add_argument(
        "--mode",
        choices=VALID_PLAYGROUND_MODES,
        required=True,
        help="接入模式：proxy（本机反代）/ static（静态托管）/ external（外部链接）",
    )
    p_add.add_argument("--project", default=None, help="项目 slug（单项目可省）")
    p_add.add_argument("--desc", default="", help="应用简介与操作说明")
    p_add.add_argument("--port", type=int, default=None, help="proxy 模式：本机监听端口（1024..65535）")
    p_add.add_argument("--upstream-path", default="", help="proxy 模式：上游路径前缀（可选）")
    p_add.add_argument("--health-path", default=DEFAULT_HEALTH_PATH, help="proxy 模式：健康探测路径（默认 /）")
    p_add.add_argument("--external-url", default="", help="external 模式：http/https 地址")
    p_add.add_argument("--html", default=None, help="static 模式：单个 HTML 文件路径")
    p_add.add_argument("--dir", default=None, help="static 模式：待上传静态网页目录")
    p_add.add_argument("--entry", default=DEFAULT_ENTRY_FILE, help="static 模式：入口文件（默认 index.html）")
    p_add.add_argument("--run", type=int, default=None, help="关联实验 Run ID（可选）")
    p_add.add_argument("--asset", type=int, default=None, help="关联模型权重/数据集 ID（可选）")
    p_add.add_argument("--tags", default="", help="逗号分隔标签（如 arena,rl）")
    p_add.add_argument("--owner", default="", help="负责人 handle（可选）")
    p_add.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_add.set_defaults(func=_cmd_playground_add)

    p_rm = pg_sub.add_parser("remove", help="删除指定 Playground 应用")
    p_rm.add_argument("playground_id", type=int, help="Playground 应用 ID")
    p_rm.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_rm.set_defaults(func=_cmd_playground_remove)
