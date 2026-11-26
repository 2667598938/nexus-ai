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
import json
import re
import traceback
import time
from pathlib import Path
from typing import Any, AsyncIterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import tools
from .agents import (
    TEAM_TEMPLATE, BudgetExceeded, build_messages, ensure_team, get_agent, invoke, recall_memory,
    reserve_budget, settle_budget, who,
)
from .config import MAX_AUTO_CALLS, MAX_TOKENS_DEFAULT, WORKSPACE_DIR, decrypt_secret
from .db import (
    Agent, Approval, Artifact, Checkpoint, Decision, MemoryEntry, Message, Project, Provider,
    SessionLocal, SessionRow, Task, TaskAttempt, ToolCall, UsageRecord, add_audit, new_id, now,
)
from .gateway import ChatResult, Mock, OpenAICompat, build_provider, compute_cost, estimate_tokens

_JSON_RE = re.compile(r"\{[\s\S]*\}")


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


async def speak(db: Session, project: Project, agent: Agent, messages: list[dict[str, str]], *,
                session_id: str, msg_type: str = "proposal", task_id: str = "",
                json_mode: bool = False, max_tokens: int = 1200) -> ChatResult:
    provider, pcfg, model = provider_for(db, agent)
    if agent.calls_used >= agent.max_calls:
        raise BudgetExceeded(f"智能体 {agent.name} 已达调用上限 {agent.max_calls}")
    ceiling = ceiling_for(pcfg, model, messages, max_tokens)
    reserved = reserve_budget(db, project, ceiling)
    bus.publish(project.id, {"type": "agent:start", "agent": agent.name, "role": agent.role,
                             "model": model, "provider": pcfg.name, "task_id": task_id})
    try:
        res = await invoke(provider, agent, messages, model=model, json_mode=json_mode, max_tokens=max_tokens)
    except Exception:
        settle_budget(db, project, reserved, 0.0)
        raise
    settle_budget(db, project, reserved, res.cost_usd)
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

        # 1) 独立立场：四个角色并行，互不可见
        targets = [agents.get(k) for k in ("pm", "arch", "test", "reviewer")]
        targets = [a for a in targets if a]
        prepared = []
        for a in targets:
            msgs = build_messages(db, project, a, purpose="stance",
                                  instruction="针对该项目给出你的独立立场：必须包含你反对的做法、以及一个可验证的判断标准。不超过 250 字。")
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
                                  instruction="你必须点名反驳至少一个具体观点，并说明如果坚持你的方案，最坏后果是什么。不超过 200 字。")
            try:
                res = await speak(db, project, a, msgs, session_id=sid, msg_type="objection", max_tokens=600)
            except Exception as e:
                bus.publish(project_id, {"type": "agent:error", "agent": a.name, "error": str(e)})

        # 3) 负责人裁决并冻结决策
        lead = agents.get("lead")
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

            # 4) 拆任务
            plan_msgs = build_messages(
                db, project, lead, purpose="plan",
                extra=f"【冻结决策】\n{res.text[:1500]}",
                instruction="把项目拆成不超过 5 个可执行任务。只输出 JSON，不要解释。",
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
        items = [
            {"title": "实现核心功能", "goal": project.brief[:200], "acceptance": ["可运行", "覆盖主要需求"],
             "assignee": "dev", "deps": []},
            {"title": "独立质量审查", "goal": "按验收标准逐条核对", "acceptance": ["给出 PASS/FAIL 与证据"],
             "assignee": "reviewer", "deps": ["1"]},
        ]
    created: list[Task] = []
    for i, it in enumerate(items, start=1):
        owner = _agent_id(agents, it.get("assignee", "dev")) or _agent_id(agents, "dev")
        t = Task(
            project_id=project.id, title=str(it.get("title") or f"任务 {i}")[:180],
            goal=str(it.get("goal") or ""), acceptance=list(it.get("acceptance") or []),
            assignee_id=owner,
            reviewer_id=_agent_id(agents, "reviewer"),
            priority=int(it.get("priority") or 2), attempts=0, max_attempts=3,
            budget_usd=float(it.get("estimate_usd") or 0.5),
            status="PENDING", deps=[],
        )
        db.add(t)
        created.append(t)
    db.flush()
    # 序号 → 真实 id
    for i, it in enumerate(items, start=1):
        t = created[i - 1]
        raw_deps = [str(x) for x in (it.get("deps") or [])]
        real: list[str] = []
        for d in raw_deps:
            if d.isdigit() and 1 <= int(d) <= len(created):
                real.append(created[int(d) - 1].id)
        t.deps = real
        t.status = "READY" if not real else "PENDING"
    db.commit()
    bus.publish(project.id, {"type": "tasks:created", "count": len(created)})
    for t in created:
        bus.publish(project.id, {"type": "task:update", "id": t.id, "title": t.title, "status": t.status})


def _deps_done(db: Session, project_id: str, task: Task) -> bool:
    if not task.deps:
        return True
    for dep_id in task.deps:
        d = db.get(Task, dep_id)
        if not d or d.status != "COMPLETED":
            return False
    return True


def _pick_task(db: Session, project_id: str) -> Task | None:
    tasks = db.scalars(select(Task).where(Task.project_id == project_id)).all()
    runnable = [t for t in tasks if t.status in ("READY", "PENDING") and _deps_done(db, project_id, t)]
    runnable.sort(key=lambda t: (t.priority, t.created_at))
    return runnable[0] if runnable else None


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
        is_review_only = task.assignee_id == _agent_id(agents, "reviewer")
        _set_task(db, task, "RUNNING")
        bus.publish(project_id, {"type": "task:start", "id": task.id, "title": task.title})

        attempt_no = task.attempts + 1
        started = now()
        try:
            if is_review_only:
                verdict, note, cost = await _review_all(db, project, task, agents.get("reviewer"), root, sid)
            else:
                verdict, note, cost = await _dev_cycle(db, project, task, agents, root, sid)

            db.add(TaskAttempt(task_id=task.id, attempt_no=attempt_no, agent_id=task.assignee_id,
                               kind="review" if is_review_only else "exec", status="ok",
                               output=note[:4000], cost_usd=cost, started_at=started, ended_at=now()))
            task.attempts = attempt_no
            task.cost_usd = round(task.cost_usd + cost, 6)
            db.commit()

            if verdict == "PASS":
                _set_task(db, task, "COMPLETED")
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


def file_evidence(root: Path, files: list[dict], per_file: int = 6000, total: int = 14000) -> str:
    """审查证据必须来自磁盘上的真实文件。

    之前这里每个文件只喂 900 字符，真实模型看到 app.js 被切断，于是判
    「文件内容不完整」——这是喂给它的证据不全，不是它误判。截断时必须写明。
    """
    out, used = "", 0
    for f in files[:6]:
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


async def _dev_cycle(db: Session, project: Project, task: Task, agents: dict[str, Agent],
                     root: Path, sid: str) -> tuple[str, str, float]:
    dev = agents.get("dev") or db.get(Agent, task.assignee_id)
    if not dev:
        raise RuntimeError("缺少开发工程师智能体")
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
                                            '"files":[{"path":"index.html","purpose":"这个文件干什么"}]}。'
                                            "最多 6 个文件，只写相对路径。"))
    pres = await speak(db, project, dev, plan_msgs, session_id=sid, msg_type="task_result",
                       task_id=task.id, json_mode=True, max_tokens=700)
    cost += pres.cost_usd
    plan = parse_json_loose(pres.text) or {}
    plan_items: list[dict[str, str]] = []
    for it in (plan.get("files") or []):
        rel = str(it.get("path") or "").strip()
        if rel and rel not in [x["path"] for x in plan_items]:
            plan_items.append({"path": rel, "content": str(it.get("content") or "")})
    plan_items = plan_items[:6]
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
            done_note = ("\n【已写好的文件】\n" + "\n".join(f"- {p}" for p in written)) if written else ""
            fp = build_messages(db, project, dev, task=task, purpose="execute", session_id=sid,
                                extra=extra + done_note,
                                instruction=(f'现在只输出这一个文件的完整内容，JSON：{{"path":"{rel}",'
                                             '"content":"完整的文件内容"}。不要输出其他文件，不要省略代码，'
                                             "不要写注释省略号。单个文件控制在 120 行以内，样式表 100 行以内，"
                                             "超了就删减装饰性内容，不要写注释。"))
            fres = await speak(db, project, dev, fp, session_id=sid, msg_type="task_result",
                               task_id=task.id, json_mode=True, max_tokens=8000)
            cost += fres.cost_usd
            got = parse_json_loose(fres.text) or {}
            content = str(got.get("content") or "")
            path = str(got.get("path") or rel).strip() or rel
            if not content.strip():
                ct = fres.completion_tokens or 0
                why = (f"输出被截断（{ct} token 达到上限）" if ct >= 7900 else "没有可解析的 content 字段")
                return "FAIL", (f"文件 {rel} 没写出来：{why}。"
                                f"前 120 字：{(fres.text or '')[:120]}"), cost
            err = write_one(path, content)
            if err:
                return "FAIL", err, cost
            written.append(path)

    files = [{"path": p} for p in written]

    # 2) 测试：真实执行
    tester = agents.get("test")
    test_out = "未配置测试智能体"
    exit_code = None
    if tester:
        listing = "\n".join(f"- {p}" for p in [x["path"] for x in tools.list_files(root, 20)])
        head = file_evidence(root, files, per_file=4000, total=8000)
        msgs = build_messages(db, project, tester, task=task, purpose="test",
                              extra=f"【工作区文件】\n{listing}\n{head}",
                              instruction="给出一条可执行的验证命令，只输出 JSON。")
        tres = await speak(db, project, tester, msgs, session_id=sid, msg_type="tool_call",
                           task_id=task.id, json_mode=True, max_tokens=500)
        cost += tres.cost_usd
        cmd = str((parse_json_loose(tres.text) or {}).get("command") or "")
        if cmd:
            try:
                r = tools.run_command(root, cmd)
            except tools.ToolError as e:
                r = {"ok": False, "exit_code": 126, "stdout": "", "stderr": f"命令被安全策略拒绝：{e}", "duration_ms": 0}
                add_audit(db, project.id, tester.name, "tool.denied", f"shell {cmd[:100]}｜{e}")
                db.commit()
                bus.publish(project.id, {"type": "audit:denied", "tool": "shell", "cmd": cmd[:120], "reason": str(e)})
            _audit_tool(db, project, task, tester, "shell", {"cmd": cmd}, r)
            exit_code = r["exit_code"]
            test_out = f"命令：{cmd}\n退出码：{exit_code}\nstdout：{r['stdout'][-1500:]}\nstderr：{r['stderr'][-800:]}"
            bus.publish(project.id, {"type": "tool:result", "tool": "shell", "cmd": cmd,
                                     "exit_code": exit_code, "ok": r["ok"], "stdout": r["stdout"][-800:]})
        else:
            test_out = "测试智能体未给出命令"

    # 3) 独立审查：基于证据
    reviewer = agents.get("reviewer")
    if not reviewer:
        return "FAIL", "缺少独立审查智能体，不允许自动通过", cost
    if reviewer.id == dev.id:
        return "FAIL", "审查者与执行者为同一实例，违反独立性要求", cost
    file_dump = file_evidence(root, files, per_file=5000, total=12000)
    msgs = build_messages(db, project, reviewer, task=task, purpose="review",
                          extra=f"【执行者产出】{file_dump}\n\n【测试结果】\n{test_out}\n\n【验收标准】\n" +
                                "\n".join(f"- {a}" for a in (task.acceptance or ["可运行"])),
                          instruction="逐条核对验收标准，只输出 JSON 结论。")
    rres = await speak(db, project, reviewer, msgs, session_id=sid, msg_type="review",
                       task_id=task.id, json_mode=True, max_tokens=1600)
    cost += rres.cost_usd
    verdict_payload = parse_json_loose(rres.text) or {}
    verdict = str(verdict_payload.get("verdict") or "").upper()
    issues = verdict_payload.get("issues") or []
    if exit_code not in (None, 0):
        verdict = "FAIL"
    if verdict not in ("PASS", "FAIL"):
        verdict = "FAIL"
    note = (
        f"审查结论：{verdict}\n" +
        "\n".join(f"[{i.get('severity','?')}] {i.get('problem','')}｜证据：{i.get('evidence','')}｜建议：{i.get('fix','')}"
                  for i in issues) + f"\n{verdict_payload.get('note','')}"
    ).strip()
    # 只写一句"审查结论：FAIL"等于没写：用户和返工的开发都拿不到原因。
    # 结构化 issues 缺失时，把审查模型的原文附上，保证可追溯。
    if not issues:
        note += f"\n（审查模型未返回结构化问题清单，原始输出：{(rres.text or '')[:400]}）"
    if verdict == "PASS":
        db.add(MemoryEntry(project_id=project.id, scope="project",
                           content=f"任务「{task.title}」通过验收，产出：{', '.join(f['path'] for f in files)}",
                           source=task.id))
        db.commit()
    return verdict, note, cost


async def _review_all(db: Session, project: Project, task: Task, reviewer: Agent | None,
                      root: Path, sid: str) -> tuple[str, str, float]:
    if not reviewer:
        return "FAIL", "缺少审查智能体", 0.0
    files = tools.list_files(root, 100)
    if not files:
        return "FAIL", "工作区为空，无可审查成果", 0.0
    listing = "\n".join(f"- {f['path']} ({f['size']}B)" for f in files)
    content = file_evidence(root, files, per_file=6000, total=14000)
    msgs = build_messages(db, project, reviewer, task=task, purpose="review",
                          extra=f"【交付文件】\n{listing}\n{content}",
                          instruction="对整体交付做终审：核对需求覆盖、可运行性、异常处理，只输出 JSON。")
    res = await speak(db, project, reviewer, msgs, session_id=sid, msg_type="review",
                      task_id=task.id, json_mode=True, max_tokens=1600)
    payload = parse_json_loose(res.text) or {}
    verdict = str(payload.get("verdict") or "FAIL").upper()
    issues = payload.get("issues") or []
    detail = "\n".join(f"[{i.get('severity','?')}] {i.get('problem','')}｜证据：{i.get('evidence','')}"
                       for i in issues) or str(payload.get("note") or "")
    if not detail.strip():
        detail = f"（终审未返回结构化问题清单，原始输出：{(res.text or '')[:400]}）"
    note = f"终审：{verdict}｜{detail}"
    return ("PASS" if verdict == "PASS" else "FAIL"), note, res.cost_usd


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
                task = _pick_task(db, project_id)
                if not task:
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
            total_calls += 1
            await execute_task(project_id, task.id)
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
        db.commit()
    return fixed
