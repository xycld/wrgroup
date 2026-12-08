"""v0.9 内置轻量 Git 仓库托管数据层与只读代码/提交浏览层（CONTRACT.md 第 13 节）。

由 HubDB 以 mixin 方式继承：
- git_repos 表管理项目内托管的裸仓库元信息，并与 assets(kind='repo') 自动同步；
- 裸仓库持久化存于与 hub.sqlite3 同级的 repos/<project_id>/<slug>.git；
- 提供安全的只读 Git 查询（分支、提交历史、Commit Diff、目录文件树、单文件内容），严格使用参数列表禁 shell 注入。
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import weakref
from pathlib import Path
from typing import Any

from ._dbcore import ConflictError, ForbiddenError, NotFoundError, _utc_now

_REPO_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,127}$")
_COMMIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
MAX_BLOB_VIEW_BYTES = 512 * 1024  # 512 KiB
MAX_DIFF_VIEW_BYTES = 256 * 1024  # 256 KiB

REPO_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS git_repos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    default_branch TEXT NOT NULL DEFAULT 'main',
    head_commit TEXT NOT NULL DEFAULT '',
    asset_id INTEGER NULL REFERENCES assets(id) ON DELETE SET NULL,
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_pushed_at TEXT NULL,
    last_pushed_by TEXT NOT NULL DEFAULT '',
    UNIQUE(project_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_git_repos_project ON git_repos(project_id, id DESC);
"""

REPO_CHANGE_HOOKS: dict[str, tuple[str, ...]] = {
    "create_git_repo": ("repos", "created"),
    "sync_git_repo_after_push": ("repos", "pushed"),
    "delete_git_repo": ("repos", "deleted"),
}


def _clean_repo_slug(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("仓库标识 slug 必须为字符串")
    slug = raw.strip().lower()
    if slug.endswith(".git"):
        slug = slug[:-4]
    if not slug or not _REPO_SLUG_RE.match(slug) or ".." in slug:
        raise ValueError(
            "仓库标识 slug 须以小写字母或数字开头，仅含小写字母/数字/./-/_，且不含 '..'，长度 1..64"
        )
    return slug


def _clean_branch_name(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "main"
    if not isinstance(raw, str):
        raise ValueError("default_branch 必须为字符串")
    branch = raw.strip()
    if (
        not _BRANCH_RE.match(branch)
        or ".." in branch
        or branch.endswith("/")
        or branch.endswith(".lock")
        or "//" in branch
    ):
        raise ValueError(f"非法分支名: {raw!r}")
    return branch


def _clean_git_ref(raw: str | None) -> str | None:
    if raw is None:
        return None
    ref = raw.strip()
    if not ref:
        return None
    if (
        ref.startswith("-")
        or ".." in ref
        or any(ord(ch) < 32 or ch.isspace() or ch in ("~", "^", ":", "\\", "*", "?", "[") for ch in ref)
        or len(ref) > 160
    ):
        raise ValueError(f"非法 Git ref: {raw!r}")
    return ref


def _clean_git_path(raw: str | None) -> str:
    if raw is None:
        return ""
    norm = raw.replace("\\", "/").strip().strip("/")
    if not norm:
        return ""
    if any(ord(ch) < 32 or ch == "\x7f" for ch in norm):
        raise ValueError(f"非法仓库路径: {raw!r}")
    parts = norm.split("/")
    for p in parts:
        if not p or p in (".", ".."):
            raise ValueError(f"非法仓库路径段: {raw!r}")
    return "/".join(parts)


def _run_git(
    repo_dir: Path,
    args: list[str],
    *,
    check: bool = True,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[bytes]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    return subprocess.run(
        ["git", "--git-dir", str(repo_dir), *args],
        capture_output=True,
        check=check,
        timeout=timeout,
        env=env,
    )


def _run_git_stdout_limited(
    repo_dir: Path,
    args: list[str],
    *,
    max_bytes: int,
    timeout: float = 15.0,
) -> tuple[bytes, bool]:
    """流式读取 git 子进程 stdout，最多读取 max_bytes + 1 字节后立刻中止，防大对象 OOM。"""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    proc = subprocess.Popen(
        ["git", "--git-dir", str(repo_dir), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    assert proc.stdout is not None
    buf = bytearray()
    truncated = False
    limit = max_bytes + 1
    try:
        while len(buf) < limit:
            chunk = proc.stdout.read(min(65536, limit - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            truncated = True
            del buf[max_bytes:]
            proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
    return bytes(buf), truncated


def _init_bare_repo(repo_dir: Path, default_branch: str) -> None:
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch", default_branch, str(repo_dir)],
        capture_output=True,
        check=True,
        timeout=15.0,
        env=env,
    )
    # 明确开启 HTTP 推送并移除默认样例 hooks 防止意外执行
    _run_git(repo_dir, ["config", "http.receivepack", "true"])
    _run_git(repo_dir, ["config", "http.uploadpack", "true"])
    hooks_dir = repo_dir / "hooks"
    if hooks_dir.is_dir():
        for item in hooks_dir.iterdir():
            try:
                if item.is_file():
                    item.unlink()
            except OSError:
                pass


def _inspect_bare_branches(repo_dir: Path) -> list[dict[str, Any]]:
    if not repo_dir.is_dir():
        return []
    head_proc = _run_git(repo_dir, ["symbolic-ref", "--short", "HEAD"], check=False)
    head_branch = (
        head_proc.stdout.decode("utf-8", errors="replace").strip()
        if head_proc.returncode == 0
        else ""
    )
    fmt = "%(refname:short)\x1f%(objectname)\x1f%(committerdate:iso-strict)\x1f%(subject)"
    proc = _run_git(
        repo_dir,
        ["for-each-ref", "--sort=-committerdate", f"--format={fmt}", "refs/heads"],
        check=False,
    )
    if proc.returncode != 0:
        return []
    branches: list[dict[str, Any]] = []
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f")
        if len(parts) < 4:
            continue
        name, commit_hash, updated_at, subject = parts[0], parts[1], parts[2], parts[3]
        branches.append(
            {
                "name": name,
                "commit": commit_hash,
                "short_commit": commit_hash[:10],
                "is_default": name == head_branch,
                "updated_at": updated_at,
                "subject": subject,
            }
        )
    return branches


def _resolve_target_ref(repo_dir: Path, ref: str | None) -> str | None:
    cleaned = _clean_git_ref(ref)
    if cleaned:
        chk = _run_git(repo_dir, ["rev-parse", "--verify", f"{cleaned}^{{commit}}"], check=False)
        if chk.returncode != 0:
            raise NotFoundError(f"分支或提交不存在: {cleaned}")
        return cleaned
    # 省略 ref 时优先用 HEAD；若 HEAD 为空则取最近更新分支
    head_chk = _run_git(repo_dir, ["rev-parse", "--verify", "HEAD^{commit}"], check=False)
    if head_chk.returncode == 0:
        return "HEAD"
    branches = _inspect_bare_branches(repo_dir)
    if branches:
        return str(branches[0]["name"])
    return None


class RepoMixin:
    """v0.9 内置轻量 Git 裸仓库存储与代码/提交只读浏览层。"""

    _REPO_SELECT_SQL = """
        SELECT gr.*, p.slug AS project_slug
        FROM git_repos gr
        JOIN projects p ON p.id = gr.project_id
    """

    def _get_repos_root(self) -> Path:
        cached: Path | None = getattr(self, "_repos_root_cache", None)
        if cached is not None:
            return cached
        if getattr(self, "_is_memory", False):
            tmp_dir = Path(tempfile.mkdtemp(prefix="rh-mem-repos-"))
            weakref.finalize(self, shutil.rmtree, tmp_dir, True)
            self._repos_root_cache = tmp_dir
            return tmp_dir
        db_file = Path(getattr(self, "db_path")).resolve()
        root_dir = db_file.parent / "repos"
        self._repos_root_cache = root_dir
        return root_dir

    def get_bare_repo_dir(self, project_id: int, repo_slug: str) -> Path:
        slug = _clean_repo_slug(repo_slug)
        return self._get_repos_root() / str(project_id) / f"{slug}.git"

    def _row_to_git_repo(self, row: sqlite3.Row) -> dict[str, Any]:
        project_slug = str(row["project_slug"])
        slug = str(row["slug"])
        git_path = f"/git/{project_slug}/{slug}.git"
        return {
            "id": int(row["id"]),
            "project_id": int(row["project_id"]),
            "project_slug": project_slug,
            "slug": slug,
            "title": str(row["title"]),
            "description": str(row["description"]),
            "default_branch": str(row["default_branch"]),
            "head_commit": str(row["head_commit"]),
            "short_commit": str(row["head_commit"])[:10] if row["head_commit"] else "",
            "asset_id": row["asset_id"],
            "git_path": git_path,
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "last_pushed_at": row["last_pushed_at"],
            "last_pushed_by": str(row["last_pushed_by"]),
        }

    def create_git_repo(
        self,
        project_id: int,
        *,
        slug: str,
        title: str = "",
        description: str = "",
        default_branch: str = "main",
        created_by: str = "agent",
    ) -> dict[str, Any]:
        cleaned_slug = _clean_repo_slug(slug)
        cleaned_title = (title or "").strip()[:120] or cleaned_slug
        cleaned_desc = str(description or "").strip()[:2000]
        cleaned_branch = _clean_branch_name(default_branch)
        actor = (created_by or "agent").strip() or "agent"
        now = _utc_now()

        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            proj = conn.execute(
                "SELECT id, slug FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"项目不存在: {project_id}")
            project_slug = str(proj["slug"])
            dup = conn.execute(
                "SELECT id FROM git_repos WHERE project_id = ? AND slug = ?",
                (project_id, cleaned_slug),
            ).fetchone()
            if dup is not None:
                raise ConflictError(f"该项目已存在同名托管仓库: {cleaned_slug}")

        repo_dir = self.get_bare_repo_dir(project_id, cleaned_slug)
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)
        _init_bare_repo(repo_dir, cleaned_branch)

        git_path = f"/git/{project_slug}/{cleaned_slug}.git"
        asset_id: int | None = None
        try:
            # 自动联动资产库（数据与模型 -> 代码仓库）
            asset = self.create_asset(  # type: ignore[attr-defined]
                project_id,
                kind="repo",
                name=cleaned_title,
                version=cleaned_branch,
                status="ready",
                storage_uri=git_path,
                description=cleaned_desc or f"Research Hub 内置托管 Git 仓库（{git_path}）",
                metadata={
                    "hosted": True,
                    "repo_slug": cleaned_slug,
                    "git_path": git_path,
                },
                created_by=actor,
            )
            asset_id = int(asset["id"])

            with self._connection(write=True) as conn:  # type: ignore[attr-defined]
                cur = conn.execute(
                    """
                    INSERT INTO git_repos (
                        project_id, slug, title, description, default_branch,
                        head_commit, asset_id, created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        cleaned_slug,
                        cleaned_title,
                        cleaned_desc,
                        cleaned_branch,
                        asset_id,
                        actor,
                        now,
                        now,
                    ),
                )
                repo_id = int(cur.lastrowid)
                row = conn.execute(
                    f"{self._REPO_SELECT_SQL} WHERE gr.id = ?", (repo_id,)
                ).fetchone()
            assert row is not None
            return self._row_to_git_repo(row)
        except Exception:
            shutil.rmtree(repo_dir, ignore_errors=True)
            if asset_id is not None:
                try:
                    self.delete_asset(asset_id)  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
            raise

    def list_git_repos(self, project_id: int) -> list[dict[str, Any]]:
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"{self._REPO_SELECT_SQL} WHERE gr.project_id = ? ORDER BY gr.id DESC",
                (project_id,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            item = self._row_to_git_repo(r)
            repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
            branches = _inspect_bare_branches(repo_dir)
            item["branch_count"] = len(branches)
            item["branches"] = [b["name"] for b in branches[:10]]
            item["is_empty"] = len(branches) == 0
            items.append(item)
        return items

    def get_git_repo_by_slug(
        self, project_slug: str, repo_slug: str
    ) -> dict[str, Any] | None:
        try:
            cleaned = _clean_repo_slug(repo_slug)
        except ValueError:
            return None
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                f"{self._REPO_SELECT_SQL} WHERE p.slug = ? AND gr.slug = ?",
                (project_slug, cleaned),
            ).fetchone()
        if row is None:
            return None
        item = self._row_to_git_repo(row)
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        branches = _inspect_bare_branches(repo_dir)
        item["branch_count"] = len(branches)
        item["is_empty"] = len(branches) == 0
        return item

    def sync_git_repo_after_push(
        self, repo_id: int, *, pushed_by: str = ""
    ) -> dict[str, Any]:
        """git-receive-pack 成功后同步默认分支、最新 HEAD 提交哈希与联动资产卡片。"""
        with self._connection(write=False) as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                f"{self._REPO_SELECT_SQL} WHERE gr.id = ?", (repo_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"托管仓库不存在: {repo_id}")
        item = self._row_to_git_repo(row)
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        branches = _inspect_bare_branches(repo_dir)

        default_branch = item["default_branch"]
        head_commit = ""
        if branches:
            matched = next((b for b in branches if b["name"] == default_branch), None)
            if matched is None:
                # 首次推送分支名与初始 default_branch 不同（如推了 master）：自动把 HEAD 指向刚推上的分支
                chosen = branches[0]
                default_branch = str(chosen["name"])
                head_commit = str(chosen["commit"])
                _run_git(
                    repo_dir,
                    ["symbolic-ref", "HEAD", f"refs/heads/{default_branch}"],
                    check=False,
                )
            else:
                head_commit = str(matched["commit"])

        now = _utc_now()
        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            conn.execute(
                """
                UPDATE git_repos
                SET default_branch = ?, head_commit = ?,
                    last_pushed_at = ?, last_pushed_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (default_branch, head_commit, now, pushed_by, now, repo_id),
            )
            updated_row = conn.execute(
                f"{self._REPO_SELECT_SQL} WHERE gr.id = ?", (repo_id,)
            ).fetchone()
        assert updated_row is not None
        updated = self._row_to_git_repo(updated_row)

        if updated.get("asset_id"):
            try:
                self.update_asset(  # type: ignore[attr-defined]
                    int(updated["asset_id"]),
                    version=default_branch,
                    sha256_or_commit=head_commit,
                    status="ready",
                )
            except Exception:  # noqa: BLE001
                pass
        return updated

    def delete_git_repo(
        self,
        project_slug: str,
        repo_slug: str,
        *,
        actor_username: str = "",
        is_admin: bool = False,
    ) -> dict[str, Any]:
        item = self.get_git_repo_by_slug(project_slug, repo_slug)
        if item is None:
            raise NotFoundError(f"托管仓库不存在: {project_slug}/{repo_slug}")
        if not is_admin and item["created_by"] != actor_username:
            raise ForbiddenError("只有仓库创建者或管理员可以删除托管仓库")

        with self._connection(write=True) as conn:  # type: ignore[attr-defined]
            conn.execute("DELETE FROM git_repos WHERE id = ?", (item["id"],))

        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)
        if item.get("asset_id"):
            try:
                self.delete_asset(int(item["asset_id"]))  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
        return {
            "deleted": True,
            "id": item["id"],
            "project_id": item["project_id"],
            "project_slug": item["project_slug"],
            "slug": item["slug"],
        }

    # ---------- 只读代码/分支/提交浏览器 ----------

    def git_list_branches(self, project_slug: str, repo_slug: str) -> list[dict[str, Any]]:
        item = self.get_git_repo_by_slug(project_slug, repo_slug)
        if item is None:
            raise NotFoundError(f"托管仓库不存在: {project_slug}/{repo_slug}")
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        return _inspect_bare_branches(repo_dir)

    def git_list_commits(
        self,
        project_slug: str,
        repo_slug: str,
        *,
        ref: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        item = self.get_git_repo_by_slug(project_slug, repo_slug)
        if item is None:
            raise NotFoundError(f"托管仓库不存在: {project_slug}/{repo_slug}")
        capped = max(1, min(int(limit), 100))
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        target_ref = _resolve_target_ref(repo_dir, ref)
        if target_ref is None:
            return {"ref": item["default_branch"], "commits": []}

        fmt = "%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%b%x1e"
        proc = _run_git(
            repo_dir,
            ["log", f"-n{capped}", f"--format={fmt}", target_ref, "--"],
            check=False,
        )
        commits: list[dict[str, Any]] = []
        if proc.returncode == 0:
            raw = proc.stdout.decode("utf-8", errors="replace")
            for rec in raw.split("\x1e"):
                rec = rec.strip()
                if not rec:
                    continue
                parts = rec.split("\x1f")
                if len(parts) < 6:
                    continue
                commits.append(
                    {
                        "hash": parts[0],
                        "short_hash": parts[1],
                        "author_name": parts[2],
                        "author_email": parts[3],
                        "authored_at": parts[4],
                        "subject": parts[5],
                        "body": parts[6].strip() if len(parts) > 6 else "",
                    }
                )
        return {"ref": target_ref, "commits": commits}

    def git_get_commit_detail(
        self, project_slug: str, repo_slug: str, commit_hash: str
    ) -> dict[str, Any]:
        item = self.get_git_repo_by_slug(project_slug, repo_slug)
        if item is None:
            raise NotFoundError(f"托管仓库不存在: {project_slug}/{repo_slug}")
        cleaned = (commit_hash or "").strip()
        if not _COMMIT_HASH_RE.match(cleaned):
            raise ValueError(f"非法 commit hash: {commit_hash!r}")
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        fmt = "%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%b"
        meta_proc = _run_git(
            repo_dir, ["show", "-s", f"--format={fmt}", cleaned], check=False
        )
        if meta_proc.returncode != 0:
            raise NotFoundError(f"提交不存在: {cleaned}")
        parts = meta_proc.stdout.decode("utf-8", errors="replace").split("\x1f")
        stat_proc = _run_git(
            repo_dir, ["show", "--stat", "--format=", cleaned], check=False
        )
        raw_diff, truncated = _run_git_stdout_limited(
            repo_dir, ["show", "--patch", "--format=", cleaned], max_bytes=MAX_DIFF_VIEW_BYTES
        )
        return {
            "hash": parts[0].strip(),
            "short_hash": parts[1].strip() if len(parts) > 1 else cleaned[:10],
            "author_name": parts[2].strip() if len(parts) > 2 else "",
            "author_email": parts[3].strip() if len(parts) > 3 else "",
            "authored_at": parts[4].strip() if len(parts) > 4 else "",
            "subject": parts[5].strip() if len(parts) > 5 else "",
            "body": parts[6].strip() if len(parts) > 6 else "",
            "stats": stat_proc.stdout.decode("utf-8", errors="replace").strip(),
            "diff": raw_diff.decode("utf-8", errors="replace"),
            "diff_truncated": truncated,
        }

    def git_list_tree(
        self,
        project_slug: str,
        repo_slug: str,
        *,
        ref: str | None = None,
        path: str = "",
    ) -> dict[str, Any]:
        item = self.get_git_repo_by_slug(project_slug, repo_slug)
        if item is None:
            raise NotFoundError(f"托管仓库不存在: {project_slug}/{repo_slug}")
        clean_path = _clean_git_path(path)
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        target_ref = _resolve_target_ref(repo_dir, ref)
        if target_ref is None:
            return {"ref": item["default_branch"], "path": clean_path, "entries": []}

        spec = f"{target_ref}:{clean_path}" if clean_path else target_ref
        proc = _run_git(repo_dir, ["ls-tree", "-l", spec], check=False)
        if proc.returncode != 0:
            raise NotFoundError(f"目录不存在: {clean_path or '/'}")

        entries: list[dict[str, Any]] = []
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            if "\t" not in line:
                continue
            head_part, name = line.split("\t", 1)
            cols = head_part.split()
            if len(cols) < 4:
                continue
            mode, obj_type, obj_hash, raw_size = cols[0], cols[1], cols[2], cols[3]
            size = int(raw_size) if raw_size.isdigit() else None
            entry_path = f"{clean_path}/{name}" if clean_path else name
            entries.append(
                {
                    "name": name,
                    "path": entry_path,
                    "type": obj_type,
                    "mode": mode,
                    "hash": obj_hash,
                    "size": size,
                }
            )
        entries.sort(key=lambda e: (0 if e["type"] == "tree" else 1, e["name"].lower()))
        return {"ref": target_ref, "path": clean_path, "entries": entries}

    def git_get_blob(
        self,
        project_slug: str,
        repo_slug: str,
        *,
        path: str,
        ref: str | None = None,
    ) -> dict[str, Any]:
        item = self.get_git_repo_by_slug(project_slug, repo_slug)
        if item is None:
            raise NotFoundError(f"托管仓库不存在: {project_slug}/{repo_slug}")
        clean_path = _clean_git_path(path)
        if not clean_path:
            raise ValueError("文件路径 path 不能为空")
        repo_dir = self.get_bare_repo_dir(int(item["project_id"]), item["slug"])
        target_ref = _resolve_target_ref(repo_dir, ref)
        if target_ref is None:
            raise NotFoundError("仓库尚未有任何提交")

        spec = f"{target_ref}:{clean_path}"
        type_proc = _run_git(repo_dir, ["cat-file", "-t", spec], check=False)
        if type_proc.returncode != 0 or type_proc.stdout.decode("utf-8", errors="replace").strip() != "blob":
            raise NotFoundError(f"文件不存在: {clean_path}")

        size_proc = _run_git(repo_dir, ["cat-file", "-s", spec], check=False)
        try:
            total_size = int(size_proc.stdout.decode("utf-8", errors="replace").strip())
        except ValueError:
            total_size = -1

        raw, truncated = _run_git_stdout_limited(
            repo_dir, ["cat-file", "blob", spec], max_bytes=MAX_BLOB_VIEW_BYTES
        )
        if total_size < 0:
            total_size = len(raw)
        sample = raw[:8192]
        is_binary = b"\x00" in sample
        if is_binary:
            return {
                "ref": target_ref,
                "path": clean_path,
                "size": total_size,
                "is_binary": True,
                "truncated": False,
                "content": "",
            }
        truncated = truncated or (total_size > MAX_BLOB_VIEW_BYTES)
        content_bytes = raw[:MAX_BLOB_VIEW_BYTES] if truncated else raw
        return {
            "ref": target_ref,
            "path": clean_path,
            "size": total_size,
            "is_binary": False,
            "truncated": truncated,
            "content": content_bytes.decode("utf-8", errors="replace"),
        }
