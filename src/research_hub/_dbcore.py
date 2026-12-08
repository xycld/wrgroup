"""数据层共用的错误类型与工具函数（v0.6 从 db.py 拆出，供 db.py 与 db_team / db_chat / db_assets 共用）。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any


class NotFoundError(LookupError):
    """目标资源不存在。"""


class ConflictError(ValueError):
    """唯一约束或状态冲突。"""


class VersionConflictError(Exception):
    """文档乐观锁版本冲突（API 映射 HTTP 409）。"""

    def __init__(self, current_version: int, message: str | None = None) -> None:
        self.current_version = current_version
        super().__init__(
            message or f"version_conflict: current_version={current_version}"
        )


class TaskBlockedError(ValueError):
    """任务处于阻塞状态无法认领（继承 ValueError("task_blocked") 保持向后兼容）。"""

    def __init__(self, unmet_deps: list[int], task_status: str = "todo") -> None:
        self.unmet_deps = [int(x) for x in unmet_deps]
        self.task_status = task_status
        super().__init__("task_blocked")


def _utc_now() -> str:
    """返回 UTC ISO-8601 时间字符串。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default() if callable(default) else default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default() if callable(default) else default


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


class ForbiddenError(Exception):
    """越权操作（API 映射 HTTP 403，MCP 映射 error="forbidden"）。"""

