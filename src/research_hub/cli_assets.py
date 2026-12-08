"""v0.6 rh 子命令（assets 模块）。由 cli.build_parser 调用 register(subparsers)。

命令函数签名 func(client: HubClient, args) -> int；助手用 `from . import cli as core`（如 core._print_json）。

- `rh assets [slug] [--kind dataset|weight|repo] [--status S] [--json]`：紧凑表格查看科研资产库。
"""

from __future__ import annotations

import argparse
import unicodedata
import urllib.parse
from typing import Any

_KINDS = ("dataset", "weight", "repo")
_STATUSES = ("planned", "downloading", "staged", "ready", "candidate", "best", "released", "archived")


def _width(text: str) -> int:
    """终端显示宽度（中日韩全角字符计 2）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _format_assets(assets: list[dict[str, Any]], slug: str) -> str:
    lines = [f"# 科研资产库 · {slug}"]
    if not assets:
        lines.append("（暂无资产）")
        return "\n".join(lines)
    header = ["kind", "name", "version", "status", "size", "storage_uri", "run"]
    rows = []
    for a in assets:
        run = ""
        if a.get("source_run_id") is not None:
            run = f"#{a['source_run_id']}"
            if a.get("source_run_name"):
                run += f" {a['source_run_name']}"
        rows.append([
            a["kind"], a["name"], a.get("version") or "-", a["status"],
            a.get("size_human") or "-", a.get("storage_uri") or "-", run,
        ])
    if not any(r[-1] for r in rows):  # 无来源 Run 时省略该列
        header.pop()
        rows = [r[:-1] for r in rows]
    widths = [max(_width(str(r[i])) for r in [header, *rows]) for i in range(len(header))]
    for r in [header, *rows]:
        cells = [str(c) + " " * (w - _width(str(c))) for c, w in zip(r, widths)]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def _cmd_assets(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params = {"kind": args.kind, "status": args.status}
    assets = client.request("GET", f"/api/projects/{encoded}/assets", params=params)
    if args.json:
        core._print_json(assets)
    else:
        print(_format_assets(assets, slug))
    return 0


def register(subparsers: Any) -> None:
    p_assets = subparsers.add_parser("assets", help="查看科研资产库（数据集 / 模型权重 / 代码仓库）")
    p_assets.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_assets.add_argument("--kind", choices=_KINDS, default=None, help="按资产类型过滤")
    p_assets.add_argument("--status", choices=_STATUSES, default=None, help="按资产状态过滤")
    p_assets.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_assets.set_defaults(func=_cmd_assets)
