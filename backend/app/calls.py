"""模型调用生命周期（WP3）。

为什么需要单独一层：
- 唯一索引只能防"同一条义务排两次"，防不了"请求已发出、服务商已计费、本地崩溃后重发"。
- 旧实现是「调用 → 立刻写消息 → 写用量 → 扣预算」一把梭，中间崩溃会出现
  "钱花了但群里永远没回复"，或"回复展示了但没落库"。

本模块把一次调用拆成不可跳过的状态：
    queued → claimed → request_sent → response_received → committed
                     ↘ failed / cancelled / unknown

关键约定：
1. 响应文本在 `response_received` 阶段**先落库**，再做提交事务；
2. 「提交」是一个事务：调用置 committed + 写消息 + 写用量 + 结算预算 + 写后续投递；
   失败则回滚，状态留在 response_received，恢复时可重提，**不重调模型**；
3. `unknown`（发出后崩溃/超时无结论）**不自动重试、不释放预算占用、不记 0 费用**；
4. 本模块**不走 gateway.chat_with_retry**，每次真实请求 = 一次显式 attempt。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from .config import MAX_CALL_SECONDS
from .db import (
    Agent, Message, ModelCall, Project, SessionLocal, UsageRecord, new_id,
)
from .gateway import ChatResult, GatewayError, compute_cost, estimate_tokens

CALL_LEASE_SECONDS = int(MAX_CALL_SECONDS) + 30
# 这些状态在重启后需要处理；committed/failed/cancelled 是终态
OPEN_STATES = ("queued", "claimed", "request_sent", "response_received")
UNRESOLVED_STATES = ("claimed", "request_sent", "response_received")


def _naive_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def _hash(obj: Any) -> str:
    raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def ceiling_for(provider_models: dict[str, Any], model: str,
                messages: list[dict[str, str]], max_tokens: int) -> float:
    pt = estimate_tokens(json.dumps(messages, ensure_ascii=False))
    return compute_cost(provider_models or {}, model, pt, max_tokens)


# ------------------------------------------------------------------ 状态流转


def open_call(db: Session, *, project_id: str, agent: Agent, provider: str, model: str,
              msg_id: str = "", delivery_id: str = "", attempt: int = 0) -> ModelCall:
    """建一条 queued 记录。幂等键 = 项目 + 触发消息 + 接收人 + 第几次尝试。"""
    key = _hash(f"{project_id}|{msg_id}|{agent.id}|{attempt}")
    call = ModelCall(
        project_id=project_id, agent_id=agent.id, msg_id=msg_id, delivery_id=delivery_id,
        provider=provider, model=model, state="queued", attempt=attempt,
        idempotency_key=key,
    )
    db.add(call)
    db.commit()
    db.refresh(call)
    return call


def claim(db: Session, call: ModelCall, owner: str) -> bool:
    """领取。用条件 UPDATE 保证同一时刻只有一个执行者。"""
    expiry = _naive_utc() + timedelta(seconds=CALL_LEASE_SECONDS)
    rows = db.execute(
        text("UPDATE model_calls SET state='claimed', lease_owner=:o, lease_expires_at=:e, "
             "updated_at=:u WHERE id=:id AND state='queued'"),
        {"o": owner, "e": expiry.isoformat(sep=" "), "u": _naive_utc().isoformat(sep=" "), "id": call.id},
    ).rowcount
    db.commit()
    db.refresh(call)
    return bool(rows)


def reserve(db: Session, project: Project, call: ModelCall, ceiling: float) -> float:
    """请求发出前的**原子预留**。余额不够直接拒绝，不会先花后停。"""
    stmt = (
        update(Project)
        .where(Project.id == project.id,
               Project.spent_usd + Project.reserved_usd + ceiling <= Project.budget_usd + 1e-9)
        .values(reserved_usd=Project.reserved_usd + ceiling)
    )
    ok = db.execute(stmt).rowcount
    db.commit()
    db.refresh(project)
    if not ok:
        db.execute(text("UPDATE model_calls SET state='failed', error_code='budget', "
                        "error_note=:n, updated_at=:u WHERE id=:id"),
                   {"n": f"预算不足：已花 ${project.spent_usd:.4f}，已预留 ${project.reserved_usd:.4f}，"
                         f"本次需 ${ceiling:.4f}，上限 ${project.budget_usd:.2f}",
                    "u": _naive_utc().isoformat(sep=" "), "id": call.id})
        db.commit()
        db.refresh(call)
        raise GatewayError("预算不足，已停止新的付费调用", status=402, retryable=False)
    db.execute(text("UPDATE model_calls SET reserved_usd=:r, updated_at=:u WHERE id=:id"),
               {"r": ceiling, "u": _naive_utc().isoformat(sep=" "), "id": call.id})
    db.commit()
    db.refresh(call)
    return ceiling


def mark_sent(db: Session, call: ModelCall, request_payload: Any = None) -> None:
    db.execute(text("UPDATE model_calls SET state='request_sent', request_hash=:h, updated_at=:u "
                    "WHERE id=:id AND state='claimed'"),
               {"h": _hash(request_payload or {}), "u": _naive_utc().isoformat(sep=" "), "id": call.id})
    db.commit()
    db.refresh(call)


def mark_response(db: Session, call: ModelCall, res: ChatResult) -> None:
    """响应先落库。哪怕后面提交失败，模型结果也不会丢，重提不必再花钱。"""
    db.execute(
        text("UPDATE model_calls SET state='response_received', response_text=:t, response_hash=:h, "
             "prompt_tokens=:pt, completion_tokens=:ct, cost_usd=:c, estimated=:est, "
             "latency_ms=:ms, provider_request_id=:rid, updated_at=:u WHERE id=:id"),
        {"t": res.text, "h": _hash(res.text), "pt": res.prompt_tokens, "ct": res.completion_tokens,
         "c": res.cost_usd, "est": 1 if res.is_estimate else 0, "ms": res.latency_ms,
         "rid": str((res.raw or {}).get("id") or "")[:80],
         "u": _naive_utc().isoformat(sep=" "), "id": call.id},
    )
    db.commit()
    db.refresh(call)


def fail(db: Session, call: ModelCall, err: Exception | str, *, retryable: bool = False) -> None:
    """明确失败：释放预留（这次确实没产生费用）。"""
    note = f"{type(err).__name__}: {err}" if isinstance(err, Exception) else str(err)
    code = "retryable" if retryable else "fatal"
    _release(db, call)
    db.execute(text("UPDATE model_calls SET state='failed', error_code=:c, error_note=:n, "
                    "updated_at=:u WHERE id=:id"),
               {"c": code, "n": note[:2000], "u": _naive_utc().isoformat(sep=" "), "id": call.id})
    db.commit()
    db.refresh(call)


def mark_unknown(db: Session, call: ModelCall, note: str) -> None:
    """结果未知：**保留预留**，不把费用记 0，等人工核对（评审第 07 项）。"""
    db.execute(text("UPDATE model_calls SET state='unknown', error_code='unknown', error_note=:n, "
                    "updated_at=:u WHERE id=:id"),
               {"n": note[:2000], "u": _naive_utc().isoformat(sep=" "), "id": call.id})
    db.commit()
    db.refresh(call)


def _release(db: Session, call: ModelCall) -> None:
    if not call.reserved_usd:
        return
    db.execute(
        update(Project)
        .where(Project.id == call.project_id)
        .values(reserved_usd=func.max(0.0, Project.reserved_usd - call.reserved_usd))
    )
    db.commit()


def cancel(db: Session, call: ModelCall, note: str = "用户取消") -> None:
    _release(db, call)
    db.execute(text("UPDATE model_calls SET state='cancelled', error_note=:n, updated_at=:u "
                    "WHERE id=:id"), {"n": note, "u": _naive_utc().isoformat(sep=" "), "id": call.id})
    db.commit()
    db.refresh(call)


# ------------------------------------------------------------------ 提交（唯一事务边界）


def finalize(db: Session, call: ModelCall, *, agent: Agent, session_id: str,
             msg_type: str = "reply", content: str | None = None,
             deliveries: Callable[[Session, Message], list[Any]] | None = None,
             meta: dict[str, Any] | None = None, depth: int = 0) -> Message | None:
    """把一次已收到响应的调用变成"群里的一条消息"。

    一个事务内完成：调用置 committed / 写消息 / 写用量 / 结算预算 / 写后续投递。
    任何一步失败 → 整体回滚；调用留在 response_received，恢复时可重提（不重调模型）。

    返回消息；若该调用已提交过（output_msg_id 非空）则返回已存在的消息，不重复写。
    """
    if call.state == "committed" and call.output_msg_id:
        return db.get(Message, call.output_msg_id)

    text_out = (content if content is not None else call.response_text) or ""
    cost = float(call.cost_usd or 0.0)
    pt = int(call.prompt_tokens or 0)
    ct = int(call.completion_tokens or 0)

    try:
        msg = Message(
            project_id=call.project_id, session_id=session_id, channel_id=session_id,
            sender_agent_id=agent.id, sender_name=agent.display_name or agent.role or agent.name,
            sender_type="agent", msg_type=msg_type, content=text_out,
            model=call.model, prompt_tokens=pt, completion_tokens=ct, cost_usd=cost,
            depth=depth, meta={"call_id": call.id, **(meta or {})},
        )
        db.add(msg)
        db.flush()  # 拿到 msg.id，但不提交

        db.add(UsageRecord(
            project_id=call.project_id, agent_id=agent.id, provider=call.provider,
            model=call.model, prompt_tokens=pt, completion_tokens=ct, cost_usd=cost,
            ok=True, latency_ms=int(call.latency_ms or 0),
            is_estimate=bool(call.estimated), model_call_id=call.id,
        ))
        db.execute(
            text("UPDATE projects SET reserved_usd = MAX(0, reserved_usd - :r), "
                 "spent_usd = spent_usd + :c WHERE id = :p"),
            {"r": float(call.reserved_usd or 0.0), "c": cost, "p": call.project_id},
        )
        agent.calls_used = (agent.calls_used or 0) + 1
        db.execute(
            text("UPDATE model_calls SET state='committed', output_msg_id=:m, updated_at=:u WHERE id=:id"),
            {"m": msg.id, "u": _naive_utc().isoformat(sep=" "), "id": call.id},
        )
        if deliveries is not None:
            deliveries(db, msg)
        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(call)
    db.expire_all()
    return msg


# ------------------------------------------------------------------ 恢复


def recover_on_boot() -> dict[str, int]:
    """启动扫描。规则见 docs/V0.7_03 第 9.1 节：

    claimed（租约过期）→ queued，并释放预留（请求没发出，不可能计费）
    request_sent / response_received（无法确认是否已计费）→ unknown，保留预留
    committed / failed / cancelled → 不动
    response_received 有响应文本 → 直接尝试补提交（不重调模型），失败则转 unknown
    """
    out = {"requeued": 0, "unknown": 0, "recovered_commit": 0, "failed": 0}
    with SessionLocal() as db:
        calls = db.scalars(
            select(ModelCall).where(ModelCall.state.in_(UNRESOLVED_STATES))
        ).all()
        for call in calls:
            try:
                if call.state == "claimed":
                    lease = _as_naive(call.lease_expires_at)
                    if lease and lease > _naive_utc():
                        continue  # 另一个执行者还活着
                    _release(db, call)
                    db.execute(text("UPDATE model_calls SET state='queued', lease_owner='', "
                                    "lease_expires_at=NULL, updated_at=:u WHERE id=:id"),
                               {"u": _naive_utc().isoformat(sep=" "), "id": call.id})
                    db.commit()
                    out["requeued"] += 1
                elif call.state == "request_sent":
                    mark_unknown(db, call, "服务重启时请求已发出但无响应，结果未知（可能已计费）")
                    out["unknown"] += 1
                elif call.state == "response_received":
                    agent = db.get(Agent, call.agent_id)
                    project = db.get(Project, call.project_id)
                    if not agent or not project:
                        mark_unknown(db, call, "恢复失败：成员或项目已不存在")
                        out["unknown"] += 1
                        continue
                    chan = db.execute(text(
                        "SELECT id FROM conversations WHERE project_id=:p ORDER BY created_at LIMIT 1"
                    ), {"p": call.project_id}).scalar() or ""
                    if not chan:
                        mark_unknown(db, call, "恢复失败：找不到频道")
                        out["unknown"] += 1
                        continue
                    try:
                        finalize(db, call, agent=agent, session_id=chan,
                                 msg_type="reply", content=call.response_text,
                                 meta={"recovered": True})
                        out["recovered_commit"] += 1
                    except Exception as exc:  # noqa: BLE001
                        mark_unknown(db, call, f"恢复提交失败：{type(exc).__name__}: {exc}")
                        out["failed"] += 1
            except Exception:  # noqa: BLE001
                db.rollback()
                out["failed"] += 1
    return out


def unknown_queue(project_id: str | None = None) -> list[dict[str, Any]]:
    """结果未知的调用清单，供界面提示"可能已计费，请核对"。"""
    with SessionLocal() as db:
        q = select(ModelCall).where(ModelCall.state == "unknown")
        if project_id:
            q = q.where(ModelCall.project_id == project_id)
        rows = db.scalars(q.order_by(ModelCall.created_at.desc())).all()
        return [{
            "id": c.id, "model": c.model, "provider": c.provider,
            "reserved_usd": c.reserved_usd, "note": c.error_note,
            "created_at": c.created_at.isoformat() if c.created_at else "",
        } for c in rows]


def pending_calls(project_id: str) -> list[dict[str, Any]]:
    with SessionLocal() as db:
        rows = db.scalars(
            select(ModelCall).where(ModelCall.project_id == project_id,
                                    ModelCall.state.in_(OPEN_STATES))
            .order_by(ModelCall.created_at.desc())
        ).all()
        return [{"id": c.id, "state": c.state, "model": c.model,
                "attempt": c.attempt, "cost_usd": c.cost_usd} for c in rows]
