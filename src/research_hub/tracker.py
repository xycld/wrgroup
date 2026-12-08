"""Research Hub 零依赖单文件训练监控上报 SDK（CONTRACT.md 第 11.3 节）。

仅依赖 Python 3.10+ 标准库，可直接复制到 GPUHub 作业目录或任意训练环境中独立运行：

    from research_hub.tracker import RunTracker  # 或直接 import tracker

    with RunTracker(run_id=5, project_slug="llm-scaling-demo") as tr:
        tr.log(step=100, loss=2.14, lr=3e-4)
        tr.log(100, {"val/policy_acc": 0.482, "val/illegal_mass": 0.0012})
        tr.log_image("outputs/confusion.png", title="混淆矩阵 step 100", kind="confusion", step=100)

环境变量（与 `rh` CLI 保持一致）：
- RESEARCH_HUB_URL       默认 http://127.0.0.1:8770
- RESEARCH_HUB_TOKEN     Bearer Token（未设时尝试读取 ~/.local/share/research-hub/service-token）
- RESEARCH_HUB_DEFAULT_PROJECT  默认项目 slug（可选，上传图片时若未传 project_slug 自动解析）
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8770"
DEFAULT_TOKEN_FILE = Path.home() / ".local" / "share" / "research-hub" / "service-token"
_META_KEYS = frozenset({"ts", "timestamp", "time", "wall_time", "created_at", "epoch", "saved_step"})


def _is_finite_number(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _flatten_numeric_metrics(
    obj: dict[str, Any],
    *,
    prefix: str = "",
    ignore_keys: set[str] | frozenset[str] = frozenset(),
) -> dict[str, float]:
    """将一层或两层数值 dict 展平为 {key: float}，自动跳过 NaN/Inf/bool/字符串与元字段。"""
    out: dict[str, float] = {}
    for raw_k, raw_v in obj.items():
        if raw_k in ignore_keys:
            continue
        full_k = f"{prefix}{raw_k}" if not prefix else f"{prefix}/{raw_k}"
        if _is_finite_number(raw_v):
            out[full_k] = float(raw_v)
        elif isinstance(raw_v, dict):
            for sub_k, sub_v in raw_v.items():
                if _is_finite_number(sub_v):
                    out[f"{full_k}/{sub_k}"] = float(sub_v)
    return out


def parse_jsonl_record(
    line: str,
    *,
    step_key: str = "step",
    prefix: str = "",
) -> dict[str, Any] | None:
    """解析单行训练日志（兼容 gpuhub progress.jsonl 与自定义 metrics.jsonl）为上报 point。"""
    stripped = line.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None

    raw_step = obj.get(step_key)
    if isinstance(raw_step, bool) or not isinstance(raw_step, (int, float)):
        return None
    step = int(raw_step)
    if step < 0:
        return None

    wall_time: float | None = None
    for ts_key in ("wall_time", "ts", "timestamp", "time"):
        val = obj.get(ts_key)
        if _is_finite_number(val) and float(val) >= 0:
            wall_time = float(val)
            break

    epoch: float | None = None
    raw_epoch = obj.get("epoch")
    if _is_finite_number(raw_epoch):
        epoch = float(raw_epoch)

    ignore = set(_META_KEYS) | {step_key}
    metrics = _flatten_numeric_metrics(obj, prefix=prefix.strip("/"), ignore_keys=ignore)
    if not metrics:
        return None

    point: dict[str, Any] = {"step": step, "metrics": metrics}
    if wall_time is not None:
        point["wall_time"] = wall_time
    if epoch is not None:
        point["epoch"] = epoch
    return point


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def _resolve_token(
    base_url: str,
    token: str | None,
    token_file: str | Path | None = None,
) -> str:
    if token:
        return token.strip()
    env_tok = os.environ.get("RESEARCH_HUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    explicit_file = token_file or os.environ.get("RESEARCH_HUB_TOKEN_FILE", "").strip()
    if explicit_file:
        path = Path(explicit_file).expanduser()
    elif _is_loopback_url(base_url):
        data_dir = os.environ.get("RESEARCH_HUB_DATA_DIR", "").strip()
        path = (Path(data_dir).expanduser() / "service-token") if data_dir else DEFAULT_TOKEN_FILE
    else:
        # 远端地址且未显式提供 Token 时绝不泄露本机 Root service-token
        return ""
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _detect_git_commit(cwd: str | Path | None = None) -> str:
    """自动探测当前工作目录 Git 短提交哈希（无 git 或非仓库时静默返回空串）。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _sample_nvidia_gpu() -> dict[str, float]:
    """纯标准库读取 nvidia-smi GPU 利用率、显存与温度（无 GPU 时返回空字典）。"""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,utilization.gpu,memory.used,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return {}
        out: dict[str, float] = {}
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 4:
                continue
            idx = parts[0]
            try:
                out[f"sys/gpu{idx}_util_pct"] = float(parts[1])
                out[f"sys/gpu{idx}_vram_mb"] = float(parts[2])
                out[f"sys/gpu{idx}_temp_c"] = float(parts[3])
            except ValueError:
                continue
        return out
    except Exception:  # noqa: BLE001
        return {}


class RunTracker:
    """轻量非阻塞实验曲线与图表制品上报客户端（纯标准库，支持断线本地落盘与可选 GPU 硬件遥测）。"""

    def __init__(
        self,
        run_id: int,
        *,
        project_slug: str | None = None,
        url: str | None = None,
        token: str | None = None,
        token_file: str | Path | None = None,
        flush_interval: float = 5.0,
        batch_size: int = 50,
        timeout: float = 10.0,
        sync_latest_summary: bool = True,
        fail_silent: bool = True,
        spool_path: str | Path | None = None,
        system_metrics: bool = False,
        system_metrics_interval: float = 30.0,
    ) -> None:
        self.run_id = int(run_id)
        self.project_slug = (project_slug or os.environ.get("RESEARCH_HUB_DEFAULT_PROJECT") or "").strip()
        self.base_url = (url or os.environ.get("RESEARCH_HUB_URL") or DEFAULT_URL).rstrip("/")
        self.token = _resolve_token(self.base_url, token, token_file)
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if _is_loopback_url(self.base_url)
            else None
        )
        self.flush_interval = max(0.2, float(flush_interval))
        self.batch_size = max(1, int(batch_size))
        self.timeout = max(1.0, float(timeout))
        self.sync_latest_summary = bool(sync_latest_summary)
        self.fail_silent = bool(fail_silent)
        self.spool_path = Path(spool_path).expanduser() if spool_path else None
        self.system_metrics = bool(system_metrics)
        self.system_metrics_interval = max(5.0, float(system_metrics_interval))
        self._last_sys_sample = 0.0
        self._auto_step = 0

        self._lock = threading.Lock()
        self._buffer: list[dict[str, Any]] = []
        self._warned_once = False
        self._closed = False
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._worker_loop,
            name=f"rh-tracker-{self.run_id}",
            daemon=True,
        )
        self._thread.start()

    def _warn(self, msg: str) -> None:
        if not self._warned_once:
            self._warned_once = True
            print(f"[research-hub tracker] {msg}", file=sys.stderr)

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        # 对回环地址自动绕过系统 HTTP_PROXY，避免本机代理软件拦截 127.0.0.1
        open_fn = self._opener.open if self._opener is not None else urllib.request.urlopen
        try:
            with open_fn(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            if self.fail_silent:
                self._warn(f"{method} {path} 失败（已静默忽略，不中断训练）: {exc}")
                return None
            raise

    def _resolve_project_slug(self) -> str:
        if self.project_slug:
            return self.project_slug
        projects = self._request("GET", "/api/projects")
        if isinstance(projects, list) and len(projects) == 1 and isinstance(projects[0], dict):
            self.project_slug = str(projects[0].get("slug") or "")
            return self.project_slug
        if not self.fail_silent:
            raise ValueError("无法自动推断 project_slug，请在初始化 RunTracker 时显式传入 project_slug")
        self._warn("未指定 project_slug 且无法自动推断，已跳过图片上传")
        return ""

    def log(
        self,
        step: int,
        metrics: dict[str, Any] | None = None,
        *,
        epoch: float | None = None,
        wall_time: float | None = None,
        **kwargs: Any,
    ) -> None:
        """缓存一条 step 指标点（支持传 dict 或关键字参数）；达到 batch_size 时触发后台刷新。"""
        merged: dict[str, float] = {}
        if metrics:
            merged.update(_flatten_numeric_metrics(metrics))
        if kwargs:
            merged.update(_flatten_numeric_metrics(kwargs))
        if not merged:
            return

        point: dict[str, Any] = {
            "step": int(step),
            "metrics": merged,
            "wall_time": float(wall_time) if wall_time is not None else time.time(),
        }
        if epoch is not None and _is_finite_number(epoch):
            point["epoch"] = float(epoch)

        should_flush = False
        with self._lock:
            if self._closed:
                return
            self._auto_step = max(self._auto_step, int(step))
            self._buffer.append(point)
            should_flush = len(self._buffer) >= self.batch_size
        if should_flush:
            self.flush()

    def _spool_failed_batch(self, batch: list[dict[str, Any]]) -> None:
        if self.spool_path is None or not batch:
            return
        try:
            self.spool_path.parent.mkdir(parents=True, exist_ok=True)
            with self.spool_path.open("a", encoding="utf-8") as fh:
                for pt in batch:
                    row = {"step": pt["step"], "wall_time": pt.get("wall_time"), **(pt.get("metrics") or {})}
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def flush(self) -> dict[str, Any] | None:
        """立即把缓冲区内的指标点批量推送到 Research Hub（失败时若配 spool_path 自动落盘防丢）。"""
        with self._lock:
            if not self._buffer:
                return None
            batch = self._buffer
            self._buffer = []
        res = self._request(
            "POST",
            f"/api/runs/{self.run_id}/metrics",
            {"points": batch, "sync_latest_summary": self.sync_latest_summary},
        )
        if res is None:
            self._spool_failed_batch(batch)
        return res

    def log_image(
        self,
        image: str | Path | bytes | Any,
        *,
        title: str,
        kind: str = "plot",
        step: int | None = None,
        caption: str = "",
        tags: list[str] | None = None,
        filename: str = "",
        dpi: int = 150,
    ) -> dict[str, Any] | None:
        """上传图片文件、原始 bytes 或 matplotlib Figure 对象并关联到当前 Run。"""
        slug = self._resolve_project_slug()
        if not slug:
            return None

        raw_bytes: bytes
        inferred_name = filename
        if isinstance(image, (str, Path)):
            path = Path(image)
            raw_bytes = path.read_bytes()
            inferred_name = inferred_name or path.name
        elif isinstance(image, (bytes, bytearray)):
            raw_bytes = bytes(image)
        elif hasattr(image, "savefig") and callable(image.savefig):
            buf = io.BytesIO()
            image.savefig(buf, format="png", dpi=dpi, bbox_inches="tight")
            raw_bytes = buf.getvalue()
            inferred_name = inferred_name or f"{title}.png"
        else:
            raise TypeError("image 必须为文件路径、bytes 或带 savefig() 方法的图形对象")

        encoded_slug = urllib.parse.quote(slug, safe="")
        payload: dict[str, Any] = {
            "title": title,
            "filename": inferred_name,
            "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
            "run_id": self.run_id,
            "kind": kind,
            "caption": caption,
            "tags": list(tags) if tags else [],
        }
        if step is not None:
            payload["step"] = int(step)
        return self._request("POST", f"/api/projects/{encoded_slug}/media", payload)

    def _worker_loop(self) -> None:
        while not self._stop_event.wait(self.flush_interval):
            if self.system_metrics:
                now = time.monotonic()
                if now - self._last_sys_sample >= self.system_metrics_interval:
                    self._last_sys_sample = now
                    gpu_metrics = _sample_nvidia_gpu()
                    if gpu_metrics:
                        self.log(self._auto_step, gpu_metrics)
            self.flush()

    def finish(self, *, status: str = "succeeded") -> None:
        """兼容 wandb.finish() 语义：刷新指标并更新 Run 终态。"""
        self.close()
        if status:
            self._request("PATCH", f"/api/runs/{self.run_id}", {"status": status})

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=min(self.timeout, 5.0))
        self.flush()

    def __enter__(self) -> RunTracker:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def import_jsonl(
    run_id: int,
    jsonl_path: str | Path,
    *,
    url: str | None = None,
    token: str | None = None,
    step_key: str = "step",
    prefix: str = "",
    batch_size: int = 500,
    sync_latest_summary: bool = True,
) -> dict[str, Any]:
    """将本地 progress.jsonl / metrics.jsonl 一次性批量导入指定 Run。"""
    points: list[dict[str, Any]] = []
    with Path(jsonl_path).open("r", encoding="utf-8") as f:
        for line in f:
            pt = parse_jsonl_record(line, step_key=step_key, prefix=prefix)
            if pt is not None:
                points.append(pt)

    total_points = 0
    all_keys: set[str] = set()
    max_step = -1
    with RunTracker(
        run_id,
        url=url,
        token=token,
        flush_interval=3600.0,
        batch_size=max(1, batch_size),
        sync_latest_summary=sync_latest_summary,
        fail_silent=False,
    ) as tr:
        for i in range(0, len(points), max(1, batch_size)):
            chunk = points[i : i + max(1, batch_size)]
            res = tr._request(
                "POST",
                f"/api/runs/{run_id}/metrics",
                {"points": chunk, "sync_latest_summary": sync_latest_summary},
            )
            if isinstance(res, dict):
                total_points += int(res.get("inserted", 0))
                all_keys.update(res.get("keys") or [])
                max_step = max(max_step, int(res.get("max_step", -1)))
    return {
        "run_id": int(run_id),
        "records": len(points),
        "inserted": total_points,
        "keys": sorted(all_keys),
        "max_step": max_step,
    }


# ---------- wandb 风格 Drop-in 模块级接口（init / log / log_image / finish） ----------

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_TRACKER: RunTracker | None = None


def _http_json_once(
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(f"{base_url.rstrip('/')}{path}", data=data, headers=headers, method=method)
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _is_loopback_url(base_url)
        else None
    )
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else None


def init(
    *,
    project: str | None = None,
    name: str | None = None,
    config: dict[str, Any] | None = None,
    group: str = "",
    seed: int | None = None,
    hypothesis_id: int | None = None,
    parent_run_id: int | None = None,
    delta_summary: str = "",
    job_id: int | None = None,
    notes: str = "",
    git_commit: str | None = None,
    auto_git: bool = True,
    url: str | None = None,
    token: str | None = None,
    token_file: str | Path | None = None,
    flush_interval: float = 5.0,
    batch_size: int = 50,
    timeout: float = 10.0,
    fail_silent: bool = True,
    spool_path: str | Path | None = None,
    system_metrics: bool = False,
    system_metrics_interval: float = 30.0,
    run_id: int | None = None,
) -> RunTracker:
    """类 wandb.init() 入口：自动创建（或附着）实验 Run、采集 Git Commit 并启动后台上报线程。"""
    global _ACTIVE_TRACKER
    base_url = (url or os.environ.get("RESEARCH_HUB_URL") or DEFAULT_URL).rstrip("/")
    resolved_token = _resolve_token(base_url, token, token_file)
    slug = (project or os.environ.get("RESEARCH_HUB_DEFAULT_PROJECT") or "").strip()

    created_run: dict[str, Any] | None = None
    resolved_run_id = run_id
    if resolved_run_id is None:
        if not slug:
            projects = _http_json_once(base_url, resolved_token, "GET", "/api/projects", timeout=timeout)
            if isinstance(projects, list) and len(projects) == 1 and isinstance(projects[0], dict):
                slug = str(projects[0].get("slug") or "").strip()
        if not slug:
            raise ValueError("tracker.init() 需要提供 project（或设置 RESEARCH_HUB_DEFAULT_PROJECT）")
        commit = git_commit if git_commit is not None else (_detect_git_commit() if auto_git else "")
        run_name = (name or "").strip() or f"run-{time.strftime('%Y%m%d-%H%M%S')}"
        payload: dict[str, Any] = {
            "name": run_name,
            "status": "running",
            "config": dict(config or {}),
            "exp_group": group,
            "git_commit": commit,
            "notes": notes,
            "delta_summary": delta_summary,
        }
        if seed is not None:
            payload["seed"] = int(seed)
        if hypothesis_id is not None:
            payload["hypothesis_id"] = int(hypothesis_id)
        if parent_run_id is not None:
            payload["parent_run_id"] = int(parent_run_id)
        if job_id is not None:
            payload["external_job_id"] = int(job_id)
        encoded_slug = urllib.parse.quote(slug, safe="")
        created_run = _http_json_once(
            base_url,
            resolved_token,
            "POST",
            f"/api/projects/{encoded_slug}/runs",
            payload,
            timeout=timeout,
        )
        if not isinstance(created_run, dict) or "id" not in created_run:
            raise RuntimeError(f"创建实验 Run 失败：{created_run!r}")
        resolved_run_id = int(created_run["id"])

    tracker = RunTracker(
        int(resolved_run_id),
        project_slug=slug or None,
        url=base_url,
        token=resolved_token or None,
        token_file=token_file,
        flush_interval=flush_interval,
        batch_size=batch_size,
        timeout=timeout,
        fail_silent=fail_silent,
        spool_path=spool_path,
        system_metrics=system_metrics,
        system_metrics_interval=system_metrics_interval,
    )
    tracker.run_info = created_run  # type: ignore[attr-defined]
    tracker._next_step = 0  # type: ignore[attr-defined]

    prev: RunTracker | None
    with _ACTIVE_LOCK:
        prev = _ACTIVE_TRACKER
        _ACTIVE_TRACKER = tracker
    if prev is not None and prev is not tracker:
        prev.close()
    return tracker


def log(
    metrics: dict[str, Any] | None = None,
    *,
    step: int | None = None,
    epoch: float | None = None,
    wall_time: float | None = None,
    **kwargs: Any,
) -> None:
    """类 wandb.log() 快捷上报：未传 step 时自动递增。"""
    with _ACTIVE_LOCK:
        tr = _ACTIVE_TRACKER
    if tr is None:
        raise RuntimeError("尚未调用 tracker.init()，请先初始化实验 Run")
    if step is None:
        cur_step = int(getattr(tr, "_next_step", 0))
        tr._next_step = cur_step + 1  # type: ignore[attr-defined]
    else:
        cur_step = int(step)
        tr._next_step = max(int(getattr(tr, "_next_step", 0)), cur_step + 1)  # type: ignore[attr-defined]
    tr.log(cur_step, metrics, epoch=epoch, wall_time=wall_time, **kwargs)


def log_image(
    image: str | Path | bytes | Any,
    *,
    title: str,
    kind: str = "plot",
    step: int | None = None,
    caption: str = "",
    tags: list[str] | None = None,
    filename: str = "",
    dpi: int = 150,
) -> dict[str, Any] | None:
    """向当前活跃 Run 上传图片或 matplotlib Figure。"""
    with _ACTIVE_LOCK:
        tr = _ACTIVE_TRACKER
    if tr is None:
        raise RuntimeError("尚未调用 tracker.init()，请先初始化实验 Run")
    return tr.log_image(
        image,
        title=title,
        kind=kind,
        step=step,
        caption=caption,
        tags=tags,
        filename=filename,
        dpi=dpi,
    )


def finish(*, status: str = "succeeded") -> None:
    """类 wandb.finish()：刷出剩余指标、标记 Run 终态并释放当前活跃 Tracker。"""
    global _ACTIVE_TRACKER
    with _ACTIVE_LOCK:
        tr = _ACTIVE_TRACKER
        _ACTIVE_TRACKER = None
    if tr is not None:
        tr.finish(status=status)
