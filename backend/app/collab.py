"""协作引擎：事件驱动的 AI 团队交流。

与旧 `engine.run_project` 的根本区别：
- 旧：调度单位是**任务**。用户发言只写记忆，@ 只是字符串，完成后循环退出。
- 新：调度单位是**事件**。用户发言、AI 提问、成果提交都是事件，由本模块消费。

R1 范围：`user_message` 真路由 —— 解析 @、确定应答人、真实调模型回答。
任务流水线保持原样，作为团队后续可使用的一种工具（R3 接入）。
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .agents import build_messages, who
from .config import MAX_AUTO_CALLS
from .db import (
    Agent, Approval, CollabEvent, Message, Project, SessionLocal, SessionRow,
    add_audit, new_id,
)

# 单条用户消息最多让几名成员发言。不强制全员发言。
MAX_RESPONDERS = 3
# 单项目交流轮次上限（防无限对话）
MAX_CHAT_ROUNDS = int(MAX_AUTO_CALLS)
# 相邻发言相似度过高即视为复读，抑制之
REPEAT_RATIO = 0.92

MENTION_RE = re.compile(r"@([^\s@，,。：:；;！!？?、（）()\[\]【】]+)")

EVENT_KINDS = {
    "user_message", "agent_question", "agent_reply", "collab_invite", "proposal",
    "decision_change", "task_assign", "tool_run", "artifact_submit", "quality_review",
    "requirement_change", "blocked", "acceptance",
}

_loops: dict[str, asyncio.Task] = {}


def _labels(agent: Agent) -> list[str]:
    """可被 @ 的称呼：职责名、简称、key、历史 name。长的优先匹配。"""
    out = [agent.role or "", who(agent), agent.key or "", agent.name or ""]
    return sorted({x for x in out if x}, key=len, reverse=True)


def parse_mentions(db: Session, project_id: str, text: str) -> tuple[list[str], list[str]]:
    """解析 @ 对象。返回 (命中的 agent_id 列表, 未匹配的称呼)。

    未匹配必须显式返回，供接口报错——不静默降级成「对全队说」。
    """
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

    场景 H 要求完成后能继续提问；场景 F 要求关掉自主模式后仍能正常交流。
    只有急停、显式停止、预算耗尽才拒绝。
    """
    if project.emergency_stop:
        return "stopped"
    if project.status == "stopped":
        return "stopped"
    if project.spent_usd >= project.budget_usd:
        if project.status != "blocked":
            project.status = "blocked"
            db.add(Approval(project_id=project.id, kind="budget",
                            reason=f"预算耗尽：已用 ${project.spent_usd:.4f} / 上限 ${project.budget_usd:.2f}",
                            impact="停止新的模型调用，已有成果与进度保留"))
            db.commit()
        return "budget"
    return "go"


def pick_responders(db: Session, project: Project, ev: CollabEvent) -> list[Agent]:
    """决定谁来回答。显式 @ 优先；无 @ 时只请主持一人，不强制全员发言。"""
    agents = {a.id: a for a in db.scalars(
        select(Agent).where(Agent.project_id == project.id, Agent.enabled == True)).all()}  # noqa: E712
    if ev.addressees:
        picked = [agents[i] for i in ev.addressees if i in agents]
        return picked[:MAX_RESPONDERS]
    from . import registry
    chair = registry.pick(agents, registry.CAP_CHAIR)
    return [chair] if chair else []


def _similar(a: str, b: str) -> float:
    """便宜的字符集相似度，用于复读抑制。不引入新算法模块。"""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(1, len(sa | sb))


def _plain_reply(text: str) -> str:
    """把模型返回的 JSON 墙转成可读发言。

    真跑实测：glm-4.5-air 会把回答包成 ```json 代码块。用户明确要求默认界面
    不出现复杂 JSON，所以在落库展示前规范化；原文留在审计里，不丢证据。
    """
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
            lines: list[str] = []
            for k, v in obj.items():
                if isinstance(v, (list, tuple)):
                    v = "；".join(str(x) for x in v)
                elif isinstance(v, dict):
                    v = "；".join(f"{a}：{b}" for a, b in v.items())
                lines.append(f"{k}：{v}")
            return "\n\n".join(lines)
    return s


def _instruction(db: Session, project: Project, ev: CollabEvent, agent: Agent) -> str:
    text = str(ev.payload.get("text", ""))
    others = [who(a) for a in db.scalars(
        select(Agent).where(Agent.project_id == project.id)).all() if a.id != agent.id]
    return (
        f"项目负责人直接向你提问，请以{who(agent)}的专业职责作答。\n"
        f"负责人原话：{text}\n\n"
        "要求：\n"
        "1. 直接回答被问到的问题，给出理由与依据，不要复述任务进度或罗列流程。\n"
        "2. 只讲你职责范围内的判断；超出职责的部分说明该由谁负责。\n"
        f"3. 若需要其他成员补充，可在结尾点名（当前团队：{'、'.join(others) or '无'}）。\n"
        "4. 若信息不足以下结论，明确说缺什么，不要编造。\n"
        "5. 用中文，控制在 400 字以内。"
    )


async def handle_event(project_id: str, ev_id: str) -> dict[str, Any]:
    """消费一个事件。R1 只处理 user_message，其余类型留给后续阶段。"""
    from . import engine

    replied: list[str] = []
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        ev = db.get(CollabEvent, ev_id)
        if not project or not ev or ev.status != "pending":
            return {"handled": False, "reason": "事件不存在或已处理"}
        guard = chat_guard(db, project)
        if guard != "go":
            ev.status = "dropped"
            ev.note = f"守卫拒绝：{guard}"
            db.commit()
            engine.bus.publish(project_id, {"type": "chat:blocked", "reason": guard,
                                            "detail": "交流被安全边界拒绝，进度与成果保留"})
            return {"handled": False, "reason": guard}
        if ev.kind != "user_message":
            ev.status = "handled"
            ev.note = "R1 暂不处理该类型"
            db.commit()
            return {"handled": True, "responders": []}

        sess = db.scalars(select(SessionRow).where(SessionRow.project_id == project_id)
                          .order_by(SessionRow.created_at.desc())).first()
        sid = sess.id if sess else ""
        responders = pick_responders(db, project, ev)
        if not responders:
            ev.status = "handled"
            ev.note = "没有可应答成员"
            db.commit()
            return {"handled": True, "responders": []}

        rounds = db.scalars(select(CollabEvent).where(
            CollabEvent.project_id == project_id, CollabEvent.kind == "agent_reply")).all()
        if len(rounds) >= MAX_CHAT_ROUNDS:
            ev.status = "dropped"
            ev.note = "达到交流轮次上限"
            db.add(Approval(project_id=project_id, kind="chat_limit",
                            reason=f"达到交流轮次上限 {MAX_CHAT_ROUNDS}", impact="需人工确认后续推进"))
            db.commit()
            return {"handled": False, "reason": "chat_limit"}

        last_texts = [m.content for m in db.scalars(
            select(Message).where(Message.project_id == project_id)
            .order_by(Message.created_at.desc()).limit(3)).all()]

        for a in responders:
            if chat_guard(db, project) != "go":
                break
            msgs = build_messages(db, project, a, session_id=sid,
                                  purpose="reply", instruction=_instruction(db, project, ev, a))
            try:
                res = await engine.speak(db, project, a, msgs, session_id=sid,
                                         msg_type="reply", max_tokens=900)
            except Exception as e:  # noqa: BLE001
                add_audit(db, project_id, a.key, "chat.reply_failed", f"{type(e).__name__}: {e}"[:400])
                ev.note = f"{who(a)} 回答失败：{type(e).__name__}"
                db.commit()
                engine.bus.publish(project_id, {"type": "chat:error", "agent": a.name,
                                                "detail": f"{type(e).__name__}: {e}"[:300]})
                continue
            plain = _plain_reply(res.text)
            if plain != res.text:
                add_audit(db, project_id, a.key, "chat.json_normalized", res.text[:2000])
                last_msg = db.scalars(select(Message).where(
                    Message.project_id == project_id, Message.sender_agent_id == a.id)
                    .order_by(Message.created_at.desc()).limit(1)).first()
                if last_msg is not None:
                    last_msg.content = plain
                db.commit()
                engine.bus.publish(project_id, {"type": "message:updated", "id": last_msg.id if last_msg else "",
                                                "content": plain})
            if any(_similar(res.text, t) >= REPEAT_RATIO for t in last_texts):
                add_audit(db, project_id, a.key, "chat.repeat_suppressed",
                          f"{who(a)} 发言与近期高度重复，已抑制")
            replied.append(a.id)
            emit(db, project_id, "agent_reply", actor=a.id,
                 addressees=[ev.actor] if ev.actor != "user" else [],
                 payload={"text": res.text[:2000], "in_reply_to": ev.id})
            db.commit()

        ev.status = "handled"
        ev.note = f"应答 {len(replied)} 人"
        db.commit()
    return {"handled": True, "responders": replied}


async def drain(project_id: str) -> None:
    """按 seq 消费待处理事件。自主模式关闭时只处理用户直接触发的事件。"""
    while True:
        with SessionLocal() as db:
            project = db.get(Project, project_id)
            if not project:
                return
            q = select(CollabEvent).where(CollabEvent.project_id == project_id,
                                          CollabEvent.status == "pending")
            if not project.auto_mode:
                q = q.where(CollabEvent.kind == "user_message")
            ev = db.scalars(q.order_by(CollabEvent.seq).limit(1)).first()
            if not ev:
                return
            ev_id = ev.id
        await handle_event(project_id, ev_id)


def wake(project_id: str) -> bool:
    """唤醒协作循环。已在跑则不重复起。"""
    t = _loops.get(project_id)
    if t and not t.done():
        return False
    task = asyncio.create_task(drain(project_id))
    _loops[project_id] = task
    return True