"""HTTP API：项目、团队、会议室、任务、文件、审批、审计、SSE。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import calls as calls_mod
from . import codegen, collab, dag, delivery, engine, registry, team, tools
from .agents import TEAM_TEMPLATE, ensure_team, vendor_of, who
from .config import APP_VERSION, MAX_TOKENS_DEFAULT, WORKSPACE_DIR, decrypt_secret, encrypt_secret, mask_secret
from .db import (
    Agent, Approval, Artifact, AuditLog, Checkpoint, CollabEvent, Decision, Delivery, MemoryEntry,
    Message, ModelCall, Project,
    Provider, SessionLocal, SessionRow, Span, Task, TaskAttempt, ToolCall, UsageRecord,
    add_audit, get_db, new_id, now,
)
from .gateway import build_provider, chat_with_retry
from .tracing import waterfall

router = APIRouter(prefix="/api")


# ---------- schemas ----------
class ProviderIn(BaseModel):
    name: str
    kind: str = Field(pattern="^(openai|anthropic|gemini|mock)$")
    base_url: str
    api_key: str = ""
    models: dict[str, dict[str, float]] = Field(default_factory=dict)
    enabled: bool = True


class ProviderPatch(BaseModel):
    name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    models: dict[str, dict[str, float]] | None = None
    enabled: bool | None = None


class TestIn(BaseModel):
    model: str = ""


class TeamAssignment(BaseModel):
    key: str
    provider_id: str
    model: str


class TeamIn(BaseModel):
    assignments: list[TeamAssignment] = Field(default_factory=list)


class TeamPlanIn(BaseModel):
    """新建协作前的零成本团队预演，不创建项目、不调用模型。"""
    brief: str
    kind: str = ""
    provider_ids: list[str] = Field(default_factory=list)


class ProjectIn(BaseModel):
    name: str
    brief: str
    constraints: str = ""
    budget_usd: float = 5.0
    provider_ids: list[str] = Field(default_factory=list)
    team: list[TeamAssignment] = Field(default_factory=list)
    auto_mode: bool = True
    # v0.6：留空＝按目标自动推断领域并动态组建；显式传 software 可沿用旧六角色
    kind: str = ""
    dynamic_team: bool = True


class AgentIn(BaseModel):
    role_key: str
    label: str
    capabilities: list[str] = Field(default_factory=list)
    charter: str
    tools: list[str] = Field(default_factory=list)
    io_contract: str = ""
    acceptance: str = ""
    provider_id: str = ""
    model: str = ""


def _specs_for(body: "ProjectIn", db: Session) -> list[dict[str, Any]] | None:
    """决定用哪套角色规格。dynamic_team=False 时回落旧六角色模板。"""
    if not body.dynamic_team:
        return None
    plan = team.plan_team(body.brief, body.kind or None)
    if not plan["valid"]:
        raise HTTPException(400, "团队组建未通过硬约束：" + "；".join(plan["errors"]))
    return plan["templates"]


def _slot_for(models: list[str], agent: Any, index: int) -> str:
    """给成员挑模型槽位。能力按**声明顺序**优先，且优先精确槽位名。

    registry.caps_of 返回 set（无序），直接 any() 子串匹配会让多能力成员
    抢到其他能力的槽位——方法论专家（plan+review）曾拿到 mock-reviewer。
    """
    exact = [m for m in models if m.lower() == agent.key or m.lower().endswith("-" + agent.key)]
    if exact:
        return exact[0]
    declared = getattr(agent, "capabilities", None)
    caps = [c for c in declared if c in registry.CAPABILITIES] if isinstance(declared, list) and declared \
        else sorted(registry.caps_of(agent))
    for c in caps:
        named = [m for m in models if m.lower() == c or m.lower().endswith("-" + c)]
        if named:
            return named[0]
    for c in caps:
        loose = [m for m in models if c in m.lower()]
        if loose:
            return loose[0]
    return models[index % len(models)]


class SayIn(BaseModel):
    content: str
    # 客户端请求唯一标识：网络重试/双击不得变成两条消息、两次模型调用
    client_message_id: str = ""
    quote_of: str = ""
    # 引用旧结论并显式声明"以此为准"：旧消息标 superseded，新消息记录 supersedes 链
    supersede: bool = False
    channel_id: str = ""


class DecideIn(BaseModel):
    approved: bool
    note: str = ""


def _pid(project_id: str, db: Session) -> Project:
    p = db.get(Project, project_id)
    if not p:
        raise HTTPException(404, "项目不存在")
    return p


def _can_run(p: Project) -> None:
    """P2 冻结策略：旧执行引擎项目只读（查看历史/文件/导出），不允许再跑或再发言。

    新旧引擎尚未统一，让旧项目继续说话会让人误以为新系统又坏了。
    """
    if p.legacy_pipeline:
        raise HTTPException(409, "该项目属于旧执行引擎，P2 期间只支持查看历史、文件与导出；"
                                 "复制为新协作项目（P3）后才能继续。")
    if (p.mode or "") == "chat":
        raise HTTPException(409, "P2 只做真实协作通信：任务派发、写文件与自动执行在 P3 开放。"
                                 "请直接在群里 @ 成员讨论。")


# ---------- 模型服务商 ----------
@router.get("/providers")
def list_providers(db: Session = Depends(get_db)):
    rows = db.scalars(select(Provider).order_by(Provider.created_at)).all()
    return [{
        "id": p.id, "name": p.name, "kind": p.kind, "base_url": p.base_url,
        "api_key_masked": mask_secret(decrypt_secret(p.api_key_enc)),
        "enabled": p.enabled, "models": p.models, "capabilities": p.capabilities,
    } for p in rows]


@router.post("/providers")
def create_provider(body: ProviderIn, db: Session = Depends(get_db)):
    existing = db.scalars(select(Provider).where(Provider.name == body.name)).first()
    if existing:
        existing.kind = body.kind
        existing.base_url = body.base_url
        if body.api_key:
            existing.api_key_enc = encrypt_secret(body.api_key)
        existing.models = body.models
        existing.enabled = body.enabled
        db.commit()
        return {"id": existing.id, "updated": True}
    p = Provider(name=body.name, kind=body.kind, base_url=body.base_url,
                 api_key_enc=encrypt_secret(body.api_key) if body.api_key else "",
                 models=body.models, enabled=body.enabled,
                 capabilities={"tools": body.kind != "gemini", "vision": body.kind != "mock",
                               "long_context": body.kind in ("openai", "anthropic", "gemini")})
    db.add(p)
    db.commit()
    add_audit(db, "", "user", "provider.create", f"{p.name}｜{p.kind}｜{p.base_url}")
    db.commit()
    return {"id": p.id, "created": True, "name": p.name, "kind": p.kind, "base_url": p.base_url,
            "api_key_masked": mask_secret(decrypt_secret(p.api_key_enc)), "enabled": p.enabled,
            "models": p.models}


@router.get("/providers/{provider_id}/models")
async def discover_provider_models(provider_id: str, db: Session = Depends(get_db)):
    """用已存 Key 调服务商的 /models，把可用模型名单拿回来。

    没有这个接口时，用户只能自己猜模型名（实测有人填成 "1"），
    猜错的代价是跑一轮真实项目才发现，太贵。
    """
    p = db.get(Provider, provider_id)
    if not p:
        raise HTTPException(404, "服务商不存在")
    if p.kind == "mock":
        return {"ok": True, "models": list((p.models or {}).keys()), "note": "本地模拟器没有远端模型列表"}
    key = decrypt_secret(p.api_key_enc)
    if not key:
        return {"ok": False, "error": "这个服务商还没填 Key", "models": []}
    url = p.base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {key}"}
    if p.kind == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    try:
        async with httpx.AsyncClient(timeout=25) as c:
            r = await c.get(url, headers=headers)
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": r.text[:300], "models": []}
        payload = r.json()
        items = payload.get("data") or payload.get("models") or []
        ids = sorted({str(m.get("id") or m.get("name") or "").strip()
                      for m in items if isinstance(m, dict)} - {""})
        return {"ok": True, "count": len(ids), "models": ids}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:300], "models": []}


@router.post("/providers/{provider_id}/test")
async def test_provider(provider_id: str, body: TestIn | None = None, db: Session = Depends(get_db)):
    p = db.get(Provider, provider_id)
    if not p:
        raise HTTPException(404, "服务商不存在")
    model = (body.model if body and body.model else "") or next(iter((p.models or {}).keys()), "")
    if not model:
        raise HTTPException(400, "未配置模型与价格")
    cfg = {"name": p.name, "kind": p.kind, "base_url": p.base_url,
           "api_key": decrypt_secret(p.api_key_enc), "models": p.models}
    try:
        prov = build_provider(cfg)
        # 始终思考的模型（智谱 GLM-5 系列）连"只回复 OK"都要先想几百 token，
        # 给 48 token 会把额度全用在推理上、正文为空，看起来像模型坏了。
        budget = 512 if "glm-5" in model.lower() else 48
        res = await chat_with_retry(prov, [{"role": "user", "content": "只回复 OK 两个字符"}], model,
                                    max_tokens=budget, retries=1)
        return {"ok": True, "reply": res.text[:60], "latency_ms": res.latency_ms, "model": model}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:300], "model": model}


@router.patch("/providers/{provider_id}")
def update_provider(provider_id: str, body: ProviderPatch, db: Session = Depends(get_db)):
    p = db.get(Provider, provider_id)
    if not p:
        raise HTTPException(404, "服务商不存在")
    if body.name:
        p.name = body.name.strip()[:80]
    if body.base_url:
        p.base_url = body.base_url.strip().rstrip("/")
    if body.api_key:
        p.api_key_enc = encrypt_secret(body.api_key.strip())
    if body.models is not None:
        p.models = body.models
    if body.enabled is not None:
        p.enabled = body.enabled
    db.commit()
    add_audit(db, "", "user", "provider.update",
              f"{p.name}｜模型={list((p.models or {}).keys())}｜enabled={p.enabled}"
              f"｜key={'已更新' if body.api_key else '未改'}")
    db.commit()
    return {"ok": True, "id": p.id}


@router.delete("/providers/{provider_id}")
def delete_provider(provider_id: str, db: Session = Depends(get_db)):
    p = db.get(Provider, provider_id)
    if not p:
        raise HTTPException(404, "服务商不存在")
    refs = db.scalars(select(Agent).where(Agent.provider_id == provider_id)).all()
    if refs:
        names = "、".join(sorted({a.name for a in refs}))[:80]
        raise HTTPException(409, f"还有 {len(refs)} 个智能体绑在它上面（{names}），先在团队配置里改绑")
    name = p.name
    db.delete(p)
    db.commit()
    add_audit(db, "", "user", "provider.delete", name)
    db.commit()
    return {"ok": True}


# ---------- 项目 ----------
def _assert_priced(prov: Provider, model: str) -> None:
    """单价为 0 的服务商不允许进团队。

    compute_cost 按单价算钱，单价 0 时每次调用成本恒为 0，spent_usd 永远不涨，
    「预算耗尽」这条闸门就永远不会触发——页面显示"已花 $0.00"，账户在真实扣费。
    这是最危险的一种"看起来正常"。
    """
    if prov.kind == "mock":
        return
    price = (prov.models or {}).get(model) or {}
    if price.get("free"):
        # 官方免费模型单价就是 0，这时 0 不是"没填"，是真实价格，不能拦。
        return
    if not (float(price.get("in") or 0.0) or float(price.get("out") or 0.0)):
        raise HTTPException(
            400,
            f"{prov.name}/{model} 的单价还是 0：预算闸门永远不会触发，项目会无上限扣你的账户。"
            f"先到「模型接入」把这个模型的输入/输出单价改成服务商官网的真实价格，再绑定它",
        )


def _usable_models(prov: Provider) -> list[str]:
    """可进团队的模型：mock 或已填真实单价/官方免费。零单价真实模型会绕过预算闸门。"""
    out: list[str] = []
    for model, price in (prov.models or {}).items():
        p = price or {}
        if prov.kind == "mock" or p.get("free") or p.get("in") or p.get("out"):
            out.append(model)
    return out


def _suggest_team_assignments(members: list[dict[str, Any]], providers: list[Provider]) -> list[dict[str, str]]:
    """给预演团队挑“服务商 + 模型”。优先真实厂商、分散厂商；审查方尽量避开产出方。"""
    candidates = [p for p in providers if p.enabled and _usable_models(p)]
    # mock 排最后，先让用户看到真实模型；同厂商按名字稳定排序。
    candidates.sort(key=lambda p: (p.kind == "mock", p.name))
    used: dict[str, int] = {}
    prod_vendors: set[str] = set()
    review_vendors: set[str] = set()
    out: list[dict[str, str]] = []
    for i, m in enumerate(members):
        caps = set(m.get("capabilities") or [])
        pool = list(candidates)
        if "review" in caps and prod_vendors:
            independent = [p for p in pool if p.id not in prod_vendors]
            if independent:
                pool = independent
        # 审查方先占住一家厂商；后续产出成员尽量避开它，保证交叉审查不是形式。
        if caps & registry.PRODUCING and review_vendors:
            independent = [p for p in pool if p.id not in review_vendors]
            if independent:
                pool = independent
        pool.sort(key=lambda p: (used.get(p.id, 0), p.kind == "mock", p.name))
        if not pool:
            break
        prov = pool[0]
        models = _usable_models(prov)
        stub = SimpleNamespace(key=m.get("role_key", ""), capabilities=list(caps))
        model = _slot_for(models, stub, i)
        out.append({
            "key": m["role_key"], "provider_id": prov.id, "provider_name": prov.name,
            "model": model,
        })
        used[prov.id] = used.get(prov.id, 0) + 1
        if caps & registry.PRODUCING:
            prod_vendors.add(prov.id)
        if "review" in caps:
            review_vendors.add(prov.id)
    return out


@router.post("/team/plan")
def plan_team_preview(body: TeamPlanIn, db: Session = Depends(get_db)):
    """新建协作前的团队预演：确定性组建，零模型调用、零费用、不落项目。"""
    brief = body.brief.strip()
    if len(brief) < 4:
        raise HTTPException(400, "目标描述太短，至少写一句话")
    plan = team.plan_team(brief, body.kind or None)
    providers = db.scalars(select(Provider).where(Provider.enabled == True)).all()  # noqa: E712
    if body.provider_ids:
        wanted = set(body.provider_ids)
        providers = [p for p in providers if p.id in wanted]
    plan["suggested"] = _suggest_team_assignments(plan["members"], list(providers))
    plan["providers_available"] = len(providers)
    plan["warnings"] = []
    if not providers:
        plan["warnings"].append("没有启用的模型服务商，先在「模型接入」里配置")
    elif len({x["provider_id"] for x in plan["suggested"]}) < 2:
        plan["warnings"].append("当前只有一家可用厂商，产出与审查无法做到独立厂商")
    by_id = {p.id: p for p in providers}
    mock_keys = [x["key"] for x in plan["suggested"]
                 if by_id.get(x["provider_id"]) and by_id[x["provider_id"]].kind == "mock"]
    if mock_keys:
        plan["warnings"].append(
            "以下成员默认落到本地模拟器，不会产生真实模型回答：" + "、".join(mock_keys)
        )
    return plan


@router.post("/projects")
def create_project(body: ProjectIn, db: Session = Depends(get_db)):
    pids = body.provider_ids
    if not pids:
        pids = [p.id for p in db.scalars(select(Provider).where(Provider.enabled == True)).all()]  # noqa: E712
    if not pids:
        raise HTTPException(400, "没有可用的模型服务商，请先在模型管理里添加")
    p = Project(name=body.name.strip()[:100], brief=body.brief.strip(), constraints=body.constraints.strip(),
                budget_usd=max(0.0001, body.budget_usd), status="draft", auto_mode=body.auto_mode)
    specs = _specs_for(body, db)
    # 领域落库：此前 kind 只参与组建、没写进 projects，交付清单无从报告领域
    p.kind = (body.kind or "").strip() or team.infer_kind(p.brief)[0]
    # P2 项目只做真实协作通信；任务流水线（写文件/跑命令/审查）属于 P3+
    p.mode = "chat"
    db.add(p)
    db.flush()
    agents = ensure_team(db, p, pids, specs=specs)
    # 分配模型：先按角色 key 精确命中，再按**声明顺序**的能力找专属槽位。
    # 此前用集合做 any() 子串匹配，caps_of 返回 set 无序，方法论专家会抢到 mock-reviewer。
    for i, a in enumerate(agents):
        prov = db.get(Provider, a.provider_id)
        models = list((prov.models or {}).keys()) if prov else []
        if not models:
            continue
        a.model = _slot_for(models, a, i)
    # 用户在创建时显式指定的「角色 → 服务商/模型」覆盖自动分配
    for asg in body.team:
        a = next((x for x in agents if x.key == asg.key), None)
        prov = db.get(Provider, asg.provider_id)
        if not a or not prov:
            continue
        if asg.model not in (prov.models or {}):
            raise HTTPException(400, f"{prov.name} 未配置模型 {asg.model} 的价格")
        _assert_priced(prov, asg.model)
        a.provider_id = prov.id
        a.model = asg.model
    db.commit()
    add_audit(db, p.id, "user", "project.created", f"{p.name}｜预算 ${p.budget_usd}")
    db.commit()
    return {"id": p.id, "agents": len(agents)}


@router.put("/projects/{project_id}/team")
def set_team(project_id: str, body: TeamIn, db: Session = Depends(get_db)):
    """把某个角色改绑到另一个服务商/模型。改完下一次模型调用即生效，不需要重启。"""
    p = _pid(project_id, db)
    changed: list[str] = []
    for asg in body.assignments:
        a = db.scalars(select(Agent).where(Agent.project_id == p.id, Agent.key == asg.key)).first()
        if not a:
            raise HTTPException(400, f"项目里没有角色 {asg.key}")
        prov = db.get(Provider, asg.provider_id)
        if not prov:
            raise HTTPException(400, f"服务商不存在：{asg.provider_id}")
        if asg.model not in (prov.models or {}):
            raise HTTPException(400, f"{prov.name} 没有配置模型 {asg.model} 的价格，"
                                     f"先在「模型接入」里补上再绑定")
        _assert_priced(prov, asg.model)
        if a.provider_id != prov.id or a.model != asg.model:
            changed.append(f"{a.name}（{a.role}）→ {prov.name}/{asg.model}")
            a.provider_id = prov.id
            a.model = asg.model
    db.commit()
    if changed:
        add_audit(db, p.id, "user", "team.rebind", "；".join(changed)[:1000])
        db.commit()
    return {"ok": True, "changed": changed, "running": p.status == "running"}


# ---------- v0.6 能力注册中心与动态团队 ----------

@router.get("/registry/capabilities")
def registry_caps():
    """引擎调度依据的能力枚举。角色名任意，能力必须在这里。"""
    return {"capabilities": sorted(registry.CAPABILITIES),
            "producing": sorted(registry.PRODUCING),
            "max_team_size": registry.MAX_TEAM_SIZE}


@router.get("/registry/roles")
def registry_roles(kind: str = ""):
    """跨领域角色库。这只是候选目录，不是固定团队。"""
    kinds = [kind] if kind else list(registry.ROLE_LIBRARY.keys())
    return {"kinds": list(registry.ROLE_LIBRARY.keys()),
            "roles": {k: registry.library_for(k) for k in kinds}}


@router.post("/projects/{project_id}/team/preview")
def team_preview(project_id: str, kind: str = "", db: Session = Depends(get_db)):
    """零成本预演动态组建：给出领域判定、得分、入选成员与被剔除理由。不调用模型。"""
    p = _pid(project_id, db)
    plan = team.plan_team(p.brief, kind or None)
    plan["current"] = [{"key": a.key, "role": a.role,
                        "capabilities": sorted(registry.caps_of(a))}
                       for a in db.scalars(select(Agent).where(Agent.project_id == p.id)).all()]
    return plan


@router.post("/projects/{project_id}/agents")
def add_agent(project_id: str, body: AgentIn, db: Session = Depends(get_db)):
    """动态新增智能体。必须声明职责边界与有效能力，否则拒绝——防止堆砌无意义成员。"""
    p = _pid(project_id, db)
    if p.status == "running":
        raise HTTPException(400, "项目正在运行，先暂停再改团队，避免任务分派到不存在的成员")
    key = re.sub(r"[^a-z0-9_]", "", body.role_key.strip().lower())[:40]
    if not key:
        raise HTTPException(400, "role_key 只能用小写字母、数字与下划线")
    if db.scalars(select(Agent).where(Agent.project_id == p.id, Agent.key == key)).first():
        raise HTTPException(400, f"角色 {key} 已存在")
    caps = [c for c in body.capabilities if c in registry.CAPABILITIES]
    if not caps:
        raise HTTPException(400, f"必须声明至少一项有效能力：{sorted(registry.CAPABILITIES)}")
    if not body.charter.strip():
        raise HTTPException(400, "必须写明职责边界，否则该成员没有存在意义")
    if registry.CAP_CHAIR in caps and db.scalars(
            select(Agent).where(Agent.project_id == p.id)).all():
        existing = db.scalars(select(Agent).where(Agent.project_id == p.id)).all()
        if any(registry.has(a, registry.CAP_CHAIR) for a in existing):
            raise HTTPException(400, "已有主持成员，一个项目只能有一名主持")

    prov = db.get(Provider, body.provider_id) if body.provider_id else None
    if prov is None:
        prov = db.scalars(select(Provider).where(Provider.enabled == True)).first()  # noqa: E712
    if prov is None:
        raise HTTPException(400, "没有可用模型服务商")
    model = body.model or next(iter((prov.models or {}).keys()), "")
    if not model:
        raise HTTPException(400, "该服务商没有配置任何模型")
    _assert_priced(prov, model)

    spec = {"role_key": key, "label": body.label.strip()[:80] or key,
            "capabilities": caps, "tools": body.tools or ["files"],
            "charter": body.charter.strip(),
            "io_contract": body.io_contract or "按任务要求输入输出",
            "acceptance": body.acceptance or "产出必须能被独立审查方回查到证据"}
    tpl = team.to_template(spec)
    a = Agent(project_id=p.id, key=key, name=key, role=tpl["role"],
              system_prompt=tpl["prompt"], provider_id=prov.id, model=model,
              tools=tpl["tools"], capabilities=caps, charter=spec["charter"],
              file_scope=["."], max_calls=200)
    db.add(a)
    db.commit()
    add_audit(db, p.id, "user", "agent.added", f"{spec['label']}（{key}）能力 {caps}")
    db.commit()
    return {"id": a.id, "key": key, "capabilities": caps}


class CapabilityIn(BaseModel):
    level: str = Field(pattern="^(full|limited|auto)$")
    reason: str = ""


@router.post("/projects/{project_id}/agents/{agent_id}/capability")
def set_capability(project_id: str, agent_id: str, body: CapabilityIn,
                   db: Session = Depends(get_db)):
    """显式降级/恢复成员能力。

    长期无法遵循结构化输出的模型可以降级为「仅发言」，但必须记录原因、界面可见，
    并且用户可以恢复；不允许把降级后的普通发言冒充结构化协作成功。
    """
    p = _pid(project_id, db)
    a = db.get(Agent, agent_id)
    if not a or a.project_id != p.id:
        raise HTTPException(404, "成员不存在")
    a.capability_level = body.level
    a.degraded_reason = body.reason.strip()[:300] if body.level != "full" else ""
    db.commit()
    add_audit(db, p.id, "user", "agent.capability",
              f"{a.display_name or a.role} → {body.level}｜{body.reason[:120]}")
    db.commit()
    return {"id": a.id, "level": a.capability_level, "reason": a.degraded_reason}


@router.delete("/projects/{project_id}/agents/{agent_id}")
def remove_agent(project_id: str, agent_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    if p.status == "running":
        raise HTTPException(400, "项目正在运行，先暂停再改团队")
    a = db.get(Agent, agent_id)
    if not a or a.project_id != p.id:
        raise HTTPException(404, "成员不存在")
    others = [x for x in db.scalars(select(Agent).where(Agent.project_id == p.id)).all()
              if x.id != a.id]
    if registry.has(a, registry.CAP_CHAIR):
        raise HTTPException(400, "不能移除唯一主持成员")
    if registry.has(a, registry.CAP_REVIEW) and not any(
            registry.has(x, registry.CAP_REVIEW) for x in others):
        raise HTTPException(400, "不能移除最后一名独立审查成员，否则退化为单模型自评")
    busy = db.scalars(select(Task).where(Task.project_id == p.id,
                                         Task.assignee_id == a.id,
                                         Task.status.in_(["READY", "RUNNING", "REWORK"]))).first()
    if busy:
        raise HTTPException(400, f"该成员还有未完成任务「{busy.title}」，先改派或取消")
    label = a.role
    db.delete(a)
    db.commit()
    add_audit(db, p.id, "user", "agent.removed", f"{label}（{a.key}）")
    db.commit()
    return {"ok": True}


class RetryIn(BaseModel):
    reason: str = ""


@router.post("/projects/{project_id}/tasks/{task_id}/retry")
async def retry_task(project_id: str, task_id: str, body: RetryIn | None = None,
                     db: Session = Depends(get_db)):
    """人工把失败/阻塞/返工的任务重置为可执行，并把项目重新推进。

    每点一次就是一轮真实模型调用。attempts 会被归零，所以必须用独立的人工重试计数
    兜住——否则连点几次就等于无限重试，页面不会有任何阻拦。
    """
    p = _pid(project_id, db)
    _can_run(p)
    t = db.get(Task, task_id)
    if not t or t.project_id != p.id:
        raise HTTPException(404, "任务不存在")
    if t.status not in ("FAILED", "BLOCKED", "WAITING_APPROVAL", "REWORK", "CANCELLED"):
        raise HTTPException(400, f"任务当前状态是 {t.status}，只有失败/阻塞/返工/取消的任务可以重试")
    prev_retries = sum(
        1 for r in db.scalars(select(AuditLog).where(
            AuditLog.project_id == p.id, AuditLog.action == "task.retry")).all()
        if task_id in (r.detail or "")
    )
    reason = (body.reason if body else "").strip()
    if prev_retries >= 3 and len(reason) < 6:
        raise HTTPException(
            409,
            f"这个任务已经人工重试过 {prev_retries} 轮，每轮都会真实调用模型。"
            f"再重试需要写明理由（请求体 reason，至少 6 个字），确认这次改动能解决根因",
        )
    prev = (t.review_note or "")[:300]
    t.status = "READY"
    t.attempts = 0
    t.review_note = (f"人工重置后重试。上一轮结论：{prev}")[:800]
    p.status = "running"
    p.emergency_stop = False
    db.commit()
    add_audit(db, p.id, "user", "task.retry",
              f"{t.title}｜{t.id}｜→ READY（attempts 归零）｜第 {prev_retries + 1} 轮人工重试"
              f"｜理由：{reason[:80] if reason else '未填'}｜上一轮：{prev[:100]}")
    db.commit()
    engine.start_run(p.id)
    return {"ok": True, "task": t.title, "status": "READY"}


@router.get("/projects")
def list_projects(db: Session = Depends(get_db)):
    rows = db.scalars(select(Project).order_by(Project.created_at.desc())).all()
    out = []
    for p in rows:
        tasks = db.scalars(select(Task).where(Task.project_id == p.id)).all()
        done = sum(1 for t in tasks if t.status == "COMPLETED")
        out.append({
            "id": p.id, "name": p.name, "status": p.status, "budget_usd": p.budget_usd,
            "spent_usd": p.spent_usd, "reserved_usd": p.reserved_usd, "auto_mode": p.auto_mode,
            "tasks_total": len(tasks), "tasks_done": done, "created_at": p.created_at.isoformat(),
            "mode": p.mode or "", "legacy_pipeline": bool(p.legacy_pipeline),
        })
    return out


@router.get("/projects/{project_id}")
def project_detail(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    agents = db.scalars(select(Agent).where(Agent.project_id == p.id)).all()
    tasks = db.scalars(select(Task).where(Task.project_id == p.id).order_by(Task.created_at)).all()
    msgs = db.scalars(select(Message).where(Message.project_id == p.id).order_by(Message.created_at)).all()
    approvals = db.scalars(select(Approval).where(Approval.project_id == p.id).order_by(Approval.created_at.desc())).all()
    decisions = db.scalars(select(Decision).where(Decision.project_id == p.id).order_by(Decision.created_at.desc())).all()
    usage = db.scalars(select(UsageRecord).where(UsageRecord.project_id == p.id).order_by(UsageRecord.created_at.desc()).limit(50)).all()
    sessions = db.scalars(select(SessionRow).where(SessionRow.project_id == p.id)
                          .order_by(SessionRow.created_at)).all()
    return {
        "project": {"id": p.id, "name": p.name, "brief": p.brief, "constraints": p.constraints,
                    "kind": p.kind or "",
                    "status": p.status, "budget_usd": p.budget_usd, "spent_usd": p.spent_usd,
                    "reserved_usd": p.reserved_usd, "auto_mode": p.auto_mode, "emergency_stop": p.emergency_stop,
                    "legacy_pipeline": bool(p.legacy_pipeline), "mode": p.mode or "",
                    "depth_level": p.depth_level, "max_depth": p.max_depth,
                    "max_rounds": p.max_rounds},
        "agents": [{"id": a.id, "key": a.key, "name": a.name, "role": a.role, "model": a.model,
                    "display_name": a.display_name or a.role, "capability_level": a.capability_level or "full",
                    "degraded_reason": a.degraded_reason or "",
                    "tools": a.tools, "enabled": a.enabled, "calls_used": a.calls_used, "max_calls": a.max_calls,
                    "capabilities": sorted(registry.caps_of(a)), "charter": a.charter or "",
                    "provider_id": a.provider_id, "vendor": vendor_of(db, a)} for a in agents],
        "tasks": [{"id": t.id, "title": t.title, "goal": t.goal, "status": t.status, "priority": t.priority,
                   "assignee_id": t.assignee_id, "reviewer_id": t.reviewer_id, "deps": t.deps,
                   "acceptance": t.acceptance, "attempts": t.attempts, "max_attempts": t.max_attempts,
                   "cost_usd": t.cost_usd, "review_note": t.review_note, "deliverable": t.deliverable,
                   "outputs": t.outputs or [], "wave": t.wave or 0} for t in tasks],
        "messages": [{"id": m.id, "session_id": m.session_id, "channel_id": m.channel_id,
                      "seq": m.seq, "sender_agent_id": m.sender_agent_id,
                      "sender_name": m.sender_name, "sender_type": m.sender_type or "",
                      "msg_type": m.msg_type, "content": m.content,
                      "addressee_ids": m.addressee_ids or [], "depth": m.depth,
                      "quote_of": m.quote_of or "", "state": m.state or "",
                      "model": m.model, "cost_usd": m.cost_usd, "task_id": m.task_id,
                      "meta": m.meta or {},
                      "tokens": m.prompt_tokens + m.completion_tokens,
                      "created_at": m.created_at.isoformat()} for m in msgs],
        "approvals": [{"id": a.id, "kind": a.kind, "reason": a.reason, "impact": a.impact,
                       "est_cost": a.est_cost, "status": a.status, "task_id": a.task_id} for a in approvals],
        "decisions": [{"id": d.id, "code": d.code, "topic": d.topic, "rationale": d.rationale,
                       "status": d.status, "approver": d.approver} for d in decisions],
        "usage": [{"id": u.id, "agent_id": u.agent_id, "model": u.model, "cost_usd": u.cost_usd,
                   "prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens,
                   "latency_ms": u.latency_ms, "ok": u.ok, "is_estimate": u.is_estimate,
                   "created_at": u.created_at.isoformat()} for u in usage],
    }


@router.post("/projects/{project_id}/start")
async def start_project(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    _can_run(p)
    if p.emergency_stop:
        raise HTTPException(409, "项目已处于紧急停止状态，请先解除")
    if p.status == "running":
        return {"ok": True, "already": True}
    p.status = "running"
    db.commit()
    add_audit(db, p.id, "user", "project.start", "启动自动推进")
    db.commit()
    engine.start_run(p.id)
    return {"ok": True}


@router.post("/projects/{project_id}/pause")
def pause_project(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    p.status = "paused"
    db.commit()
    engine.cancel_run(p.id)
    add_audit(db, p.id, "user", "project.pause")
    db.commit()
    return {"ok": True, "status": p.status}


@router.post("/projects/{project_id}/resume")
async def resume_project(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    if p.emergency_stop:
        raise HTTPException(409, "紧急停止未解除")
    # 聊天项目没有任务流水线；resume 只需恢复“自主派生”的协作循环。
    # 之前走 _can_run 会被 P2 的 chat 拦截规则挡住，暂停后点“恢复”必然 409。
    if (p.mode or "") == "chat":
        guard = collab.chat_guard(db, p)
        if guard != "go":
            raise HTTPException(409, f"当前不能恢复：{guard}")
        p.status = "running"
        db.commit()
        add_audit(db, p.id, "user", "project.resume", "恢复聊天协作")
        db.commit()
        started = collab.wake(p.id)
        return {"ok": True, "status": p.status, "started": started}
    _can_run(p)
    p.status = "running"
    db.commit()
    add_audit(db, p.id, "user", "project.resume")
    db.commit()
    engine.start_run(p.id)
    return {"ok": True}


@router.post("/projects/{project_id}/stop")
def stop_project(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    p.emergency_stop = True
    p.status = "stopped"
    db.commit()
    cancelled = engine.cancel_run(p.id)
    chat_cancelled = collab.cancel(p.id)
    # 聊天循环被取消后，未领取/已领取但不会再有结果的投递必须显式结束，
    # 否则界面会永远挂着“待处理”，用户也会误以为恢复后还能自动补答。
    open_deliveries = db.scalars(select(Delivery).where(
        Delivery.project_id == p.id, Delivery.state.in_(("pending", "seen")))).all()
    for d in open_deliveries:
        d.state = "expired"
        d.decline_reason = "stopped"
        d.lease_owner = ""
        d.handled_at = now()
    running_tasks = db.scalars(select(Task).where(Task.project_id == p.id, Task.status == "RUNNING")).all()
    for t in running_tasks:
        t.status = "CANCELLED"
    add_audit(db, p.id, "user", "project.emergency_stop",
              f"取消运行={cancelled}；取消聊天循环={chat_cancelled}；"
              f"{len(open_deliveries)} 条未完成投递置为 expired；"
              f"{len(running_tasks)} 个执行中任务置为 CANCELLED；"
              f"仍在等待的模型请求无法从服务端强制中断，最多等待单次超时")
    db.commit()
    engine.bus.publish(p.id, {"type": "run:status", "status": "stopped"})
    return {"ok": True, "cancelled": cancelled, "chat_cancelled": chat_cancelled,
            "expired_deliveries": len(open_deliveries), "in_flight": [t.title for t in running_tasks]}


@router.post("/projects/{project_id}/unlock")
def unlock_project(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    p.emergency_stop = False
    p.status = "paused"
    db.commit()
    add_audit(db, p.id, "user", "project.unlock")
    db.commit()
    return {"ok": True}


@router.post("/projects/{project_id}/say")
async def say(project_id: str, body: SayIn, db: Session = Depends(get_db)):
    """真路由：解析 @ → 写 user_message 事件 → 唤醒协作循环让被点名成员真实作答。

    P2 三个硬要求：
    - 幂等：同一 (project, client_message_id) 重发只返回原消息与既有投递，不再调模型；
    - 旧项目禁发言：新旧执行引擎未统一，旧项目只允许查看/导出；
    - 交流不消费任务状态：completed / paused 仍可说话，只有急停/停止/预算耗尽才拒绝。
    """
    p = _pid(project_id, db)
    text = body.content.strip()
    if not text:
        raise HTTPException(400, "内容为空")
    if p.legacy_pipeline:
        raise HTTPException(409, "该项目由旧执行引擎创建，P2 期间只支持查看历史、文件与导出；"
                                 "暂不允许继续发言（将在 P3 支持复制为新的协作项目后恢复）")

    # 幂等：客户端重试不应产生第二条消息，也不应再次触发模型调用
    cid = (body.client_message_id or "").strip()
    if cid:
        old = db.scalars(select(Message).where(
            Message.project_id == p.id, Message.client_message_id == cid)).first()
        if old:
            dls = collab.list_deliveries(db, p.id)
            return {"ok": True, "id": old.id, "dup": True, "addressees": old.addressee_ids or [],
                    "deliveries": [d for d in dls if d["msg_id"] == old.id], "guard": "go"}

    # 急停/停止/预算耗尽是“拒绝”，不能先写用户消息再返回 guard。
    # 否则界面刷新后会看到一条没有回应的发言，像是团队漏答。
    guard = collab.chat_guard(db, p)
    if guard != "go":
        add_audit(db, p.id, "user", "chat.blocked", f"交流被拒绝：{guard}")
        db.commit()
        detail = {"stopped": "项目已停止，先解除急停再发言", "budget": "预算已耗尽，补充预算后再发言"}
        raise HTTPException(409, detail.get(guard, f"当前不能发言：{guard}"))

    addressees, unknown = collab.parse_mentions(db, p.id, text)
    if unknown:
        names = [a.role or a.name for a in db.scalars(select(Agent).where(Agent.project_id == p.id)).all()]
        raise HTTPException(400, f"团队里没有「{'、'.join(unknown)}」。当前成员：{'、'.join(names)}")

    sid = (body.channel_id or "").strip()
    sess = db.get(SessionRow, sid) if sid else None
    if sess and sess.project_id != p.id:
        raise HTTPException(400, "频道不属于该项目")
    if not sess:
        sess = db.scalars(select(SessionRow).where(SessionRow.project_id == p.id)
                          .order_by(SessionRow.created_at.desc())).first()
    if not sess:
        sess = SessionRow(project_id=p.id, topic="主群", kind="public", title="主群")
        db.add(sess)
        db.flush()
    sid = sess.id

    m = Message(project_id=p.id, session_id=sid, channel_id=sid, sender_agent_id="user",
                sender_name="你", sender_type="user", msg_type="decision", content=text,
                addressee_ids=addressees, depth=0, client_message_id=cid,
                quote_of=(body.quote_of or ""), state="visible")
    db.add(m)
    db.flush()
    if body.supersede:
        if not body.quote_of:
            raise HTTPException(400, "声明取代旧结论时必须引用被取代的那条消息")
        old = db.get(Message, body.quote_of)
        if not old or old.project_id != p.id:
            raise HTTPException(400, "被取代的消息不存在或不属于该项目")
        old.state = "superseded"
        old.meta = {**(old.meta or {}), "superseded_by": m.id}
        m.meta = {"supersedes": old.id}
    db.add(MemoryEntry(project_id=p.id, scope="team", content=f"项目负责人补充约束：{text}",
                       source="user", pinned=True))
    db.commit()
    if body.supersede:
        add_audit(db, p.id, "user", "message.supersede",
                  f"{body.quote_of} → {m.id}")
    ev = collab.emit(db, p.id, "user_message", actor="user", addressees=addressees,
                     payload={"text": text, "message_id": m.id},
                     )
    engine.bus.publish(p.id, {"type": "agent:message", "agent": "你", "role": "项目负责人",
                              "msg_type": "decision", "content": text, "model": "", "cost": 0,
                              "tokens": 0, "id": m.id, "addressees": addressees})
    started = collab.wake(p.id)
    # 新建的聊天项目在第一条消息前是 draft；一旦真正开始对话，就不能再显示“待开始”。
    # 暂停/完成仍按原状态保留，只有 draft → running 这一步自动推进。
    if p.mode == "chat" and p.status == "draft":
        p.status = "running"
        db.commit()
    return {"ok": True, "id": m.id, "event_id": ev.id, "addressees": addressees,
            "scheduled": started, "guard": "go", "channel_id": sid}


@router.get("/projects/{project_id}/deliveries")
def project_deliveries(project_id: str, state: str = "", db: Session = Depends(get_db)):
    """投递台账：谁因为哪条消息、什么原因、被要求做什么，现在到哪一步。"""
    p = _pid(project_id, db)
    rows = collab.list_deliveries(db, p.id, state)
    agents = {a.id: (a.display_name or a.role) for a in db.scalars(
        select(Agent).where(Agent.project_id == p.id)).all()}
    for r in rows:
        r["recipient_name"] = agents.get(r["recipient_id"], r["recipient_id"])
    return {"deliveries": rows, "pending": sum(1 for r in rows if r["state"] == "pending")}


@router.post("/projects/{project_id}/deliveries/{delivery_id}/requeue")
async def requeue_delivery(project_id: str, delivery_id: str, db: Session = Depends(get_db)):
    """人工重投：原地复用投递记录（attempt+1），不新增行、不绕过深度与配额检查。"""
    p = _pid(project_id, db)
    dl = db.scalars(select(Delivery).where(Delivery.id == delivery_id,
                                           Delivery.project_id == p.id)).first()
    if not dl:
        raise HTTPException(404, "投递不存在")
    if not collab.requeue_delivery(db, dl, "user"):
        raise HTTPException(409, "该投递仍在 pending，无需重投")
    add_audit(db, p.id, "user", "delivery.requeue", f"delivery={dl.id}")
    db.commit()
    started = collab.wake(p.id)
    return {"ok": True, "id": dl.id, "attempt": dl.attempt, "scheduled": started}


@router.get("/projects/{project_id}/calls")
def project_calls(project_id: str, state: str = "", limit: int = 100,
                  db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    q = select(ModelCall).where(ModelCall.project_id == p.id)
    if state:
        q = q.where(ModelCall.state == state)
    rows = db.scalars(q.order_by(ModelCall.created_at.desc()).limit(max(1, min(limit, 500)))).all()
    return {"calls": [_call_dict(c) for c in rows],
            "unknown": sum(1 for c in rows if c.state == "unknown")}


@router.get("/calls/{call_id}")
def call_detail(call_id: str, db: Session = Depends(get_db)):
    c = db.get(ModelCall, call_id)
    if not c:
        raise HTTPException(404, "调用不存在")
    return _call_dict(c, full=True)


def _call_dict(c: ModelCall, full: bool = False) -> dict[str, Any]:
    d = {
        "id": c.id, "project_id": c.project_id, "agent_id": c.agent_id, "provider": c.provider,
        "model": c.model, "state": c.state, "attempt": c.attempt,
        "reserved_usd": c.reserved_usd, "cost_usd": c.cost_usd, "estimated": bool(c.estimated),
        "prompt_tokens": c.prompt_tokens, "completion_tokens": c.completion_tokens,
        "error_code": c.error_code, "error": c.error_note, "msg_id": c.msg_id,
        "delivery_id": c.delivery_id, "output_msg_id": c.output_msg_id,
        "latency_ms": c.latency_ms, "created_at": _iso(c.created_at),
        "updated_at": _iso(c.updated_at),
    }
    if full:
        d["response_text"] = c.response_text or ""
        d["response_hash"] = c.response_hash or ""
    return d


def _iso(v) -> str:
    return v.isoformat() if v else ""


@router.get("/projects/{project_id}/budget")
def project_budget(project_id: str, db: Session = Depends(get_db)):
    """预算真账：已花、被预留、剩余，以及 unknown 调用占着多少。"""
    p = _pid(project_id, db)
    rows = db.scalars(select(ModelCall).where(ModelCall.project_id == p.id)).all()
    unknown = [c for c in rows if c.state == "unknown"]
    by_state: dict[str, int] = {}
    for c in rows:
        by_state[c.state] = by_state.get(c.state, 0) + 1
    remaining = round(p.budget_usd - p.spent_usd - p.reserved_usd, 6)
    return {
        "budget_usd": p.budget_usd, "spent_usd": p.spent_usd, "reserved_usd": p.reserved_usd,
        "remaining_usd": remaining, "percent": (p.spent_usd / p.budget_usd) if p.budget_usd else 0,
        "calls_by_state": by_state,
        "unknown_calls": len(unknown),
        "unknown_reserved_usd": round(sum(float(c.reserved_usd or 0) for c in unknown), 6),
        "note": "unknown 表示请求可能已计费但没有结论；预算占用保留到人工核对，不记零。",
    }


@router.get("/projects/{project_id}/stream")
async def stream(project_id: str):
    async def gen():
        async for e in engine.bus.stream(project_id):
            yield f"data: {json.dumps(e, ensure_ascii=False, default=str)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- 文件工作区 ----------
def _root(project_id: str):
    return tools.project_root(WORKSPACE_DIR, project_id)


@router.get("/projects/{project_id}/files")
def files(project_id: str, db: Session = Depends(get_db)):
    _pid(project_id, db)
    root = _root(project_id)
    r = tools.list_files(root, 300)
    return {"files": r, "git": tools.git_status(root)}


@router.get("/projects/{project_id}/file")
def file_content(project_id: str, path: str = Query(...), db: Session = Depends(get_db)):
    _pid(project_id, db)
    try:
        return {"path": path, "content": tools.read_file(_root(project_id), path)}
    except tools.ToolError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/projects/{project_id}/artifacts")
def artifacts(project_id: str, path: str = Query(""), db: Session = Depends(get_db)):
    q = select(Artifact).where(Artifact.project_id == project_id)
    if path:
        q = q.where(Artifact.path == path)
    rows = db.scalars(q.order_by(Artifact.created_at.desc()).limit(100)).all()
    return [{"id": a.id, "path": a.path, "version": a.version, "size": a.size,
             "sha256": a.sha256[:12], "created_at": a.created_at.isoformat()} for a in rows]




@router.get("/projects/{project_id}/events")
def list_events(project_id: str, status: str = "", db: Session = Depends(get_db)):
    """协作事件流水，验收取证用。"""
    q = select(CollabEvent).where(CollabEvent.project_id == project_id)
    if status:
        q = q.where(CollabEvent.status == status)
    rows = db.scalars(q.order_by(CollabEvent.seq.desc()).limit(120)).all()
    return [{"id": e.id, "seq": e.seq, "kind": e.kind, "actor": e.actor,
             "addressees": e.addressees, "status": e.status, "note": e.note,
             "payload": e.payload, "created_at": e.created_at.isoformat()} for e in rows]

# ---------- 交付中心（v0.6：补回 v0.5 被砍掉的导出） ----------
@router.get("/projects/{project_id}/delivery")
def delivery_manifest(project_id: str, db: Session = Depends(get_db)):
    """零成本交付清单：现算文件 sha256，验收结论由任务状态推导，不达标就明说。"""
    try:
        return delivery.build_manifest(db, project_id)
    except KeyError:
        raise HTTPException(404, "项目不存在") from None


@router.get("/projects/{project_id}/delivery/preview")
def delivery_preview(project_id: str, db: Session = Depends(get_db)):
    """人可读交付说明（Markdown），与 zip 里的 DELIVERY.md 完全一致。"""
    try:
        m = delivery.build_manifest(db, project_id)
    except KeyError:
        raise HTTPException(404, "项目不存在") from None
    return {"markdown": delivery.render_delivery_md(m)}


@router.post("/projects/{project_id}/export")
def export_project(project_id: str, db: Session = Depends(get_db)):
    """真实打包落盘：产物文件 + DELIVERY.md + manifest.json。不调模型、不花钱。"""
    try:
        info = delivery.export_bundle(db, project_id)
    except KeyError:
        raise HTTPException(404, "项目不存在") from None
    add_audit(db, project_id, "用户", "delivery.export",
              f'{info["filename"]} · {info["file_count"]} 文件 · {info["bytes"]} 字节 · {info["verdict"]}')
    db.commit()
    return info


@router.get("/projects/{project_id}/export/{filename}")
def download_export(project_id: str, filename: str):
    try:
        p = delivery.safe_export_path(project_id, filename)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(400, str(e)) from e
    return FileResponse(p, media_type="application/zip", filename=filename)


@router.get("/projects/{project_id}/exports")
def list_exports(project_id: str):
    """历史交付包，供重复下载与比对。"""
    out = []
    for p in sorted(delivery.EXPORT_DIR.glob(f"{project_id}-*.zip"), reverse=True):
        out.append({"filename": p.name, "bytes": p.stat().st_size,
                    "created_at": p.stat().st_mtime,
                    "download": f"/api/projects/{project_id}/export/{p.name}"})
    return out


# ---------- 审批 ----------
@router.get("/approvals")
def list_approvals(db: Session = Depends(get_db)):
    rows = db.scalars(select(Approval).where(Approval.status == "pending").order_by(Approval.created_at.desc())).all()
    return [{"id": a.id, "project_id": a.project_id, "kind": a.kind, "reason": a.reason,
             "impact": a.impact, "est_cost": a.est_cost, "task_id": a.task_id} for a in rows]


@router.post("/approvals/{approval_id}/decide")
async def decide(approval_id: str, body: DecideIn, db: Session = Depends(get_db)):
    a = db.get(Approval, approval_id)
    if not a:
        raise HTTPException(404, "审批不存在")
    a.status = "approved" if body.approved else "rejected"
    a.decided_at = now()
    p = db.get(Project, a.project_id)
    if p and body.approved:
        _can_run(p)
        p.status = "running"
        if a.task_id:
            t = db.get(Task, a.task_id)
            if t:
                t.status = "READY"
                t.attempts = 0
                t.review_note = f"人工批准重试：{body.note}"[:500]
        db.commit()
        engine.start_run(p.id)
    elif p and not body.approved:
        p.status = "blocked"
    db.commit()
    add_audit(db, a.project_id, "user", "approval.decide", f"{a.kind} → {a.status}｜{body.note}")
    db.commit()
    return {"ok": True, "status": a.status}


# ---------- 审计与成本 ----------
@router.get("/projects/{project_id}/audit")
def audit(project_id: str, db: Session = Depends(get_db)):
    rows = db.scalars(select(AuditLog).where(AuditLog.project_id == project_id)
                      .order_by(AuditLog.created_at.desc()).limit(200)).all()
    return [{"id": x.id, "actor": x.actor, "action": x.action, "detail": x.detail,
             "created_at": x.created_at.isoformat()} for x in rows]


@router.get("/projects/{project_id}/toolcalls")
def toolcalls(project_id: str, db: Session = Depends(get_db)):
    rows = db.scalars(select(ToolCall).where(ToolCall.project_id == project_id)
                      .order_by(ToolCall.created_at.desc()).limit(100)).all()
    return [{"id": t.id, "tool": t.tool, "args": t.args, "ok": t.ok, "exit_code": t.exit_code,
             "stdout": t.stdout[-600:], "stderr": t.stderr[-600:], "duration_ms": t.duration_ms,
             "created_at": t.created_at.isoformat()} for t in rows]


@router.post("/projects/{project_id}/selfcheck")
def selfcheck(project_id: str, db: Session = Depends(get_db)):
    """零成本复核交付物：语法门禁 + 真跑工作区里的测试脚本。不调用任何模型。

    为什么需要它：语法门禁只看语法，`node --check` 通过不代表能跑。
    真实跑里产出过 1393 行 check.js，语法没问题但运行即 ReferenceError，
    而当时平台的测试环节只跑了模型临时编的一行 node -e，从没执行这个脚本。
    用户需要一个不花钱、随时可点的复核入口，直接看产出到底能不能运行。
    """
    p = _pid(project_id, db)
    root = WORKSPACE_DIR / p.id
    if not root.exists():
        raise HTTPException(404, "工作区不存在")
    files = tools.list_files(root, 200)
    paths = [f["path"] for f in files]
    syntax = [{"path": x, "ok": ok, "error": msg}
              for x in paths for ok, msg in [codegen.syntax_check(root, x)]]
    scripts = [x for x in paths if engine.TEST_SCRIPT_RE.search(x)]
    runs = []
    for s in scripts:
        runner = "python" if s.lower().endswith(".py") else "node"
        cmd = f'{runner} "{s}"'
        try:
            r = tools.run_command(root, cmd, timeout=90)
            runs.append({"path": s, "cmd": cmd, "exit_code": r["exit_code"], "ok": r["ok"],
                         "stdout": r["stdout"][-2000:], "stderr": r["stderr"][-1200:],
                         "duration_ms": r["duration_ms"], "contained": r.get("contained", False)})
        except tools.ToolError as e:
            runs.append({"path": s, "cmd": cmd, "exit_code": None, "ok": False,
                         "stdout": "", "stderr": str(e), "duration_ms": 0, "contained": False})
    bad_syntax = [x for x in syntax if not x["ok"]]
    bad_runs = [x for x in runs if not x["ok"]]
    # 静态未定义引用：语法过但调用了不存在的函数，运行必崩。零成本就能查出来。
    refs = []
    for x in paths:
        if Path(x).suffix.lower() not in (".js", ".mjs", ".cjs"):
            continue
        try:
            missing = codegen.undefined_calls(tools.read_file(root, x))
        except tools.ToolError:
            continue
        if missing:
            refs.append({"path": x, "missing": missing})
    add_audit(db, p.id, "user", "project.selfcheck",
              f"文件 {len(paths)}｜语法失败 {len(bad_syntax)}｜脚本 {len(runs)} 失败 {len(bad_runs)}"
              f"｜未定义引用 {len(refs)}")
    db.commit()
    return {"files": len(paths), "syntax": syntax, "runs": runs, "refs": refs,
            "ok": not bad_syntax and not bad_runs and not refs,
            "syntax_failed": len(bad_syntax), "run_failed": len(bad_runs),
            "ref_failed": len(refs)}


@router.get("/projects/{project_id}/costs")
def costs(project_id: str, limit: int = Query(200, ge=1, le=500), db: Session = Depends(get_db)):
    """每一次模型调用的 token 与金额明细，用来核账。

    只有总额时，用户无法判断钱花在谁身上、哪一次烧得多。
    mock 服务商单价为 0，这里照样列出调用，但金额是 0，不做假账。
    """
    p = _pid(project_id, db)
    rows = db.scalars(
        select(Message)
        .where(Message.project_id == p.id,
               (Message.prompt_tokens + Message.completion_tokens) > 0)
        .order_by(Message.created_at.desc()).limit(limit)
    ).all()
    items = [{
        "id": m.id, "agent": m.sender_name, "type": m.msg_type, "model": m.model or "-",
        "prompt_tokens": m.prompt_tokens, "completion_tokens": m.completion_tokens,
        "total_tokens": m.prompt_tokens + m.completion_tokens,
        "cost_usd": m.cost_usd, "task_id": m.task_id,
        "created_at": m.created_at.isoformat(),
    } for m in rows]
    by_agent: dict[str, dict[str, float]] = {}
    for m in rows:
        d = by_agent.setdefault(m.sender_name or "-", {"calls": 0, "tokens": 0, "cost": 0.0})
        d["calls"] += 1
        d["tokens"] += m.prompt_tokens + m.completion_tokens
        d["cost"] += m.cost_usd
    return {
        "items": items,
        "calls": len(rows),
        "total_tokens": sum(i["total_tokens"] for i in items),
        "total_usd": round(sum(i["cost_usd"] for i in items), 6),
        "by_agent": sorted(
            ({"agent": k, **v} for k, v in by_agent.items()),
            key=lambda x: -x["cost"]),
        "provider_mix": sorted({i["model"] for i in items}),
    }


@router.get("/projects/{project_id}/usage")
def usage(project_id: str, db: Session = Depends(get_db)):
    p = _pid(project_id, db)
    rows = db.scalars(select(UsageRecord).where(UsageRecord.project_id == project_id)).all()
    by_model: dict[str, dict[str, float]] = {}
    for u in rows:
        k = f"{u.provider}/{u.model}"
        d = by_model.setdefault(k, {"calls": 0, "cost": 0.0, "pt": 0, "ct": 0})
        d["calls"] += 1
        d["cost"] += u.cost_usd
        d["pt"] += u.prompt_tokens
        d["ct"] += u.completion_tokens
    return {"budget_usd": p.budget_usd, "spent_usd": p.spent_usd, "reserved_usd": p.reserved_usd,
            "calls": len(rows), "by_model": by_model}


@router.get("/projects/{project_id}/checkpoints")
def checkpoints(project_id: str, db: Session = Depends(get_db)):
    rows = db.scalars(select(Checkpoint).where(Checkpoint.project_id == project_id)
                      .order_by(Checkpoint.created_at.desc()).limit(10)).all()
    return [{"id": c.id, "state": c.state, "created_at": c.created_at.isoformat()} for c in rows]


@router.get("/projects/{project_id}/dag")
def project_dag(project_id: str, db: Session = Depends(get_db)):
    """任务依赖图：分层、环检测结果、连线，供前端拓扑视图直接渲染。"""
    _pid(project_id, db)
    tasks = db.scalars(select(Task).where(Task.project_id == project_id).order_by(Task.created_at)).all()
    g = dag.build_graph(list(tasks))
    agents = {a.id: a for a in db.scalars(select(Agent).where(Agent.project_id == project_id)).all()}
    for n in g["nodes"]:
        a = agents.get(n["assignee_id"])
        n["assignee_key"] = a.key if a else ""
        n["assignee_role"] = who(a) if a else ""
    return g


@router.get("/projects/{project_id}/traces")
def project_traces(project_id: str, limit: int = Query(400, ge=1, le=2000),
                   db: Session = Depends(get_db)):
    """调用瀑布：每个 span 的相对起点、耗时、层级、token 与成本。"""
    _pid(project_id, db)
    rows = db.scalars(select(Span).where(Span.project_id == project_id)
                      .order_by(Span.started_ms.desc()).limit(limit)).all()
    data = waterfall(list(rows))
    data["by_kind"] = {}
    for s in data["spans"]:
        d = data["by_kind"].setdefault(s["kind"], {"count": 0, "ms": 0.0, "cost": 0.0, "tokens": 0})
        d["count"] += 1
        d["ms"] += s["duration_ms"]
        d["cost"] += s["cost_usd"]
        d["tokens"] += s["tokens"]
    return data


@router.get("/projects/{project_id}/versions")
def file_versions(project_id: str, path: str = Query(...), db: Session = Depends(get_db)):
    _pid(project_id, db)
    rows = db.scalars(select(Artifact).where(Artifact.project_id == project_id, Artifact.path == path)
                      .order_by(Artifact.version)).all()
    return [{"version": a.version, "size": a.size, "sha256": a.sha256[:12],
             "task_id": a.task_id, "created_at": a.created_at.isoformat()} for a in rows]


@router.get("/projects/{project_id}/diff")
def file_diff(project_id: str, path: str = Query(...), vfrom: int = Query(0), vto: int = Query(0),
              db: Session = Depends(get_db)):
    """取同一文件的两个版本全文，差异计算交给前端（Myers 算法在 diff.ts）。

    返工到底改了什么，是这个平台最该被看见的东西；只给"版本 2"列表等于没给。
    """
    _pid(project_id, db)
    rows = db.scalars(select(Artifact).where(Artifact.project_id == project_id, Artifact.path == path)
                      .order_by(Artifact.version)).all()
    if len(rows) < 1:
        raise HTTPException(404, "这个文件还没有任何版本")
    a = next((r for r in rows if r.version == vfrom), rows[-2] if len(rows) > 1 else rows[0])
    b = next((r for r in rows if r.version == vto), rows[-1])
    return {"path": path,
            "from": {"version": a.version, "content": a.content, "created_at": a.created_at.isoformat()},
            "to": {"version": b.version, "content": b.content, "created_at": b.created_at.isoformat()},
            "versions": [r.version for r in rows]}


@router.get("/health")
def health():
    return {"ok": True, "name": "nexus", "version": APP_VERSION}


@router.get("/meta")
def meta():
    # 软件模板只作为兼容默认值列出；真实候选角色库见 /registry/roles
    return {"team": [{"key": s["key"], "name": s["name"], "role": s["role"], "tools": s["tools"]} for s in TEAM_TEMPLATE],
            "role_kinds": list(registry.ROLE_LIBRARY.keys()),
            "capabilities": sorted(registry.CAPABILITIES),
            "task_statuses": ["PENDING", "READY", "RUNNING", "BLOCKED", "WAITING_APPROVAL",
                              "IN_REVIEW", "REWORK", "COMPLETED", "FAILED", "CANCELLED"]}
