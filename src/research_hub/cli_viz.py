"""v0.7 rh 子命令（科研可视化：时序指标上报/导入 + 图表制品上传/列表）。

- `rh metrics log <run_id> --step N k=v [k2=v2 ...] [--epoch E] [--no-sync] [--json]`
- `rh metrics import <run_id> <jsonl_path> [--step-key step] [--prefix ""] [--batch-size 500] [--follow] [--json]`
- `rh media upload <file_path> [--project SLUG] [--run ID] [--title "..."] [--kind ...] [--step N] [--caption "..."] [--tags a,b] [--json]`
- `rh media list [slug] [--run ID] [--kind ...] [--json]`
"""

from __future__ import annotations

import argparse
import base64
import math
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .db_viz import VALID_MEDIA_KINDS
from .tracker import parse_jsonl_record


def _parse_kv_pairs(pairs: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"指标参数格式应为 key=value，收到: {item!r}")
        k, raw_v = item.split("=", 1)
        key = k.strip()
        if not key:
            raise ValueError(f"指标名不能为空: {item!r}")
        try:
            val = float(raw_v.strip())
        except ValueError as exc:
            raise ValueError(f"指标 {key!r} 的值不是合法数字: {raw_v!r}") from exc
        if not math.isfinite(val):
            raise ValueError(f"指标 {key!r} 不允许 NaN/Inf")
        out[key] = val
    if not out:
        raise ValueError("请至少提供一个 key=value 指标")
    return out


def _cmd_metrics_log(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    try:
        metrics = _parse_kv_pairs(args.pairs)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    body: dict[str, Any] = {
        "step": args.step,
        "metrics": metrics,
        "sync_latest_summary": not args.no_sync,
    }
    if args.epoch is not None:
        body["epoch"] = args.epoch
    res = client.request("POST", f"/api/runs/{args.run_id}/metrics", body=body)
    if args.json:
        core._print_json(res)
    else:
        print(
            f"已上报 Run #{res['run_id']} step={res['max_step']} "
            f"({res['inserted']} 个指标: {', '.join(res.get('keys') or [])})"
        )
    return 0


def _flush_points(
    client: Any, run_id: int, points: list[dict[str, Any]], *, sync_latest: bool
) -> dict[str, Any]:
    return client.request(
        "POST",
        f"/api/runs/{run_id}/metrics",
        body={"points": points, "sync_latest_summary": sync_latest},
    )


def _cmd_metrics_import(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    path = Path(args.jsonl_path).expanduser()
    if not path.is_file() and not args.follow:
        print(f"错误: 找不到文件 {path}", file=sys.stderr)
        return 1

    batch_size = max(1, int(args.batch_size))
    sync_latest = not args.no_sync
    total_records = 0
    total_inserted = 0
    all_keys: set[str] = set()
    max_step = -1

    # 等待文件出现（仅 --follow）
    while args.follow and not path.is_file():
        time.sleep(0.5)

    offset = 0
    pending: list[dict[str, Any]] = []

    while True:
        try:
            file_size = path.stat().st_size
            if file_size < offset:
                # 文件被截断/轮转，从头继续
                offset = 0
            with path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(offset)
                for line in f:
                    pt = parse_jsonl_record(line, step_key=args.step_key, prefix=args.prefix)
                    if pt is None:
                        continue
                    pending.append(pt)
                    total_records += 1
                    if len(pending) >= batch_size:
                        res = _flush_points(client, args.run_id, pending, sync_latest=sync_latest)
                        total_inserted += int(res.get("inserted", 0))
                        all_keys.update(res.get("keys") or [])
                        max_step = max(max_step, int(res.get("max_step", -1)))
                        pending = []
                offset = f.tell()
        except FileNotFoundError:
            if not args.follow:
                break

        if pending:
            res = _flush_points(client, args.run_id, pending, sync_latest=sync_latest)
            total_inserted += int(res.get("inserted", 0))
            all_keys.update(res.get("keys") or [])
            max_step = max(max_step, int(res.get("max_step", -1)))
            if args.follow and not args.json:
                print(
                    f"[follow] 已同步 Run #{args.run_id} step={max_step} "
                    f"(累计 {total_records} 行 / {total_inserted} 点)",
                    flush=True,
                )
            pending = []

        if not args.follow:
            break
        time.sleep(max(0.2, float(args.poll_interval)))

    summary = {
        "run_id": args.run_id,
        "records": total_records,
        "inserted": total_inserted,
        "keys": sorted(all_keys),
        "max_step": max_step,
    }
    if args.json:
        core._print_json(summary)
    else:
        print(
            f"已导入 Run #{args.run_id}: {total_records} 行 / {total_inserted} 个标量点 "
            f"(max_step={max_step}, 指标: {', '.join(summary['keys']) or '无'})"
        )
    return 0


def _cmd_media_upload(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    path = Path(args.file_path).expanduser()
    if not path.is_file():
        print(f"错误: 找不到图片文件 {path}", file=sys.stderr)
        return 1
    raw = path.read_bytes()
    slug = core.resolve_cli_project_slug(client, args.project)
    encoded = urllib.parse.quote(slug, safe="")

    title = (args.title or "").strip() or path.stem
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    body: dict[str, Any] = {
        "title": title,
        "filename": path.name,
        "data_base64": base64.b64encode(raw).decode("ascii"),
        "kind": args.kind,
        "caption": args.caption or "",
        "tags": tags,
    }
    if args.run is not None:
        body["run_id"] = args.run
    if args.step is not None:
        body["step"] = args.step

    created = client.request("POST", f"/api/projects/{encoded}/media", body=body)
    if args.json:
        core._print_json(created)
    else:
        print(f"已上传图表 #{created['id']} ({created['mime_type']}, {created['size_bytes']} B)")
        print(f"Markdown 引用: {created['markdown']}")
    return 0


def _cmd_media_list(client: Any, args: argparse.Namespace) -> int:
    from . import cli as core

    slug = core.resolve_cli_project_slug(client, args.slug)
    encoded = urllib.parse.quote(slug, safe="")
    params: dict[str, Any] = {}
    if args.run is not None:
        params["run_id"] = args.run
    if args.kind is not None:
        params["kind"] = args.kind
    items = client.request("GET", f"/api/projects/{encoded}/media", params=params)
    if args.json:
        core._print_json(items)
        return 0
    print(f"# 科研图表画廊 · {slug}（共 {len(items)} 张）")
    if not items:
        print("（暂无图表制品）")
        return 0
    for it in items:
        run_part = f"Run #{it['run_id']}" if it.get("run_id") else "项目级"
        step_part = f" step={it['step']}" if it.get("step") is not None else ""
        print(f"  #{it['id']} [{it['kind']}] {it['title']} ({run_part}{step_part}) -> {it['markdown']}")
    return 0


def register(subparsers: Any) -> None:
    # rh metrics log | import
    p_metrics = subparsers.add_parser("metrics", help="上报或导入实验 Step 级训练曲线指标")
    m_sub = p_metrics.add_subparsers(dest="metrics_command", required=True)

    p_log = m_sub.add_parser("log", help="为实验 Run 上报单步指标（如 rh metrics log 5 --step 100 loss=1.42）")
    p_log.add_argument("run_id", type=int, help="实验 Run ID")
    p_log.add_argument("--step", type=int, required=True, help="训练步数（非负整数）")
    p_log.add_argument("--epoch", type=float, default=None, help="可选 epoch 数值")
    p_log.add_argument("--no-sync", action="store_true", help="不同步最新值到 Run 摘要指标")
    p_log.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_log.add_argument("pairs", nargs="+", help="指标键值对，例如 train/loss=1.42 val/acc=0.51")
    p_log.set_defaults(func=_cmd_metrics_log)

    p_imp = m_sub.add_parser("import", help="导入 gpuhub progress.jsonl 或任意 metrics.jsonl 到训练曲线")
    p_imp.add_argument("run_id", type=int, help="实验 Run ID")
    p_imp.add_argument("jsonl_path", help="JSONL 文件路径")
    p_imp.add_argument("--step-key", default="step", help="步数字段名（默认 step）")
    p_imp.add_argument("--prefix", default="", help="可选指标名前缀（如 train）")
    p_imp.add_argument("--batch-size", type=int, default=500, help="单批上报行数（默认 500）")
    p_imp.add_argument("--follow", action="store_true", help="持续尾随文件追加实时上报（类似 tail -f）")
    p_imp.add_argument("--poll-interval", type=float, default=2.0, help="--follow 轮询间隔秒数（默认 2.0）")
    p_imp.add_argument("--no-sync", action="store_true", help="不同步最新值到 Run 摘要指标")
    p_imp.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_imp.set_defaults(func=_cmd_metrics_import)

    # rh media upload | list
    p_media = subparsers.add_parser("media", help="上传或查看科研图表制品（PNG / JPEG / WebP / SVG）")
    med_sub = p_media.add_subparsers(dest="media_command", required=True)

    p_up = med_sub.add_parser("upload", help="上传本地图片并输出可直接贴入文档/群聊的 Markdown 引用")
    p_up.add_argument("file_path", help="本地图片文件路径")
    p_up.add_argument("--project", default=None, help="项目 slug（可省）")
    p_up.add_argument("--run", type=int, default=None, help="关联的实验 Run ID（可选）")
    p_up.add_argument("--title", default=None, help="图表标题（默认取文件名）")
    p_up.add_argument("--kind", choices=VALID_MEDIA_KINDS, default="plot", help="图表分类（默认 plot）")
    p_up.add_argument("--step", type=int, default=None, help="对应训练步数（可选）")
    p_up.add_argument("--caption", default="", help="图注说明（可选）")
    p_up.add_argument("--tags", default="", help="逗号分隔标签（可选）")
    p_up.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_up.set_defaults(func=_cmd_media_upload)

    p_ls = med_sub.add_parser("list", help="列出项目科研图表制品")
    p_ls.add_argument("slug", nargs="?", default=None, help="项目 slug（可省）")
    p_ls.add_argument("--run", type=int, default=None, help="按实验 Run ID 过滤")
    p_ls.add_argument("--kind", choices=VALID_MEDIA_KINDS, default=None, help="按类型过滤")
    p_ls.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ls.set_defaults(func=_cmd_media_list)
