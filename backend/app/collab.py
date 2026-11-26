"""协作引擎：真实双向消息通信（P2 / v0.7.0）。

与 v0.6 的区别：
- v0.6：调度单位是**事件**，只有用户发言能触发回答，成员发言里的 @ 不生成投递
  （实测 `B5_invite_routed=False`）。
- v0.7：调度单位是**投递（Delivery）**。一条消息对谁产生处理义务，就有一条 delivery；
  成员发言里 @ 了谁，谁就真的被唤醒、真的调模型。事件只作为审计日志保留。

四条护栏（docs/V0.7_03 第 6 节）：
1. 幂等：UNIQUE(msg_id, recipient_id)，同一条消息对同一人只有一份义务；
2. 深度：传播超过 max_depth 不再自动派生成员间投递；
3. 配对配额：A→B 互问超过 PAIR_QUOTA 次，转系统提示，不继续；
4. 收敛/上限：达上限写 `limit_reached`，**不冒充"讨论已得出结论"**。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .agents import build_messages, who
from .config import MAX_AUTO_CALLS
from .db import (
    Agent, Approval, CollabEvent, Delivery, Message, Project, SessionLocal, SessionRow,
    add_audit, now,
)
from .gateway import GatewayError

MAX_RESPONDERS = 3
MAX_CHAT_ROUNDS = int(MAX_AUTO_CALLS)
REPEAT_RATIO = 0.92
# 一次调度最多处理几条投递，防止一条消息引爆整棵对话树
MAX_CHAIN = 6
# 配对配额：同一对成员互相点名上限（超限转人工，不静默继续）
PAIR_QUOTA = 2
# 失败最多两次显式尝试；unknown 永不自动重试
MAX_ATTEMPTS = 2

MENTION_RE = re.compile(r"@([^\s@，,。：:；;！!？?、（）()\[\]【】]+)")

EVENT_KINDS = {
    "user_message", "agent_question", "agent_reply", "collab_invite", "proposal",
    "decision_change", "task_assign", "tool_run", "artifact_submit", "quality_review",
    "requirement_change", "blocked", "acceptance",
}

_loops: dict[str, asyncio.Task] = {}

SYSTEM_REASONS = {
    "mention": "被点名",
    "role": "职责相关",
    "chair": "主控指派",
    "broadcast": "群内广播",
    "invited": "受邀参与",
    "escalation": "升级处理",
}


def _u() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def _labels(agent: Agent) -> list[str]:
    """可被 @ 的称呼：职责名、显示名、key、历史 name。长的优先匹配。"""
    out = [agent.role or "", agent.display_name or "", who(agent), agent.key or "", agent.name or ""]
    return sorted({x for x in out if x}, key=len, reverse=True)


def parse_mentions(db: Session, project_id: str, text: str) -> tuple[list[str], list[str]]:
    """解析 @ 对象。返回 (命中的 agent_id 列表, 未匹配的称呼)。未匹配必须显式返回。"""
    agents = db.scalars(select(Agent).where(Agent.project_id == project_id)).all()
    hits: list[str] = []
    unknown: list[str] = []
    for raw in MENTION_RE.findall(text):
        token = raw.strip()
        if not token:
            continue
        found = None
        for a in agents:
            for lb in _labels(a):
                if token == lb or token.startswith(lb) or lb.startswith(token):
                    found = a
                    break
            if found:
                break
        if found:
            if found.id not in hits:
                hits.append(found.id)
        elif token not in unknown:
            unknown.append(token)
    return hits, unknown


def emit(db: Session, project_id: str, kind: str, *, actor: str = "user",
         addressees: list[str] | None = None, payload: dict[str, Any] | None = None,
         commit: bool = True) -> CollabEvent:
    if kind not in EVENT_KINDS:
        raise ValueError(f"未知事件类型：{kind}")
    last = db.scalars(
        select(CollabEvent).where(CollabEvent.project_id == project_id)
        .order_by(CollabEvent.seq.desc()).limit(1)
    ).first()
    ev = CollabEvent(project_id=project_id, seq=(last.seq + 1) if last else 1, kind=kind,
                     actor=actor, addressees=addressees or [], payload=payload or {})
    db.add(ev)
    if commit:
        db.commit()
    return ev


def chat_guard(db: Session, project: Project) -> str:
    """交流守卫。与任务守卫不同：**completed / paused 仍允许交流**。

    只有急停、显式停止、预算耗尽才拒绝。
    """
    if project.emergency_stop:
        return "stopped"
    if project.status == "stopped":
        return "stopped"
    if project.spent_usd + project.reserved_usd >= project.budget_usd:
        if project.status != "blocked":
            project.status = "blocked"
            db.add(Approval(project_id=project.id, kind="budget",
                            reason=f"预算耗尽：已花 ${project.spent_usd:.4f} / 上限 ${project.budget_usd:.2f}",
                            impact="停止新的模型调用，已有成果与进度保留"))
            db.commit()
        return "budget"
    return "go"


def pick_responders(db: Session, project: Project, ev: CollabEvent) -> list[Agent]:
    """事件层的应答人选择。显式 @ 优先；无 @ 时只请主持一人。"""
    agents = {a.id: a for a in db.scalars(
        select(Agent).where(Agent.project_id == project.id, Agent.enabled == True)).all()}  # noqa: E712
    if ev.addressees:
        return [agents[i] for i in ev.addressees if i in agents][:MAX_RESPONDERS]
    from . import registry
    chair = registry.pick(agents, registry.CAP_CHAIR)
    return [chair] if chair else []


def _similar(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(1, len(sa | sb))


def _plain_reply(text: str) -> str:
    """把模型返回的 JSON 墙转成可读发言（原文留审计）。"""
    s = (text or "").strip()
    fence = re.match(r"^```(?:json|JSON)?\s*(.+?)\s*```$", s, flags=re.S)
    if fence:
        s = fence.group(1).strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
        except Exception:  # noqa: BLE001
            return s
        if isinstance(obj, dict):
            # 软件开发类模型常把"交付文件"直接当回答。聊天场景不该铺源码/JSON，
            # 只说明它想做什么，真正的文件写入属于 P3 工具执行。
            if isinstance(obj.get("files"), list):
                names = [str(f.get("path") or "未命名") for f in obj["files"] if isinstance(f, dict)]
                head = str(obj.get("summary") or "").strip()
                return (head + "\n\n" if head else "") + "准备产出： " + "、".join(names[:6]) + \
                       ("（P2 只讨论，不写入文件）" if names else "")
            if "path" in obj and "content" in obj:
                return (f"准备写入 {obj.get('path')}（{len(str(obj.get('content') or ''))} 字符）。"
                        "P2 只讨论，不写入文件。")
            if isinstance(obj.get("command"), str) or "command" in obj:
                return "准备执行一条命令。P2 不执行工具与代码，这里只记录意图。"
            if isinstance(obj.get("tasks"), list):
                titles = [str(t.get("title") or "") for t in obj["tasks"] if isinstance(t, dict)]
                return "建议拆成 " + str(len(titles)) + " 个任务： " + "；".join(titles[:5]) + \
                       ("。P2 只讨论，不派工。" if titles else "")
            lines: list[str] = []
            for k, v in obj.items():
                if isinstance(v, (list, tuple)):
                    v = "；".join(str(x) for x in v)
                elif isinstance(v, dict):
                    v = "；".join(f"{a}：{b}" for a, b in v.items())
                lines.append(f"{k}：{v}")
            return "\n\n".join(lines)
    return s


# ------------------------------------------------------------------ 投递层


def create_deliveries(db: Session, *, project_id: str, channel_id: str, msg_id: str,
                      recipients: list[str], reason: str, priority: int,
                      commit: bool = True) -> list[Delivery]:
    """幂等写入：同一 (msg_id, recipient) 只有一条，多个原因并入 reasons。"""
    out: list[Delivery] = []
    for rid in recipients:
        existing = db.scalars(select(Delivery).where(
            Delivery.msg_id == msg_id, Delivery.recipient_id == rid)).first()
        if existing:
            reasons = set(existing.reasons or [])
            if reason not in reasons:
                reasons.add(reason)
                existing.reasons = sorted(reasons)
            existing.priority = min(int(existing.priority or 9), priority)
            out.append(existing)
            continue
        dl = Delivery(project_id=project_id, channel_id=channel_id, msg_id=msg_id,
                      recipient_id=rid, reasons=[reason], priority=priority)
        db.add(dl)
        out.append(dl)
    if commit:
        db.commit()
    return out


def pending_delivery(db: Session, project_id: str) -> Delivery | None:
    return db.scalars(
        select(Delivery).where(Delivery.project_id == project_id, Delivery.state == "pending")
        .order_by(Delivery.priority, Delivery.created_at).limit(1)
    ).first()


def claim_delivery(db: Session, dl: Delivery, owner: str, ttl: int = 300) -> bool:
    expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=ttl)
    rows = db.execute(
        text("UPDATE deliveries SET state='seen', lease_owner=:o, lease_expires_at=:e, attempt=attempt+1 "
             "WHERE id=:id AND state='pending'"),
        {"o": owner, "e": expiry.isoformat(sep=" "), "id": dl.id},
    ).rowcount
    db.commit()
    db.refresh(dl)
    return bool(rows)


def settle_delivery(db: Session, dl: Delivery, state: str, reason: str = "") -> None:
    dl.state = state
    dl.decline_reason = reason[:32] if reason else ""
    dl.handled_at = now()
    dl.lease_owner = ""
    db.commit()


def requeue_delivery(db: Session, dl: Delivery, actor: str = "user") -> bool:
    """显式重投：原地复用记录，不新增行（唯一索引的意义就在这）。"""
    if dl.state == "pending":
        return False
    dl.state = "pending"
    dl.attempt = int(dl.attempt or 0) + 1
    dl.reprocess_count = int(dl.reprocess_count or 0) + 1
    dl.decline_reason = ""
    dl.handled_at = None
    db.commit()
    add_audit(db, dl.project_id, actor, "delivery.requeue",
              f"msg={dl.msg_id} to={dl.recipient_id} 第 {dl.reprocess_count} 次人工重投")
    db.commit()
    return True


def list_deliveries(db: Session, project_id: str, state: str = "") -> list[dict[str, Any]]:
    q = select(Delivery).where(Delivery.project_id == project_id)
    if state:
        q = q.where(Delivery.state == state)
    rows = db.scalars(q.order_by(Delivery.created_at.desc()).limit(200)).all()
    return [{
        "id": d.id, "msg_id": d.msg_id, "recipient_id": d.recipient_id,
        "reasons": d.reasons, "priority": d.priority, "state": d.state,
        "decline_reason": d.decline_reason, "attempt": d.attempt,
        "reprocess_count": d.reprocess_count,
    } for d in rows]


def _system_note(db: Session, project: Project, msg_type: str, content: str,
                 channel_id: str = "", meta: dict[str, Any] | None = None) -> Message:
    # 同一条深度/配额限制在同一个频道只留一张卡，避免多个成员同时触顶时刷屏。
    if msg_type == "limit_reached":
        exists = db.query(Message).filter(
            Message.project_id == project.id, Message.channel_id == channel_id,
            Message.msg_type == msg_type, Message.content == content,
        ).first()
        if exists:
            return exists
    m = Message(project_id=project.id, session_id=channel_id, channel_id=channel_id,
                sender_agent_id="system", sender_name="系统", sender_type="system",
                msg_type=msg_type, content=content, meta=meta or {})
    db.add(m)
    db.commit()
    return m


def _note_budget_pause(db: Session, project: Project, channel_id: str, detail: str = "") -> None:
    """在群里留一张预算暂停卡；同一频道只留一张，避免重投刷屏。"""
    exists = db.query(Message).filter(
        Message.project_id == project.id,
        Message.channel_id == channel_id,
        Message.msg_type == "budget_paused",
    ).first()
    if exists:
        return
    _system_note(
        db, project, "budget_paused",
        f"预算不足，已暂停新的付费调用（已花 ${project.spent_usd:.4f}，"
        f"预留 ${project.reserved_usd:.4f}，上限 ${project.budget_usd:.2f}）。"
        "本次投递未执行，进度与历史消息均已保留；补充预算后可重投该条投递。",
        channel_id, {"reason": "budget", "detail": detail[:300]})


def _note_natural_end(db: Session, project: Project, channel_id: str) -> None:
    """多成员往返后无人继续点名：写一张"自然结束"卡，绝不写成"项目完成/最终结论"。"""
    last = db.scalars(select(Message).where(
        Message.project_id == project.id, Message.channel_id == channel_id)
        .order_by(Message.seq.desc()).limit(1)).first()
    if last and last.msg_type in ("converged", "limit_reached", "budget_paused", "blocked"):
        return
    _system_note(db, project, "converged",
                 "本轮多成员交流自然结束：最后一位发言者没有继续点名。"
                 "这只表示本轮发言收束，不代表项目完成或最终裁决；你可以继续点名或补充要求。",
                 channel_id, {"reason": "no_more_addressee"})


def _pair_count(db: Session, project_id: str, a_id: str, b_id: str) -> int:
    """A→B 的成员间点名次数（用投递记录数，不看文本相似度）。"""
    rows = db.execute(text(
        "SELECT COUNT(*) FROM deliveries d JOIN messages m ON d.msg_id = m.id "
        "WHERE d.project_id=:p AND m.sender_agent_id=:a AND d.recipient_id=:b "
        "AND d.reasons LIKE '%\"mention\"%'"
    ), {"p": project_id, "a": a_id, "b": b_id}).scalar()
    return int(rows or 0)


def _derive_deliveries(db: Session, project: Project, msg: Message, channel_id: str) -> list[Delivery]:
    """成员发言里的 @ → 真实投递。这是「AI 之间能通消息」的落点。

    在 finalize 的事务里调用：投递与消息同生共死。
    """
    if project.legacy_pipeline:
        return []
    # 用户暂停的是"自主讨论"，不是"交流"：成员消息不再派生新投递，
    # 用户自己 @ 人仍会正常投递（P2-8 / V13）。
    if (project.status or "") == "paused" and msg.sender_type == "agent":
        return []
    hits, _unknown = parse_mentions(db, project.id, msg.content)
    targets = [h for h in hits if h != msg.sender_agent_id][:MAX_RESPONDERS]
    if not targets:
        return []
    if int(msg.depth or 0) >= int(project.max_depth or 3):
        _system_note(db, project, "limit_reached",
                     f"讨论链已达深度上限（{project.max_depth} 层），为避免无限递归暂停自动派生。"
                     "你可以直接点名让某位成员继续。", channel_id,
                     {"reason": "depth_limit", "limit": project.max_depth})
        return []

    out: list[Delivery] = []
    for rid in targets:
        if _pair_count(db, project.id, msg.sender_agent_id, rid) >= PAIR_QUOTA:
            agent = db.get(Agent, rid)
            _system_note(db, project, "limit_reached",
                         f"{msg.sender_name} 与 {who(agent) if agent else '该成员'} 已互问 "
                         f"{PAIR_QUOTA} 次，达到安全上限，转由你决定是否继续。", channel_id,
                         {"reason": "quota_limit", "pair": [msg.sender_agent_id, rid]})
            continue
        out.extend(create_deliveries(
            db, project_id=project.id, channel_id=channel_id, msg_id=msg.id,
            recipients=[rid], reason="mention", priority=2, commit=False,
        ))
    return out


def _delivery_instruction(db: Session, project: Project, agent: Agent, dl: Delivery,
                          trigger: Message) -> str:
    sender_label = "项目负责人" if trigger.sender_type == "user" else trigger.sender_name
    others = [who(a) for a in db.scalars(
        select(Agent).where(Agent.project_id == project.id)).all() if a.id != agent.id]
    reasons = "、".join(SYSTEM_REASONS.get(r, r) for r in (dl.reasons or []))
    extra = ""
    if (agent.capability_level or "full") != "full":
        extra = ("\n6. 你当前被标记为「仅发言」能力（此前未稳定遵循结构化输出），"
                 "只输出普通文本，不要输出 JSON 或结构化动作。")
    return (
        f"{sender_label}在群里说：\n「{trigger.content}」\n\n"
        f"这条消息与你有关（{reasons}）。请以{who(agent)}的专业职责回应。\n"
        "要求：\n"
        "1. 直接回应对方的具体内容，不要复述流程、不要罗列任务进度。\n"
        "2. 有不同意见就明确说不同在哪里、依据是什么；不要为了显得合作而附和。\n"
        "3. 只讲你职责范围内的判断；超出职责的部分说明该由谁负责。\n"
        f"4. 需要其他人补充时，在结尾用 @职责名 点名（当前团队：{'、'.join(others) or '无'}）。\n"
        "5. 信息不足以下结论就说明缺什么，不要编造。用中文，400 字以内。"
        + extra
    )


async def handle_delivery(project_id: str, dl_id: str) -> dict[str, Any]:
    """处理一条投递：真实调用模型 → 响应落库 → 提交消息与后续投递。"""
    from . import calls, engine

    with SessionLocal() as db:
        project = db.get(Project, project_id)
        dl = db.get(Delivery, dl_id)
        if not project or not dl or dl.state != "pending":
            return {"handled": False, "reason": "投递不存在或非 pending"}
        if not claim_delivery(db, dl, owner=f"drain-{project_id[:8]}"):
            return {"handled": False, "reason": "已被其他执行者领取"}

        guard = chat_guard(db, project)
        if guard != "go":
            settle_delivery(db, dl, "expired", guard)
            if guard == "budget":
                _note_budget_pause(db, project, dl.channel_id,
                                   f"已花 ${project.spent_usd:.4f}，上限 ${project.budget_usd:.2f}")
            engine.bus.publish(project_id, {"type": "chat:blocked", "reason": guard,
                                            "detail": "交流被安全边界拒绝，进度与成果保留"})
            return {"handled": False, "reason": guard}

        agent = db.get(Agent, dl.recipient_id)
        trigger = db.get(Message, dl.msg_id)
        if not agent or not agent.enabled or not trigger:
            settle_delivery(db, dl, "expired", "agent_missing")
            return {"handled": False, "reason": "成员或触发消息不存在"}

        # 暂停后不再执行"成员自主派生"的待办；用户点名产生的投递照常执行。
        if (project.status or "") == "paused" and trigger.sender_type == "agent":
            settle_delivery(db, dl, "expired", "paused")
            add_audit(db, project_id, "system", "chat.paused_skip",
                      f"成员自主投递在暂停期间未执行：{dl.msg_id} → {dl.recipient_id}")
            return {"handled": False, "reason": "paused"}

        answered = db.scalars(select(Delivery).where(
            Delivery.project_id == project_id, Delivery.state == "answered")).all()
        if len(answered) >= MAX_CHAT_ROUNDS:
            settle_delivery(db, dl, "expired", "rate_limited")
            _system_note(db, project, "limit_reached",
                         f"本项目已产生 {len(answered)} 次回答，达到交流轮次上限（{MAX_CHAT_ROUNDS}）。"
                         "这是安全限制，不是讨论得出结论。", dl.channel_id,
                         {"reason": "round_limit"})
            return {"handled": False, "reason": "chat_limit"}

        channel_id = trigger.channel_id or dl.channel_id
        try:
            provider, pcfg, model = engine.provider_for(db, agent)
        except Exception as exc:  # noqa: BLE001
            settle_delivery(db, dl, "expired", "provider_missing")
            add_audit(db, project_id, agent.key, "call.no_provider", str(exc)[:300])
            return {"handled": False, "reason": "provider_missing"}

        depth = int(trigger.depth or 0) + 1
        instruction = _delivery_instruction(db, project, agent, dl, trigger)
        messages = build_messages(db, project, agent, session_id=channel_id,
                                  purpose="reply", instruction=instruction)
        ceiling = engine.ceiling_for(pcfg, model, messages, 900)
        engine.bus.publish(project_id, {
            "type": "agent:start", "agent": agent.display_name or agent.role,
            "role": agent.role, "model": model, "provider": pcfg.name,
            "delivery_id": dl.id,
        })

        res = None
        for attempt in range(MAX_ATTEMPTS):
            call = calls.open_call(db, project_id=project_id, agent=agent, provider=pcfg.name,
                                   model=model, msg_id=dl.msg_id, delivery_id=dl.id, attempt=attempt)
            if not calls.claim(db, call, owner=f"drain-{project_id[:8]}"):
                return {"handled": False, "reason": "该调用已被领取"}
            try:
                calls.reserve(db, project, call, ceiling)
            except Exception as exc:  # noqa: BLE001
                settle_delivery(db, dl, "expired", "budget")
                # D2 要求"说明原因"必须落在群内可见记录，不能只发一个前端提示。
                _note_budget_pause(db, project, channel_id, str(exc))
                engine.bus.publish(project_id, {
                    "type": "chat:paused", "reason": "budget",
                    "detail": f"预算不足，已停止新的付费调用：{exc}",
                })
                return {"handled": False, "reason": "budget"}

            calls.mark_sent(db, call, {"instruction": instruction[:1500], "model": model})
            try:
                res = await provider.chat(messages, model, temperature=0.35, max_tokens=900,
                                          json_mode=False)
            except GatewayError as exc:
                # status=0 表示"请求可能已到达服务商但没有结论" → 结果未知，不重试
                if int(getattr(exc, "status", 0) or 0) == 0:
                    calls.mark_unknown(db, call, f"{type(exc).__name__}: {exc}")
                    settle_delivery(db, dl, "expired", "unknown")
                    engine.bus.publish(project_id, {
                        "type": "chat:error", "agent": agent.display_name or agent.role,
                        "detail": f"调用结果未知（可能已计费），已保留预算占用：{exc}"[:300],
                        "unknown": True,
                    })
                    return {"handled": False, "reason": "unknown"}
                calls.fail(db, call, exc, retryable=bool(getattr(exc, "retryable", False)))
                if getattr(exc, "retryable", False) and attempt + 1 < MAX_ATTEMPTS:
                    continue
                settle_delivery(db, dl, "expired", "failed")
                engine.bus.publish(project_id, {
                    "type": "chat:error", "agent": agent.display_name or agent.role,
                    "detail": f"{type(exc).__name__}: {exc}"[:300],
                })
                return {"handled": False, "reason": "failed"}
            except asyncio.CancelledError:
                calls.cancel(db, call, "任务被取消")
                settle_delivery(db, dl, "expired", "cancelled")
                raise
            except Exception as exc:  # noqa: BLE001
                calls.mark_unknown(db, call, f"{type(exc).__name__}: {exc}")
                settle_delivery(db, dl, "expired", "unknown")
                return {"handled": False, "reason": "unknown"}
            break

        if res is None:
            settle_delivery(db, dl, "expired", "failed")
            return {"handled": False, "reason": "failed"}

        calls.mark_response(db, call, res)
        plain = _plain_reply(res.text)
        if plain != res.text:
            add_audit(db, project_id, agent.key, "chat.json_normalized", res.text[:2000])

        def _deliver(db2: Session, msg: Message) -> list[Delivery]:
            return _derive_deliveries(db2, project, msg, channel_id)

        try:
            msg = calls.finalize(
                db, call, agent=agent, session_id=channel_id, msg_type="answer", content=plain,
                deliveries=_deliver, depth=depth,
                meta={"in_reply_to": dl.msg_id, "delivery_id": dl.id,
                      "capability_level": agent.capability_level or "full"},
            )
        except Exception as exc:  # noqa: BLE001
            # 提交事务失败：响应仍在库里（response_received），恢复时能重提，不必再花钱
            settle_delivery(db, dl, "expired", "commit_failed")
            add_audit(db, project_id, agent.key, "chat.commit_failed",
                      f"{type(exc).__name__}: {exc}"[:400])
            engine.bus.publish(project_id, {
                "type": "chat:error", "agent": agent.display_name or agent.role,
                "detail": f"回复已收到但保存失败，系统会在重启后自动补存：{type(exc).__name__}"[:300],
            })
            return {"handled": False, "reason": "commit_failed"}
        settle_delivery(db, dl, "answered")
        engine.bus.publish(project_id, {
            "type": "agent:message", "id": msg.id, "agent": agent.display_name or agent.role,
            "role": agent.role, "msg_type": "answer", "content": plain, "model": res.model,
            "provider": res.provider, "tokens": res.prompt_tokens + res.completion_tokens,
            "cost": res.cost_usd, "latency_ms": res.latency_ms, "call_id": call.id,
            "delivery_id": dl.id,
        })
        latest = db.get(Project, project_id)
        engine.bus.publish(project_id, {"type": "usage", "spent": latest.spent_usd,
                                        "budget": latest.budget_usd,
                                        "reserved": latest.reserved_usd})
        return {"handled": True, "responder": agent.id, "message_id": msg.id, "call_id": call.id}


# ------------------------------------------------------------------ 事件与循环


def handle_event(project_id: str, ev_id: str) -> dict[str, Any]:
    """把一个协作事件转成投递。事件本身只作审计，不再直接驱动模型。"""
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        ev = db.get(CollabEvent, ev_id)
        if not project or not ev or ev.status != "pending":
            return {"handled": False, "reason": "事件不存在或已处理"}
        if ev.kind != "user_message":
            ev.status = "handled"
            ev.note = "P2 只处理 user_message，其余类型待后续阶段"
            db.commit()
            return {"handled": True, "responders": []}

        msg_id = str(ev.payload.get("message_id") or "")
        trigger = db.get(Message, msg_id) if msg_id else None
        channel_id = (trigger.channel_id if trigger else "") or ""
        if not channel_id:
            sess = db.scalars(select(SessionRow).where(SessionRow.project_id == project_id)
                              .order_by(SessionRow.created_at.desc())).first()
            channel_id = sess.id if sess else ""
        if trigger is None:
            # 兼容无 message_id 的旧事件：补一条用户消息，保证投递能挂到真实消息上
            trigger = Message(project_id=project_id, session_id=channel_id, channel_id=channel_id,
                              sender_agent_id="user", sender_name="你", sender_type="user",
                              msg_type="decision", content=str(ev.payload.get("text", "")))
            db.add(trigger)
            db.commit()
            msg_id = trigger.id

        responders = pick_responders(db, project, ev)
        ids = [a.id for a in responders]
        if not ids:
            ev.status = "handled"
            ev.note = "没有可应答成员"
            db.commit()
            return {"handled": True, "responders": []}

        for rid in ids:
            create_deliveries(db, project_id=project_id, channel_id=channel_id, msg_id=msg_id,
                              recipients=[rid], reason="mention" if ev.addressees else "chair",
                              priority=1 if ev.addressees else 3, commit=False)
        db.commit()

        ev.status = "handled"
        ev.note = f"派生 {len(ids)} 条投递"
        db.commit()
        return {"handled": True, "responders": ids, "deliveries": len(ids)}


async def drain(project_id: str) -> None:
    """先转事件，再逐条消费投递。"""
    processed = 0
    while processed < MAX_CHAIN:
        with SessionLocal() as db:
            project = db.get(Project, project_id)
            if not project:
                return
            ev = db.scalars(select(CollabEvent).where(
                CollabEvent.project_id == project_id, CollabEvent.status == "pending")
                .order_by(CollabEvent.seq).limit(1)).first()
            ev_id = ev.id if ev else ""
            dl = None if ev_id else pending_delivery(db, project_id)
            dl_id = dl.id if dl else ""
        if ev_id:
            handle_event(project_id, ev_id)
            continue
        if not dl_id:
            if processed >= 2:
                with SessionLocal() as s2:
                    proj = s2.get(Project, project_id)
                    last = s2.scalars(select(Message).where(
                        Message.project_id == project_id).order_by(Message.seq.desc()).limit(1)).first()
                    if proj and last and last.channel_id:
                        _note_natural_end(s2, proj, last.channel_id)
            return
        await handle_delivery(project_id, dl_id)
        processed += 1

    with SessionLocal() as db:
        project = db.get(Project, project_id)
        if project:
            sess = db.scalars(select(SessionRow).where(SessionRow.project_id == project_id)
                              .order_by(SessionRow.created_at.desc())).first()
            _system_note(db, project, "limit_reached",
                         f"本轮自动协作已达单次处理上限（{MAX_CHAIN} 条投递），暂停等待你确认。"
                         "这是安全限制，不代表讨论结束。", sess.id if sess else "",
                         {"reason": "chain_limit"})


def wake(project_id: str) -> bool:
    t = _loops.get(project_id)
    if t and not t.done():
        return False
    task = asyncio.create_task(drain(project_id))
    _loops[project_id] = task
    return True


def cancel(project_id: str) -> bool:
    """急停时取消聊天循环；内存任务丢失后，残留投递由调用方统一过期。"""
    t = _loops.pop(project_id, None)
    if t and not t.done():
        t.cancel()
        return True
    return False
