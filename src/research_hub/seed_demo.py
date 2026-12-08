"""通用 AI4S 演示项目幂等导入脚本（`rh init --demo` 使用，零私有耦合）。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import HubDB

DEMO_PROJECT_SLUG = "llm-scaling-demo"


def seed_demo(db: HubDB) -> dict[str, Any]:
    """幂等导入通用语言模型 Scaling 消融示例项目，帮助新用户 10 秒体验全套科研协作功能。"""
    existing = db.get_project_by_slug(DEMO_PROJECT_SLUG)
    if existing is not None:
        return {"project_id": int(existing["id"]), "project_slug": DEMO_PROJECT_SLUG, "created": False}

    proj = db.create_project(
        DEMO_PROJECT_SLUG,
        "Mini-LM 架构消融演示项目",
        description="面向新用户的通用 AI4S 多 Agent 协作演示：涵盖研究宪章、可证伪假设、谱系实验树与阶段闸门。",
    )
    pid = proj["id"]

    db.upsert_doc(
        pid,
        slug="program",
        title="研究宪章（Program Charter）· Mini-LM 效率优化",
        content_md=(
            "# 研究目标\n\n"
            "在固定 1B Token 预算下，评估 RMSNorm + RoPE + SwiGLU 相对标准 GPT-2 基线的验证集困惑度（val_ppl）收益。\n\n"
            "## 约束红线\n"
            "- 所有对照臂必须使用同一随机种子（seed=42）与同一冻结验证集；\n"
            "- 任何进入主干的改动必须附带 `git_commit` 与显著性区间。\n"
        ),
        updated_by="admin",
    )

    rq = db.create_rq(
        pid,
        code="RQ-1",
        title="现代 Transformer 归一化与激活组件在小预算下的 Scaling 净收益",
        description="分离 RMSNorm、RoPE 与 SwiGLU 的独立贡献并验证吞吐开销。",
        status="active",
        created_by="admin",
    )
    hyp = db.create_hypothesis(
        pid,
        rq["id"],
        code="H-1.1",
        statement="SwiGLU + RoPE 在等参数量与等 Token 预算下，可使 val_loss 下降 >= 0.04 nats 且吞吐退化不超过 5%。",
        prediction="val_loss <= 3.12 且 tokens_per_sec >= 95% baseline",
        falsification_criteria="若 3 组独立种子均值改善 < 0.02 nats 或吞吐下降 > 10%，则证伪放弃。",
        confidence=75,
        updated_by="admin",
    )

    db.create_checkpoint(
        pid,
        code="CP-1",
        title="基线复现与单变量消融验收闸门",
        stage="阶段一 · Baseline & Ablation",
        description="确认基线零泄漏、吞吐可复现并由人类 PI 拍板下一阶段 10B 扩规模方向。",
        status="awaiting_signoff",
        gate_criteria=[
            {"item": "基线训练曲线平滑收敛且可复现", "passed": True, "evidence_ref": "Run #1"},
            {"item": "RoPE + SwiGLU 双变量消融完成", "passed": True, "evidence_ref": "Run #2/#3"},
            {"item": "人类 PI 确认进入 10B 扩规模训练", "passed": False, "evidence_ref": ""},
        ],
        linked_rq_ids=[rq["id"]],
        created_by="admin",
    )

    r1 = db.create_run(
        pid,
        name="baseline-gpt2-125m-s42",
        exp_group="baseline",
        hypothesis_id=hyp["id"],
        config={"d_model": 768, "n_layers": 12, "lr": 3e-4, "act": "gelu"},
        status="succeeded",
        metrics={"val_loss": 3.182, "val_ppl": 24.10, "tokens_per_sec": 42500},
        seed=42,
        verdict="keep",
        verdict_reason="干净基线，作为后续所有消融的父节点",
        created_by="admin",
    )
    r2 = db.create_run(
        pid,
        name="ablation-rope-125m-s42",
        exp_group="ablation",
        hypothesis_id=hyp["id"],
        parent_run_id=r1["id"],
        delta_summary="仅将绝对位置编码替换为 RoPE",
        config={"d_model": 768, "n_layers": 12, "lr": 3e-4, "act": "gelu", "pos": "rope"},
        status="succeeded",
        metrics={"val_loss": 3.141, "val_ppl": 23.13, "tokens_per_sec": 41900},
        seed=42,
        verdict="keep",
        verdict_reason="val_loss 稳定下降 0.041 nats，吞吐几乎持平 (-1.4%)",
        created_by="admin",
    )
    r3 = db.create_run(
        pid,
        name="ablation-rope-swiglu-125m-s42",
        exp_group="ablation",
        hypothesis_id=hyp["id"],
        parent_run_id=r2["id"],
        delta_summary="在 RoPE 基础上叠加 SwiGLU 门控前馈",
        config={"d_model": 768, "n_layers": 12, "lr": 3e-4, "act": "swiglu", "pos": "rope"},
        status="succeeded",
        metrics={"val_loss": 3.098, "val_ppl": 22.15, "tokens_per_sec": 40800},
        seed=42,
        verdict="keep",
        verdict_reason="累计降 0.084 nats，吞吐 -4.0% 在 5% 红线内，通过 H-1.1 检验",
        created_by="admin",
    )

    for run_id, start_loss, end_loss in (
        (r1["id"], 4.45, 3.182),
        (r2["id"], 4.42, 3.141),
        (r3["id"], 4.38, 3.098),
    ):
        pts = []
        for idx in range(1, 11):
            frac = idx / 10.0
            loss = round(start_loss - (start_loss - end_loss) * (frac**0.65), 4)
            pts.append({"step": idx * 1000, "metrics": {"val_loss": loss}})
        db.log_run_metrics(run_id, pts, sync_latest_summary=False)

    db.create_finding(
        pid,
        title="RoPE + SwiGLU 在 1B Token 预算下累计降低 0.084 nats（吞吐仅降 4.0%）",
        summary_md="同种子 s42 对照显示 RoPE 贡献 -0.041 nats，叠加 SwiGLU 再降 -0.043 nats，已达到 H-1.1 预设阈值。",
        rq_id=rq["id"],
        source_ref=f"Runs #{r1['id']}-#{r3['id']}",
        tags=["scaling", "ablation"],
        author="admin",
    )
    db.create_task(
        pid,
        title="补跑 s43 / s44 双随机种子确证区间",
        description="复核 H-1.1 在多种子下的稳定性，完成后更新 CP-1 验收证据。",
        rq_id=rq["id"],
        priority="p0",
        files=["train.py", "configs/ablation.yaml"],
        created_by="admin",
    )

    db.create_asset(
        pid,
        kind="dataset",
        name="mini-lm-corpus-1b",
        version="v1",
        status="ready",
        size_human="4.2 GB",
        storage_uri="data/mini-lm-corpus-1b",
        description="1B Token 公开预训练与冻结验证分片",
        created_by="admin",
    )
    db.create_asset(
        pid,
        kind="weight",
        name="ablation-rope-swiglu-best",
        version="s42",
        status="best",
        size_human="480 MB",
        storage_uri="checkpoints/ablation-rope-swiglu-125m-s42.pt",
        source_run_id=r3["id"],
        description="RoPE + SwiGLU 消融最佳验证权重",
        created_by="admin",
    )

    return {"project_id": int(pid), "project_slug": DEMO_PROJECT_SLUG, "created": True}
