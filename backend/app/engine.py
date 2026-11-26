"""编排引擎：会议室 → 决策冻结 → 任务拆解 → DAG 执行 → 独立审查 → 返工 → 验收。

设计要点（对应规格第九、十、十五、十六章）：
- 任务状态机：PENDING/READY/RUNNING/BLOCKED/WAITING_APPROVAL/IN_REVIEW/REWORK/COMPLETED/FAILED/CANCELLED
- 执行者与审查者强制不同实例
- 每次模型调用前预留预算，调用后按实际结算
- 崩溃恢复：重启时把 RUNNING 打回 READY，COMPLETED 不重跑
- 无无限循环：任务重试上限 + 全局调用上限 + 预算上限
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import re
import traceback
import time
from pathlib import Path
from typing import Any, AsyncIterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import codegen, dag, registry, tools, verify
from .agents import (
    TEAM_TEMPLATE, BudgetExceeded, build_messages, cross_vendor, ensure_team, get_agent, invoke,
    recall_memory, reserve_budget, settle_budget, vendor_of, who,
)
from .config import MAX_AUTO_CALLS, MAX_TOKENS_DEFAULT, WORKSPACE_DIR, decrypt_secret
from .db import (
    Agent, Approval, Artifact, Checkpoint, Decision, Delivery, MemoryEntry, Message, Project, Provider,
    SessionLocal, SessionRow, Span, Task, TaskAttempt, ToolCall, UsageRecord, add_audit, new_id, now,
)
from .gateway import ChatResult, Mock, OpenAICompat, build_provider, compute_cost, estimate_tokens
from .tracing import now_ms

_JSON_RE = re.compile(r"\{[\s\S]*\}")

# 追踪上下文：asyncio 每个分支会复制 contextvar，天然做到并行任务的 span 父子隔离
_TRACE: contextvars.ContextVar[str] = contextvars.ContextVar("nexus_trace", default="")
_PARENT: contextvars.ContextVar[str] = contextvars.ContextVar("nexus_parent", default="")
MAX_PARALLEL_TASKS = 3
MAX_FILES_PER_TASK = 24
# 产出里出现这些文件名，说明交付物自带测试脚本，必须真跑而不是只做静态阅读
_TEST_SCRIPT_RE = re.compile(r"(^|/)(check|test|tests|spec)[\w.-]*\.(js|mjs|cjs|py)$|_test\.py$|^test_", re.I)
TEST_SCRIPT_RE = _TEST_SCRIPT_RE  # 供零成本复核接口复用同一套识别规则


class EventBus:
    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue]] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}

    def publish(self, project_id: str, event: dict[str, Any]) -> None:
        e = {"ts": time.time(), **event}
        hist = self._history.setdefault(project_id, [])
        hist.append(e)
        if len(hist) > 400:
            del hist[:-300]
        for q in self._queues.get(project_id, []):
            try:
                q.put_nowait(e)
            except asyncio.QueueFull:
                pass

    async def stream(self, project_id: str) -> AsyncIterator[dict[str, Any]]:
        q: asyncio.Queue = asyncio.Queue(maxsize=300)
        self._queues.setdefault(project_id, []).append(q)
        try:
            for e in self._history.get(project_id, [])[-60:]:
                yield e
            while True:
                try:
                    yield await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield {"type": "ping", "ts": time.time()}
        finally:
            lst = self._queues.get(project_id, [])
            if q in lst:
                lst.remove(q)


bus = EventBus()
_running: dict[str, asyncio.Task] = {}


def parse_json_loose(text: str) -> dict[str, Any] | None:
    try:
        return json.loads(text)
    except Exception:
        pass
    m = _JSON_RE.search(text or "")
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def provider_for(db: Session, agent: Agent) -> tuple[Any, Provider, str]:
    p = db.get(Provider, agent.provider_id)
    if not p:
        raise RuntimeError(f"智能体「{who(agent)}」未绑定模型服务商")
    cfg = {
        "name": p.name, "kind": p.kind, "base_url": p.base_url,
        "api_key": decrypt_secret(p.api_key_enc), "models": p.models or {},
    }
    model = agent.model or next(iter((p.models or {}).keys()), "")
    if not model:
        raise RuntimeError(f"智能体「{who(agent)}」没有可用模型")
    return build_provider(cfg), p, model


def ceiling_for(p: Provider, model: str, messages: list[dict[str, str]], max_tokens: int) -> float:
    pt = estimate_tokens(json.dumps(messages, ensure_ascii=False))
    return compute_cost(p.models or {}, model, pt, max_tokens)


def record_message(db: Session, project_id: str, session_id: str, agent: Agent, res: ChatResult,
                   msg_type: str, task_id: str = "") -> Message:
    m = Message(
        project_id=project_id, session_id=session_id, sender_agent_id=agent.id, sender_name=agent.name,
        msg_type=msg_type, content=res.text, model=res.model, prompt_tokens=res.prompt_tokens,
        completion_tokens=res.completion_tokens, cost_usd=res.cost_usd, task_id=task_id,
    )
    db.add(m)
    db.add(UsageRecord(
        project_id=project_id, agent_id=agent.id, task_id=task_id, provider=res.provider,
        model=res.model, prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens,
        cost_usd=res.cost_usd, ok=True, latency_ms=res.latency_ms, is_estimate=res.is_estimate,
    ))
    agent.calls_used = (agent.calls_used or 0) + 1
    db.commit()
    return m


def open_span(db: Session, project_id: str, kind: str, name: str, *, agent_key: str = "",
              task_id: str = "", attrs: dict[str, Any] | None = None) -> Span:
    s = Span(project_id=project_id, trace_id=_TRACE.get() or new_id("tr_"),
             parent_id=_PARENT.get(), kind=kind, name=name[:200], agent_key=agent_key,
             task_id=task_id, started_ms=now_ms(), attrs=attrs or {})
    db.add(s)
    db.commit()
    return s


def close_span(db: Session, s: Span, *, status: str = "ok", tokens: int = 0,
               cost: float = 0.0, extra: dict[str, Any] | None = None) -> None:
    s.ended_ms = now_ms()
    s.status = status
    s.tokens = tokens
    s.cost_usd = cost
    if extra:
        a = dict(s.attrs or {})
        a.update(extra)
        s.attrs = a
    db.commit()


async def speak(db: Session, project: Project, agent: Agent, messages: list[dict[str, str]], *,
                session_id: str, msg_type: str = "proposal", task_id: str = "",
                json_mode: bool = False, max_tokens: int = 1200) -> ChatResult:
    provider, pcfg, model = provider_for(db, agent)
    if agent.calls_used >= agent.max_calls:
        raise BudgetExceeded(f"智能体 {who(agent)} 已达调用上限 {agent.max_calls}")
    ceiling = ceiling_for(pcfg, model, messages, max_tokens)
    reserved = reserve_budget(db, project, ceiling)
    sp = open_span(db, project.id, "model", f"{who(agent)}·{msg_type}", agent_key=agent.key,
                   task_id=task_id, attrs={"provider": pcfg.name, "model": model,
                                          "max_tokens": max_tokens, "json_mode": json_mode})
    bus.publish(project.id, {"type": "agent:start", "agent": agent.name, "role": agent.role,
                             "model": model, "provider": pcfg.name, "task_id": task_id,
                             "span_id": sp.id})
    try:
        res = await invoke(provider, agent, messages, model=model, json_mode=json_mode, max_tokens=max_tokens)
    except Exception as e:  # noqa: BLE001
        settle_budget(db, project, reserved, 0.0)
        close_span(db, sp, status="error", extra={"error": f"{type(e).__name__}: {e}"[:400]})
        raise
    settle_budget(db, project, reserved, res.cost_usd)
    close_span(db, sp, tokens=res.prompt_tokens + res.completion_tokens, cost=res.cost_usd,
               extra={"latency_ms": res.latency_ms, "is_estimate": res.is_estimate})
    # 输出 token 明显超出申请额度 = 该模型的思考没被 max_tokens 约束住，
    # 预算天花板会失真。必须留痕并推给界面，而不是让用户事后看账单才发现。
    if res.completion_tokens > max_tokens * 1.5:
        detail = (f"{who(agent)}/{res.model} 申请 {max_tokens} token，实际输出 {res.completion_tokens}，"
                  f"本次 ${res.cost_usd:.6f}（预估上限 ${ceiling:.6f}）")
        add_audit(db, project.id, agent.key, "cost.overrun", detail)
        db.commit()
        bus.publish(project.id, {"type": "cost:overrun", "agent": agent.name, "role": agent.role,
                                 "detail": detail, "cost": res.cost_usd})
    msg = record_message(db, project.id, session_id, agent, res, msg_type, task_id)
    bus.publish(project.id, {
        "type": "agent:message", "id": msg.id, "agent": agent.name, "role": agent.role, "msg_type": msg_type,
        "model": res.model, "provider": res.provider, "content": res.text,
        "tokens": res.prompt_tokens + res.completion_tokens, "cost": res.cost_usd,
        "latency_ms": res.latency_ms, "is_estimate": res.is_estimate, "task_id": task_id,
    })
    bus.publish(project.id, {"type": "usage", "spent": project.spent_usd, "budget": project.budget_usd,
                             "reserved": project.reserved_usd})
    return res


def _set_task(db: Session, task: Task, status: str, note: str = "") -> None:
    task.status = status
    if note:
        task.review_note = note
    db.commit()
    bus.publish(task.project_id, {"type": "task:update", "id": task.id, "title": task.title,
                                  "status": status, "attempts": task.attempts})


def _audit_tool(db: Session, project: Project, task: Task, agent: Agent, tool: str,
                args: dict[str, Any], result: dict[str, Any]) -> None:
    db.add(ToolCall(
        project_id=project.id, task_id=task.id, agent_id=agent.id, tool=tool, args=args,
        ok=bool(result.get("ok", True)), exit_code=int(result.get("exit_code", 0)),
        stdout=str(result.get("stdout", "")), stderr=str(result.get("stderr", "")),
        duration_ms=int(result.get("duration_ms", 0)),
    ))
    db.commit()


async def meeting_and_plan(project_id: str) -> None:
    """阶段一：独立思考 → 交叉质疑 → 负责人裁决 → 冻结决策 → 拆任务。"""
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        if not project:
            return
        agents = {a.key: a for a in db.scalars(select(Agent).where(Agent.project_id == project_id)).all()}
        if not agents:
            raise RuntimeError("项目缺少智能体团队")
        sess = SessionRow(project_id=project_id, topic="需求评审与技术方案", mode="independent")
        db.add(sess)
        db.commit()
        sid = sess.id
        bus.publish(project_id, {"type": "meeting:start", "session_id": sid, "topic": sess.topic})

        # 1) 独立立场：除主持外全部成员并行，互不可见。
        # 不再写死 pm/arch/test/reviewer 四个人 —— 团队里有几个专家就该有几个人发言。
        targets = registry.speakers(agents)
        prepared = []
        for a in targets:
            msgs = build_messages(db, project, a, purpose="stance",
                                  instruction="针对该项目给出你的独立立场：必须包含你反对的做法、以及一个可验证的判断标准。不超过 250 字。"
                                              "本阶段只写自然语言立场，禁止输出 JSON、代码块、shell 命令或审查结论格式——那些是后续阶段的事。")
            provider, pcfg, model = provider_for(db, a)
            ceiling = ceiling_for(pcfg, model, msgs, 400)
            reserved = reserve_budget(db, project, ceiling)
            prepared.append((a, msgs, provider, model, pcfg, reserved, 400))

        async def run_one(item):
            a, msgs, provider, model, pcfg, reserved, mx = item
            try:
                res = await invoke(provider, a, msgs, model=model, max_tokens=mx, temperature=0.4)
                return a, res, "", reserved
            except Exception as e:  # 单个失败不拖垮会议
                return a, None, str(e), reserved

        results = await asyncio.gather(*[run_one(x) for x in prepared])
        for a, res, err, reserved in results:
            if res:
                settle_budget(db, project, reserved, res.cost_usd)
                msg = record_message(db, project_id, sid, a, res, "proposal")
                bus.publish(project_id, {"type": "agent:message", "id": msg.id, "agent": a.name, "role": a.role,
                                         "msg_type": "proposal", "content": res.text, "model": res.model,
                                         "cost": res.cost_usd, "tokens": res.prompt_tokens + res.completion_tokens})
            else:
                settle_budget(db, project, reserved, 0.0)
                bus.publish(project_id, {"type": "agent:error", "agent": a.name, "error": err})

        # 2) 交叉质疑：每人看到其他人的立场，必须点名反驳
        digest = "\n".join(f"{who(r[0])}：{r[1].text[:400]}" for r in results if r[1])
        for a in targets:
            msgs = build_messages(db, project, a, purpose="challenge",
                                  extra=f"【其他成员立场】\n{digest}",
                                  instruction="你必须点名反驳至少一个具体观点，并说明如果坚持你的方案，最坏后果是什么。不超过 200 字。"
                                              "本阶段只写自然语言反驳，禁止输出 JSON、代码块、shell 命令或审查结论格式。")
            try:
                res = await speak(db, project, a, msgs, session_id=sid, msg_type="objection", max_tokens=600)
            except Exception as e:
                bus.publish(project_id, {"type": "agent:error", "agent": a.name, "error": str(e)})

        # 3) 负责人裁决并冻结决策
        lead = registry.pick(agents, registry.CAP_CHAIR)
        if lead:
            name_map = {a.name: who(a) for a in agents.values()}
            summary = "\n".join(
                f"{name_map.get(m.sender_name, m.sender_name)}（{m.msg_type}）：{m.content[:300]}"
                for m in db.scalars(select(Message).where(Message.session_id == sid).order_by(Message.created_at)).all()
            )
            msgs = build_messages(db, project, lead, purpose="decide", extra=f"【完整会议记录】\n{summary}",
                                  instruction="你现在做裁决：给出被采纳方案、被否决方案及理由、三个必须遵守的约束、以及明确的验收标准。不要复述讨论，只给结论。")
            res = await speak(db, project, lead, msgs, session_id=sid, msg_type="decision", max_tokens=800)
            d = Decision(
                project_id=project_id, code=f"D-{len(db.scalars(select(Decision).where(Decision.project_id == project_id)).all()) + 1:03d}",
                topic="需求范围与技术方案", evidence=summary[:3000], rationale=res.text,
                status="frozen", approver=who(lead),
            )
            db.add(d)
            db.add(MemoryEntry(project_id=project_id, scope="team", content=f"冻结决策：{res.text[:800]}", source=sid, pinned=True))
            db.commit()
            bus.publish(project_id, {"type": "decision", "code": d.code, "content": res.text[:1200]})

            # 4) 拆任务。assignee 候选必须来自**当前真实团队**，不能写死 dev/reviewer，
            # 否则游戏策划、文献研究员这类角色永远分不到任务。
            roster = "；".join(
                f'{a.key}={who(a)}（能力：{"/".join(sorted(registry.caps_of(a))) or "无"}）'
                for a in agents.values() if a is not None)
            plan_msgs = build_messages(
                db, project, lead, purpose="plan",
                extra=f"【冻结决策】\n{res.text[:1500]}\n【当前团队成员与能力】\n{roster}",
                instruction=("把项目拆成不超过 8 个可执行任务，只输出 JSON，不要解释。格式："
                             '{"tasks":[{"title":"...","goal":"...","acceptance":["可验证的标准"],'
                             '"assignee":"成员key","deps":[],"outputs":["相对路径"],"priority":1}]}。'
                             "assignee 只能取上面团队名单里出现过的 key，按能力匹配分派，"
                             "不要分给不具备该能力的成员；没有写文件能力的团队就不要安排写代码任务。"
                             "deps 用从 1 开始的任务序号；outputs 写这个任务会产出/修改的文件路径，"
                             "两个任务的 outputs 不要重叠，重叠会被强制串行。"),
            )
            pres = await speak(db, project, lead, plan_msgs, session_id=sid, msg_type="task_assignment",
                               json_mode=True, max_tokens=1000)
            plan = parse_json_loose(pres.text) or {}
            _create_tasks(db, project, agents, plan.get("tasks") or [])

        sess.status = "closed"
        db.commit()
        bus.publish(project_id, {"type": "meeting:end", "session_id": sid})


def _agent_id(agents: dict[str, Agent], key: str) -> str:
    a = agents.get(key)
    return a.id if a else ""


def _create_tasks(db: Session, project: Project, agents: dict[str, Agent], items: list[dict[str, Any]]) -> None:
    if not items:
        # 兜底任务按团队真实能力生成：没有 write_files 就不安排写代码
        producer_key = (getattr(registry.pick(agents, registry.CAP_WRITE), "key", "")
                        or getattr(registry.pick(agents, registry.CAP_RESEARCH), "key", "")
                        or getattr(registry.pick(agents, registry.CAP_ANALYZE), "key", ""))
        reviewer_key = getattr(registry.pick(agents, registry.CAP_REVIEW), "key", "")
        items = [
            {"title": "产出核心成果", "goal": project.brief[:200], "acceptance": ["可验证", "覆盖主要需求"],
             "assignee": producer_key, "deps": []},
            {"title": "独立质量审查", "goal": "按验收标准逐条核对", "acceptance": ["给出 PASS/FAIL 与证据"],
             "assignee": reviewer_key, "deps": ["1"]},
        ]
    items = items[:12]
    created: list[Task] = []
    for i, it in enumerate(items, start=1):
        owner = (_agent_id(agents, str(it.get("assignee") or ""))
                 or getattr(registry.pick(agents, registry.CAP_WRITE), "id", "")
                 or getattr(registry.pick(agents, registry.CAP_RESEARCH), "id", "")
                 or getattr(registry.pick(agents, registry.CAP_ANALYZE), "id", ""))
        t = Task(
            project_id=project.id, title=str(it.get("title") or f"任务 {i}")[:180],
            goal=str(it.get("goal") or ""), acceptance=list(it.get("acceptance") or []),
            assignee_id=owner,
            reviewer_id=getattr(registry.pick(agents, registry.CAP_REVIEW), "id", ""),
            priority=int(it.get("priority") or 2), attempts=0, max_attempts=3,
            budget_usd=float(it.get("estimate_usd") or 0.5),
            status="PENDING", deps=[],
            outputs=[str(x).replace("\\", "/") for x in (it.get("outputs") or [])][:24],
        )
        db.add(t)
        created.append(t)
    db.flush()
    # 序号 → 真实 id
    id_list = [t.id for t in created]
    edges: dict[str, list[str]] = {}
    for i, it in enumerate(items, start=1):
        t = created[i - 1]
        raw_deps = [str(x) for x in (it.get("deps") or [])]
        real: list[str] = []
        for d in raw_deps:
            if d.isdigit() and 1 <= int(d) <= len(created):
                dep_id = created[int(d) - 1].id
                if dep_id != t.id and dep_id not in real:
                    real.append(dep_id)
        edges[t.id] = real
    # 环检测：有环的任务集永远跑不完，必须在入口拆环而不是运行时卡死
    cyc = dag.detect_cycle(id_list, edges)
    if cyc:
        add_audit(db, project.id, "engine", "dag.cycle_broken",
                  f"模型给出的依赖存在环：{' → '.join(cyc[:6])}；已断开环上最后一条边")
        for n in cyc[:-1]:
            if cyc[-1] in edges.get(n, []):
                edges[n] = [d for d in edges[n] if d != cyc[-1]]
                break
    waves = dag.layers(id_list, edges)
    for t in created:
        t.deps = edges[t.id]
        t.wave = waves.get(t.id, 0)
        t.status = "READY" if not t.deps else "PENDING"
    db.commit()
    bus.publish(project.id, {"type": "tasks:created", "count": len(created)})
    for t in created:
        bus.publish(project.id, {"type": "task:update", "id": t.id, "title": t.title, "status": t.status})
    bus.publish(project.id, {"type": "dag:update", "waves": max(waves.values(), default=0) + 1})


def _deps_done(db: Session, project_id: str, task: Task) -> bool:
    if not task.deps:
        return True
    for dep_id in task.deps:
        d = db.get(Task, dep_id)
        if not d or d.status != "COMPLETED":
            return False
    return True


def _pick_wave(db: Session, project_id: str, limit: int = MAX_PARALLEL_TASKS) -> list[Task]:
    """挑一批可并行执行的任务：依赖已满足，且声明产出路径互不冲突。

    文件级写锁：两个任务都要写 app.js 时并行会互相覆盖，这里强制它们串行。
    没声明 outputs 的任务视为可能写任意文件，与同样未声明的任务互斥。
    """
    tasks = db.scalars(select(Task).where(Task.project_id == project_id)).all()
    runnable = [t for t in tasks if t.status in ("READY", "PENDING") and _deps_done(db, project_id, t)]
    runnable.sort(key=lambda t: (t.wave, t.priority, t.created_at))
    picked: list[Task] = []
    claimed: set[str] = set()
    wild = False
    for t in runnable:
        outs = set(t.outputs or [])
        if not outs:
            if wild or claimed:
                continue
            wild = True
        else:
            if wild or (outs & claimed):
                continue
            claimed |= outs
        picked.append(t)
        if len(picked) >= limit:
            break
    return picked


async def _workspace(db: Session, project: Project) -> Path:
    return tools.project_root(WORKSPACE_DIR, project.id)


async def execute_task(project_id: str, task_id: str) -> None:
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        task = db.get(Task, task_id)
        if not project or not task:
            return
        agents = {a.key: a for a in db.scalars(select(Agent).where(Agent.project_id == project_id)).all()}
        root = await _workspace(db, project)
        session_id = db.scalars(select(SessionRow).where(SessionRow.project_id == project_id)
                                .order_by(SessionRow.created_at.desc())).first()
        sid = session_id.id if session_id else new_id("s_")

        # 纯审查任务：不写代码，只核对
        is_review_only = task.assignee_id == getattr(
            registry.pick(agents, registry.CAP_REVIEW), "id", "\x00")
        _set_task(db, task, "RUNNING")
        bus.publish(project_id, {"type": "task:start", "id": task.id, "title": task.title})
        sp = open_span(db, project_id, "task", task.title, task_id=task.id,
                       attrs={"attempt": task.attempts + 1, "review_only": is_review_only,
                              "outputs": list(task.outputs or [])})
        parent_token = _PARENT.set(sp.id)

        attempt_no = task.attempts + 1
        started = now()
        try:
            if is_review_only:
                verdict, note, cost = await _review_all(
                    db, project, task, registry.pick(agents, registry.CAP_REVIEW), root, sid)
            else:
                verdict, note, cost = await _dev_cycle(db, project, task, agents, root, sid)

            db.add(TaskAttempt(task_id=task.id, attempt_no=attempt_no, agent_id=task.assignee_id,
                               kind="review" if is_review_only else "exec", status="ok",
                               output=note[:4000], cost_usd=cost, started_at=started, ended_at=now()))
            task.attempts = attempt_no
            task.cost_usd = round(task.cost_usd + cost, 6)
            db.commit()

            if verdict == "PASS":
                # 必须带上本轮结论：早先这里不传 note，任务卡上会一直挂着上一轮的 FAIL 原文，
                # 界面显示"已完成"却配一段驳回意见，看的人无法判断到底过没过。
                _set_task(db, task, "COMPLETED", note)
                tools.git_init_and_commit(root, f"{task.title}")
                add_audit(db, project_id, "engine", "task.completed", f"{task.title}｜{note[:200]}")
                db.commit()
                bus.publish(project_id, {"type": "task:done", "id": task.id, "title": task.title})
            else:
                if task.attempts >= task.max_attempts:
                    _set_task(db, task, "FAILED", note)
                    add_audit(db, project_id, "engine", "task.failed", f"{task.title}｜{note[:300]}")
                    db.add(Approval(project_id=project_id, task_id=task.id, kind="task_failed",
                                    reason=f"任务「{task.title}」重试 {task.attempts} 次仍未通过审查",
                                    impact=note[:1500], est_cost=0.0))
                    project.status = "blocked"
                    db.commit()
                    bus.publish(project_id, {"type": "task:failed", "id": task.id, "title": task.title, "note": note})
                    bus.publish(project_id, {"type": "approval", "kind": "task_failed", "task": task.title})
                else:
                    _set_task(db, task, "REWORK", note)
                    add_audit(db, project_id, "engine", "task.rework", f"{task.title}｜{note[:300]}")
                    db.commit()
                    bus.publish(project_id, {"type": "task:rework", "id": task.id, "title": task.title, "note": note})
        except BudgetExceeded as e:
            _set_task(db, task, "BLOCKED", str(e))
            project.status = "blocked"
            db.add(Approval(project_id=project_id, task_id=task.id, kind="budget",
                            reason=str(e), impact="调度已暂停", est_cost=0.0))
            db.commit()
            bus.publish(project_id, {"type": "blocked", "reason": str(e)})
        except Exception as e:  # noqa: BLE001
            # 有些异常（如 TimeoutError）的 str() 是空字符串。之前这里直接写 str(e)，
            # 结果库里只留一条空记录，用户完全不知道为什么停。必须带上类型名与堆栈。
            reason = str(e).strip() or f"{type(e).__name__}（该异常没有附带错误信息）"
            _set_task(db, task, "FAILED", reason[:1000])
            db.add(TaskAttempt(task_id=task.id, attempt_no=attempt_no, agent_id=task.assignee_id,
                               status="error", error=(reason + "\n" + traceback.format_exc())[:2000],
                               started_at=started, ended_at=now()))
            add_audit(db, project_id, "engine", "task.error", f"{task.title}｜{reason[:300]}")
            db.commit()
            bus.publish(project_id, {"type": "task:error", "id": task.id, "error": reason[:400]})
        finally:
            close_span(db, sp, status="ok" if task.status == "COMPLETED" else task.status.lower(),
                       cost=task.cost_usd, extra={"verdict_note": (task.review_note or "")[:300]})
            _PARENT.reset(parent_token)


def file_evidence(root: Path, files: list[dict], per_file: int = 6000, total: int = 14000) -> str:
    """审查证据必须来自磁盘上的真实文件。

    之前这里每个文件只喂 900 字符，真实模型看到 app.js 被切断，于是判
    「文件内容不完整」——这是喂给它的证据不全，不是它误判。截断时必须写明。
    """
    out, used = "", 0
    for f in files[:MAX_FILES_PER_TASK]:
        if used >= total:
            break
        try:
            text = tools.read_file(root, f["path"])
        except Exception:
            continue
        chunk = text[:per_file]
        out += f"\n【{f['path']}】（全文件 {len(text)} 字符）\n{chunk}\n"
        used += len(chunk)
        if len(text) > per_file:
            out += f"（此处只截取前 {per_file} 字符，完整文件在项目目录里）\n"
    return out


async def _write_file_chunked(db: Session, project: Project, task: Task, dev: Agent, sid: str,
                              rel: str, extra: str, written: list[str]) -> tuple[str, str, float]:
    """锚点续写：一个文件分多块生成，服务端拼接后一次落盘。

    返回 (完整内容, 错误说明, 累计成本)。

    为什么要锚点：直接说"继续"，模型多半会从头重写或换个写法重写，拼起来是重复代码。
    把已写内容的末 20 行回喂，并明确要求"从最后一行之后接着写"，续写才有确定性。
    为什么限制块数：模型可能永远 done=false，必须有硬上限，否则一个文件烧光预算。
    """
    parts: list[str] = []
    prev_chunk = ""
    cost = 0.0
    total_bytes = 0
    done_note = ("\n【已写好的文件】\n" + "\n".join(f"- {p}" for p in written)) if written else ""
    for part in range(1, codegen.MAX_CHUNKS + 1):
        if parts:
            anchor = codegen.tail_anchor("".join(parts), lines=20)
            instruction = (
                f'继续写文件 {rel}，这是第 {part} 块。只输出 JSON：'
                f'{{"path":"{rel}","content":"接下来的内容","done":true 或 false}}。\n'
                f"【已写入内容的最后 20 行·续写锚点】\n{anchor}\n"
                "必须从锚点最后一行之后紧接着写，不要重复已有内容、不要从头重写、不要加解释。"
                "写完了就 done=true；还没写完就 done=false，并在一个完整行的边界停下。")
        else:
            instruction = (
                f'现在只写这一个文件：{rel}。只输出 JSON：'
                f'{{"path":"{rel}","content":"文件内容","done":true 或 false}}。\n'
                "不要输出其他文件，不要省略代码，禁止出现 '...'、'其余略'、'TODO 待补' 这类占位。"
                "文件长度不限：如果这次输出装不下完整文件，就把 done 设为 false，"
                "在一个完整行的边界停下，系统会让你从断点继续写。")
        fp = build_messages(db, project, dev, task=task, purpose="execute", session_id=sid,
                            extra=extra + done_note, instruction=instruction)
        fres = await speak(db, project, dev, fp, session_id=sid, msg_type="task_result",
                           task_id=task.id, json_mode=True, max_tokens=8000)
        cost += fres.cost_usd
        got = parse_json_loose(fres.text) or {}
        chunk = str(got.get("content") or "")
        finished = bool(got.get("done", True))
        if not chunk.strip():
            # JSON 被 token 上限切在字符串中间时 json.loads 必失败，
            # 但已经写出来的几千字代码是好的。抢救出来当未完成块继续续写。
            spath, spart, closed = codegen.salvage_truncated(fres.text or "")
            if spart.strip():
                chunk = spart
                finished = False
                add_audit(db, project.id, who(dev), "code.salvaged",
                          f"{rel}｜第 {part} 块 JSON 被截断，抢救 {len(spart)} 字符继续续写")
                db.commit()
                bus.publish(project.id, {"type": "code:chunk", "path": rel, "part": part,
                                         "chars": len(spart), "salvaged": True})
        if not chunk.strip():
            if parts:
                break
            ct = fres.completion_tokens or 0
            why = (f"输出被截断（{ct} token 达到上限）" if ct >= 7900 else "没有可解析的 content 字段")
            return "", (f"文件 {rel} 没写出来：{why}。前 120 字：{(fres.text or '')[:120]}"), cost
        if parts and codegen.is_stalled(prev_chunk, chunk):
            add_audit(db, project.id, who(dev), "code.chunk_stalled",
                      f"{rel}｜第 {part} 块与上一块重复，停止续写")
            db.commit()
            break
        if parts and not "".join(parts).endswith("\n"):
            parts.append("\n")
        # 模型常常不老实从锚点接，而是往回退一段重写。直接拼接会产生重复定义，
        # 并把本该写在接缝处的函数漏掉（真实跑里 check.js 的 createReport 就这么丢的）。
        if parts:
            merged, trimmed = codegen.stitch_overlap("".join(parts), chunk)
            if trimmed:
                add_audit(db, project.id, who(dev), "code.overlap_trimmed",
                          f"{rel}｜第 {part} 块开头与已写内容重叠 {trimmed} 行，已裁剪后拼接")
                db.commit()
                bus.publish(project.id, {"type": "code:overlap", "path": rel,
                                         "part": part, "lines": trimmed})
            parts = [merged]
        else:
            parts.append(chunk)
        prev_chunk = chunk
        total_bytes = len("".join(parts).encode("utf-8", "ignore"))
        if total_bytes > tools.MAX_FILE_BYTES:
            return "", f"文件 {rel} 超过单文件上限 {tools.MAX_FILE_BYTES} 字节", cost
        bus.publish(project.id, {"type": "code:chunk", "path": rel, "part": part,
                                 "bytes": total_bytes, "done": finished})
        if finished:
            break
    content = "".join(parts)
    if not content.strip():
        return "", f"文件 {rel} 内容为空", cost
    return content, "", cost


async def _dev_cycle(db: Session, project: Project, task: Task, agents: dict[str, Agent],
                     root: Path, sid: str) -> tuple[str, str, float]:
    dev = (registry.pick(agents, registry.CAP_WRITE)
           or db.get(Agent, task.assignee_id))
    if not dev:
        raise RuntimeError("团队里没有具备 write_files 能力的成员，无法执行产出任务")
    cost = 0.0

    # 1a) 先要文件清单，不要内容。
    # 真实模型的输出上限通常 4k–8k token，一个任务塞 6 个文件必然被截断，
    # 截断后既写不进文件、也解析不成 JSON。所以拆成两步：先定清单，再逐文件写。
    extra = ""
    if task.review_note:
        extra = f"【上一轮审查未通过，必须修复】\n{task.review_note[:1500]}"
    plan_msgs = build_messages(db, project, dev, task=task, purpose="execute", session_id=sid,
                               extra=extra,
                               instruction=("先只输出文件清单，不要写任何文件内容。JSON 格式："
                                            '{"summary":"一句话交付说明",'
                                            '"files":[{"path":"index.html","purpose":"这个文件干什么",'
                                            '"estimated_lines":120}]}。'
                                            f"最多 {MAX_FILES_PER_TASK} 个文件，只写相对路径。"
                                            "文件行数不设上限，按真实需要估计，不要为了缩短而砍功能。"))
    pres = await speak(db, project, dev, plan_msgs, session_id=sid, msg_type="task_result",
                       task_id=task.id, json_mode=True, max_tokens=900)
    cost += pres.cost_usd
    plan = parse_json_loose(pres.text) or {}
    plan_items: list[dict[str, str]] = []
    for it in (plan.get("files") or []):
        rel = str(it.get("path") or "").strip()
        if rel and rel not in [x["path"] for x in plan_items]:
            plan_items.append({"path": rel, "content": str(it.get("content") or "")})
    plan_items = plan_items[:MAX_FILES_PER_TASK]
    if not plan_items:
        return "FAIL", (f"开发智能体没有给出文件清单（返回 {pres.completion_tokens} token，"
                        f"前 120 字：{(pres.text or '')[:120]}）"), cost

    def write_one(path: str, content: str) -> str:
        try:
            info = tools.write_file(root, path, content)
        except tools.ToolError as e:
            _audit_tool(db, project, task, dev, "write_file", {"path": path}, {"ok": False, "stderr": str(e)})
            add_audit(db, project.id, dev.name, "tool.denied", f"write_file {path}｜{e}")
            db.commit()
            bus.publish(project.id, {"type": "audit:denied", "tool": "write_file", "path": path, "reason": str(e)})
            return f"文件写入被拒绝：{e}"
        _audit_tool(db, project, task, dev, "write_file", {"path": path},
                    {"ok": True, "stdout": f"{info['bytes']} bytes", "duration_ms": 0})
        prev = db.scalars(select(Artifact).where(Artifact.project_id == project.id, Artifact.path == path)
                          .order_by(Artifact.version.desc())).first()
        db.add(Artifact(project_id=project.id, task_id=task.id, path=path,
                        version=(prev.version + 1 if prev else 1), sha256=info["sha256"],
                        size=info["bytes"], content=content[:200000]))
        db.commit()
        return ""

    written: list[str] = []
    # 有的实现方（本地模拟器、部分模型的 JSON 模式）一次就把内容给全了。
    # 这种情况下不必再逐个追问，否则会把已写好的内容再问一遍、还可能问不出来。
    if all(x["content"].strip() for x in plan_items):
        for it in plan_items:
            err = write_one(it["path"], it["content"])
            if err:
                return "FAIL", err, cost
            written.append(it["path"])
    else:
        for it in plan_items:
            rel = it["path"]
            content, werr, wcost = await _write_file_chunked(
                db, project, task, dev, sid, rel, extra, written)
            cost += wcost
            if werr:
                return "FAIL", werr, cost
            err = write_one(rel, content)
            if err:
                return "FAIL", err, cost
            written.append(rel)

    files = [{"path": p} for p in written]
    if written and not (task.outputs or []):
        task.outputs = list(written)
        db.commit()

    # 1c) 语法门禁：写进磁盘的东西先过解析器，语法错先自修一次。
    # 让审查员去发现"少个括号"是浪费一次跨厂商调用，也污染返工统计。
    broken = codegen.check_all(root, written)
    for b in broken[:4]:
        rel, errmsg = b["path"], b["error"]
        try:
            current = tools.read_file(root, rel)
        except tools.ToolError:
            continue
        fix_msgs = build_messages(
            db, project, dev, task=task, purpose="execute", session_id=sid,
            extra=f"【语法校验未通过】{rel}：{errmsg}\n【当前文件全文】\n{current[:14000]}",
            instruction=(f'修复这个语法错误，只输出 JSON：{{"path":"{rel}","content":"修复后的完整文件内容"}}。'
                         "只改导致报错的地方，不要顺手删功能、不要缩短文件。"))
        fres = await speak(db, project, dev, fix_msgs, session_id=sid, msg_type="task_result",
                           task_id=task.id, json_mode=True, max_tokens=8000)
        cost += fres.cost_usd
        fixed = str((parse_json_loose(fres.text) or {}).get("content") or "")
        if fixed.strip():
            write_one(rel, fixed)
            ok2, msg2 = codegen.syntax_check(root, rel)
            add_audit(db, project.id, who(dev), "code.syntax_repair",
                      f"{rel}｜{errmsg[:120]}｜修复后={'通过' if ok2 else msg2[:120]}")
            db.commit()
            bus.publish(project.id, {"type": "code:repair", "path": rel, "ok": ok2,
                                     "error": errmsg[:200]})
    still_broken = codegen.check_all(root, written)
    if still_broken:
        detail = "；".join(f"{b['path']}：{b['error']}" for b in still_broken)[:600]
        return "FAIL", f"语法门禁未通过（已自动修复一轮）：{detail}", cost

    # 1d) 未定义引用门禁：语法过 ≠ 能跑。
    # check.js 过了 node --check，但 createReport 只有调用没有定义（续写接缝丢的），
    # 直到运行才 ReferenceError。这里静态查"调用了但没声明"的函数名，
    # 命中就定点要一次补写。补不上不硬判失败（静态分析可能漏判跨文件），
    # 而是把结论写进审计与测试证据，交给审查方定性。
    ref_notes: list[str] = []
    for rel in written:
        if Path(rel).suffix.lower() not in (".js", ".mjs", ".cjs"):
            continue
        try:
            src = tools.read_file(root, rel)
        except tools.ToolError:
            continue
        missing = codegen.undefined_calls(src)
        if not missing:
            continue
        names = "、".join(missing[:6])
        fix_msgs = build_messages(
            db, project, dev, task=task, purpose="execute", session_id=sid,
            extra=(f"【静态检查：调用了未定义的函数】{rel}：{names}\n"
                   f"【当前文件全文】\n{src[:14000]}"),
            instruction=(f'这些函数被调用但文件里没有定义：{names}。'
                         f'只输出 JSON：{{"path":"{rel}","content":"补全定义后的完整文件内容"}}。'
                         "在调用点之前补上这些函数的完整实现，不要删改已有功能、不要缩短文件、"
                         "不要改成把调用注释掉。"))
        fres = await speak(db, project, dev, fix_msgs, session_id=sid, msg_type="task_result",
                           task_id=task.id, json_mode=True, max_tokens=8000)
        cost += fres.cost_usd
        fixed = str((parse_json_loose(fres.text) or {}).get("content") or "")
        left = missing
        if fixed.strip():
            write_one(rel, fixed)
            ok2, _ = codegen.syntax_check(root, rel)
            left = codegen.undefined_calls(tools.read_file(root, rel)) if ok2 else missing
        add_audit(db, project.id, who(dev), "code.undefined_ref",
                  f"{rel}｜未定义调用 {names}｜补写后={'已补全' if not left else '仍缺 ' + '、'.join(left[:6])}")
        db.commit()
        bus.publish(project.id, {"type": "code:undefined", "path": rel,
                                 "missing": missing, "left": left})
        if left:
            ref_notes.append(f"{rel} 调用了未定义的函数 {'、'.join(left[:6])}（补写一轮后仍缺）")

    # 2) 测试：真实执行
    tester = registry.pick(agents, registry.CAP_TEST)
    test_out = "未配置测试智能体"
    exit_code = None
    # 2a) 本次产出里如果就有测试脚本，直接真跑它，别让测试模型另编一行 node -e 糊过去。
    # 真实跑踩到的坑：产出了 1393 行 check.js，语法门禁过（node --check 只看语法），
    # 但运行即 ReferenceError: createReport is not defined。平台全程没跑过这个脚本，
    # 缺陷被静态阅读放过。脚本存在就必须执行——这是零额外模型成本的强证据。
    script = next((p for p in written if _TEST_SCRIPT_RE.search(p)), "")
    if script:
        runner = "python" if script.lower().endswith(".py") else "node"
        cmd = f'{runner} "{script}"'
        try:
            r = tools.run_command(root, cmd, timeout=90)
            _audit_tool(db, project, task, tester or dev, "shell", {"cmd": cmd, "source": "workspace_script"}, r)
            exit_code = r["exit_code"]
            test_out = (f"命令：{cmd}（直接执行本次产出的测试脚本）\n退出码：{exit_code}\n"
                        f"stdout：{r['stdout'][-1500:]}\nstderr：{r['stderr'][-800:]}")
            bus.publish(project.id, {"type": "tool:result", "tool": "shell", "cmd": cmd,
                                     "exit_code": exit_code, "ok": r["ok"], "stdout": r["stdout"][-800:]})
        except tools.ToolError as e:
            add_audit(db, project.id, "engine", "tool.denied", f"workspace script {cmd}｜{e}")
            db.commit()
    if tester and not script:
        listing = "\n".join(f"- {p}" for p in [x["path"] for x in tools.list_files(root, 20)])
        head = file_evidence(root, files, per_file=4000, total=8000)
        rule = ("给出一条可执行的验证命令，只输出 JSON {\"command\":\"...\"}。"
                "命令必须是单条 node -e \"...\" 或 python -c \"...\"，"
                "禁止 cmd 内建命令（if/for/set/call/echo 拼接）、禁止 && || & | 串联多条、禁止重定向。")
        retry_note = ""
        # 策略拒绝 ≠ 代码有缺陷。此前一次 `... && if ...` 被白名单挡下返回 126，
        # 引擎当成测试失败，白白返工两轮、白烧两次钱。这里改为回喂原因重问一次；
        # 仍不合规就把测试标为"未执行"，交给审查按文件证据判断，不冒充失败证据。
        for attempt in range(2):
            msgs = build_messages(db, project, tester, task=task, purpose="test",
                                  extra=f"【工作区文件】\n{listing}\n{head}{retry_note}",
                                  instruction=rule)
            tres = await speak(db, project, tester, msgs, session_id=sid, msg_type="tool_call",
                               task_id=task.id, json_mode=True, max_tokens=500)
            cost += tres.cost_usd
            cmd = str((parse_json_loose(tres.text) or {}).get("command") or "")
            if not cmd:
                test_out = "测试智能体未给出命令"
                break
            try:
                r = tools.run_command(root, cmd)
            except tools.ToolError as e:
                add_audit(db, project.id, tester.name, "tool.denied", f"shell {cmd[:100]}｜{e}")
                db.commit()
                bus.publish(project.id, {"type": "audit:denied", "tool": "shell",
                                         "cmd": cmd[:120], "reason": str(e)})
                if attempt == 0:
                    retry_note = (f"\n\n【上一条命令被安全策略拒绝】{cmd[:160]}\n原因：{e}\n"
                                  f"请改用单条 node -e 或 python -c 重写，不要用 cmd 内建命令与命令串联。")
                    bus.publish(project.id, {"type": "test:rejected", "cmd": cmd[:120], "reason": str(e)})
                    continue
                test_out = (f"测试未执行：命令两次被安全策略拒绝（{e}）。"
                            f"这不构成代码缺陷证据，请只依据文件内容与验收标准判断。")
                exit_code = None
                break
            _audit_tool(db, project, task, tester, "shell", {"cmd": cmd}, r)
            exit_code = r["exit_code"]
            test_out = f"命令：{cmd}\n退出码：{exit_code}\nstdout：{r['stdout'][-1500:]}\nstderr：{r['stderr'][-800:]}"
            bus.publish(project.id, {"type": "tool:result", "tool": "shell", "cmd": cmd,
                                     "exit_code": exit_code, "ok": r["ok"], "stdout": r["stdout"][-800:]})
            break

    # 静态未定义引用补不上时，作为硬证据交给审查方，不让它悄悄溜过去
    if ref_notes:
        test_out = (test_out or "") + "\n【静态检查未通过】" + "；".join(ref_notes)
        if exit_code is None:
            exit_code = 1

    # 3) 独立审查：基于证据，且证据必须能回查到磁盘
    reviewer = registry.pick(agents, registry.CAP_REVIEW, exclude=[dev.id])
    if not reviewer:
        return "FAIL", "缺少独立审查智能体，不允许自动通过", cost
    if reviewer.id == dev.id:
        return "FAIL", "审查者与执行者为同一实例，违反独立性要求", cost
    xv = cross_vendor(db, dev, reviewer)
    file_dump = file_evidence(root, files, per_file=7000, total=20000)
    acc_text = "\n".join(f"- {a}" for a in (task.acceptance or ["可运行"]))
    msgs = build_messages(db, project, reviewer, task=task, purpose="review",
                          extra=f"【执行者产出】{file_dump}\n\n【测试结果】\n{test_out}\n\n【验收标准】\n{acc_text}",
                          instruction="逐条核对验收标准，只输出 JSON 结论。每条 issue 的 evidence 必须写成 "
                                      "`文件名:行号` 或用反引号引用文件原文，系统会回查磁盘核对。")
    rres = await speak(db, project, reviewer, msgs, session_id=sid, msg_type="review",
                       task_id=task.id, json_mode=True, max_tokens=1600)
    cost += rres.cost_usd
    payload = parse_json_loose(rres.text) or {}
    grounded = verify.ground_review(root, payload, written, exit_code)
    verdict = grounded["verdict"]

    # 3b) 证据不可核验 → 追问一次，仍不可核验则交第三方仲裁，不让幻觉驱动返工
    if verdict == "UNVERIFIED":
        again = build_messages(
            db, project, reviewer, task=task, purpose="review",
            extra=(f"【执行者产出】{file_dump}\n\n【测试结果】\n{test_out}\n\n【验收标准】\n{acc_text}\n"
                   f"【上一轮你给出的问题】\n{json.dumps(grounded['issues'], ensure_ascii=False)[:1500]}"),
            instruction=("你上一轮的每一条 evidence 都无法在交付文件里回查到（行号越界或引文不存在）。"
                         "请重新核对：要么给出准确的 `文件名:行号` 或文件原文引文，要么把 verdict 改为 PASS。"
                         "只输出 JSON。"))
        r2 = await speak(db, project, reviewer, again, session_id=sid, msg_type="review",
                         task_id=task.id, json_mode=True, max_tokens=1600)
        cost += r2.cost_usd
        grounded = verify.ground_review(root, parse_json_loose(r2.text) or {}, written, exit_code)
        verdict = grounded["verdict"]
        if verdict == "UNVERIFIED":
            verdict, ac, anote = await _arbitrate(
                db, project, task, agents, root, sid, written, test_out, grounded,
                reason="审查方连续两轮给不出可核验证据",
                review_note=str((parse_json_loose(r2.text) or {}).get("note") or r2.text or ""))
            cost += ac
            note = f"审查结论：{verdict}（第三方仲裁）\n{anote}"
            _remember_pass(db, project, task, files, verdict)
            return verdict, note, cost

    # 3c) 测试通过但审查仅凭 P2/P3 驳回 → 证据冲突，交仲裁
    minor_only = (grounded["issues"] and
                  all(str(i.get("severity", "P3")).upper() in ("P2", "P3") for i in grounded["issues"]))
    if verdict == "FAIL" and not grounded["test_failed"] and minor_only:
        verdict, ac, anote = await _arbitrate(
            db, project, task, agents, root, sid, written, test_out, grounded,
            reason="测试退出码 0，但审查方仅以 P2/P3 问题驳回",
            review_note=str(payload.get("note") or rres.text or ""))
        cost += ac
        note = f"审查结论：{verdict}（第三方仲裁）\n{anote}"
        _remember_pass(db, project, task, files, verdict)
        return verdict, note, cost

    # 3d) 测试失败但审查逐条核对后判通过 → 很可能是测试脚本自己写错了。
    # 真实跑里出现过：测试用 /checkbox.*addEventListener.*change.*toggleTodo/ 匹配跨行代码，
    # 正则不命中就报 FAIL，审查方明确指出这是断言写法问题、非功能缺陷。
    # 此时盲目按退出码驳回会永远收敛不了（坏断言每轮都失败），必须让第三方分清
    # "代码有缺陷" 还是 "测试有缺陷"。这是审查方纠正测试方的那条链路。
    raw_verdict = str(payload.get("verdict", "")).upper()
    if grounded["test_failed"] and raw_verdict == "PASS" and (not grounded["issues"] or minor_only):
        verdict, ac, anote = await _arbitrate(
            db, project, task, agents, root, sid, written, test_out, grounded,
            reason="测试退出码非 0，但独立审查逐条核对验收标准后判定通过，疑为测试断言本身写错",
            review_note=str(payload.get("note") or rres.text or ""))
        cost += ac
        note = f"审查结论：{verdict}（第三方仲裁）\n{anote}"
        _remember_pass(db, project, task, files, verdict)
        return verdict, note, cost

    issues = grounded["issues"]
    note = (
        f"审查结论：{verdict}｜{grounded['reason']}｜"
        f"{'跨厂商独立审查' if xv else '同厂商审查（独立性仅形式上成立）'}\n" +
        "\n".join(
            f"[{i.get('severity','?')}] {i.get('problem','')}｜证据：{i.get('evidence','')}"
            f"｜核验：{'✓ ' + i.get('how','') if i.get('verified') else '✗ ' + i.get('how','')}"
            f"｜建议：{i.get('fix','')}" for i in issues) +
        f"\n{payload.get('note','')}"
    ).strip()
    if not issues:
        note += f"\n（审查模型未返回结构化问题清单，原始输出：{(rres.text or '')[:400]}）"
    add_audit(db, project.id, who(reviewer), "review.grounded",
              f"{task.title}｜{verdict}｜可核验 {grounded['verified_count']}/{grounded['issue_count']}"
              f"｜跨厂商={xv}")
    db.commit()
    _remember_pass(db, project, task, files, verdict)
    return verdict, note, cost


def _remember_pass(db: Session, project: Project, task: Task, files: list[dict], verdict: str) -> None:
    if verdict != "PASS":
        return
    db.add(MemoryEntry(project_id=project.id, scope="project",
                       content=f"任务「{task.title}」通过验收，产出：{', '.join(f['path'] for f in files)}",
                       source=task.id))
    db.commit()


async def _arbitrate(db: Session, project: Project, task: Task, agents: dict[str, Agent],
                     root: Path, sid: str, written: list[str], test_out: str,
                     grounded: dict[str, Any], *, reason: str, review_note: str = "") -> tuple[str, float, str]:
    """第三方仲裁：仲裁者必须与开发、审查都不同厂商，裁决冻结为决策。

    这是"多智能体互相纠错"真正落地的一环：不是让两个模型轮流说话，
    而是在证据冲突时引入独立第三方，并且把裁决写成不可反悔的约束。
    """
    dev = registry.pick(agents, registry.CAP_WRITE)
    reviewer = registry.pick(agents, registry.CAP_REVIEW)
    # 仲裁者从全体成员里挑，不再限定 arch/lead/pm/test 四个固定角色
    candidates = list(agents.values())
    arbiter = next((a for a in candidates
                    if a and a.id not in {getattr(dev, "id", ""), getattr(reviewer, "id", "")}
                    and cross_vendor(db, a, dev) and cross_vendor(db, a, reviewer)), None)
    if not arbiter:
        arbiter = next((a for a in candidates
                        if a and a.id not in {getattr(dev, "id", ""), getattr(reviewer, "id", "")}), None)
    if not arbiter:
        return "FAIL", 0.0, f"仲裁失败：没有可用的第三方成员（触发原因：{reason}）"
    dump = file_evidence(root, [{"path": p} for p in written], per_file=6000, total=16000)
    sp = open_span(db, project.id, "arbiter", f"{who(arbiter)}·仲裁", agent_key=arbiter.key,
                   task_id=task.id, attrs={"reason": reason})
    msgs = build_messages(
        db, project, arbiter, task=task, purpose="decide",
        extra=(f"【争议原因】{reason}\n【交付文件】{dump}\n\n【测试结果】\n{test_out}\n"
               f"【审查方逐条说明】\n{review_note[:2500]}\n"
               f"【审查方意见（含核验结果）】\n{json.dumps(grounded['issues'], ensure_ascii=False)[:2000]}"),
        instruction=("你是第三方仲裁者，与开发方、审查方都不是同一家厂商。"
                     "只依据文件与测试结果裁决，不要和稀泥。"
                     "必须先分清失败到底是【代码缺陷】还是【测试脚本/断言自身写错】："
                     "若断言写法有误而代码满足验收标准，判 PASS 并在 binding 里写出测试应如何改；"
                     "若代码确实不满足验收标准，判 FAIL 并指出具体文件与行。只输出 JSON："
                     '{"verdict":"PASS|FAIL","reason":"裁决理由","binding":["必须遵守的约束"]}'))
    res = await speak(db, project, arbiter, msgs, session_id=sid, msg_type="decision",
                      task_id=task.id, json_mode=True, max_tokens=1200)
    close_span(db, sp, tokens=res.prompt_tokens + res.completion_tokens, cost=res.cost_usd)
    p = parse_json_loose(res.text) or {}
    verdict = "PASS" if str(p.get("verdict", "")).upper() == "PASS" else "FAIL"
    why = str(p.get("reason") or res.text[:300])
    binding = [str(x) for x in (p.get("binding") or [])][:5]
    d = Decision(
        project_id=project.id,
        code=f"A-{len(db.scalars(select(Decision).where(Decision.project_id == project.id)).all()) + 1:03d}",
        topic=f"任务「{task.title}」审查争议仲裁", evidence=test_out[:1500],
        rationale=f"{reason}｜裁决 {verdict}：{why}", status="frozen", approver=who(arbiter),
    )
    db.add(d)
    if binding:
        db.add(MemoryEntry(project_id=project.id, scope="team", pinned=True, source=task.id,
                           content="仲裁约束：" + "；".join(binding)))
    add_audit(db, project.id, who(arbiter), "review.arbitrated",
              f"{task.title}｜{reason}｜裁决={verdict}｜{why[:200]}")
    db.commit()
    bus.publish(project.id, {"type": "decision", "code": d.code,
                             "content": f"仲裁 {verdict}：{why}"[:1200]})
    note = (f"仲裁者：{who(arbiter)}（{vendor_of(db, arbiter)}）｜触发：{reason}\n裁决理由：{why}"
            + ("\n约束：" + "；".join(binding) if binding else ""))
    return verdict, res.cost_usd, note


async def _review_all(db: Session, project: Project, task: Task, reviewer: Agent | None,
                      root: Path, sid: str) -> tuple[str, str, float]:
    if not reviewer:
        return "FAIL", "缺少审查智能体", 0.0
    files = tools.list_files(root, 100)
    if not files:
        return "FAIL", "工作区为空，无可审查成果", 0.0
    listing = "\n".join(f"- {f['path']} ({f['size']}B)" for f in files)
    content = file_evidence(root, files, per_file=7000, total=22000)
    paths = [f["path"] for f in files]
    msgs = build_messages(db, project, reviewer, task=task, purpose="review",
                          extra=f"【交付文件】\n{listing}\n{content}",
                          instruction="对整体交付做终审：核对需求覆盖、可运行性、异常处理，只输出 JSON。"
                                      "每条 issue 的 evidence 必须写成 `文件名:行号` 或引用文件原文。")
    res = await speak(db, project, reviewer, msgs, session_id=sid, msg_type="review",
                      task_id=task.id, json_mode=True, max_tokens=1600)
    payload = parse_json_loose(res.text) or {}
    grounded = verify.ground_review(root, payload, paths, None)
    verdict = grounded["verdict"]
    if verdict == "UNVERIFIED":
        # 终审没有测试退出码兜底，不可核验时按证据优先不予驳回，但必须留痕
        add_audit(db, project.id, who(reviewer), "review.unverified",
                  f"{task.title}｜终审证据全部不可核验，按证据优先原则放行")
        db.commit()
        verdict = "PASS"
        grounded["reason"] = "终审证据不可核验，按证据优先放行（已记审计）"
    detail = "\n".join(
        f"[{i.get('severity','?')}] {i.get('problem','')}｜证据：{i.get('evidence','')}"
        f"｜核验：{'✓' if i.get('verified') else '✗'} {i.get('how','')}"
        for i in grounded["issues"]) or str(payload.get("note") or "")
    if not detail.strip():
        detail = f"（终审未返回结构化问题清单，原始输出：{(res.text or '')[:400]}）"
    note = f"终审：{verdict}｜{grounded['reason']}\n{detail}"
    return verdict, note, res.cost_usd


def _guard(db: Session, project: Project) -> str:
    if project.emergency_stop:
        if project.status != "stopped":
            project.status = "stopped"
            db.commit()
        return "stopped"
    if project.status in ("paused", "stopped", "blocked", "completed"):
        return "stop"
    if project.spent_usd >= project.budget_usd:
        project.status = "blocked"
        db.add(Approval(project_id=project.id, kind="budget",
                        reason=f"预算耗尽：已用 ${project.spent_usd:.4f} / 上限 ${project.budget_usd:.2f}",
                        impact="停止调度新请求，已完成任务不受影响", est_cost=0.0))
        db.commit()
        bus.publish(project.id, {"type": "blocked", "reason": "预算耗尽"})
        return "stop"
    return "go"


def _save_checkpoint(db: Session, project: Project) -> None:
    tasks = db.scalars(select(Task).where(Task.project_id == project.id)).all()
    state = {"status": project.status, "spent": project.spent_usd,
             "tasks": [{"id": t.id, "status": t.status, "attempts": t.attempts} for t in tasks]}
    db.add(Checkpoint(project_id=project.id, state=state))
    db.commit()


async def run_project(project_id: str) -> None:
    total_calls = 0
    trace_token = _TRACE.set(new_id("tr_"))
    try:
        with SessionLocal() as db:
            p = db.get(Project, project_id)
            if not p:
                return
            has_tasks = db.scalars(select(Task).where(Task.project_id == project_id)).first() is not None
        if not has_tasks:
            bus.publish(project_id, {"type": "run:status", "status": "planning"})
            await meeting_and_plan(project_id)
        bus.publish(project_id, {"type": "run:status", "status": "running"})
        while True:
            with SessionLocal() as db:
                project = db.get(Project, project_id)
                if not project:
                    return
                guard = _guard(db, project)
                if guard == "stop":
                    if project.status == "stopped":
                        bus.publish(project_id, {"type": "run:status", "status": "stopped"})
                    return
                if total_calls >= MAX_AUTO_CALLS:
                    project.status = "blocked"
                    db.add(Approval(project_id=project_id, kind="call_limit",
                                    reason=f"达到单轮自动调用上限 {MAX_AUTO_CALLS} 次", impact="需人工确认后续推进"))
                    db.commit()
                    bus.publish(project_id, {"type": "blocked", "reason": "调用次数达到上限"})
                    return
                task_batch = _pick_wave(db, project_id)
                if not task_batch:
                    all_tasks = db.scalars(select(Task).where(Task.project_id == project_id)).all()
                    if all(t.status in ("COMPLETED", "CANCELLED") for t in all_tasks) and all_tasks:
                        project.status = "completed"
                        db.commit()
                        _save_checkpoint(db, project)
                        bus.publish(project_id, {"type": "run:status", "status": "completed"})
                        return
                    if any(t.status in ("FAILED",) for t in all_tasks):
                        project.status = "blocked"
                        db.commit()
                        return
                    if any(t.status in ("REWORK",) for t in all_tasks):
                        # 返工任务重新置为可执行
                        for t in all_tasks:
                            if t.status == "REWORK" and t.attempts < t.max_attempts:
                                t.status = "READY"
                        db.commit()
                        continue
                    bus.publish(project_id, {"type": "run:status", "status": "blocked"})
                    project.status = "blocked"
                    db.commit()
                    return
                _save_checkpoint(db, project)
            total_calls += len(task_batch)
            if len(task_batch) == 1:
                await execute_task(project_id, task_batch[0].id)
            else:
                # 同一波次的任务彼此无依赖、产出文件不重叠，可以真并行。
                # return_exceptions=True：一个任务炸掉不能连带取消同波次的其他任务。
                bus.publish(project_id, {"type": "wave:start",
                                         "ids": [t.id for t in task_batch],
                                         "titles": [t.title for t in task_batch]})
                results = await asyncio.gather(
                    *[execute_task(project_id, t.id) for t in task_batch], return_exceptions=True)
                for t, r in zip(task_batch, results):
                    if isinstance(r, BaseException):
                        with SessionLocal() as db2:
                            add_audit(db2, project_id, "engine", "wave.task_crash",
                                      f"{t.title}｜{type(r).__name__}: {r}")
                            db2.commit()
                bus.publish(project_id, {"type": "wave:end", "ids": [t.id for t in task_batch]})
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        with SessionLocal() as db:
            p = db.get(Project, project_id)
            if p:
                p.reserved_usd = 0.0
                if p.status == "running":
                    p.status = "stopped"
                db.commit()
        bus.publish(project_id, {"type": "run:status", "status": "stopped"})
        raise
    except Exception as e:  # noqa: BLE001
        with SessionLocal() as db:
            p = db.get(Project, project_id)
            if p:
                p.reserved_usd = 0.0
                # 急停优先：任何中途异常都不能把已停止的项目改回 blocked
                p.status = "stopped" if p.emergency_stop else "blocked"
                kind = "budget" if isinstance(e, BudgetExceeded) or "预算" in str(e) else "run_error"
                db.add(Approval(project_id=project_id, kind=kind, reason=str(e)[:800],
                                impact="已停止调度；已完成任务的产出文件与记录不受影响",
                                est_cost=0.0))
                add_audit(db, project_id, "engine", "run_error", str(e)[:1000])
                db.commit()
        bus.publish(project_id, {"type": "error", "message": str(e)[:500]})
        bus.publish(project_id, {"type": "run:status", "status": "blocked"})
    finally:
        _TRACE.reset(trace_token)


def start_run(project_id: str) -> None:
    old = _running.get(project_id)
    if old and not old.done():
        return
    _running[project_id] = asyncio.create_task(run_project(project_id))


def cancel_run(project_id: str) -> bool:
    t = _running.get(project_id)
    if t and not t.done():
        t.cancel()
        return True
    return False


def recover_on_boot() -> int:
    """服务重启后：RUNNING 打回 READY，running 项目重新入队。"""
    from .db import SessionLocal
    fixed = 0
    with SessionLocal() as db:
        for t in db.scalars(select(Task).where(Task.status == "RUNNING")).all():
            t.status = "READY"
            fixed += 1
        for p in db.scalars(select(Project).where(Project.status == "running")).all():
            p.status = "paused"
        # 聊天投递在重启前可能处于 seen（已领取、正在调用）：内存任务已丢失，
        # 不能永远挂着。有回复落库的补 answered，没有的标 expired(restart)。
        for d in db.scalars(select(Delivery).where(Delivery.state == "seen")).all():
            answered = any((m.meta or {}).get("delivery_id") == d.id for m in db.scalars(
                select(Message).where(Message.project_id == d.project_id)).all())
            d.state = "answered" if answered else "expired"
            d.decline_reason = "" if answered else "restart"
            d.lease_owner = ""
            d.handled_at = now()
        db.commit()
    return fixed
