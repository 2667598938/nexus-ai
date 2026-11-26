"""数据层：SQLite + SQLAlchemy 2.0。

v0.7.0（P2）新增：
- `deliveries`：消息对成员的**处理义务**，唯一键 (msg_id, recipient_id) 保证一条消息对一人只有一份义务
- `model_calls`：模型调用的**生命周期**（八状态 + 租约 + 费用预留），与 messages/actions 分离
- `schema_version` / `migration_logs`：版本化迁移与可追溯日志

迁移原则（见 docs/V0.7_05）：先做一致备份（SQLite Backup API），再迁移；
SQLite 的 DDL 在显式事务中**可以**回滚，每个迁移步骤各自成事务，失败回滚该步并记日志。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import DATA_DIR, DB_PATH, DB_URL


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:14]


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("p_"))
    name: Mapped[str] = mapped_column(String(120))
    brief: Mapped[str] = mapped_column(Text)
    constraints: Mapped[str] = mapped_column(Text, default="")
    budget_usd: Mapped[float] = mapped_column(Float, default=10.0)
    spent_usd: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_usd: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(24), default="draft")  # draft/running/paused/blocked/completed/stopped
    auto_mode: Mapped[bool] = mapped_column(Boolean, default=True)
    emergency_stop: Mapped[bool] = mapped_column(Boolean, default=False)
    memory_digest: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(24), default="")
    # v0.7：协作模式与协作深度（模式=策略，不是独立引擎，见 docs/V0.7_04 第 2 节）
    mode: Mapped[str] = mapped_column(String(16), default="controlled")  # free/controlled/autonomous
    depth_level: Mapped[str] = mapped_column(String(8), default="D0")  # D0 讨论 / D1 产出 / D2 项目
    max_depth: Mapped[int] = mapped_column(Integer, default=3)
    max_rounds: Mapped[int] = mapped_column(Integer, default=20)
    # 流水线时期项目：禁止切模式、禁止自动推进、不参与成员间投递（docs/V0.7_05 第 9 节）
    legacy_pipeline: Mapped[bool] = mapped_column(Boolean, default=False)
    workspace_id: Mapped[str] = mapped_column(String(32), default="local")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    __table_args__ = (Index("ix_projects_status", "status"),)


class Provider(Base):
    __tablename__ = "model_providers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("mp_"))
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(24))  # openai / anthropic / gemini / mock
    base_url: Mapped[str] = mapped_column(String(300))
    api_key_enc: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    models: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # {model: {"in": $/M, "out": $/M}}
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("a_"))
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(String(60))  # 历史列，保留不展示（冻结条款禁止给 AI 取人名）
    display_name: Mapped[str] = mapped_column(String(60), default="")  # v0.7：界面只读这一列，回填=role
    role: Mapped[str] = mapped_column(String(80))
    system_prompt: Mapped[str] = mapped_column(Text)
    provider_id: Mapped[str] = mapped_column(String(32), ForeignKey("model_providers.id"))
    model: Mapped[str] = mapped_column(String(80))
    tools: Mapped[list[str]] = mapped_column(JSON, default=list)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list)
    charter: Mapped[str] = mapped_column(Text, default="")
    file_scope: Mapped[list[str]] = mapped_column(JSON, default=list)
    max_calls: Mapped[int] = mapped_column(Integer, default=200)
    calls_used: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # v0.7：发言/审批策略与能力等级。
    # capability_level=speak_only 表示该模型长期不遵循结构化协议，已降级为仅发言（原因必填、可恢复）。
    speak_policy: Mapped[str] = mapped_column(String(20), default="role_relevant")
    approval_policy: Mapped[str] = mapped_column(String(20), default="high_risk_only")
    tool_scope: Mapped[list[str]] = mapped_column(JSON, default=list)
    context_policy: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    capability_level: Mapped[str] = mapped_column(String(16), default="full")  # full / speak_only
    degraded_reason: Mapped[str] = mapped_column(Text, default="")
    workspace_id: Mapped[str] = mapped_column(String(32), default="local")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SessionRow(Base):
    """频道（历史表名 conversations，类名 SessionRow 保留以兼容已有数据）。"""

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("s_"))
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    topic: Mapped[str] = mapped_column(String(300))
    mode: Mapped[str] = mapped_column(String(24), default="roundtable")
    status: Mapped[str] = mapped_column(String(24), default="open")
    # v0.7：频道语义（公开主频道 / 专题子会话）
    kind: Mapped[str] = mapped_column(String(16), default="public")  # public/topic
    title: Mapped[str] = mapped_column(String(300), default="")
    participants: Mapped[list[str]] = mapped_column(JSON, default=list)  # 空=全组
    parent_id: Mapped[str] = mapped_column(String(32), default="")
    channel_status: Mapped[str] = mapped_column(String(16), default="open")  # open/converged/closed
    workspace_id: Mapped[str] = mapped_column(String(32), default="local")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("m_"))
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[str] = mapped_column(String(32), index=True)
    # v0.7：channel_id 与 session_id 同值（迁移期并存，新代码读写 channel_id）
    channel_id: Mapped[str] = mapped_column(String(32), default="", index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)  # 频道内递增；0=未分配
    sender_agent_id: Mapped[str] = mapped_column(String(32), default="user")
    sender_name: Mapped[str] = mapped_column(String(60), default="用户")
    sender_type: Mapped[str] = mapped_column(String(12), default="agent")  # user/agent/system
    msg_type: Mapped[str] = mapped_column(String(24), default="proposal")
    content: Mapped[str] = mapped_column(Text)
    addressee_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    reply_to: Mapped[str] = mapped_column(String(32), default="")
    quote_of: Mapped[str] = mapped_column(String(32), default="")
    depth: Mapped[int] = mapped_column(Integer, default=0)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(16), default="active")  # active/superseded/retracted
    # 客户端幂等：同一用户请求重复提交（网络重试/双击）返回原 message_id，不再次调模型
    client_message_id: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(80), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    task_id: Mapped[str] = mapped_column(String(32), default="")
    artifact_refs: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (
        Index("ix_messages_project_session", "project_id", "session_id"),
        Index("ix_messages_project_seq", "project_id", "channel_id", "seq"),
        # 部分唯一索引：只约束非空 client_message_id，历史行（''）不参与
        Index(
            "ux_messages_client_id",
            "project_id",
            "client_message_id",
            unique=True,
            sqlite_where=text("client_message_id <> ''"),
        ),
    )


class Delivery(Base):
    """一条消息对某个成员的处理义务。

    唯一键 (msg_id, recipient_id)：同一条消息对同一人**只有一份义务**，
    多个投递来源合并进 reasons 数组。原设计 (msg_id,recipient_id,reason) 会让同一消息
    因 mention/role/invited 被三次调用，已废弃（docs/V0.7_03 3.2）。
    """

    __tablename__ = "deliveries"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("dl_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    channel_id: Mapped[str] = mapped_column(String(32), default="")
    msg_id: Mapped[str] = mapped_column(String(32), index=True)
    recipient_id: Mapped[str] = mapped_column(String(32), index=True)
    reasons: Mapped[list[str]] = mapped_column(JSON, default=list)  # mention/role/chair/broadcast/invited/escalation
    priority: Mapped[int] = mapped_column(Integer, default=4)  # 越小越优先
    state: Mapped[str] = mapped_column(String(16), default="pending")  # pending/seen/answered/declined/expired
    decline_reason: Mapped[str] = mapped_column(String(32), default="")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    reprocess_count: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str] = mapped_column(String(40), default="")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("msg_id", "recipient_id", name="ux_deliveries_msg_recipient"),
        Index("ix_deliveries_project_state", "project_id", "state"),
    )


class ModelCall(Base):
    """一次真实模型调用的生命周期。

    与消息/动作分离的原因：唯一索引只能防"同一义务排两次"，防不了
    "请求已发出、已计费、本地崩溃后重发"。必须有状态、租约、幂等键和"结果未知"态。
    """

    __tablename__ = "model_calls"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("mc_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    agent_id: Mapped[str] = mapped_column(String(32), default="")
    msg_id: Mapped[str] = mapped_column(String(32), default="")  # 触发的消息
    delivery_id: Mapped[str] = mapped_column(String(32), default="")
    output_msg_id: Mapped[str] = mapped_column(String(32), default="")  # 提交事务里写入，防恢复时重复落消息
    provider: Mapped[str] = mapped_column(String(40), default="")
    model: Mapped[str] = mapped_column(String(80), default="")
    state: Mapped[str] = mapped_column(String(16), default="queued")
    # queued/claimed/request_sent/response_received/committed/failed/cancelled/unknown
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str] = mapped_column(String(40), default="")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), default="")
    request_hash: Mapped[str] = mapped_column(String(64), default="")
    response_hash: Mapped[str] = mapped_column(String(64), default="")
    response_text: Mapped[str] = mapped_column(Text, default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    # 请求发出前预留的额度；unknown 状态**不释放**，待人工核对（docs/V0.7_06 6.2）
    reserved_usd: Mapped[float] = mapped_column(Float, default=0.0)
    estimated: Mapped[bool] = mapped_column(Boolean, default=True)
    provider_request_id: Mapped[str] = mapped_column(String(80), default="")
    error_code: Mapped[str] = mapped_column(String(40), default="")
    error_note: Mapped[str] = mapped_column(Text, default="")
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    __table_args__ = (
        Index("ix_calls_project_state", "project_id", "state"),
        Index("ix_calls_idem", "project_id", "idempotency_key"),
    )


class SchemaVersion(Base):
    __tablename__ = "schema_version"

    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    checksum: Mapped[str] = mapped_column(String(64), default="")
    note: Mapped[str] = mapped_column(Text, default="")


class MigrationLog(Base):
    __tablename__ = "migration_logs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ml_"))
    run_id: Mapped[str] = mapped_column(String(32), index=True)
    step: Mapped[str] = mapped_column(String(80))
    sql_hash: Mapped[str] = mapped_column(String(64), default="")
    rows_affected: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok/failed/skipped
    error: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("t_"))
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text)
    inputs: Mapped[str] = mapped_column(Text, default="")
    assignee_id: Mapped[str] = mapped_column(String(32), default="")
    reviewer_id: Mapped[str] = mapped_column(String(32), default="")
    acceptance: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    priority: Mapped[int] = mapped_column(Integer, default=2)
    deps: Mapped[list[str]] = mapped_column(JSON, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    budget_usd: Mapped[float] = mapped_column(Float, default=1.0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    deliverable: Mapped[str] = mapped_column(Text, default="")
    review_note: Mapped[str] = mapped_column(Text, default="")
    locked_by: Mapped[str] = mapped_column(String(40), default="")
    outputs: Mapped[list[str]] = mapped_column(JSON, default=list)
    wave: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    __table_args__ = (Index("ix_tasks_project_status", "project_id", "status"),)


class TaskAttempt(Base):
    __tablename__ = "task_attempts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ta_"))
    task_id: Mapped[str] = mapped_column(String(32), ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer)
    agent_id: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16), default="exec")  # exec / review
    status: Mapped[str] = mapped_column(String(16), default="ok")
    output: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Artifact(Base):
    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ar_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    task_id: Mapped[str] = mapped_column(String(32), default="")
    path: Mapped[str] = mapped_column(String(400))
    version: Mapped[int] = mapped_column(Integer, default=1)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (Index("ix_artifact_path", "project_id", "path", "version"),)


class ToolCall(Base):
    __tablename__ = "tool_calls"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("tc_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    task_id: Mapped[str] = mapped_column(String(32), default="")
    agent_id: Mapped[str] = mapped_column(String(32), default="")
    tool: Mapped[str] = mapped_column(String(40))
    args: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    exit_code: Mapped[int] = mapped_column(Integer, default=0)
    stdout: Mapped[str] = mapped_column(Text, default="")
    stderr: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Decision(Base):
    __tablename__ = "decisions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("d_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    code: Mapped[str] = mapped_column(String(20), default="")
    topic: Mapped[str] = mapped_column(String(300))
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    evidence: Mapped[str] = mapped_column(Text, default="")
    pros: Mapped[str] = mapped_column(Text, default="")
    cons: Mapped[str] = mapped_column(Text, default="")
    risk: Mapped[str] = mapped_column(Text, default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="frozen")  # proposed/frozen/superseded
    approver: Mapped[str] = mapped_column(String(60), default="AI 项目负责人")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CollabEvent(Base):
    """协作事件：v0.6 起是调度入口之一（v0.7 的调度单位是 Delivery）。"""

    __tablename__ = "collab_events"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ev_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(60), default="user")
    addressees: Mapped[list[str]] = mapped_column(JSON, default=list)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/handled/dropped
    note: Mapped[str] = mapped_column(Text, default="")
    # v0.7：可追溯到真实调用与产出消息
    msg_id: Mapped[str] = mapped_column(String(32), default="")
    output_msg_id: Mapped[str] = mapped_column(String(32), default="")
    model_call_id: Mapped[str] = mapped_column(String(32), default="")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    skip_reason: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (Index("ix_collab_pending", "project_id", "status", "seq"),)


class UsageRecord(Base):
    __tablename__ = "usage_records"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("u_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    agent_id: Mapped[str] = mapped_column(String(32), default="")
    task_id: Mapped[str] = mapped_column(String(32), default="")
    provider: Mapped[str] = mapped_column(String(40), default="")
    model: Mapped[str] = mapped_column(String(80), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    is_estimate: Mapped[bool] = mapped_column(Boolean, default=True)
    model_call_id: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ap_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    task_id: Mapped[str] = mapped_column(String(32), default="")
    kind: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text)
    impact: Mapped[str] = mapped_column(Text, default="")
    est_cost: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("lg_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    actor: Mapped[str] = mapped_column(String(60))
    action: Mapped[str] = mapped_column(String(60))
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class MemoryEntry(Base):
    __tablename__ = "memory_entries"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("me_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    scope: Mapped[str] = mapped_column(String(20), default="project")
    owner_id: Mapped[str] = mapped_column(String(32), default="")
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(200), default="")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    conflict: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Checkpoint(Base):
    __tablename__ = "checkpoints"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ck_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Span(Base):
    __tablename__ = "spans"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("sp_"))
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    trace_id: Mapped[str] = mapped_column(String(32), index=True)
    parent_id: Mapped[str] = mapped_column(String(32), default="")
    kind: Mapped[str] = mapped_column(String(20), default="model")
    name: Mapped[str] = mapped_column(String(200), default="")
    agent_key: Mapped[str] = mapped_column(String(40), default="")
    task_id: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="ok")
    started_ms: Mapped[float] = mapped_column(Float, default=0.0)
    ended_ms: Mapped[float] = mapped_column(Float, default=0.0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    attrs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (Index("ix_spans_project_trace", "project_id", "trace_id"),)


engine = create_engine(DB_URL, connect_args={"check_same_thread": False}, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)

_INTEGRITY_BEFORE = "unknown"


@event.listens_for(Message, "before_insert")
def _fill_message_channel(mapper, connection, target: Message) -> None:  # noqa: ARG001
    """旧代码（engine.py 等）写消息时不带 channel_id/seq，这里补齐。

    没有这一步，新旧两条写入路径会产生 channel 为空、seq 全 0 的消息，
    排序会乱、按频道检索会漏。补齐放在 ORM 层，避免到处改调用方。
    """
    if not target.channel_id:
        target.channel_id = target.session_id or ""
    if not target.seq and target.channel_id:
        row = connection.execute(
            text("SELECT COALESCE(MAX(seq), 0) FROM messages "
                 "WHERE project_id = :p AND channel_id = :c"),
            {"p": target.project_id, "c": target.channel_id},
        ).scalar()
        target.seq = int(row or 0) + 1

# ---------------------------------------------------------------- 迁移


def _sql_type(col) -> str:
    return str(col.type.compile(engine.dialect))


def _sql_default(col) -> str:
    """给 ADD COLUMN 用的默认值。只处理标量默认与 JSON 容器，其余给空串。"""
    d = col.default
    if d is not None and getattr(d, "is_scalar", False):
        v = d.arg
        if callable(v):
            try:
                v = v()
            except Exception:
                v = None
        if isinstance(v, bool):
            return "1" if v else "0"
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, str):
            return "'" + v.replace("'", "''") + "'"
    t = _sql_type(col).upper()
    if t.startswith("JSON"):
        return "'[]'"
    if t.startswith(("INTEGER", "FLOAT", "BOOLEAN")):
        return "0"
    return "''"


def _log(run_id: str, step: str, *, status: str, rows: int = 0, sql: str = "",
         error: str = "", duration_ms: int = 0) -> None:
    """迁移日志单独事务写，保证失败步骤也能留下记录。"""
    digest = hashlib.sha256(sql.encode()).hexdigest()[:32] if sql else ""
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO migration_logs (id, run_id, step, sql_hash, rows_affected, status, error, duration_ms, created_at) "
                "VALUES (:id, :run_id, :step, :sql_hash, :rows, :status, :error, :dur, :ts)"
            ), {
                "id": new_id("ml_"), "run_id": run_id, "step": step, "sql_hash": digest,
                "rows": rows, "status": status, "error": error[:2000],
                "dur": duration_ms, "ts": now().isoformat(),
            })
    except Exception:
        pass  # 日志失败不能反过来让迁移失败


def _table_counts() -> dict[str, int]:
    out: dict[str, int] = {}
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )).fetchall()
        for (name,) in rows:
            try:
                out[name] = int(conn.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar() or 0)
            except Exception:
                out[name] = -1
    return out


def _integrity() -> str:
    with engine.connect() as conn:
        try:
            return str(conn.execute(text("PRAGMA integrity_check")).scalar())
        except Exception as exc:
            return f"error: {exc}"


def backup_db(reason: str = "backup") -> str | None:
    """一致备份：用 SQLite Backup API，绝不在写入活动期直接复制 .db（WAL 会丢页）。"""
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        return None
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = DATA_DIR / f"nexus.db.{reason}-{ts}"
    src = sqlite3.connect(str(DB_PATH))
    out = sqlite3.connect(str(dst))
    try:
        src.backup(out)  # 页面级一致快照，自动处理 WAL
    finally:
        out.close()
        src.close()
    return str(dst)


# 迁移最高版本。新增 vN 块时必须同步改这个常量，测试用它做断言。
LATEST_VERSION = 6


def _current_version() -> int:
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT MAX(version) FROM schema_version")).scalar()
            return int(row or 0)
    except Exception:
        return 0


def _set_version(version: int, note: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT OR REPLACE INTO schema_version (version, applied_at, checksum, note) "
            "VALUES (:v, :ts, :ck, :note)"
        ), {"v": version, "ts": now().isoformat(), "ck": "", "note": note})
        conn.execute(text(f"PRAGMA user_version = {int(version)}"))


def _add_missing_columns(run_id: str) -> int:
    """按 ORM 元数据给已有表补列。只加缺的，可反复执行。返回新增列数。"""
    from sqlalchemy import inspect

    insp = inspect(engine)
    existing = set(insp.get_table_names())
    added = 0
    for table in Base.metadata.sorted_tables:
        if table.name not in existing:
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            sql = (f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" '
                   f'{_sql_type(col)} DEFAULT {_sql_default(col)}')
            with engine.begin() as conn:
                conn.execute(text(sql))
            added += 1
    return added


def _migrate() -> None:
    """版本化迁移。每步独立事务：SQLite 的 DDL 在事务内可回滚，失败只回滚该步。

    步骤：
      v1 补列（所有缺失列，可重入）
      v2 回填历史数据（channel/seq/sender_type/display_name）
      v3 一次性历史标记（legacy_pipeline/mode/depth_level）——只在首迁执行
      v4 索引（含 messages 的 client_message_id 部分唯一索引）
    """
    from sqlalchemy import inspect

    run_id = new_id("mr_")
    started = _table_counts()
    version = _current_version()

    # v1 —— 补列（幂等：只加缺的）
    if version < 1:
        t0 = time.time()
        try:
            added = _add_missing_columns(run_id)
            _log(run_id, "v1_add_columns", status="ok", rows=added,
                 duration_ms=int((time.time() - t0) * 1000))
            _set_version(1, f"add {added} columns")
        except Exception as exc:
            _log(run_id, "v1_add_columns", status="failed", error=str(exc),
                 duration_ms=int((time.time() - t0) * 1000))
            raise
        version = 1

    # v2 —— 回填（每步都可重入，条件带 IS NULL/空值）
    if version < 2:
        steps = [
            ("m_channel", "UPDATE messages SET channel_id = session_id "
                          "WHERE (channel_id IS NULL OR channel_id = '') AND session_id <> ''"),
            ("m_sender_type", "UPDATE messages SET sender_type = CASE "
                              "WHEN sender_agent_id = 'user' THEN 'user' ELSE 'agent' END "
                              "WHERE sender_type IS NULL OR sender_type = ''"),
            ("a_display", "UPDATE agents SET display_name = role "
                          "WHERE display_name IS NULL OR display_name = ''"),
            ("p_workspace", "UPDATE projects SET workspace_id = 'local' "
                            "WHERE workspace_id IS NULL OR workspace_id = ''"),
            ("c_workspace", "UPDATE conversations SET workspace_id = 'local', "
                            "channel_status = 'open' WHERE workspace_id IS NULL OR workspace_id = ''"),
        ]
        for name, sql in steps:
            t0 = time.time()
            try:
                with engine.begin() as conn:
                    rows = conn.execute(text(sql)).rowcount or 0
                _log(run_id, f"v2_{name}", status="ok", rows=int(rows), sql=sql,
                     duration_ms=int((time.time() - t0) * 1000))
            except Exception as exc:
                _log(run_id, f"v2_{name}", status="failed", sql=sql, error=str(exc),
                     duration_ms=int((time.time() - t0) * 1000))
                raise

        # seq 用窗口函数按频道重构；0 表示未分配，天然可重入
        t0 = time.time()
        try:
            with engine.begin() as conn:
                rows = conn.execute(text(
                    "WITH n AS (SELECT id, ROW_NUMBER() OVER "
                    "(PARTITION BY channel_id ORDER BY created_at, id) AS rn "
                    "FROM messages WHERE channel_id <> '') "
                    "UPDATE messages SET seq = (SELECT rn FROM n WHERE n.id = messages.id) "
                    "WHERE seq = 0 AND channel_id <> ''"
                )).rowcount or 0
            _log(run_id, "v2_seq", status="ok", rows=int(rows),
                 duration_ms=int((time.time() - t0) * 1000))
        except Exception as exc:
            _log(run_id, "v2_seq", status="failed", error=str(exc),
                 duration_ms=int((time.time() - t0) * 1000))
            raise
        _set_version(2, "backfill channel/seq/sender_type/display_name")
        version = 2

    # v3 —— 一次性历史标记：只在首次迁移时给"当时已存在"的项目打 legacy
    if version < 3:
        t0 = time.time()
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE projects SET legacy_pipeline = 1, mode = 'controlled' "
                    "WHERE legacy_pipeline = 0"
                ))
                conn.execute(text(
                    "UPDATE projects SET depth_level = CASE WHEN EXISTS "
                    "(SELECT 1 FROM tasks WHERE tasks.project_id = projects.id) "
                    "THEN 'D2' ELSE 'D0' END WHERE depth_level = 'D0'"
                ))
            _log(run_id, "v3_legacy", status="ok", duration_ms=int((time.time() - t0) * 1000))
            _set_version(3, "mark legacy pipeline projects")
        except Exception as exc:
            _log(run_id, "v3_legacy", status="failed", error=str(exc),
                 duration_ms=int((time.time() - t0) * 1000))
            raise
        version = 3

    # v4 —— 索引（create_all 只给新表建索引，旧表要显式补）
    if version < 4:
        idx = [
            "CREATE INDEX IF NOT EXISTS ix_messages_project_seq "
            "ON messages (project_id, channel_id, seq)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_client_id "
            "ON messages (project_id, client_message_id) WHERE client_message_id <> ''",
        ]
        for sql in idx:
            t0 = time.time()
            try:
                with engine.begin() as conn:
                    conn.execute(text(sql))
                _log(run_id, "v4_index", status="ok", sql=sql,
                     duration_ms=int((time.time() - t0) * 1000))
            except Exception as exc:
                _log(run_id, "v4_index", status="failed", sql=sql, error=str(exc),
                     duration_ms=int((time.time() - t0) * 1000))
                raise
        _set_version(4, "indexes")
        version = 4

    # v5 —— 收编"无频道"的历史消息（decision/reply 类，写入时未带 session_id）
    if version < 5:
        t0 = time.time()
        try:
            with engine.begin() as conn:
                orphan_projects = [r[0] for r in conn.execute(text(
                    "SELECT DISTINCT project_id FROM messages "
                    "WHERE session_id IS NULL OR session_id = '' OR channel_id IS NULL OR channel_id = ''"
                )).fetchall()]
                for pid in orphan_projects:
                    cid = conn.execute(text(
                        "SELECT id FROM conversations WHERE project_id = :p ORDER BY created_at LIMIT 1"
                    ), {"p": pid}).scalar()
                    if not cid:
                        cid = new_id("s_")
                        conn.execute(text(
                            "INSERT INTO conversations (id, project_id, topic, mode, status, created_at, "
                            "kind, title, participants, parent_id, channel_status, workspace_id) "
                            "VALUES (:id, :p, '主群', 'roundtable', 'open', :ts, 'public', '主群', '[]', '', 'open', 'local')"
                        ), {"id": cid, "p": pid, "ts": now().isoformat()})
                    conn.execute(text(
                        "UPDATE messages SET session_id = :c, channel_id = :c "
                        "WHERE project_id = :p AND (session_id IS NULL OR session_id = '' "
                        "OR channel_id IS NULL OR channel_id = '')"
                    ), {"c": cid, "p": pid})
                # 受影响项目整条频道重排序号（不是只补 0 的，否则会与既有 seq 撞号）
                for pid in orphan_projects:
                    conn.execute(text(
                        "WITH n AS (SELECT id, ROW_NUMBER() OVER "
                        "(PARTITION BY channel_id ORDER BY created_at, id) AS rn "
                        "FROM messages WHERE project_id = :p) "
                        "UPDATE messages SET seq = (SELECT rn FROM n WHERE n.id = messages.id) "
                        "WHERE project_id = :p"
                    ), {"p": pid})
            _log(run_id, "v5_orphan_channels", status="ok", rows=len(orphan_projects),
                 duration_ms=int((time.time() - t0) * 1000))
            _set_version(5, "adopt channel-less legacy messages")
        except Exception as exc:
            _log(run_id, "v5_orphan_channels", status="failed", error=str(exc),
                 duration_ms=int((time.time() - t0) * 1000))
            raise
        version = 5

    # v6 —— 结构性补列（任何版本新增字段都在这里重跑一次，幂等）
    if version < 6:
        t0 = time.time()
        try:
            added = _add_missing_columns(run_id)
            _log(run_id, "v6_add_columns", status="ok", rows=added,
                 duration_ms=int((time.time() - t0) * 1000))
            _set_version(6, f"add {added} columns (model_calls.output_msg_id)")
        except Exception as exc:
            _log(run_id, "v6_add_columns", status="failed", error=str(exc),
                 duration_ms=int((time.time() - t0) * 1000))
            raise
        version = 6

    after = _table_counts()
    report = {
        "run_id": run_id,
        "version": version,
        "integrity_before": _INTEGRITY_BEFORE,
        "integrity_after": _integrity(),
        "counts_before": started,
        "counts_after": after,
        "changed_tables": {k: [started.get(k, 0), after.get(k, 0)] for k in after
                           if started.get(k, 0) != after.get(k, 0)},
        "at": now().isoformat(),
    }
    try:
        (DATA_DIR / "migration_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def init_db(*, allow_backup: bool = True) -> None:
    """建表 + 迁移。已有数据时**先一致备份**再动任何 DDL。"""
    global _INTEGRITY_BEFORE
    had_data = False
    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        try:
            src = sqlite3.connect(str(DB_PATH))
            try:
                names = {r[0] for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "projects" in names:
                    had_data = int(src.execute("SELECT COUNT(*) FROM projects").fetchone()[0]) > 0
                _INTEGRITY_BEFORE = str(src.execute("PRAGMA integrity_check").fetchone()[0])
            finally:
                src.close()
        except Exception:
            had_data = False
    if had_data and allow_backup:
        backup_db("pre-migrate")
    Base.metadata.create_all(engine)
    _migrate()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def add_audit(db: Session, project_id: str, actor: str, action: str, detail: str = "") -> None:
    db.add(AuditLog(project_id=project_id, actor=actor, action=action, detail=detail[:4000]))


def dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
