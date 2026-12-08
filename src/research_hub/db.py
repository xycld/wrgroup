"""Research Hub SQLite 存储层（WAL + 外键约束 + 乐观锁 + 实验对比 + 依赖阻塞计算）。"""

from __future__ import annotations

import functools
import hashlib
import hmac
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .models import (
    USERNAME_PATTERN,
    VALID_CHECKPOINT_STATUSES,
    VALID_COMMENT_STATUSES,
    VALID_FEEDBACK_SEVERITIES,
    VALID_FEEDBACK_STATUSES,
    VALID_FINDING_KINDS,
    VALID_HYPOTHESIS_STATUSES,
    VALID_RQ_STATUSES,
    VALID_RUN_STATUSES,
    VALID_RUN_VERDICTS,
    VALID_SIGNOFF_STATUSES,
    VALID_TASK_PRIORITIES,
    VALID_TASK_STATUSES,
    VALID_USER_ROLES,
)

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "research-hub" / "hub.sqlite3"
ENV_DEFAULT_PROJECT = "RESEARCH_HUB_DEFAULT_PROJECT"
_USERNAME_RE = re.compile(USERNAME_PATTERN)
RESERVED_USERNAMES = frozenset({"admin", "local-admin", "system", "all"})

# 常见“越小越好”科研指标词段（用于 compare_runs 自动高亮最优值）
_LOWER_IS_BETTER_TOKENS = frozenset(
    {
        "loss",
        "err",
        "error",
        "mae",
        "mse",
        "rmse",
        "nll",
        "ppl",
        "perplexity",
        "bpb",
        "wer",
        "cer",
        "kl",
        "latency",
        "ms",
        "sec",
        "seconds",
        "time",
        "runtime",
        "cost",
        "regret",
        "illegal",
        "deal_in",
        "dealin",
        "houjuu",
        "fangchong",
    }
)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


from ._dbcore import (  # noqa: E402  v0.6 起错误类型与通用工具迁至 _dbcore（供各功能模块共用，避免循环导入）
    ConflictError,
    ForbiddenError,  # noqa: F401  对外再导出（api_* / mcp_* 从 .db 导入）
    NotFoundError,
    TaskBlockedError,
    VersionConflictError,
    _json_dumps,
    _json_loads,
    _utc_now,
)
from .db_assets import ASSET_CHANGE_HOOKS, ASSETS_SCHEMA_SQL, AssetMixin  # noqa: E402
from .db_chat import CHAT_CHANGE_HOOKS, CHAT_SCHEMA_SQL, ChatMixin  # noqa: E402
from .db_playground import (  # noqa: E402
    PLAYGROUND_CHANGE_HOOKS,
    PLAYGROUND_SCHEMA_SQL,
    PlaygroundMixin,
)
from .db_repos import REPO_CHANGE_HOOKS, REPO_SCHEMA_SQL, RepoMixin  # noqa: E402
from .db_team import TEAM_CHANGE_HOOKS, TEAM_SCHEMA_SQL, TeamMixin  # noqa: E402
from .db_viz import VIZ_CHANGE_HOOKS, VIZ_SCHEMA_SQL, VizMixin  # noqa: E402


def _extra_lower_tokens() -> set[str]:
    raw = os.environ.get("RESEARCH_HUB_LOWER_IS_BETTER_TOKENS", "").strip()
    if not raw:
        return set()
    return {t.strip().lower() for t in raw.split(",") if t.strip()}


def _is_lower_better(metric_key: str) -> bool:
    key_lower = metric_key.lower()
    extra = _extra_lower_tokens()
    tokens = [t for t in _TOKEN_SPLIT_RE.split(key_lower) if t]
    if any(t in _LOWER_IS_BETTER_TOKENS or t in extra for t in tokens):
        return True
    # 处理复合指标名（如 val_loss_ema、avg_rank 及自定义环境变量扩展词段）
    lower_substrings = (
        "loss",
        "error",
        "latency",
        "deal_in",
        "deal-in",
        "dealin",
        "houjuu",
        "fangchong",
        *extra,
    )
    if any(sub in key_lower for sub in lower_substrings):
        return True
    if "rank" in tokens and "acc" not in tokens and "rate" not in tokens:
        return True
    return False


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'active', 'answered', 'parked')),
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rq_project ON research_questions(project_id);

CREATE TABLE IF NOT EXISTS hypotheses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    rq_id INTEGER NOT NULL REFERENCES research_questions(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    statement TEXT NOT NULL,
    prediction TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'testing', 'supported', 'refuted', 'inconclusive')),
    evidence_summary TEXT NOT NULL DEFAULT '',
    evidence_run_ids TEXT NOT NULL DEFAULT '[]',
    updated_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hyp_project ON hypotheses(project_id);
CREATE INDEX IF NOT EXISTS idx_hyp_rq ON hypotheses(rq_id);

CREATE TABLE IF NOT EXISTS experiment_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    hypothesis_id INTEGER NULL REFERENCES hypotheses(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    exp_group TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    git_commit TEXT NOT NULL DEFAULT '',
    gpuhub_job_id INTEGER NULL,
    status TEXT NOT NULL DEFAULT 'planned'
        CHECK (status IN ('planned', 'queued', 'running', 'succeeded', 'failed')),
    metrics_json TEXT NOT NULL DEFAULT '{}',
    artifact_paths_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_project ON experiment_runs(project_id);
CREATE INDEX IF NOT EXISTS idx_runs_hyp ON experiment_runs(hypothesis_id);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    rq_id INTEGER NULL REFERENCES research_questions(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo'
        CHECK (status IN ('todo', 'doing', 'review', 'done', 'blocked')),
    priority TEXT NOT NULL DEFAULT 'p1'
        CHECK (priority IN ('p0', 'p1', 'p2')),
    assignee TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL DEFAULT '[]',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    review_note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);

CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    content_md TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_docs_project ON docs(project_id);

CREATE TABLE IF NOT EXISTS doc_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
    anchor_quote TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    author TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'resolved')),
    created_at TEXT NOT NULL,
    resolved_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_doc_comments_doc ON doc_comments(doc_id);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    rq_id INTEGER NULL REFERENCES research_questions(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    summary_md TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    author TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_project ON findings(project_id);

CREATE TABLE IF NOT EXISTS tool_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'bug'
        CHECK (severity IN ('blocker', 'bug', 'ux', 'feature')),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    repro_payload_json TEXT NOT NULL DEFAULT '{}',
    reporter TEXT NOT NULL DEFAULT 'agent',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'fixing', 'fixed', 'wontfix')),
    assigned_to TEXT NOT NULL DEFAULT '',
    fix_commit TEXT NOT NULL DEFAULT '',
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_status ON tool_feedback(status);
CREATE INDEX IF NOT EXISTS idx_feedback_project ON tool_feedback(project_slug);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'member'
        CHECK (role IN ('admin', 'member', 'agent')),
    is_active INTEGER NOT NULL DEFAULT 1
        CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT NULL,
    revoked_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON api_tokens(user_id);

CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    gate_criteria_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'upcoming'
        CHECK (status IN ('upcoming', 'active', 'awaiting_signoff', 'passed', 'pivoted')),
    decision_note TEXT NOT NULL DEFAULT '',
    signed_off_by TEXT NOT NULL DEFAULT '',
    signed_off_at TEXT NULL,
    linked_rq_ids_json TEXT NOT NULL DEFAULT '[]',
    linked_run_ids_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, code)
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_project ON checkpoints(project_id);
"""

# v0.4（CONTRACT.md 8.3）老库无损迁移：缺失列按 PRAGMA table_info 检测后幂等 ADD COLUMN。
# 新库同样先按 v0.3 结构建表再走本迁移，保证新老库结构完全一致。
SCHEMA_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "experiment_runs": [
        (
            "parent_run_id",
            "INTEGER NULL REFERENCES experiment_runs(id) ON DELETE SET NULL",
        ),
        ("delta_summary", "TEXT NOT NULL DEFAULT ''"),
        ("seed", "INTEGER NULL"),
        ("verdict", "TEXT NOT NULL DEFAULT 'pending'"),
        ("verdict_reason", "TEXT NOT NULL DEFAULT ''"),
    ],
    "hypotheses": [
        ("falsification_criteria", "TEXT NOT NULL DEFAULT ''"),
        ("confidence", "INTEGER NOT NULL DEFAULT 50"),
        ("critique", "TEXT NOT NULL DEFAULT ''"),
    ],
    "findings": [
        ("kind", "TEXT NOT NULL DEFAULT 'observation'"),
    ],
    "chat_channels": [
        ("owner_handle", "TEXT NOT NULL DEFAULT ''"),
        ("owner_user", "TEXT NOT NULL DEFAULT ''"),
        ("rules_md", "TEXT NOT NULL DEFAULT ''"),
        ("slow_mode_seconds", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "team_agents": [
        ("can_view_all_dms", "INTEGER NOT NULL DEFAULT 0"),
        ("can_mute", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "chat_messages": [
        ("is_pinned", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "channel_mutes": [
        ("created_by_is_admin", "INTEGER NOT NULL DEFAULT 0"),
    ],
}

POST_MIGRATION_SQL = """
CREATE INDEX IF NOT EXISTS idx_runs_parent ON experiment_runs(parent_run_id);
CREATE INDEX IF NOT EXISTS idx_findings_kind ON findings(project_id, kind);
"""


_BUSY_TIMEOUT_MS = 15000
_INIT_LOCK_RETRY_SEC = 30.0


def _split_sql(script: str) -> list[str]:
    """把多语句 SQL 脚本按完整语句拆分（sqlite3.complete_statement 判定语句边界）。"""
    statements: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if stmt:
                statements.append(stmt)
            buf = ""
    if buf.strip():
        raise ValueError(f"incomplete SQL statement: {buf.strip()[:80]}")
    return statements


_SCHEMA_STATEMENTS = _split_sql(
    SCHEMA_SQL
    + TEAM_SCHEMA_SQL
    + CHAT_SCHEMA_SQL
    + ASSETS_SCHEMA_SQL
    + VIZ_SCHEMA_SQL
    + PLAYGROUND_SCHEMA_SQL
    + REPO_SCHEMA_SQL
)
_POST_MIGRATION_STATEMENTS = _split_sql(POST_MIGRATION_SQL)


def _validate_confidence(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"confidence must be an integer in 0..100: {value!r}")
    if not 0 <= value <= 100:
        raise ValueError(f"confidence out of range 0..100: {value}")
    return value


def _validate_verdict(value: Any) -> str:
    if value not in VALID_RUN_VERDICTS:
        raise ValueError(f"invalid run verdict: {value}")
    return str(value)


def _validate_finding_kind(value: Any) -> str:
    if value not in VALID_FINDING_KINDS:
        raise ValueError(f"invalid finding kind: {value}")
    return str(value)


_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1


def _validate_optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer: {value!r}")
    if not _SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX:
        raise ValueError(f"{name} out of 64-bit integer range: {value}")
    return value


def _normalize_gate_criteria(raw: Any) -> list[dict[str, Any]]:
    """规范化闸门验收项：[{id, item, passed, evidence_ref}]，缺失 id 自动补 c1/c2...，id 去重。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("gate_criteria must be a list")
    result: list[dict[str, Any]] = []
    used: set[str] = set()
    for entry in raw:
        if hasattr(entry, "model_dump"):
            entry = entry.model_dump()
        if isinstance(entry, str):
            entry = {"item": entry}
        if not isinstance(entry, dict):
            raise ValueError("gate_criteria items must be objects or strings")
        item = str(entry.get("item") or "").strip()
        if not item:
            raise ValueError("gate_criteria item must be non-empty")
        passed = entry.get("passed", False)
        if not isinstance(passed, bool):
            raise ValueError("gate_criteria passed must be a boolean")
        cid = str(entry.get("id") or "").strip()
        if not cid or cid in used:
            n = len(result) + 1
            while f"c{n}" in used:
                n += 1
            cid = f"c{n}"
        used.add(cid)
        result.append(
            {
                "id": cid,
                "item": item,
                "passed": passed,
                "evidence_ref": str(entry.get("evidence_ref") or ""),
            }
        )
    return result


def _int_list(raw: Any, name: str) -> list[int]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{name} must be a list of integers")
    result: list[int] = []
    for x in raw:
        if isinstance(x, bool):
            raise ValueError(f"{name} must be a list of integers")
        try:
            val = int(x)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a list of integers") from exc
        if val not in result:
            result.append(val)
    return result


def _metric_stats(values: list[float]) -> dict[str, Any] | None:
    """多 seed 统计；数值溢出（如 ~1e308 量级）时返回 None 由调用方跳过，避免非有限值进入 JSON。"""
    n = len(values)
    try:
        mean = sum(v / n for v in values)
        if n >= 2:
            var = sum(((v - mean) / math.sqrt(n - 1)) ** 2 for v in values)
            std = math.sqrt(var)
        else:
            std = 0.0
    except OverflowError:
        return None
    if not (math.isfinite(mean) and math.isfinite(std)):
        return None
    return {
        "n": n,
        "mean": float(mean),
        "std": float(std),
        "min": float(min(values)),
        "max": float(max(values)),
    }


class HubDB(TeamMixin, ChatMixin, AssetMixin, VizMixin, PlaygroundMixin, RepoMixin):
    """Research Hub 核心 SQLite 数据访问与服务层。"""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = ":memory:" if self._is_memory else str(Path(db_path).expanduser())
        self._lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._tracked_conns: list[sqlite3.Connection] = []
        self._chat_fts5_ready: bool = False
        self._feedback_cond = threading.Condition()
        self._feedback_seq: int = 0
        self._shutting_down: bool = False
        # v0.6（CONTRACT.md 10.2）：频道消息长轮询（与反馈长轮询同样受 shutdown_waiters 唤醒）
        self._chat_cond = threading.Condition()
        self._chat_seq: int = 0
        self._chat_async_waiters: set[tuple[Any, Any]] = set()
        # v0.5（CONTRACT.md 9.1）：写操作提交成功后的变更回调（由 app.py 接入 EventBus）
        self._change_listeners: list[Any] = []

        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        else:
            self._mem_conn = self._open_connection()

        self.init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,  # 显式管理事务（含 BEGIN IMMEDIATE）
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
        return conn

    def _get_thread_connection(self) -> sqlite3.Connection:
        """获取当前线程复用的 SQLite 连接（文件库模式），避免每次查询重复建连与 WAL 读锁串行。"""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.in_transaction  # 检查连接是否已被 close()
                return conn
            except sqlite3.ProgrammingError:
                self._local.conn = None
        conn = self._open_connection()
        self._local.conn = conn
        with self._conns_lock:
            self._tracked_conns.append(conn)
        return conn

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            with self._lock:
                assert self._mem_conn is not None
                conn = self._mem_conn
                started_tx = False
                try:
                    if write and not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE;")
                        started_tx = True
                    yield conn
                    if started_tx and conn.in_transaction:
                        conn.execute("COMMIT;")
                except Exception:
                    if started_tx and conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            return

        if write:
            with self._lock:
                conn = self._get_thread_connection()
                started_tx = False
                try:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE;")
                        started_tx = True
                    yield conn
                    if started_tx and conn.in_transaction:
                        conn.execute("COMMIT;")
                except Exception:
                    if started_tx and conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            return

        # 读操作不抢进程全局写锁，彻底释放 SQLite WAL 多线程并发读能力
        conn = self._get_thread_connection()
        yield conn

    def resume_waiters(self) -> None:
        """恢复长轮询等待（用于同一实例重新启动时）。"""
        with self._feedback_cond:
            self._shutting_down = False

    def shutdown_waiters(self) -> None:
        """优雅停机时唤醒所有阻塞在长轮询上的线程。"""
        with self._feedback_cond:
            self._shutting_down = True
            self._feedback_cond.notify_all()
        with self._chat_cond:
            self._chat_cond.notify_all()
        self.wake_async_chat_waiters()

    def close(self) -> None:
        self.shutdown_waiters()
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None
        with self._conns_lock:
            conns = list(self._tracked_conns)
            self._tracked_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        if hasattr(self._local, "conn"):
            self._local.conn = None

    # ---------- v0.5 变更通知 ----------

    def add_change_listener(self, listener: Any) -> None:
        """注册写操作变更回调：``listener(scope, *, project_slug, entity_id, action)``。"""
        if listener not in self._change_listeners:
            self._change_listeners.append(listener)

    def remove_change_listener(self, listener: Any) -> None:
        if listener in self._change_listeners:
            self._change_listeners.remove(listener)

    def _project_slug_for_change(self, scope: str, result: dict[str, Any]) -> str:
        if scope == "projects":
            return str(result.get("slug") or "")
        if scope == "feedback":
            return str(result.get("project_slug") or "")
        if scope in ("users", "tokens"):
            return ""
        with self._connection(write=False) as conn:
            if scope == "comments":
                row = conn.execute(
                    """
                    SELECT p.slug FROM doc_comments c
                    JOIN docs d ON d.id = c.doc_id
                    JOIN projects p ON p.id = d.project_id
                    WHERE c.id = ?
                    """,
                    (result.get("id"),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT slug FROM projects WHERE id = ?", (result.get("project_id"),)
                ).fetchone()
        return str(row["slug"]) if row is not None else ""

    def _emit_change(
        self, scope: str, action: str, result: Any, entity_key: str = "id"
    ) -> None:
        """在写事务提交之后调用；回调异常一律吞掉，绝不影响写操作本身。"""
        if not self._change_listeners:
            return
        info = result if isinstance(result, dict) else {}
        try:
            project_slug = self._project_slug_for_change(scope, info)
        except Exception:  # noqa: BLE001
            project_slug = ""
        if scope == "docs" and action == "upserted":
            action = "created" if info.get("version") == 1 else "updated"
        for listener in list(self._change_listeners):
            try:
                listener(
                    scope,
                    project_slug=project_slug,
                    entity_id=info.get(entity_key),
                    action=action,
                )
            except Exception:  # noqa: BLE001
                continue

    def init_schema(self) -> None:
        """初始化 WAL 模式、外键约束、全部数据表与 v0.4 老库迁移（多进程并发启动安全）。

        - WAL 切换先查当前模式，仅非 wal 时切换，遇 database is locked 退避重试；
        - 建表 / 迁移 / 建索引全部拆成单条语句，在同一个 BEGIN IMMEDIATE 写事务内串行执行
          （不用 executescript：它会隐式提交并绕开写锁）。
        """
        with self._connection(write=False) as conn:
            if not self._is_memory:
                self._ensure_wal(conn)
            conn.execute("PRAGMA foreign_keys=ON;")
            self._run_with_lock_retry(conn, self._create_and_migrate)
            if hasattr(self, "_ensure_chat_fts5"):
                self._ensure_chat_fts5(conn)

    @staticmethod
    def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    def _ensure_wal(self, conn: sqlite3.Connection) -> None:
        deadline = time.monotonic() + _INIT_LOCK_RETRY_SEC
        delay = 0.02
        while True:
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                if str(mode).lower() == "wal":
                    return
                mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()[0]
                if str(mode).lower() == "wal":
                    return
            except sqlite3.OperationalError as exc:
                if not self._is_locked_error(exc):
                    raise
            if time.monotonic() >= deadline:
                raise sqlite3.OperationalError("database is locked: cannot enable WAL")
            time.sleep(delay)
            delay = min(delay * 2, 0.5)

    def _run_with_lock_retry(
        self, conn: sqlite3.Connection, fn: Any
    ) -> None:
        deadline = time.monotonic() + _INIT_LOCK_RETRY_SEC
        delay = 0.02
        while True:
            try:
                fn(conn)
                return
            except sqlite3.OperationalError as exc:
                if not self._is_locked_error(exc) or time.monotonic() >= deadline:
                    raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)

    @staticmethod
    def _create_and_migrate(conn: sqlite3.Connection) -> None:
        """单个写事务内：建表 → 幂等补列（先持写锁再读 table_info）→ 建 v0.4 索引；失败整体回滚。"""
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)
            for table, columns in SCHEMA_MIGRATIONS.items():
                existing = {
                    str(r["name"])
                    for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                for col, ddl in columns:
                    if col not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            for stmt in _POST_MIGRATION_STATEMENTS:
                conn.execute(stmt)
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    # ---------- 行序列化工具 ----------

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "slug": row["slug"],
            "name": row["name"],
            "description": row["description"],
            "repo_path": row["repo_path"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_hypothesis(row: sqlite3.Row) -> dict[str, Any]:
        raw_ids = _json_loads(row["evidence_run_ids"], list)
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "rq_id": row["rq_id"],
            "code": row["code"],
            "statement": row["statement"],
            "prediction": row["prediction"],
            "status": row["status"],
            "evidence_summary": row["evidence_summary"],
            "evidence_run_ids": [int(x) for x in raw_ids] if isinstance(raw_ids, list) else [],
            "updated_by": row["updated_by"],
            "falsification_criteria": row["falsification_criteria"],
            "confidence": int(row["confidence"]),
            "critique": row["critique"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_rq(
        row: sqlite3.Row, hypotheses: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "code": row["code"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "hypotheses": hypotheses if hypotheses is not None else [],
        }

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        config = _json_loads(row["config_json"], dict)
        metrics = _json_loads(row["metrics_json"], dict)
        artifact_paths = _json_loads(row["artifact_paths_json"], list)
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "hypothesis_id": row["hypothesis_id"],
            "name": row["name"],
            "exp_group": row["exp_group"],
            "config": config if isinstance(config, dict) else {},
            "git_commit": row["git_commit"],
            "gpuhub_job_id": row["gpuhub_job_id"],
            "external_job_id": row["gpuhub_job_id"],
            "status": row["status"],
            "metrics": metrics if isinstance(metrics, dict) else {},
            "artifact_paths": artifact_paths if isinstance(artifact_paths, list) else [],
            "notes": row["notes"],
            "created_by": row["created_by"],
            "parent_run_id": row["parent_run_id"],
            "delta_summary": row["delta_summary"],
            "seed": row["seed"],
            "verdict": row["verdict"],
            "verdict_reason": row["verdict_reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_checkpoint(row: sqlite3.Row) -> dict[str, Any]:
        criteria = _json_loads(row["gate_criteria_json"], list)
        criteria = criteria if isinstance(criteria, list) else []
        rq_ids = _json_loads(row["linked_rq_ids_json"], list)
        run_ids = _json_loads(row["linked_run_ids_json"], list)
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "code": row["code"],
            "title": row["title"],
            "stage": row["stage"],
            "description": row["description"],
            "gate_criteria": criteria,
            "status": row["status"],
            "decision_note": row["decision_note"],
            "signed_off_by": row["signed_off_by"],
            "signed_off_at": row["signed_off_at"],
            "linked_rq_ids": [int(x) for x in rq_ids] if isinstance(rq_ids, list) else [],
            "linked_run_ids": [int(x) for x in run_ids] if isinstance(run_ids, list) else [],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "passed_count": sum(
                1 for c in criteria if isinstance(c, dict) and c.get("passed") is True
            ),
            "total_count": len(criteria),
        }

    @staticmethod
    def _row_to_task(
        row: sqlite3.Row, status_by_id: dict[int, str]
    ) -> dict[str, Any]:
        files = _json_loads(row["files_json"], list)
        deps_raw = _json_loads(row["depends_on_json"], list)
        depends_on = [int(d) for d in deps_raw] if isinstance(deps_raw, list) else []
        unmet_deps = [d for d in depends_on if status_by_id.get(d) != "done"]
        is_blocked = bool(unmet_deps) or row["status"] == "blocked"
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "rq_id": row["rq_id"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "priority": row["priority"],
            "assignee": row["assignee"],
            "reviewer": row["reviewer"],
            "files": files if isinstance(files, list) else [],
            "depends_on": depends_on,
            "review_note": row["review_note"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "is_blocked": is_blocked,
            "unmet_deps": unmet_deps,
        }

    @staticmethod
    def _row_to_comment(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "doc_id": row["doc_id"],
            "anchor_quote": row["anchor_quote"],
            "body": row["body"],
            "author": row["author"],
            "status": row["status"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
        }

    @staticmethod
    def _row_to_doc(
        row: sqlite3.Row, comments: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": row["id"],
            "project_id": row["project_id"],
            "slug": row["slug"],
            "title": row["title"],
            "content_md": row["content_md"],
            "version": row["version"],
            "updated_by": row["updated_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if comments is not None:
            doc["comments"] = comments
        return doc

    @staticmethod
    def _row_to_finding(row: sqlite3.Row) -> dict[str, Any]:
        tags = _json_loads(row["tags_json"], list)
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "rq_id": row["rq_id"],
            "title": row["title"],
            "summary_md": row["summary_md"],
            "source_ref": row["source_ref"],
            "tags": tags if isinstance(tags, list) else [],
            "kind": row["kind"],
            "author": row["author"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_feedback(row: sqlite3.Row) -> dict[str, Any]:
        repro = _json_loads(row["repro_payload_json"], dict)
        return {
            "id": row["id"],
            "project_slug": row["project_slug"],
            "tool_name": row["tool_name"],
            "severity": row["severity"],
            "title": row["title"],
            "description": row["description"],
            "repro_payload": repro if isinstance(repro, dict) else {},
            "reporter": row["reporter"],
            "status": row["status"],
            "assigned_to": row["assigned_to"],
            "fix_commit": row["fix_commit"],
            "resolution_note": row["resolution_note"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "resolved_at": row["resolved_at"],
        }

    @staticmethod
    def _row_to_token(row: sqlite3.Row) -> dict[str, Any]:
        # 严禁返回 token_hash，仅暴露安全元数据
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "label": row["label"],
            "token_prefix": row["token_prefix"],
            "created_at": row["created_at"],
            "last_used_at": row["last_used_at"],
            "revoked_at": row["revoked_at"],
        }

    @staticmethod
    def _row_to_user(
        row: sqlite3.Row, tokens: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "is_active": bool(row["is_active"]),
            "created_at": row["created_at"],
            "tokens": tokens if tokens is not None else [],
        }

    # ---------- 内部校验辅助 ----------

    @staticmethod
    def _require_project(conn: sqlite3.Connection, project_id: int) -> None:
        row = conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"project not found: {project_id}")

    @staticmethod
    def _require_rq_in_project(
        conn: sqlite3.Connection, project_id: int, rq_id: int
    ) -> None:
        row = conn.execute(
            "SELECT project_id FROM research_questions WHERE id = ?", (rq_id,)
        ).fetchone()
        if row is None or row["project_id"] != project_id:
            raise NotFoundError(f"rq {rq_id} not found in project {project_id}")

    @staticmethod
    def _require_hypothesis_in_project(
        conn: sqlite3.Connection, project_id: int, hypothesis_id: int
    ) -> None:
        row = conn.execute(
            "SELECT project_id FROM hypotheses WHERE id = ?", (hypothesis_id,)
        ).fetchone()
        if row is None or row["project_id"] != project_id:
            raise NotFoundError(
                f"hypothesis {hypothesis_id} not found in project {project_id}"
            )

    @staticmethod
    def _require_run_in_project(
        conn: sqlite3.Connection, project_id: int, run_id: int
    ) -> None:
        row = conn.execute(
            "SELECT project_id FROM experiment_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None or row["project_id"] != project_id:
            raise NotFoundError(f"run {run_id} not found in project {project_id}")

    @classmethod
    def _check_run_parent(
        cls,
        conn: sqlite3.Connection,
        project_id: int,
        run_id: int,
        parent_run_id: int,
    ) -> None:
        """父 run 必须同项目、不可自引用，且不得在谱系中形成环。"""
        if parent_run_id == run_id:
            raise ValueError("parent_run_id cannot reference the run itself")
        cls._require_run_in_project(conn, project_id, parent_run_id)
        seen: set[int] = set()
        cursor: int | None = parent_run_id
        while cursor is not None and cursor not in seen:
            if cursor == run_id:
                raise ValueError("parent_run_id would create a lineage cycle")
            seen.add(cursor)
            row = conn.execute(
                "SELECT parent_run_id FROM experiment_runs WHERE id = ?", (cursor,)
            ).fetchone()
            cursor = None if row is None else row["parent_run_id"]

    @staticmethod
    def _project_task_status_map(
        conn: sqlite3.Connection, project_id: int
    ) -> dict[int, str]:
        rows = conn.execute(
            "SELECT id, status FROM tasks WHERE project_id = ?", (project_id,)
        ).fetchall()
        return {int(r["id"]): str(r["status"]) for r in rows}

    # ---------- Projects ----------

    def create_project(
        self,
        slug: str,
        name: str,
        description: str = "",
        repo_path: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        try:
            with self._connection(write=True) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO projects (slug, name, description, repo_path, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (slug, name, description, repo_path, now),
                )
                row = conn.execute(
                    "SELECT * FROM projects WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                assert row is not None
                project = self._row_to_project(row)
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"project slug already exists: {slug}") from exc
        # v0.6（CONTRACT.md 10.3.3）：新项目自动确保默认总群
        self.ensure_general_channel(project["id"])
        return project

    def list_projects(self) -> list[dict[str, Any]]:
        with self._connection(write=False) as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY id ASC").fetchall()
            return [self._row_to_project(r) for r in rows]

    def get_project_by_slug(self, slug: str) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE slug = ?", (slug,)
            ).fetchone()
            return self._row_to_project(row) if row is not None else None

    def resolve_project_slug(self, project_slug: str | None = None) -> str:
        """解析项目 slug：显式入参 > RESEARCH_HUB_DEFAULT_PROJECT > 单项目自动推断。"""
        if project_slug is not None:
            cleaned = project_slug.strip()
            if cleaned:
                return cleaned

        env_slug = os.environ.get(ENV_DEFAULT_PROJECT, "").strip()
        if env_slug:
            return env_slug

        projects = self.list_projects()
        if len(projects) == 1:
            return str(projects[0]["slug"])

        available = [str(p["slug"]) for p in projects]
        if not available:
            raise ValueError(
                "未指定 project_slug 且数据库暂无可用项目，请先创建项目或设置 "
                f"{ENV_DEFAULT_PROJECT}。可用项目: []"
            )
        raise ValueError(
            "未指定 project_slug 且存在多个项目，请显式指定或设置 "
            f"{ENV_DEFAULT_PROJECT}。可用项目: {', '.join(available)}"
        )

    # ---------- Research Questions & Hypotheses ----------

    def create_rq(
        self,
        project_id: int,
        code: str,
        title: str,
        description: str = "",
        status: str = "open",
        created_by: str = "agent",
    ) -> dict[str, Any]:
        if status not in VALID_RQ_STATUSES:
            raise ValueError(f"invalid rq status: {status}")
        now = _utc_now()
        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            cur = conn.execute(
                """
                INSERT INTO research_questions
                    (project_id, code, title, description, status, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (project_id, code, title, description, status, created_by, now, now),
            )
            row = conn.execute(
                "SELECT * FROM research_questions WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_rq(row, hypotheses=[])

    def list_rqs(self, project_id: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            rq_rows = conn.execute(
                "SELECT * FROM research_questions WHERE project_id = ? ORDER BY id ASC",
                (project_id,),
            ).fetchall()
            hyp_rows = conn.execute(
                "SELECT * FROM hypotheses WHERE project_id = ? ORDER BY id ASC",
                (project_id,),
            ).fetchall()

            hyps_by_rq: dict[int, list[dict[str, Any]]] = {}
            for hr in hyp_rows:
                hyps_by_rq.setdefault(int(hr["rq_id"]), []).append(
                    self._row_to_hypothesis(hr)
                )

            return [
                self._row_to_rq(r, hypotheses=hyps_by_rq.get(int(r["id"]), []))
                for r in rq_rows
            ]

    def update_rq(self, rq_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {"code", "title", "description", "status"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"unsupported rq field: {k}")
            if v is not None:
                if k == "status" and v not in VALID_RQ_STATUSES:
                    raise ValueError(f"invalid rq status: {v}")
                updates[k] = v

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM research_questions WHERE id = ?", (rq_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"rq not found: {rq_id}")

            if updates:
                updates["updated_at"] = _utc_now()
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE research_questions SET {set_clause} WHERE id = ?",
                    (*updates.values(), rq_id),
                )

            row = conn.execute(
                "SELECT * FROM research_questions WHERE id = ?", (rq_id,)
            ).fetchone()
            assert row is not None
            hyp_rows = conn.execute(
                "SELECT * FROM hypotheses WHERE rq_id = ? ORDER BY id ASC", (rq_id,)
            ).fetchall()
            return self._row_to_rq(
                row, hypotheses=[self._row_to_hypothesis(hr) for hr in hyp_rows]
            )

    def create_hypothesis(
        self,
        project_id: int,
        rq_id: int,
        code: str,
        statement: str,
        prediction: str = "",
        status: str = "open",
        updated_by: str = "agent",
        evidence_summary: str = "",
        evidence_run_ids: list[int] | None = None,
        falsification_criteria: str = "",
        confidence: int = 50,
        critique: str = "",
    ) -> dict[str, Any]:
        if status not in VALID_HYPOTHESIS_STATUSES:
            raise ValueError(f"invalid hypothesis status: {status}")
        confidence = _validate_confidence(confidence)
        run_ids = [int(x) for x in (evidence_run_ids or [])]
        now = _utc_now()
        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            self._require_rq_in_project(conn, project_id, rq_id)
            cur = conn.execute(
                """
                INSERT INTO hypotheses
                    (project_id, rq_id, code, statement, prediction, status,
                     evidence_summary, evidence_run_ids, updated_by,
                     falsification_criteria, confidence, critique, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    rq_id,
                    code,
                    statement,
                    prediction,
                    status,
                    evidence_summary,
                    _json_dumps(run_ids),
                    updated_by,
                    falsification_criteria,
                    confidence,
                    critique,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM hypotheses WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_hypothesis(row)

    def update_hypothesis(self, hyp_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {
            "code",
            "statement",
            "prediction",
            "status",
            "evidence_summary",
            "evidence_run_ids",
            "updated_by",
            "falsification_criteria",
            "confidence",
            "critique",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"unsupported hypothesis field: {k}")
            if v is not None:
                if k == "status" and v not in VALID_HYPOTHESIS_STATUSES:
                    raise ValueError(f"invalid hypothesis status: {v}")
                if k == "confidence":
                    v = _validate_confidence(v)
                if k == "evidence_run_ids":
                    updates[k] = _json_dumps([int(x) for x in v])
                else:
                    updates[k] = v

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM hypotheses WHERE id = ?", (hyp_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"hypothesis not found: {hyp_id}")

            if updates:
                updates["updated_at"] = _utc_now()
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE hypotheses SET {set_clause} WHERE id = ?",
                    (*updates.values(), hyp_id),
                )

            row = conn.execute(
                "SELECT * FROM hypotheses WHERE id = ?", (hyp_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_hypothesis(row)

    # ---------- Experiment Runs ----------

    def create_run(
        self,
        project_id: int,
        name: str,
        exp_group: str = "",
        hypothesis_id: int | None = None,
        config: dict[str, Any] | None = None,
        git_commit: str = "",
        gpuhub_job_id: int | None = None,
        external_job_id: int | None = None,
        status: str = "planned",
        metrics: dict[str, Any] | None = None,
        artifact_paths: list[str] | None = None,
        notes: str = "",
        created_by: str = "agent",
        parent_run_id: int | None = None,
        delta_summary: str = "",
        seed: int | None = None,
        verdict: str = "pending",
        verdict_reason: str = "",
    ) -> dict[str, Any]:
        if status not in VALID_RUN_STATUSES:
            raise ValueError(f"invalid run status: {status}")
        verdict = _validate_verdict(verdict)
        seed = _validate_optional_int(seed, "seed")
        parent_run_id = _validate_optional_int(parent_run_id, "parent_run_id")
        if external_job_id is not None and gpuhub_job_id is None:
            gpuhub_job_id = external_job_id
        now = _utc_now()
        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            if hypothesis_id is not None:
                self._require_hypothesis_in_project(conn, project_id, hypothesis_id)
            if parent_run_id is not None:
                self._require_run_in_project(conn, project_id, parent_run_id)
            cur = conn.execute(
                """
                INSERT INTO experiment_runs
                    (project_id, hypothesis_id, name, exp_group, config_json, git_commit,
                     gpuhub_job_id, status, metrics_json, artifact_paths_json, notes,
                     created_by, parent_run_id, delta_summary, seed, verdict,
                     verdict_reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    hypothesis_id,
                    name,
                    exp_group,
                    _json_dumps(config if config is not None else {}),
                    git_commit,
                    gpuhub_job_id,
                    status,
                    _json_dumps(metrics if metrics is not None else {}),
                    _json_dumps(artifact_paths if artifact_paths is not None else []),
                    notes,
                    created_by,
                    parent_run_id,
                    delta_summary,
                    seed,
                    verdict,
                    verdict_reason,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM experiment_runs WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM experiment_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return self._row_to_run(row) if row is not None else None

    def list_runs(
        self,
        project_id: int,
        hypothesis_id: int | None = None,
        exp_group: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_RUN_STATUSES:
            raise ValueError(f"invalid run status: {status}")

        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if hypothesis_id is not None:
            clauses.append("hypothesis_id = ?")
            params.append(hypothesis_id)
        if exp_group is not None:
            clauses.append("exp_group = ?")
            params.append(exp_group)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)

        where_sql = " AND ".join(clauses)
        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            rows = conn.execute(
                f"SELECT * FROM experiment_runs WHERE {where_sql} ORDER BY id ASC",
                params,
            ).fetchall()
            return [self._row_to_run(r) for r in rows]

    def update_run(
        self,
        run_id: int,
        *,
        merge_metrics: bool = True,
        **fields: Any,
    ) -> dict[str, Any]:
        col_map = {
            "name": "name",
            "exp_group": "exp_group",
            "hypothesis_id": "hypothesis_id",
            "config": "config_json",
            "git_commit": "git_commit",
            "gpuhub_job_id": "gpuhub_job_id",
            "external_job_id": "gpuhub_job_id",
            "status": "status",
            "metrics": "metrics_json",
            "artifact_paths": "artifact_paths_json",
            "notes": "notes",
            "parent_run_id": "parent_run_id",
            "delta_summary": "delta_summary",
            "seed": "seed",
            "verdict": "verdict",
            "verdict_reason": "verdict_reason",
        }
        json_fields = {"config", "artifact_paths"}
        nullable_fields = {"hypothesis_id", "gpuhub_job_id", "external_job_id", "parent_run_id", "seed"}
        updates: dict[str, Any] = {}
        incoming_metrics: dict[str, Any] | None = None

        for k, v in fields.items():
            if k not in col_map:
                raise ValueError(f"unsupported run field: {k}")
            if v is None:
                if k in nullable_fields:
                    updates[col_map[k]] = None
                continue
            if k == "status" and v not in VALID_RUN_STATUSES:
                raise ValueError(f"invalid run status: {v}")
            if k == "verdict":
                _validate_verdict(v)
            if k in {"seed", "parent_run_id"}:
                _validate_optional_int(v, k)
            if k == "metrics":
                if not isinstance(v, dict):
                    raise ValueError("metrics must be a dict")
                # 提前校验 NaN/Inf，确保非法数值稳定抛 ValueError
                _json_dumps(v)
                incoming_metrics = v
                continue
            col = col_map[k]
            updates[col] = _json_dumps(v) if k in json_fields else v

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM experiment_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"run not found: {run_id}")

            if updates.get("hypothesis_id") is not None:
                self._require_hypothesis_in_project(
                    conn, int(existing["project_id"]), int(updates["hypothesis_id"])
                )

            if updates.get("parent_run_id") is not None:
                self._check_run_parent(
                    conn,
                    int(existing["project_id"]),
                    run_id,
                    int(updates["parent_run_id"]),
                )

            if incoming_metrics is not None:
                if merge_metrics:
                    prev_metrics = _json_loads(existing["metrics_json"], dict)
                    merged = dict(prev_metrics) if isinstance(prev_metrics, dict) else {}
                    merged.update(incoming_metrics)
                    updates["metrics_json"] = _json_dumps(merged)
                else:
                    updates["metrics_json"] = _json_dumps(incoming_metrics)

            if updates:
                updates["updated_at"] = _utc_now()
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE experiment_runs SET {set_clause} WHERE id = ?",
                    (*updates.values(), run_id),
                )

            row = conn.execute(
                "SELECT * FROM experiment_runs WHERE id = ?", (run_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def compare_runs(
        self,
        project_id: int,
        hypothesis_id: int | None = None,
        run_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        runs = self.list_runs(project_id, hypothesis_id=hypothesis_id)
        if run_ids is not None:
            wanted = {int(rid) for rid in run_ids}
            runs = [r for r in runs if r["id"] in wanted]

        metric_keys_set: set[str] = set()
        for run in runs:
            metric_keys_set.update(run["metrics"].keys())
        metric_keys = sorted(metric_keys_set)

        best_by_metric: dict[str, dict[str, Any]] = {}
        for key in metric_keys:
            numeric_points: list[tuple[int, float | int]] = []
            for run in runs:
                val = run["metrics"].get(key)
                if _is_finite_number(val):
                    numeric_points.append((int(run["id"]), val))
            if not numeric_points:
                continue

            lower_better = _is_lower_better(key)
            best_val = (
                min(v for _, v in numeric_points)
                if lower_better
                else max(v for _, v in numeric_points)
            )
            best_run_ids = [rid for rid, v in numeric_points if v == best_val]
            best_by_metric[key] = {
                "run_id": best_run_ids[0],
                "run_ids": best_run_ids,
                "value": best_val,
                "direction": "min" if lower_better else "max",
            }

        return {
            "runs": runs,
            "metric_keys": metric_keys,
            "best_by_metric": best_by_metric,
            "grouped_by_exp_group": self._group_runs_by_exp_group(runs),
        }

    @staticmethod
    def _group_runs_by_exp_group(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按非空 exp_group 聚合多 seed 统计（n>=2 用样本标准差，n==1 为 0.0）。"""
        groups: dict[str, list[dict[str, Any]]] = {}
        for run in runs:
            group = str(run.get("exp_group") or "")
            if group.strip():
                groups.setdefault(group, []).append(run)

        result: list[dict[str, Any]] = []
        for group, members in groups.items():
            verdicts: dict[str, int] = {}
            values_by_key: dict[str, list[float]] = {}
            for run in members:
                verdict = str(run.get("verdict") or "pending")
                verdicts[verdict] = verdicts.get(verdict, 0) + 1
                for key, val in run["metrics"].items():
                    if _is_finite_number(val):
                        values_by_key.setdefault(key, []).append(float(val))
            metrics_summary: dict[str, dict[str, Any]] = {}
            for key, vals in sorted(values_by_key.items()):
                stats = _metric_stats(vals)
                if stats is not None:
                    metrics_summary[key] = stats
            result.append(
                {
                    "exp_group": group,
                    "run_ids": [int(r["id"]) for r in members],
                    "n_runs": len(members),
                    "seeds": [int(r["seed"]) for r in members if r.get("seed") is not None],
                    "verdicts": verdicts,
                    "metrics_summary": metrics_summary,
                }
            )
        return result

    # ---------- Tasks ----------

    def create_task(
        self,
        project_id: int,
        title: str,
        description: str = "",
        rq_id: int | None = None,
        priority: str = "p1",
        assignee: str = "",
        reviewer: str = "",
        files: list[str] | None = None,
        depends_on: list[int] | None = None,
        created_by: str = "agent",
        status: str = "todo",
    ) -> dict[str, Any]:
        if priority not in VALID_TASK_PRIORITIES:
            raise ValueError(f"invalid task priority: {priority}")
        if status not in VALID_TASK_STATUSES:
            raise ValueError(f"invalid task status: {status}")

        dep_list = [int(d) for d in (depends_on or [])]
        file_list = [str(f) for f in (files or [])]
        now = _utc_now()

        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            if rq_id is not None:
                self._require_rq_in_project(conn, project_id, rq_id)
            cur = conn.execute(
                """
                INSERT INTO tasks
                    (project_id, rq_id, title, description, status, priority, assignee,
                     reviewer, files_json, depends_on_json, review_note, created_by,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?)
                """,
                (
                    project_id,
                    rq_id,
                    title,
                    description,
                    status,
                    priority,
                    assignee,
                    reviewer,
                    _json_dumps(file_list),
                    _json_dumps(dep_list),
                    created_by,
                    now,
                    now,
                ),
            )
            status_map = self._project_task_status_map(conn, project_id)
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_task(row, status_map)

    def list_tasks(
        self,
        project_id: int,
        status: str | None = None,
        ready_only: bool = False,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_TASK_STATUSES:
            raise ValueError(f"invalid task status: {status}")

        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? ORDER BY id ASC",
                (project_id,),
            ).fetchall()
            status_map = {int(r["id"]): str(r["status"]) for r in rows}
            tasks = [self._row_to_task(r, status_map) for r in rows]

        if status is not None:
            tasks = [t for t in tasks if t["status"] == status]
        if ready_only:
            tasks = [
                t for t in tasks if t["status"] == "todo" and not t["is_blocked"]
            ]
        return tasks

    def claim_task(self, task_id: int, assignee: str) -> dict[str, Any]:
        cleaned_assignee = assignee.strip()
        if not cleaned_assignee:
            raise ValueError("assignee_required")

        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {task_id}")

            status_map = self._project_task_status_map(conn, int(row["project_id"]))
            task = self._row_to_task(row, status_map)

            if task["is_blocked"]:
                raise TaskBlockedError(task["unmet_deps"], task_status=task["status"])
            if task["status"] != "todo":
                raise ValueError(f"task_not_claimable:{task['status']}")

            now = _utc_now()
            conn.execute(
                "UPDATE tasks SET status = 'doing', assignee = ?, updated_at = ? WHERE id = ?",
                (cleaned_assignee, now, task_id),
            )
            status_map[task_id] = "doing"
            updated_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert updated_row is not None
            return self._row_to_task(updated_row, status_map)

    def update_task(self, task_id: int, **fields: Any) -> dict[str, Any]:
        col_map = {
            "title": "title",
            "description": "description",
            "rq_id": "rq_id",
            "status": "status",
            "priority": "priority",
            "assignee": "assignee",
            "reviewer": "reviewer",
            "files": "files_json",
            "depends_on": "depends_on_json",
            "review_note": "review_note",
        }
        nullable_fields = {"rq_id"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in col_map:
                raise ValueError(f"unsupported task field: {k}")
            if v is None:
                if k in nullable_fields:
                    updates[col_map[k]] = None
                continue
            if k == "status" and v not in VALID_TASK_STATUSES:
                raise ValueError(f"invalid task status: {v}")
            if k == "priority" and v not in VALID_TASK_PRIORITIES:
                raise ValueError(f"invalid task priority: {v}")
            if k == "depends_on":
                dep_ids = [int(d) for d in v]
                if task_id in dep_ids:
                    raise ValueError("task cannot depend on itself")
                updates[col_map[k]] = _json_dumps(dep_ids)
            elif k == "files":
                updates[col_map[k]] = _json_dumps([str(f) for f in v])
            else:
                updates[col_map[k]] = v

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"task not found: {task_id}")

            project_id = int(existing["project_id"])
            if updates.get("rq_id") is not None:
                self._require_rq_in_project(conn, project_id, int(updates["rq_id"]))

            if updates:
                updates["updated_at"] = _utc_now()
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE tasks SET {set_clause} WHERE id = ?",
                    (*updates.values(), task_id),
                )

            status_map = self._project_task_status_map(conn, project_id)
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_task(row, status_map)

    # ---------- Docs & Comments ----------

    def upsert_doc(
        self,
        project_id: int,
        slug: str,
        title: str,
        content_md: str,
        expected_version: int | None = None,
        updated_by: str = "agent",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            existing = conn.execute(
                "SELECT * FROM docs WHERE project_id = ? AND slug = ?",
                (project_id, slug),
            ).fetchone()

            if existing is None:
                cur = conn.execute(
                    """
                    INSERT INTO docs
                        (project_id, slug, title, content_md, version, updated_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (project_id, slug, title, content_md, updated_by, now, now),
                )
                doc_id = int(cur.lastrowid)
            else:
                current_version = int(existing["version"])
                if expected_version is not None and current_version != expected_version:
                    raise VersionConflictError(current_version)
                doc_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE docs
                    SET title = ?, content_md = ?, version = ?, updated_by = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (title, content_md, current_version + 1, updated_by, now, doc_id),
                )

            row = conn.execute("SELECT * FROM docs WHERE id = ?", (doc_id,)).fetchone()
            assert row is not None
            comment_rows = conn.execute(
                "SELECT * FROM doc_comments WHERE doc_id = ? ORDER BY id ASC",
                (doc_id,),
            ).fetchall()
            return self._row_to_doc(
                row, comments=[self._row_to_comment(cr) for cr in comment_rows]
            )

    def list_docs(self, project_id: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            doc_rows = conn.execute(
                "SELECT * FROM docs WHERE project_id = ? ORDER BY id ASC",
                (project_id,),
            ).fetchall()
            counts_rows = conn.execute(
                """
                SELECT dc.doc_id,
                       COUNT(*) AS total_count,
                       SUM(CASE WHEN dc.status = 'open' THEN 1 ELSE 0 END) AS open_count
                FROM doc_comments dc
                JOIN docs d ON d.id = dc.doc_id
                WHERE d.project_id = ?
                GROUP BY dc.doc_id
                """,
                (project_id,),
            ).fetchall()
            counts = {
                int(r["doc_id"]): (int(r["open_count"] or 0), int(r["total_count"] or 0))
                for r in counts_rows
            }

            result: list[dict[str, Any]] = []
            for r in doc_rows:
                item = self._row_to_doc(r)
                open_cnt, total_cnt = counts.get(int(r["id"]), (0, 0))
                item["open_comments_count"] = open_cnt
                item["total_comments_count"] = total_cnt
                result.append(item)
            return result

    def get_doc(self, project_id: int, slug: str) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            row = conn.execute(
                "SELECT * FROM docs WHERE project_id = ? AND slug = ?",
                (project_id, slug),
            ).fetchone()
            if row is None:
                return None
            comment_rows = conn.execute(
                "SELECT * FROM doc_comments WHERE doc_id = ? ORDER BY id ASC",
                (row["id"],),
            ).fetchall()
            return self._row_to_doc(
                row, comments=[self._row_to_comment(cr) for cr in comment_rows]
            )

    def add_doc_comment(
        self,
        doc_id: int,
        body: str,
        author: str,
        anchor_quote: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connection(write=True) as conn:
            doc_exists = conn.execute(
                "SELECT 1 FROM docs WHERE id = ?", (doc_id,)
            ).fetchone()
            if doc_exists is None:
                raise NotFoundError(f"doc not found: {doc_id}")
            cur = conn.execute(
                """
                INSERT INTO doc_comments
                    (doc_id, anchor_quote, body, author, status, created_at, resolved_at)
                VALUES (?, ?, ?, ?, 'open', ?, NULL)
                """,
                (doc_id, anchor_quote, body, author, now),
            )
            row = conn.execute(
                "SELECT * FROM doc_comments WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_comment(row)

    def resolve_doc_comment(
        self, comment_id: int, status: str = "resolved"
    ) -> dict[str, Any]:
        if status not in VALID_COMMENT_STATUSES:
            raise ValueError(f"invalid comment status: {status}")
        resolved_at = _utc_now() if status == "resolved" else None

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM doc_comments WHERE id = ?", (comment_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"comment not found: {comment_id}")
            conn.execute(
                "UPDATE doc_comments SET status = ?, resolved_at = ? WHERE id = ?",
                (status, resolved_at, comment_id),
            )
            row = conn.execute(
                "SELECT * FROM doc_comments WHERE id = ?", (comment_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_comment(row)

    # ---------- Findings ----------

    def create_finding(
        self,
        project_id: int,
        title: str,
        summary_md: str,
        author: str,
        rq_id: int | None = None,
        source_ref: str = "",
        tags: list[str] | None = None,
        kind: str = "observation",
    ) -> dict[str, Any]:
        kind = _validate_finding_kind(kind)
        now = _utc_now()
        tag_list = [str(t) for t in (tags or [])]
        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            if rq_id is not None:
                self._require_rq_in_project(conn, project_id, rq_id)
            cur = conn.execute(
                """
                INSERT INTO findings
                    (project_id, rq_id, title, summary_md, source_ref, tags_json, kind,
                     author, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    rq_id,
                    title,
                    summary_md,
                    source_ref,
                    _json_dumps(tag_list),
                    kind,
                    author,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM findings WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_finding(row)

    def list_findings(
        self,
        project_id: int,
        rq_id: int | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if rq_id is not None:
            clauses.append("rq_id = ?")
            params.append(rq_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(_validate_finding_kind(kind))
        where_sql = " AND ".join(clauses)
        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            rows = conn.execute(
                f"""
                SELECT * FROM findings
                WHERE {where_sql}
                ORDER BY created_at DESC, id DESC
                """,
                params,
            ).fetchall()
            return [self._row_to_finding(r) for r in rows]

    def get_finding(self, finding_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM findings WHERE id = ?", (finding_id,)
            ).fetchone()
            return self._row_to_finding(row) if row is not None else None

    def update_finding(
        self,
        finding_id: int,
        **fields: Any,
    ) -> dict[str, Any]:
        """原地勘正/修订实证发现（避免被迫发多条冗余勘正记录）。"""
        allowed = {"title", "summary_md", "rq_id", "source_ref", "tags", "kind"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"unsupported finding field: {k}")
            if v is None and k != "rq_id":
                continue
            if k == "kind":
                updates["kind"] = _validate_finding_kind(v)
            elif k == "tags":
                if not isinstance(v, list):
                    raise ValueError("tags must be a list")
                updates["tags_json"] = _json_dumps([str(t) for t in v])
            elif k == "title":
                cleaned = str(v).strip()
                if not cleaned:
                    raise ValueError("title cannot be empty")
                updates["title"] = cleaned
            elif k == "summary_md":
                cleaned = str(v)
                if not cleaned.strip():
                    raise ValueError("summary_md cannot be empty")
                updates["summary_md"] = cleaned
            elif k == "source_ref":
                updates["source_ref"] = str(v)
            elif k == "rq_id":
                updates["rq_id"] = v

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM findings WHERE id = ?", (finding_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"finding not found: {finding_id}")
            if updates.get("rq_id") is not None:
                self._require_rq_in_project(conn, int(existing["project_id"]), int(updates["rq_id"]))
            if updates:
                set_sql = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE findings SET {set_sql} WHERE id = ?",
                    (*updates.values(), finding_id),
                )
            row = conn.execute(
                "SELECT * FROM findings WHERE id = ?", (finding_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_finding(row)

    # ---------- Checkpoints（科研阶段闸门） ----------

    def _validate_checkpoint_links(
        self,
        conn: sqlite3.Connection,
        project_id: int,
        rq_ids: list[int],
        run_ids: list[int],
    ) -> None:
        for rq_id in rq_ids:
            self._require_rq_in_project(conn, project_id, rq_id)
        for run_id in run_ids:
            self._require_run_in_project(conn, project_id, run_id)

    def create_checkpoint(
        self,
        project_id: int,
        code: str,
        title: str,
        stage: str = "",
        description: str = "",
        gate_criteria: list[Any] | None = None,
        status: str = "upcoming",
        linked_rq_ids: list[int] | None = None,
        linked_run_ids: list[int] | None = None,
        created_by: str = "agent",
    ) -> dict[str, Any]:
        if status not in VALID_CHECKPOINT_STATUSES:
            raise ValueError(f"invalid checkpoint status: {status}")
        if status in VALID_SIGNOFF_STATUSES:
            raise ConflictError(
                "checkpoint_signoff_required: create the checkpoint first, then signoff passed/pivoted"
            )
        code = str(code or "").strip()
        title = str(title or "").strip()
        if not code or not title:
            raise ValueError("checkpoint code and title must be non-empty")
        criteria = _normalize_gate_criteria(gate_criteria)
        rq_ids = _int_list(linked_rq_ids, "linked_rq_ids")
        run_ids = _int_list(linked_run_ids, "linked_run_ids")
        now = _utc_now()
        with self._connection(write=True) as conn:
            self._require_project(conn, project_id)
            self._validate_checkpoint_links(conn, project_id, rq_ids, run_ids)
            try:
                cur = conn.execute(
                    """
                    INSERT INTO checkpoints
                        (project_id, code, title, stage, description, gate_criteria_json,
                         status, linked_rq_ids_json, linked_run_ids_json, created_by,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        code,
                        title,
                        stage,
                        description,
                        _json_dumps(criteria),
                        status,
                        _json_dumps(rq_ids),
                        _json_dumps(run_ids),
                        created_by,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"checkpoint code already exists: {code}") from exc
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_checkpoint(row)

    def list_checkpoints(
        self, project_id: int, status: str | None = None
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_CHECKPOINT_STATUSES:
            raise ValueError(f"invalid checkpoint status: {status}")
        with self._connection(write=False) as conn:
            self._require_project(conn, project_id)
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM checkpoints WHERE project_id = ? ORDER BY id ASC",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM checkpoints
                    WHERE project_id = ? AND status = ?
                    ORDER BY id ASC
                    """,
                    (project_id, status),
                ).fetchall()
            return [self._row_to_checkpoint(r) for r in rows]

    def get_checkpoint(self, cp_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE id = ?", (cp_id,)
            ).fetchone()
            return None if row is None else self._row_to_checkpoint(row)

    def update_checkpoint(self, cp_id: int, **fields: Any) -> dict[str, Any]:
        """更新闸门；passed/pivoted 终态只能经 signoff_checkpoint 拍板（同值回写视为无操作）。"""
        allowed = {
            "code",
            "title",
            "stage",
            "description",
            "gate_criteria",
            "status",
            "decision_note",
            "linked_rq_ids",
            "linked_run_ids",
        }
        for k in fields:
            if k not in allowed:
                raise ValueError(f"unsupported checkpoint field: {k}")

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM checkpoints WHERE id = ?", (cp_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"checkpoint not found: {cp_id}")
            project_id = int(existing["project_id"])

            current_status = str(existing["status"])
            new_status = fields.get("status") or current_status
            if new_status not in VALID_CHECKPOINT_STATUSES:
                raise ValueError(f"invalid checkpoint status: {new_status}")
            if new_status in VALID_SIGNOFF_STATUSES and new_status != current_status:
                raise ConflictError(
                    "checkpoint_signoff_required: use signoff to set passed/pivoted"
                )
            stays_signed = (
                current_status in VALID_SIGNOFF_STATUSES
                and new_status == current_status
            )

            updates: dict[str, Any] = {}
            for k, v in fields.items():
                if v is None or k == "status":
                    continue
                if k in {"code", "title"}:
                    cleaned = str(v).strip()
                    if not cleaned:
                        raise ValueError(f"checkpoint {k} must be non-empty")
                    updates[k] = cleaned
                elif k == "gate_criteria":
                    encoded = _json_dumps(_normalize_gate_criteria(v))
                    if stays_signed and encoded != existing["gate_criteria_json"]:
                        raise ConflictError(
                            "checkpoint_locked: gate_criteria of a signed-off checkpoint is frozen"
                        )
                    updates["gate_criteria_json"] = encoded
                elif k == "decision_note":
                    if stays_signed and v != existing["decision_note"]:
                        raise ConflictError(
                            "checkpoint_locked: decision_note of a signed-off checkpoint is frozen"
                        )
                    updates[k] = v
                elif k == "linked_rq_ids":
                    ids = _int_list(v, k)
                    self._validate_checkpoint_links(conn, project_id, ids, [])
                    updates["linked_rq_ids_json"] = _json_dumps(ids)
                elif k == "linked_run_ids":
                    ids = _int_list(v, k)
                    self._validate_checkpoint_links(conn, project_id, [], ids)
                    updates["linked_run_ids_json"] = _json_dumps(ids)
                else:
                    updates[k] = v

            if new_status != current_status:
                updates["status"] = new_status
                if current_status in VALID_SIGNOFF_STATUSES:
                    # 重新打开已拍板闸门：清空旧签署记录，避免陈旧决策被误读
                    updates["signed_off_by"] = ""
                    updates["signed_off_at"] = None
                    if "decision_note" not in updates:
                        updates["decision_note"] = ""

            if updates:
                updates["updated_at"] = _utc_now()
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                try:
                    conn.execute(
                        f"UPDATE checkpoints SET {set_clause} WHERE id = ?",
                        (*updates.values(), cp_id),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ConflictError(
                        f"checkpoint code already exists: {updates.get('code')}"
                    ) from exc

            row = conn.execute(
                "SELECT * FROM checkpoints WHERE id = ?", (cp_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_checkpoint(row)

    def signoff_checkpoint(
        self,
        cp_id: int,
        status: str,
        decision_note: str = "",
        signed_off_by: str = "admin",
    ) -> dict[str, Any]:
        if status not in VALID_SIGNOFF_STATUSES:
            raise ValueError(f"invalid signoff status: {status} (passed|pivoted)")
        now = _utc_now()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT 1 FROM checkpoints WHERE id = ?", (cp_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"checkpoint not found: {cp_id}")
            conn.execute(
                """
                UPDATE checkpoints
                SET status = ?, decision_note = ?, signed_off_by = ?,
                    signed_off_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, decision_note, signed_off_by, now, now, cp_id),
            )
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE id = ?", (cp_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_checkpoint(row)

    # ---------- Tool Feedback & Long-Poll Wakeup ----------

    def _notify_feedback_waiters(self) -> None:
        with self._feedback_cond:
            self._feedback_seq += 1
            self._feedback_cond.notify_all()

    def _get_earliest_open_feedback(self) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM tool_feedback WHERE status = 'open' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            return self._row_to_feedback(row) if row is not None else None

    def create_feedback(
        self,
        title: str,
        tool_name: str = "",
        description: str = "",
        severity: str = "bug",
        repro_payload: dict[str, Any] | None = None,
        reporter: str = "agent",
        project_slug: str = "",
    ) -> dict[str, Any]:
        cleaned_title = title.strip()
        if not cleaned_title:
            raise ValueError("feedback title is required")
        if severity not in VALID_FEEDBACK_SEVERITIES:
            raise ValueError(f"invalid feedback severity: {severity}")
        if repro_payload is not None and not isinstance(repro_payload, dict):
            raise ValueError("repro_payload must be a dict")

        payload_json = _json_dumps(repro_payload if repro_payload is not None else {})
        now = _utc_now()
        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO tool_feedback
                    (project_slug, tool_name, severity, title, description,
                     repro_payload_json, reporter, status, assigned_to,
                     fix_commit, resolution_note, created_at, updated_at, resolved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'open', '', '', '', ?, ?, NULL)
                """,
                (
                    project_slug.strip(),
                    tool_name.strip(),
                    severity,
                    cleaned_title,
                    description,
                    payload_json,
                    reporter.strip() or "agent",
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM tool_feedback WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            result = self._row_to_feedback(row)

        self._notify_feedback_waiters()
        return result

    def list_feedback(
        self,
        status: str | None = None,
        severity: str | None = None,
        project_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_FEEDBACK_STATUSES:
            raise ValueError(f"invalid feedback status: {status}")
        if severity is not None and severity not in VALID_FEEDBACK_SEVERITIES:
            raise ValueError(f"invalid feedback severity: {severity}")

        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if severity is not None:
            clauses.append("severity = ?")
            params.append(severity)
        if project_slug is not None and project_slug.strip():
            clauses.append("project_slug = ?")
            params.append(project_slug.strip())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection(write=False) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM tool_feedback
                {where_sql}
                ORDER BY
                    CASE status
                        WHEN 'open' THEN 0
                        WHEN 'fixing' THEN 1
                        WHEN 'fixed' THEN 2
                        ELSE 3
                    END ASC,
                    CASE severity
                        WHEN 'blocker' THEN 0
                        WHEN 'bug' THEN 1
                        WHEN 'ux' THEN 2
                        ELSE 3
                    END ASC,
                    id DESC
                """,
                params,
            ).fetchall()
            return [self._row_to_feedback(r) for r in rows]

    def get_feedback(self, feedback_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM tool_feedback WHERE id = ?", (feedback_id,)
            ).fetchone()
            return self._row_to_feedback(row) if row is not None else None

    def update_feedback(self, feedback_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {
            "status",
            "assigned_to",
            "fix_commit",
            "resolution_note",
            "severity",
            "title",
            "description",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"unsupported feedback field: {k}")
            if v is None:
                continue
            if k == "status":
                if v not in VALID_FEEDBACK_STATUSES:
                    raise ValueError(f"invalid feedback status: {v}")
                updates["status"] = v
            elif k == "severity":
                if v not in VALID_FEEDBACK_SEVERITIES:
                    raise ValueError(f"invalid feedback severity: {v}")
                updates["severity"] = v
            elif k == "title":
                cleaned = str(v).strip()
                if not cleaned:
                    raise ValueError("feedback title cannot be empty")
                updates["title"] = cleaned
            else:
                updates[k] = v

        reopened = False
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM tool_feedback WHERE id = ?", (feedback_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"feedback not found: {feedback_id}")

            now = _utc_now()
            if "status" in updates:
                new_status = updates["status"]
                if new_status in ("fixed", "wontfix"):
                    updates["resolved_at"] = now
                else:
                    updates["resolved_at"] = None
                    if new_status == "open" and existing["status"] != "open":
                        reopened = True

            if updates:
                updates["updated_at"] = now
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE tool_feedback SET {set_clause} WHERE id = ?",
                    (*updates.values(), feedback_id),
                )

            row = conn.execute(
                "SELECT * FROM tool_feedback WHERE id = ?", (feedback_id,)
            ).fetchone()
            assert row is not None
            result = self._row_to_feedback(row)

        if reopened:
            self._notify_feedback_waiters()
        return result

    def wait_for_open_feedback(self, timeout_sec: float = 30.0) -> dict[str, Any] | None:
        """长轮询等待最早一条 open 反馈；进程内写入毫秒级唤醒，跨进程写入 ≤1s 兜底感知。"""
        if not math.isfinite(timeout_sec):
            raise ValueError("timeout_sec must be finite")
        clamped = min(max(float(timeout_sec), 0.0), 300.0)
        deadline = time.monotonic() + clamped

        while True:
            with self._feedback_cond:
                if self._shutting_down:
                    return None
                seq_before = self._feedback_seq

            item = self._get_earliest_open_feedback()
            if item is not None:
                return item

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None

            with self._feedback_cond:
                if self._shutting_down:
                    return None
                if self._feedback_seq != seq_before:
                    continue
                self._feedback_cond.wait(timeout=min(remaining, 1.0))

    # ---------- Users & Personal API Tokens ----------

    def _tokens_for_user(
        self, conn: sqlite3.Connection, user_id: int
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM api_tokens WHERE user_id = ? ORDER BY id ASC",
            (user_id,),
        ).fetchall()
        return [self._row_to_token(r) for r in rows]

    def create_user(
        self,
        username: str,
        display_name: str = "",
        role: str = "member",
        is_active: bool = True,
    ) -> dict[str, Any]:
        cleaned = username.strip()
        if not _USERNAME_RE.fullmatch(cleaned):
            raise ValueError(f"invalid username: {username}")
        if cleaned.lower() in RESERVED_USERNAMES:
            # Root Token 主体名 admin、本机免密主体名 local-admin 以用户名做归属判定，禁止被个人账号占用
            raise ValueError(f"reserved username: {cleaned}")
        if role not in VALID_USER_ROLES:
            raise ValueError(f"invalid user role: {role}")
        if not isinstance(is_active, bool):
            raise ValueError("is_active must be a boolean")

        now = _utc_now()
        try:
            with self._connection(write=True) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO users (username, display_name, role, is_active, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (cleaned, display_name.strip(), role, 1 if is_active else 0, now),
                )
                row = conn.execute(
                    "SELECT * FROM users WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                assert row is not None
                return self._row_to_user(row, tokens=[])
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"username already exists: {cleaned}") from exc

    def list_users(self) -> list[dict[str, Any]]:
        with self._connection(write=False) as conn:
            user_rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
            token_rows = conn.execute(
                "SELECT * FROM api_tokens ORDER BY id ASC"
            ).fetchall()
            tokens_by_user: dict[int, list[dict[str, Any]]] = {}
            for tr in token_rows:
                tokens_by_user.setdefault(int(tr["user_id"]), []).append(
                    self._row_to_token(tr)
                )
            return [
                self._row_to_user(ur, tokens=tokens_by_user.get(int(ur["id"]), []))
                for ur in user_rows
            ]

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return None
            return self._row_to_user(row, tokens=self._tokens_for_user(conn, user_id))

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username.strip(),)
            ).fetchone()
            if row is None:
                return None
            return self._row_to_user(
                row, tokens=self._tokens_for_user(conn, int(row["id"]))
            )

    def update_user(self, user_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {"display_name", "role", "is_active"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"unsupported user field: {k}")
            if v is None:
                continue
            if k == "role":
                if v not in VALID_USER_ROLES:
                    raise ValueError(f"invalid user role: {v}")
                updates["role"] = v
            elif k == "is_active":
                if not isinstance(v, bool):
                    raise ValueError("is_active must be a boolean")
                updates["is_active"] = 1 if v else 0
            elif k == "display_name":
                updates["display_name"] = str(v).strip()

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"user not found: {user_id}")

            if updates:
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE users SET {set_clause} WHERE id = ?",
                    (*updates.values(), user_id),
                )

            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_user(row, tokens=self._tokens_for_user(conn, user_id))

    def issue_user_token(self, user_id: int, label: str = "default") -> dict[str, Any]:
        raw_token = f"rh_{secrets.token_urlsafe(32)}"
        token_prefix = raw_token[:12]
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        cleaned_label = label.strip() or "default"
        now = _utc_now()

        with self._connection(write=True) as conn:
            user_exists = conn.execute(
                "SELECT 1 FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if user_exists is None:
                raise NotFoundError(f"user not found: {user_id}")

            cur = conn.execute(
                """
                INSERT INTO api_tokens
                    (user_id, label, token_prefix, token_hash, created_at, last_used_at, revoked_at)
                VALUES (?, ?, ?, ?, ?, NULL, NULL)
                """,
                (user_id, cleaned_label, token_prefix, token_hash, now),
            )
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            meta = self._row_to_token(row)
            # 明文仅在签发接口返回这一次，绝不落库
            meta["token"] = raw_token
            return meta

    def revoke_user_token(self, token_id: int) -> dict[str, Any]:
        now = _utc_now()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM api_tokens WHERE id = ?", (token_id,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"token not found: {token_id}")
            if existing["revoked_at"] is None:
                conn.execute(
                    "UPDATE api_tokens SET revoked_at = ? WHERE id = ?",
                    (now, token_id),
                )
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE id = ?", (token_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_token(row)

    def is_user_token_active(self, token_id: int) -> bool:
        """只读复核：个人 Token 未吊销且所属用户仍激活（供 SSE 长连接周期性复核鉴权）。"""
        with self._connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM api_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.id = ? AND t.revoked_at IS NULL AND u.is_active = 1
                """,
                (token_id,),
            ).fetchone()
        return row is not None

    def authenticate_user_token(self, raw_token: str) -> dict[str, Any] | None:
        """按 SHA-256 查库并做恒定时间复核，通过后更新 last_used_at 并返回 AuthPrincipal 字典。"""
        if not raw_token or not isinstance(raw_token, str):
            return None
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        with self._connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT t.id AS token_id,
                       t.user_id,
                       t.label AS token_label,
                       t.token_hash,
                       t.revoked_at,
                       u.username,
                       u.display_name,
                       u.role,
                       u.is_active
                FROM api_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = ?
                """,
                (digest,),
            ).fetchone()

        if row is None:
            return None
        if not hmac.compare_digest(str(row["token_hash"]), digest):
            return None
        if row["revoked_at"] is not None or int(row["is_active"]) != 1:
            return None

        token_id = int(row["token_id"])
        user_id = int(row["user_id"])
        now = _utc_now()
        with self._connection(write=True) as conn:
            # 写事务内再次确认未被并发吊销且用户仍处于激活态
            active_row = conn.execute(
                """
                SELECT u.username, u.display_name, u.role
                FROM api_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.id = ? AND t.revoked_at IS NULL AND u.is_active = 1
                """,
                (token_id,),
            ).fetchone()
            if active_row is None:
                return None
            conn.execute(
                "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
                (now, token_id),
            )

        return {
            "user_id": user_id,
            "username": str(active_row["username"]),
            "display_name": str(active_row["display_name"]),
            "role": str(active_row["role"]),
            "auth_type": "user_token",
            "token_id": token_id,
            "token_label": str(row["token_label"]),
        }

    # ---------- Lab Brief ----------

    def get_lab_brief(
        self,
        project_slug: str | None = None,
        *,
        compact: bool = False,
        max_best_metrics: int = 12,
        max_program_chars: int = 1200,
    ) -> dict[str, Any]:
        resolved_slug = self.resolve_project_slug(project_slug)
        project = self.get_project_by_slug(resolved_slug)
        if project is None:
            raise NotFoundError(f"project not found: {resolved_slug}")

        project_id = int(project["id"])
        rqs = self.list_rqs(project_id)
        all_runs = self.list_runs(project_id)
        recent_runs = list(reversed(all_runs[-10:]))
        runs_compare = self.compare_runs(project_id)
        all_tasks = self.list_tasks(project_id)
        ready_tasks = [
            t for t in all_tasks if t["status"] == "todo" and not t["is_blocked"]
        ]
        review_tasks = [t for t in all_tasks if t["status"] == "review"]
        docs = self.list_docs(project_id)
        docs_summary = [
            {
                "id": d["id"],
                "slug": d["slug"],
                "title": d["title"],
                "version": d["version"],
                "updated_by": d["updated_by"],
                "updated_at": d["updated_at"],
                "open_comments_count": d["open_comments_count"],
                "total_comments_count": d["total_comments_count"],
            }
            for d in docs
        ]
        all_findings = self.list_findings(project_id)
        checkpoints = self.list_checkpoints(project_id)
        active_checkpoint = next(
            (
                cp
                for cp in checkpoints
                if cp["status"] in ("active", "awaiting_signoff")
            ),
            None,
        )
        program = self.get_doc(project_id, "program")
        program_doc = (
            None
            if program is None
            else {
                key: program[key]
                for key in (
                    "id",
                    "slug",
                    "title",
                    "version",
                    "updated_by",
                    "updated_at",
                    "content_md",
                )
            }
        )

        with self._connection(write=False) as conn:
            fb_rows = conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM tool_feedback
                WHERE project_slug = '' OR project_slug = ?
                GROUP BY status
                """,
                (resolved_slug,),
            ).fetchall()
        fb_counts = {str(r["status"]): int(r["cnt"]) for r in fb_rows}
        open_feedback = fb_counts.get("open", 0)
        fixing_feedback = fb_counts.get("fixing", 0)

        status_counts = {s: 0 for s in VALID_TASK_STATUSES}
        for t in all_tasks:
            status_counts[t["status"]] = status_counts.get(t["status"], 0) + 1

        if compact:
            # 分层世界模型模式：大幅压缩上下文占用（去重全量 Runs、筛选高频核心指标、截断长正文）
            if program_doc is not None and max_program_chars > 0:
                raw_md = str(program_doc.get("content_md") or "")
                if len(raw_md) > max_program_chars:
                    program_doc["content_md"] = raw_md[:max_program_chars] + "\n…（已截断，全文请调用 doc_read(slug='program', outline_only=True)）"
                    program_doc["truncated"] = True
                    program_doc["total_chars"] = len(raw_md)

            # 按指标在全部 Run 中的出现频次排序，淘汰仅出现一次的稀疏噪点指标
            key_freq: dict[str, int] = {}
            for r in all_runs:
                for mk in (r.get("metrics") or {}):
                    key_freq[mk] = key_freq.get(mk, 0) + 1
            best_all = runs_compare.get("best_by_metric") or {}
            sorted_keys = sorted(
                best_all.keys(),
                key=lambda k: (-key_freq.get(k, 0), k),
            )
            limit_k = max(1, int(max_best_metrics))
            top_keys = sorted_keys[:limit_k]
            runs_compare = {
                "metric_keys": top_keys,
                "best_by_metric": {k: best_all[k] for k in top_keys},
                "total_metric_keys": len(best_all),
                "omitted_metric_keys": max(0, len(best_all) - len(top_keys)),
            }

            compact_runs: list[dict[str, Any]] = []
            for r in recent_runs[:5]:
                rm = r.get("metrics") or {}
                top_rm_keys = sorted(rm.keys(), key=lambda k: (-key_freq.get(k, 0), k))[:8]
                compact_runs.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "exp_group": r["exp_group"],
                        "status": r["status"],
                        "verdict": r["verdict"],
                        "parent_run_id": r["parent_run_id"],
                        "external_job_id": r["external_job_id"],
                        "gpuhub_job_id": r["gpuhub_job_id"],
                        "metrics": {k: rm[k] for k in top_rm_keys},
                        "total_metrics_count": len(rm),
                        "updated_at": r["updated_at"],
                    }
                )
            recent_runs = compact_runs

            compact_findings: list[dict[str, Any]] = []
            for f in all_findings[:6]:
                summary = str(f.get("summary_md") or "")
                trunc = len(summary) > 240
                compact_findings.append(
                    {
                        "id": f["id"],
                        "rq_id": f["rq_id"],
                        "kind": f["kind"],
                        "title": f["title"],
                        "summary_md": (summary[:240] + "…") if trunc else summary,
                        "truncated": trunc,
                        "source_ref": f["source_ref"],
                        "author": f["author"],
                        "created_at": f["created_at"],
                    }
                )
            recent_findings_out = compact_findings
            checkpoints_out = [
                {
                    "id": cp["id"],
                    "code": cp["code"],
                    "title": cp["title"],
                    "status": cp["status"],
                    "passed_count": cp["passed_count"],
                    "total_count": cp["total_count"],
                }
                for cp in checkpoints
            ]
        else:
            recent_findings_out = all_findings[:10]
            checkpoints_out = checkpoints

        return {
            "project": project,
            "compact": compact,
            "counts": {
                "rqs": len(rqs),
                "hypotheses": sum(len(rq["hypotheses"]) for rq in rqs),
                "runs": len(all_runs),
                "tasks_total": len(all_tasks),
                "tasks_todo": status_counts["todo"],
                "tasks_doing": status_counts["doing"],
                "tasks_review": status_counts["review"],
                "tasks_done": status_counts["done"],
                "tasks_blocked": status_counts["blocked"],
                "tasks_ready": len(ready_tasks),
                "docs": len(docs_summary),
                "open_comments": sum(d["open_comments_count"] for d in docs_summary),
                "findings": len(all_findings),
                "open_feedback": open_feedback,
                "fixing_feedback": fixing_feedback,
                "unresolved_feedback": open_feedback + fixing_feedback,
                "checkpoints_total": len(checkpoints),
                "checkpoints_passed": sum(
                    1 for cp in checkpoints if cp["status"] == "passed"
                ),
            },
            "active_checkpoint": active_checkpoint,
            "checkpoints": checkpoints_out,
            "program_doc": program_doc,
            "rqs": rqs,
            "recent_runs": recent_runs,
            "runs_compare": runs_compare,
            "ready_tasks": ready_tasks,
            "review_tasks": review_tasks,
            "docs": docs_summary,
            "recent_findings": recent_findings_out,
        }


# v0.5（CONTRACT.md 9.1）：全部写操作提交成功后广播变更（方法返回即事务已 COMMIT）。
# authenticate_user_token 仅刷新 last_used_at，属每请求噪声，不广播。
# 值为 (scope, action) 或 (scope, action, entity_key)；entity_key 缺省取结果的 "id"。
_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "create_project": ("projects", "created"),
    "create_rq": ("rqs", "created"),
    "update_rq": ("rqs", "updated"),
    "create_hypothesis": ("hypotheses", "created"),
    "update_hypothesis": ("hypotheses", "updated"),
    "create_checkpoint": ("checkpoints", "created"),
    "update_checkpoint": ("checkpoints", "updated"),
    "signoff_checkpoint": ("checkpoints", "signed_off"),
    "create_run": ("runs", "created"),
    "update_run": ("runs", "updated"),
    "create_task": ("tasks", "created"),
    "claim_task": ("tasks", "claimed"),
    "update_task": ("tasks", "updated"),
    "upsert_doc": ("docs", "upserted"),
    "add_doc_comment": ("comments", "created"),
    "resolve_doc_comment": ("comments", "updated"),
    "create_finding": ("findings", "created"),
    "update_finding": ("findings", "updated"),
    "create_feedback": ("feedback", "created"),
    "update_feedback": ("feedback", "updated"),
    "create_user": ("users", "created"),
    "update_user": ("users", "updated"),
    "issue_user_token": ("tokens", "created"),
    "revoke_user_token": ("tokens", "revoked"),
}


_CHANGE_HOOKS.update(TEAM_CHANGE_HOOKS)
_CHANGE_HOOKS.update(CHAT_CHANGE_HOOKS)
_CHANGE_HOOKS.update(ASSET_CHANGE_HOOKS)
_CHANGE_HOOKS.update(VIZ_CHANGE_HOOKS)
_CHANGE_HOOKS.update(PLAYGROUND_CHANGE_HOOKS)
_CHANGE_HOOKS.update(REPO_CHANGE_HOOKS)


def _install_change_hooks() -> None:
    for method_name, spec in _CHANGE_HOOKS.items():
        scope, action = spec[0], spec[1]
        entity_key = spec[2] if len(spec) > 2 else "id"
        original = getattr(HubDB, method_name)

        @functools.wraps(original)
        def wrapper(
            self: HubDB,
            *args: Any,
            _original: Any = original,
            _scope: str = scope,
            _action: str = action,
            _entity_key: str = entity_key,
            **kwargs: Any,
        ) -> Any:
            result = _original(self, *args, **kwargs)
            self._emit_change(_scope, _action, result, _entity_key)
            return result

        setattr(HubDB, method_name, wrapper)


_install_change_hooks()
