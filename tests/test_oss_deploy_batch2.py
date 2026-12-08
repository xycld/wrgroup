"""批次 2 一键部署 CLI（init / backup / restore）、Demo Seed 与通用字段回归测试。"""

from __future__ import annotations

import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_hub import cli, cli_ops
from research_hub.app import create_app
from research_hub.db import HubDB, _is_lower_better
from research_hub.seed_demo import DEMO_PROJECT_SLUG, seed_demo

ROOT_TOKEN = "rh-batch2-root-secret-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ROOT_TOKEN}"}


def test_rh_init_with_demo_and_idempotency(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tmp_path / "hubdata"
    rc = cli.main(["init", "--data-dir", str(data_dir), "--demo"])
    assert rc == 0
    assert (data_dir / "hub.sqlite3").is_file()
    assert (data_dir / "service-token").is_file()
    out = capsys.readouterr().out
    assert DEMO_PROJECT_SLUG in out

    # 幂等重跑不报错、不重复建记录
    db = HubDB(data_dir / "hub.sqlite3")
    again = seed_demo(db)
    assert again["created"] is False
    proj = db.get_project_by_slug(DEMO_PROJECT_SLUG)
    assert proj is not None
    runs = db.list_runs(proj["id"])
    assert len(runs) == 3
    assert runs[1]["parent_run_id"] == runs[0]["id"]


def test_rh_backup_and_restore_roundtrip_and_path_traversal_guard(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_data"
    assert cli.main(["init", "--data-dir", str(src_dir), "--project", "alpha"]) == 0
    (src_dir / "media").mkdir(parents=True, exist_ok=True)
    (src_dir / "media" / "plot.png").write_bytes(b"PNGDATA")

    archive = tmp_path / "backups" / "snap.tar.gz"
    assert cli.main(["backup", str(archive), "--data-dir", str(src_dir)]) == 0
    assert archive.is_file()

    # 恢复到全新目录
    dst_dir = tmp_path / "dst_data"
    assert cli.main(["restore", str(archive), "--data-dir", str(dst_dir)]) == 0
    db = HubDB(dst_dir / "hub.sqlite3")
    assert db.get_project_by_slug("alpha") is not None
    assert (dst_dir / "media" / "plot.png").read_bytes() == b"PNGDATA"

    # 目标目录已有数据库且不加 --force 时拒绝覆盖
    with pytest.raises(FileExistsError):
        cli_ops.restore_data_dir(archive, dst_dir, force=False)
    # 显式 --force 可覆盖
    cli_ops.restore_data_dir(archive, dst_dir, force=True)

    # 恶意路径穿越备份包必须被拦截
    evil_arc = tmp_path / "evil.tar.gz"
    dummy = tmp_path / "x"
    dummy.write_text("pwn", encoding="utf-8")
    with tarfile.open(evil_arc, "w:gz") as tf:
        tf.add(dummy, arcname="../escaped.txt")
    with pytest.raises(ValueError, match="不安全"):
        cli_ops.restore_data_dir(evil_arc, tmp_path / "evil_dst", force=True)


def test_external_job_id_alias_and_custom_lower_metric_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(db_path=tmp_path / "gen.sqlite3", token=ROOT_TOKEN, static_dir=tmp_path)
    db = app.state.get_db()
    db.create_project("demo", "Demo")

    with TestClient(app) as client:
        r = client.post(
            "/api/projects/demo/runs",
            json={"name": "slurm-run", "external_job_id": 4242},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 201
        data = r.json()
        assert data["external_job_id"] == 4242
        assert data["gpuhub_job_id"] == 4242

        u = client.patch(
            f"/api/runs/{data['id']}",
            json={"external_job_id": 5151},
            headers=ADMIN_HEADERS,
        )
        assert u.status_code == 200
        assert u.json()["external_job_id"] == 5151
        assert u.json()["gpuhub_job_id"] == 5151

    monkeypatch.setenv("RESEARCH_HUB_LOWER_IS_BETTER_TOKENS", "rmsd,energy_gap")
    assert _is_lower_better("ligand_rmsd_angstrom") is True
    assert _is_lower_better("energy_gap_ev") is True
    assert _is_lower_better("val_accuracy") is False
