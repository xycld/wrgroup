"""Research Hub Pydantic 数据模型与状态枚举定义。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

RQStatus = Literal["open", "active", "answered", "parked"]
HypothesisStatus = Literal["open", "testing", "supported", "refuted", "inconclusive"]
RunStatus = Literal["planned", "queued", "running", "succeeded", "failed"]
TaskStatus = Literal["todo", "doing", "review", "done", "blocked"]
TaskPriority = Literal["p0", "p1", "p2"]
CommentStatus = Literal["open", "resolved"]
FeedbackSeverity = Literal["blocker", "bug", "ux", "feature"]
FeedbackStatus = Literal["open", "fixing", "fixed", "wontfix"]
UserRole = Literal["admin", "member", "agent"]
CheckpointStatus = Literal["upcoming", "active", "awaiting_signoff", "passed", "pivoted"]
SignoffStatus = Literal["passed", "pivoted"]
RunVerdict = Literal["pending", "keep", "discard", "crash", "inconclusive"]
FindingKind = Literal["observation", "postmortem", "pivot", "literature"]

VALID_RQ_STATUSES: frozenset[str] = frozenset({"open", "active", "answered", "parked"})
VALID_HYPOTHESIS_STATUSES: frozenset[str] = frozenset(
    {"open", "testing", "supported", "refuted", "inconclusive"}
)
VALID_RUN_STATUSES: frozenset[str] = frozenset(
    {"planned", "queued", "running", "succeeded", "failed"}
)
VALID_TASK_STATUSES: frozenset[str] = frozenset(
    {"todo", "doing", "review", "done", "blocked"}
)
VALID_TASK_PRIORITIES: frozenset[str] = frozenset({"p0", "p1", "p2"})
VALID_COMMENT_STATUSES: frozenset[str] = frozenset({"open", "resolved"})
VALID_FEEDBACK_SEVERITIES: frozenset[str] = frozenset(
    {"blocker", "bug", "ux", "feature"}
)
VALID_FEEDBACK_STATUSES: frozenset[str] = frozenset(
    {"open", "fixing", "fixed", "wontfix"}
)
VALID_USER_ROLES: frozenset[str] = frozenset({"admin", "member", "agent"})
VALID_CHECKPOINT_STATUSES: frozenset[str] = frozenset(
    {"upcoming", "active", "awaiting_signoff", "passed", "pivoted"}
)
VALID_SIGNOFF_STATUSES: frozenset[str] = frozenset({"passed", "pivoted"})
VALID_RUN_VERDICTS: frozenset[str] = frozenset(
    {"pending", "keep", "discard", "crash", "inconclusive"}
)
VALID_FINDING_KINDS: frozenset[str] = frozenset(
    {"observation", "postmortem", "pivot", "literature"}
)
USERNAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"

MetricValue = float | int | str


# ---------- Projects ----------


class ProjectCreate(BaseModel):
    slug: str = Field(..., min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    name: str = Field(..., min_length=1, max_length=256)
    description: str = ""
    repo_path: str = ""


class ProjectOut(BaseModel):
    id: int
    slug: str
    name: str
    description: str
    repo_path: str
    created_at: str


# ---------- Research Questions & Hypotheses ----------


class RQCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=512)
    description: str = ""
    status: RQStatus = "open"
    created_by: str = ""


class RQUpdate(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=512)
    description: str | None = None
    status: RQStatus | None = None


class HypothesisCreate(BaseModel):
    rq_id: int
    code: str = Field(..., min_length=1, max_length=64)
    statement: str = Field(..., min_length=1)
    prediction: str = ""
    status: HypothesisStatus = "open"
    evidence_summary: str = ""
    evidence_run_ids: list[int] = Field(default_factory=list)
    updated_by: str = ""
    falsification_criteria: str = ""
    confidence: int = 50
    critique: str = ""


class HypothesisUpdate(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=64)
    statement: str | None = Field(default=None, min_length=1)
    prediction: str | None = None
    status: HypothesisStatus | None = None
    evidence_summary: str | None = None
    evidence_run_ids: list[int] | None = None
    updated_by: str | None = None
    falsification_criteria: str | None = None
    confidence: int | None = None
    critique: str | None = None


class HypothesisOut(BaseModel):
    id: int
    project_id: int
    rq_id: int
    code: str
    statement: str
    prediction: str
    status: HypothesisStatus
    evidence_summary: str
    evidence_run_ids: list[int]
    updated_by: str
    falsification_criteria: str = ""
    confidence: int = 50
    critique: str = ""
    created_at: str
    updated_at: str


class RQOut(BaseModel):
    id: int
    project_id: int
    code: str
    title: str
    description: str
    status: RQStatus
    created_by: str
    created_at: str
    updated_at: str
    hypotheses: list[HypothesisOut] = Field(default_factory=list)


# ---------- Experiment Runs ----------


class RunCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=256)
    exp_group: str = ""
    hypothesis_id: int | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    git_commit: str = ""
    gpuhub_job_id: int | None = None
    external_job_id: int | None = None
    status: RunStatus = "planned"
    metrics: dict[str, MetricValue] = Field(default_factory=dict)
    artifact_paths: list[str] = Field(default_factory=list)
    notes: str = ""
    created_by: str = ""
    parent_run_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    delta_summary: str = ""
    seed: int | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    verdict: RunVerdict = "pending"
    verdict_reason: str = ""


class RunUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=256)
    exp_group: str | None = None
    hypothesis_id: int | None = None
    config: dict[str, Any] | None = None
    git_commit: str | None = None
    gpuhub_job_id: int | None = None
    external_job_id: int | None = None
    status: RunStatus | None = None
    metrics: dict[str, MetricValue] | None = None
    merge_metrics: bool = True
    artifact_paths: list[str] | None = None
    notes: str | None = None
    parent_run_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    delta_summary: str | None = None
    seed: int | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    verdict: RunVerdict | None = None
    verdict_reason: str | None = None


class RunOut(BaseModel):
    id: int
    project_id: int
    hypothesis_id: int | None
    name: str
    exp_group: str
    config: dict[str, Any]
    git_commit: str
    gpuhub_job_id: int | None
    external_job_id: int | None = None
    status: RunStatus
    metrics: dict[str, MetricValue]
    artifact_paths: list[str]
    notes: str
    created_by: str
    parent_run_id: int | None = None
    delta_summary: str = ""
    seed: int | None = None
    verdict: RunVerdict = "pending"
    verdict_reason: str = ""
    created_at: str
    updated_at: str


# ---------- Tasks ----------


class TaskCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=512)
    description: str = ""
    rq_id: int | None = None
    priority: TaskPriority = "p1"
    assignee: str = ""
    reviewer: str = ""
    files: list[str] = Field(default_factory=list)
    depends_on: list[int] = Field(default_factory=list)
    created_by: str = ""
    status: TaskStatus = "todo"


class TaskClaimRequest(BaseModel):
    assignee: str = Field(default="", max_length=128)


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=512)
    description: str | None = None
    rq_id: int | None = None
    status: TaskStatus | None = None
    priority: TaskPriority | None = None
    assignee: str | None = None
    reviewer: str | None = None
    files: list[str] | None = None
    depends_on: list[int] | None = None
    review_note: str | None = None


class TaskOut(BaseModel):
    id: int
    project_id: int
    rq_id: int | None
    title: str
    description: str
    status: TaskStatus
    priority: TaskPriority
    assignee: str
    reviewer: str
    files: list[str]
    depends_on: list[int]
    review_note: str
    created_by: str
    created_at: str
    updated_at: str
    is_blocked: bool
    unmet_deps: list[int]


# ---------- Docs & Comments ----------


class DocUpsert(BaseModel):
    title: str = Field(..., min_length=1, max_length=512)
    content_md: str = ""
    expected_version: int | None = None
    updated_by: str = ""


class DocCommentCreate(BaseModel):
    body: str = Field(..., min_length=1)
    author: str = Field(default="", max_length=128)
    anchor_quote: str = ""


class DocCommentUpdate(BaseModel):
    status: CommentStatus


class DocCommentOut(BaseModel):
    id: int
    doc_id: int
    anchor_quote: str
    body: str
    author: str
    status: CommentStatus
    created_at: str
    resolved_at: str | None


class DocOut(BaseModel):
    id: int
    project_id: int
    slug: str
    title: str
    content_md: str
    version: int
    updated_by: str
    created_at: str
    updated_at: str
    comments: list[DocCommentOut] = Field(default_factory=list)


# ---------- Findings ----------


class FindingCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=512)
    summary_md: str = Field(..., min_length=1)
    author: str = Field(default="", max_length=128)
    rq_id: int | None = None
    source_ref: str = ""
    tags: list[str] = Field(default_factory=list)
    kind: FindingKind = "observation"


class FindingUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=512)
    summary_md: str | None = Field(default=None, min_length=1)
    rq_id: int | None = None
    source_ref: str | None = None
    tags: list[str] | None = None
    kind: FindingKind | None = None


class FindingOut(BaseModel):
    id: int
    project_id: int
    rq_id: int | None
    title: str
    summary_md: str
    source_ref: str
    tags: list[str]
    kind: FindingKind = "observation"
    author: str
    created_at: str


# ---------- Checkpoints（科研阶段闸门） ----------


class GateCriterion(BaseModel):
    id: str = ""
    item: str = Field(..., min_length=1)
    passed: bool = False
    evidence_ref: str = ""


class CheckpointCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=512)
    stage: str = ""
    description: str = ""
    gate_criteria: list[GateCriterion] = Field(default_factory=list)
    status: CheckpointStatus = "upcoming"
    linked_rq_ids: list[int] = Field(default_factory=list)
    linked_run_ids: list[int] = Field(default_factory=list)
    created_by: str = ""


class CheckpointUpdate(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=512)
    stage: str | None = None
    description: str | None = None
    gate_criteria: list[GateCriterion] | None = None
    status: CheckpointStatus | None = None
    decision_note: str | None = None
    linked_rq_ids: list[int] | None = None
    linked_run_ids: list[int] | None = None


class CheckpointSignoff(BaseModel):
    status: SignoffStatus
    decision_note: str = ""
    signed_off_by: str = ""


class CheckpointOut(BaseModel):
    id: int
    project_id: int
    code: str
    title: str
    stage: str
    description: str
    gate_criteria: list[GateCriterion]
    status: CheckpointStatus
    decision_note: str
    signed_off_by: str
    signed_off_at: str | None
    linked_rq_ids: list[int]
    linked_run_ids: list[int]
    created_by: str
    created_at: str
    updated_at: str
    passed_count: int
    total_count: int


# ---------- Tool Feedback ----------


class FeedbackCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=512)
    tool_name: str = ""
    description: str = ""
    severity: FeedbackSeverity = "bug"
    repro_payload: dict[str, Any] | None = None
    reporter: str = ""
    project_slug: str = ""


class FeedbackUpdate(BaseModel):
    status: FeedbackStatus | None = None
    assigned_to: str | None = None
    fix_commit: str | None = None
    resolution_note: str | None = None
    severity: FeedbackSeverity | None = None
    title: str | None = Field(default=None, min_length=1, max_length=512)
    description: str | None = None


class FeedbackOut(BaseModel):
    id: int
    project_slug: str
    tool_name: str
    severity: FeedbackSeverity
    title: str
    description: str
    repro_payload: dict[str, Any]
    reporter: str
    status: FeedbackStatus
    assigned_to: str
    fix_commit: str
    resolution_note: str
    created_at: str
    updated_at: str
    resolved_at: str | None


# ---------- Users & Personal API Tokens ----------


class AdminUserCreate(BaseModel):
    username: str = Field(..., min_length=1, max_length=64, pattern=USERNAME_PATTERN)
    display_name: str = ""
    role: UserRole = "member"
    issue_token: bool = True
    token_label: str = "default"


class AdminUserUpdate(BaseModel):
    display_name: str | None = None
    role: UserRole | None = None
    is_active: bool | None = None


class AdminTokenIssue(BaseModel):
    label: str = "default"


class TokenMetaOut(BaseModel):
    id: int
    user_id: int
    label: str
    token_prefix: str
    created_at: str
    last_used_at: str | None
    revoked_at: str | None


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    role: UserRole
    is_active: bool
    created_at: str
    tokens: list[TokenMetaOut] = Field(default_factory=list)
