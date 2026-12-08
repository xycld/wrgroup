"""v0.6a（CONTRACT.md 第 10 节）老库无损迁移：v0.3 老库直接被新代码打开，旧数据零丢失、新表幂等创建。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from research_hub.db import HubDB
from test_api import _make_v03_legacy_db

NEW_TABLES = {"team_agents", "chat_channels", "chat_messages", "assets"}


def _table_counts(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(path)
    try:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {n: conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in names}
    finally:
        conn.close()


def test_v03_legacy_db_migrates_to_v06_without_data_loss(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.sqlite3"
    _make_v03_legacy_db(db_file)
    before = _table_counts(db_file)
    assert not NEW_TABLES & set(before)

    db = HubDB(db_file)
    after = _table_counts(db_file)
    assert NEW_TABLES <= set(after)
    for table, count in before.items():
        assert after[table] == count, table

    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()

    # 老项目按需补默认总群，幂等
    for project in db.list_projects():
        first = db.ensure_general_channel(project["id"])
        again = db.ensure_general_channel(project["id"])
        assert first["slug"] == "general" and first["id"] == again["id"]
        assert first["kind"] == "group"

    # 新项目创建即带总群；重复打开库幂等
    proj = db.create_project("v06-new", "新项目")
    assert db.ensure_general_channel(proj["id"])["name"].startswith("总群")
    HubDB(db_file)
    conn = sqlite3.connect(db_file)
    try:
        general = conn.execute("SELECT COUNT(*) FROM chat_channels WHERE slug = 'general'").fetchone()[0]
    finally:
        conn.close()
    assert general == len(db.list_projects())
