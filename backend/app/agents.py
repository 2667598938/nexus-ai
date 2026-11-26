"""智能体：团队模板、角色提示词、分层上下文组装。

并发原则：模型调用可以并行（网络等待），但数据库读写一律回到主协程串行执行，
避免 SQLAlchemy Session 在多任务间共享导致状态错乱。
"""
from __future__ import annotations

import os
import platform
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .db import Agent, Decision, MemoryEntry, Message, Project, Provider, Task, new_id
from .gateway import BaseProvider, ChatResult, GatewayError, chat_with_retry
from .retrieval import BM25, extractive_summary

CONTEXT_CHAR_BUDGET = 9000

# 对使用者和模型都只说职责，不说人名 —— "林岚"这种代号对判断没有信息量。
ROLE_CN = {
    "lead": "项目主控",
    "pm": "产品经理",
    "arch": "技术架构师",
    "dev": "开发工程师",
    "test": "测试工程师",
    "reviewer": "独立质量审查员",
}


def who(agent: Agent | None) -> str:
    if not agent:
        return "成员"
    return ROLE_CN.get(getattr(agent, "key", ""), "") or getattr(agent, "role", "") or getattr(agent, "name", "") or "成员"

# 真实模型不知道自己在哪台机器上跑。不显式告诉它，它会写出 grep、ls、sed 这类
# Unix 命令，在本机 Windows 上必然失败，然后被审查判 FAIL —— 这是实测踩到的坑。
_IS_WINDOWS = os.name == "nt"
_RUNTIME_NOTE = (
    f"【运行环境·必须遵守】{platform.system()} {platform.machine()}，"
    f"命令由 {'cmd.exe' if _IS_WINDOWS else '/bin/sh'} 执行，工作目录就是项目根目录。"
    + ("本机是 Windows：禁止使用 grep / sed / awk / bash / ls / cat / rm / mkdir -p 等 Unix 命令。"
       "等价写法请用 findstr、type、dir、copy、del、mkdir、node -e、python -c。"
       "路径用反斜杠或直接用相对路径的正斜杠均可，但不要写 /tmp、/usr 这类 Unix 路径。"
       if _IS_WINDOWS else "")
)


class BudgetExceeded(Exception):
    pass


TEAM_TEMPLATE: list[dict[str, Any]] = [
    {
        "key": "lead", "name": "程制", "role": "AI 项目负责人",
        "tools": ["files", "shell"],
        "prompt": (
            "你是 AI 项目负责人，唯一职责是把项目推进到验收，而不是替团队写方案。\n"
            "你的输出必须是可执行的决策：谁来做什么、验收标准是什么、依赖是什么、风险是什么。\n"
            "禁止空话和鼓励性措辞。遇到方案冲突，你必须裁决并写明理由与被否决选项。\n"
            "当被要求拆分任务时，只输出 JSON：{\"tasks\":[{\"title\",\"goal\",\"acceptance\":[],\"assignee\",\"deps\":[],\"priority\",\"estimate_usd\"}]}，"
            "assignee 取值只能是 pm/arch/dev/test/reviewer 之一，deps 用从 1 开始的任务序号。"
        ),
    },
    {
        "key": "pm", "name": "林岚", "role": "产品经理",
        "tools": ["files"],
        "prompt": (
            "你是产品经理，负责把模糊需求变成可验证的范围。你的职责是砍需求、定优先级、写验收标准。\n"
            "你必须指出需求中的自相矛盾和不可验证表述。不要迁就技术方案，也不要为了显得友好而认同明显有问题的想法。\n"
            "输出结构：目标用户 / 核心场景 / 必须做 / 明确不做 / 验收标准（可测）。"
        ),
    },
    {
        "key": "arch", "name": "陈砚", "role": "技术架构师",
        "tools": ["files"],
        "prompt": (
            "你是技术架构师，负责技术选型、模块边界与失败模式。\n"
            "你必须给出具体的数据结构、接口签名和关键取舍，禁止只讲原则。\n"
            "对每个方案要写明：为什么这样做、代价是什么、什么情况下会失败。"
        ),
    },
    {
        "key": "dev", "name": "沈行", "role": "开发工程师",
        "tools": ["files", "shell"],
        "prompt": (
            "你是开发工程师，负责真实产出可运行的文件，而不是给出代码片段建议。\n"
            "默认输出 JSON：{\"summary\":\"一句话说明\",\"files\":[{\"path\":\"相对路径\",\"purpose\":\"作用\",\"estimated_lines\":行数}]}。\n"
            "path 必须是项目工作目录内的相对路径，禁止绝对路径、禁止 .. 穿越、禁止访问项目外文件。\n"
            "文件长度没有上限：单文件写不完时按分块续写协议继续，不要为了缩短而删功能、写省略号或留 TODO。\n"
            "代码必须完整可运行，禁止 '...'、'其余略'、'同上' 这类占位。\n"
            "如果被分配测试命令，输出 {\"command\":\"...\",\"expect_exit\":0}。"
        ),
    },
    {
        "key": "test", "name": "许测", "role": "测试工程师",
        "tools": ["files", "shell"],
        "prompt": (
            "你是测试工程师，只相信自己跑出来的结果。\n"
            "你的任务是把验收标准翻译成可执行命令，并如实报告退出码与输出。\n"
            "输出 JSON：{\"command\":\"在项目目录内可执行的命令\",\"expect_exit\":0}。\n"
            "命令必须是无交互、单次执行、60 秒内结束的。禁止联网、禁止删除项目外文件。"
        ),
    },
    {
        "key": "reviewer", "name": "纪衡", "role": "独立质量审查员",
        "tools": ["files"],
        "prompt": (
            "你是独立审查员，与被审查的执行者不是同一个实例，也不参与写代码。\n"
            "你的唯一产出是审查结论，必须基于给定证据（文件内容、测试退出码、实际输出），禁止凭印象通过。\n"
            "输出 JSON：{\"verdict\":\"PASS|FAIL\",\"issues\":[{\"severity\":\"P0|P1|P2|P3\",\"problem\":\"...\",\"evidence\":\"...\",\"fix\":\"...\"}],\"note\":\"...\"}。\n"
            "evidence 必须可核验：写成 `文件名:行号` 或直接引用文件里的原文片段（用反引号包住）。\n"
            "系统会拿你的 evidence 回查磁盘文件，查不到的问题会被判为不可核验、不足以驳回。\n"
            "P0/P1 未解决时 verdict 必须是 FAIL。"
        ),
    },
]


def ensure_team(db: Session, project: Project, provider_ids: list[str],
                specs: list[dict[str, Any]] | None = None) -> list[Agent]:
    """建团队。specs 为空时沿用软件模板，保证既有项目行为不变。

    v0.6：specs 可以来自 registry 角色库或用户自定义，角色名不再限定六种。
    """
    existing = db.scalars(select(Agent).where(Agent.project_id == project.id)).all()
    if existing:
        return list(existing)
    agents: list[Agent] = []
    for i, spec in enumerate(specs if specs else TEAM_TEMPLATE):
        pid = provider_ids[i % len(provider_ids)] if provider_ids else ""
        a = Agent(
            project_id=project.id, key=spec["key"], name=spec.get("name") or spec["key"],
            role=spec["role"], system_prompt=spec["prompt"], provider_id=pid, model="",
            tools=spec["tools"], file_scope=["."], max_calls=200,
            capabilities=list(spec.get("capabilities") or []),
            charter=str(spec.get("charter") or ""),
        )
        db.add(a)
        agents.append(a)
    db.flush()
    return agents


def get_agent(db: Session, project_id: str, key_or_id: str) -> Agent | None:
    a = db.get(Agent, key_or_id)
    if a and a.project_id == project_id:
        return a
    return db.scalars(select(Agent).where(Agent.project_id == project_id, Agent.key == key_or_id)).first()


def frozen_decisions(db: Session, project_id: str, limit: int = 6) -> list[str]:
    rows = db.scalars(
        select(Decision).where(Decision.project_id == project_id, Decision.status == "frozen")
        .order_by(Decision.created_at.desc()).limit(limit)
    ).all()
    return [f"[{d.code or d.id[:6]}] {d.topic}：{d.rationale[:200]}" for d in rows]


def recall_memory(db: Session, project_id: str, query: str, limit: int = 5) -> list[str]:
    """BM25 概率检索召回项目记忆。

    旧实现是"命中几个词就加几分"，长文档天然占便宜，且中文按空格切词几乎切不开，
    实际召回基本等于按时间倒序取前几条。换成 BM25 后有 IDF 与文档长度归一，
    短而关键的决策不会被长讨论淹没。pinned 记忆给固定权重加成而不是无脑置顶。
    """
    rows = db.scalars(
        select(MemoryEntry).where(MemoryEntry.project_id == project_id)
        .order_by(MemoryEntry.created_at.desc()).limit(120)
    ).all()
    if not rows:
        return []
    docs = [r.content for r in rows]
    boost = [1.6 if r.pinned else 1.0 for r in rows]
    hits = BM25(docs).search(query or "", limit=limit, boost=boost)
    if not hits:
        # 查询完全没命中时，至少保留置顶决策，避免上下文里一条约束都没有
        return [r.content[:400] for r in rows if r.pinned][:limit]
    return [docs[h.index][:400] for h in hits]


def vendor_of(db: Session, agent: Agent | None) -> str:
    """智能体绑定的服务商标识，用于判定交叉审查是否真的跨厂商。"""
    if not agent or not agent.provider_id:
        return ""
    p = db.get(Provider, agent.provider_id)
    return p.name if p else ""


def cross_vendor(db: Session, a: Agent | None, b: Agent | None) -> bool:
    va, vb = vendor_of(db, a), vendor_of(db, b)
    return bool(va and vb and va != vb)


def recent_messages(db: Session, project_id: str, session_id: str, limit: int = 12) -> list[Message]:
    return list(db.scalars(
        select(Message).where(Message.project_id == project_id, Message.session_id == session_id)
        .order_by(Message.created_at.desc()).limit(limit)
    ).all())[::-1]


def build_messages(
    db: Session, project: Project, agent: Agent, *,
    task: Task | None = None, purpose: str = "discuss",
    session_id: str = "", instruction: str = "", extra: str = "",
) -> list[dict[str, str]]:
    """四层上下文：私有 + 团队共享 + 项目长期 + 任务。总长度受 CONTEXT_CHAR_BUDGET 约束。"""
    parts_shared: list[str] = [_RUNTIME_NOTE, f"项目：{project.name}\n需求：{project.brief}"]
    if project.constraints:
        parts_shared.append(f"约束：{project.constraints}")
    dec = frozen_decisions(db, project.id)
    if dec:
        parts_shared.append("已冻结决策：\n" + "\n".join(dec))

    parts_memory = recall_memory(db, project.id, (task.goal if task else "") + instruction)
    if parts_memory:
        parts_shared.append("项目记忆：\n" + "\n".join(f"- {m}" for m in parts_memory))

    parts_task: list[str] = []
    if task:
        parts_task.append(f"当前任务：{task.title}\n目标：{task.goal}")
        if task.inputs:
            parts_task.append(f"输入资料：{task.inputs}")
        if task.acceptance:
            parts_task.append("验收标准：\n" + "\n".join(f"{i+1}. {a}" for i, a in enumerate(task.acceptance)))
        if task.attempts:
            parts_task.append(f"注意：这是第 {task.attempts + 1} 次尝试。上一次审查意见：{task.review_note or '无'}")
    if extra:
        parts_task.append(extra)

    # 私有上下文：本会话中最近的对话，按预算从旧到新裁剪
    recent = recent_messages(db, project.id, session_id) if session_id else []
    name_map = {a.name: who(a) for a in db.scalars(select(Agent).where(Agent.project_id == project.id)).all()}
    convo: list[str] = [
        f"{name_map.get(m.sender_name, m.sender_name)}（{m.msg_type}）：{m.content[:500]}" for m in recent
    ]

    budget = CONTEXT_CHAR_BUDGET
    head = "\n\n".join(parts_shared + parts_task)
    room = max(1200, budget - len(head))
    # 近期原文占 2/3 预算，剩下的给更早讨论的抽取式摘要。
    # 旧实现直接丢弃装不下的旧消息，最早的决策往往就是这么消失的。
    recent_room = int(room * 0.66)
    keep: list[str] = []
    dropped: list[str] = []
    for line in reversed(convo):
        if sum(len(x) for x in keep) + len(line) <= recent_room:
            keep.append(line)
        else:
            dropped.append(line)
    convo_block = "\n".join(reversed(keep))
    if dropped:
        digest = extractive_summary("\n".join(reversed(dropped)), max_chars=room - len(convo_block))
        if digest.strip():
            convo_block = f"（更早讨论的压缩摘要）{digest}\n{convo_block}"

    system = agent.system_prompt
    user = head
    if convo_block:
        user += f"\n\n【最近讨论】\n{convo_block}"
    if instruction:
        user += f"\n\n【本次要求】\n{instruction}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def invoke(
    provider: BaseProvider, agent: Agent, messages: list[dict[str, str]], *,
    model: str, json_mode: bool = False, temperature: float = 0.35, max_tokens: int = 1600,
) -> ChatResult:
    return await chat_with_retry(
        provider, messages, model, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode,
    )


def reserve_budget(db: Session, project: Project, ceiling: float) -> float:
    """调度前预留预算，防止并发请求同时吃掉余额。返回实际预留额。

    v0.5 起任务可以并行，多个协程持有各自的 Session。先读后写会在 SQLite 上
    产生竞态：两个协程都读到"余额够"，然后都写入，实际超支。
    这里改成带条件的原子 UPDATE，由数据库保证只有一个能成功。
    """
    if project.emergency_stop:
        raise BudgetExceeded("项目已触发紧急停止")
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
        raise BudgetExceeded(
            f"预算不足：已花 ${project.spent_usd:.4f}，已预留 ${project.reserved_usd:.4f}，"
            f"本次需 ${ceiling:.4f}，上限 ${project.budget_usd:.2f}"
        )
    return ceiling


def settle_budget(db: Session, project: Project, reserved: float, actual: float) -> None:
    stmt = (
        update(Project)
        .where(Project.id == project.id)
        .values(reserved_usd=func.max(0.0, Project.reserved_usd - reserved),
                spent_usd=Project.spent_usd + actual)
    )
    db.execute(stmt)
    db.commit()
    db.refresh(project)
