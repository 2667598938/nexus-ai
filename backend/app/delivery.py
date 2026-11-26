"""交付中心：把项目真实产物打成可验收、可复现、可带走的交付包。

设计原则（对应 v0.5 被否掉的「砍掉导出」）：
1. 清单只写**磁盘上真实存在的文件**，sha256 现算，不采信数据库里的历史值。
2. 验收结论由任务状态与复核结果推导，**不达标就明说不达标**，绝不粉饰。
3. 交付包含 DELIVERY.md（人读）+ manifest.json（机读）+ 全部产物文件。
4. 零成本：不调用任何模型。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import registry
from .config import APP_VERSION, DATA_DIR, WORKSPACE_DIR

EXPORT_DIR = DATA_DIR / "exports"
EXPORT_DIR.mkdir(parents=True, exist_ok=True)

# 交付包里跳过的目录：版本控制与依赖不属于项目成果
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "dist", ".pytest_cache"}
MAX_TEXT_PREVIEW = 4000


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def project_root(project_id: str) -> Path:
    return WORKSPACE_DIR / project_id


def collect_files(project_id: str) -> list[dict[str, Any]]:
    """遍历工作区真实文件，现算 sha256 与行数。数据库记录只作对照，不作依据。"""
    root = project_root(project_id)
    out: list[dict[str, Any]] = []
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        raw = p.read_bytes()
        rel = p.relative_to(root).as_posix()
        try:
            text = raw.decode("utf-8")
            lines = len(text.splitlines())
            binary = False
        except UnicodeDecodeError:
            lines = 0
            binary = True
        out.append({
            "path": rel,
            "bytes": len(raw),
            "lines": lines,
            "binary": binary,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "modified_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds"),
        })
    return out


def _team_rows(db: Session, project_id: str, providers: dict[str, str]) -> list[dict[str, Any]]:
    from .db import Agent

    rows = db.scalars(select(Agent).where(Agent.project_id == project_id)).all()
    return [{
        "key": a.key,
        # 用职责名，不用 name：历史项目 name 里存的是人名（用户明确否掉过给 AI 取人名）
        "name": a.role or a.name,
        "capabilities": sorted(registry.caps_of(a)),
        "charter": a.charter or "",
        "vendor": providers.get(a.provider_id, "未绑定"),
        "model": a.model,
        "calls_used": a.calls_used,
    } for a in rows]


def _task_rows(db: Session, project_id: str, agent_names: dict[str, str]) -> list[dict[str, Any]]:
    from .db import Task

    rows = db.scalars(
        select(Task).where(Task.project_id == project_id).order_by(Task.wave, Task.created_at)
    ).all()
    return [{
        "id": t.id,
        "title": t.title,
        "status": t.status,
        "assignee": agent_names.get(t.assignee_id, ""),
        "reviewer": agent_names.get(t.reviewer_id, ""),
        "attempts": t.attempts,
        "max_attempts": t.max_attempts,
        "acceptance": t.acceptance or [],
        "outputs": t.outputs or [],
        "review_note": (t.review_note or "")[:MAX_TEXT_PREVIEW],
        "cost_usd": round(t.cost_usd or 0.0, 6),
        "wave": t.wave,
        "deps": t.deps or [],
    } for t in rows]


def _decision_rows(db: Session, project_id: str) -> list[dict[str, Any]]:
    from .db import Decision

    rows = db.scalars(
        select(Decision).where(Decision.project_id == project_id).order_by(Decision.created_at)
    ).all()
    return [{
        "code": d.code or d.id,
        "topic": d.topic,
        "status": d.status,
        "rationale": (d.rationale or "")[:MAX_TEXT_PREVIEW],
        "risk": (d.risk or "")[:MAX_TEXT_PREVIEW],
        "approver": d.approver,
    } for d in rows]


def judge(project: Any, tasks: list[dict[str, Any]], files: list[dict[str, Any]]) -> dict[str, Any]:
    """推导交付结论。有任何硬缺口就判未达标，并列出具体原因。"""
    blockers: list[str] = []
    if not files:
        blockers.append("工作区没有任何产物文件，无可交付内容")
    if not tasks:
        blockers.append("项目没有任务记录，无法证明成果经过协作产出")
    unfinished = [t for t in tasks if t["status"] != "COMPLETED"]
    if unfinished:
        blockers.append(
            "有 %d 个任务未完成：%s" % (
                len(unfinished),
                "、".join(f'{t["title"]}（{t["status"]}）' for t in unfinished[:6]),
            )
        )
    exhausted = [t for t in tasks if t["attempts"] >= t["max_attempts"] and t["status"] != "COMPLETED"]
    if exhausted:
        blockers.append("有 %d 个任务耗尽返工次数仍未通过" % len(exhausted))
    if project.status not in ("completed", "paused", "stopped"):
        blockers.append(f'项目当前状态为 {project.status}，尚未收敛')

    total_bytes = sum(f["bytes"] for f in files)
    return {
        "deliverable": not blockers,
        "verdict": "可交付" if not blockers else "未达交付门槛",
        "blockers": blockers,
        "file_count": len(files),
        "total_bytes": total_bytes,
        "task_done": sum(1 for t in tasks if t["status"] == "COMPLETED"),
        "task_total": len(tasks),
    }


def build_manifest(db: Session, project_id: str) -> dict[str, Any]:
    from .db import Agent, Project, Provider, UsageRecord

    project = db.get(Project, project_id)
    if project is None:
        raise KeyError(project_id)
    providers = {p.id: p.name for p in db.scalars(select(Provider)).all()}
    agent_names = {
        a.id: a.name for a in db.scalars(select(Agent).where(Agent.project_id == project_id)).all()
    }
    team = _team_rows(db, project_id, providers)
    tasks = _task_rows(db, project_id, agent_names)
    files = collect_files(project_id)
    decisions = _decision_rows(db, project_id)
    usage = db.scalars(select(UsageRecord).where(UsageRecord.project_id == project_id)).all()
    cost = round(sum(u.cost_usd or 0.0 for u in usage), 6)

    # 独立性分两级，避免一刀切误判：
    # 一级（对交付物负责）：审查方厂商 ≠ 任何**产出成果**成员的厂商（写文件/检索/分析）
    # 二级（更严）：审查方厂商 ≠ 任何产出型成员，含只做规划的成员
    ARTIFACT_CAPS = {registry.CAP_WRITE, registry.CAP_RESEARCH, registry.CAP_ANALYZE}
    artifact_vendors = {
        m["vendor"] for m in team if ARTIFACT_CAPS & set(m["capabilities"])
    }
    all_prod_vendors = {
        m["vendor"] for m in team if set(m["capabilities"]) & registry.PRODUCING
    }
    reviewers = [m for m in team if registry.CAP_REVIEW in m["capabilities"]]
    indep_artifact = [m for m in reviewers if m["vendor"] not in artifact_vendors]
    indep_all = [m for m in reviewers if m["vendor"] not in all_prod_vendors]

    return {
        "schema": "nexus.delivery/1",
        "generated_at": _now_iso(),
        "generator": f"NEXUS AI {APP_VERSION}",
        "project": {
            "id": project.id,
            "name": project.name,
            "goal": project.brief,
            "kind": getattr(project, "kind", "") or "",
            "status": project.status,
            "budget_usd": project.budget_usd,
            "spent_usd": cost,
            "model_calls": len(usage),
        },
        "team": team,
        "tasks": tasks,
        "files": files,
        "decisions": decisions,
        "review_independence": {
            "independent_reviewers": [m["name"] for m in indep_artifact],
            "cross_vendor": bool(indep_artifact),
            "strict_cross_vendor": bool(indep_all),
            "artifact_vendors": sorted(artifact_vendors),
            "note": (
                "审查方与成果产出方分属不同厂商" if indep_artifact
                else "审查方与成果产出方同厂商，交叉审查只是形式上的"
            ),
        },
        "judgement": judge(project, tasks, files),
    }


def render_delivery_md(m: dict[str, Any]) -> str:
    p, j = m["project"], m["judgement"]
    L: list[str] = []
    L.append(f'# 交付说明 · {p["name"]}')
    L.append("")
    L.append(f'- 生成时间：{m["generated_at"]}')
    L.append(f'- 生成者：{m["generator"]}')
    L.append(f'- 项目标识：`{p["id"]}`')
    L.append(f'- 领域：{p["kind"] or "未标注"}')
    L.append(f'- **交付结论：{j["verdict"]}**')
    L.append("")
    L.append("## 项目目标")
    L.append("")
    L.append(p["goal"] or "（未填写）")
    L.append("")
    if j["blockers"]:
        L.append("## 未达标原因")
        L.append("")
        for b in j["blockers"]:
            L.append(f"- {b}")
        L.append("")
    L.append("## 成果清单")
    L.append("")
    L.append(f'共 {j["file_count"]} 个文件，{j["total_bytes"]} 字节。sha256 为打包时现算。')
    L.append("")
    L.append("| 文件 | 行数 | 字节 | sha256（前 12 位） |")
    L.append("| --- | --- | --- | --- |")
    for f in m["files"]:
        L.append(f'| `{f["path"]}` | {f["lines"]} | {f["bytes"]} | `{f["sha256"][:12]}` |')
    L.append("")
    L.append("## 协作团队")
    L.append("")
    L.append("| 职责 | 能力 | 厂商 | 模型 | 职责边界 |")
    L.append("| --- | --- | --- | --- | --- |")
    for t in m["team"]:
        L.append(
            f'| {t["name"]} | {" / ".join(t["capabilities"]) or "未声明"} | '
            f'{t["vendor"]} | {t["model"]} | {t["charter"] or "—"} |'
        )
    L.append("")
    ri = m["review_independence"]
    if ri["cross_vendor"]:
        L.append(
            f'审查独立性：独立审查方 {"、".join(ri["independent_reviewers"])}，'
            f'与成果产出方（{"、".join(ri["artifact_vendors"]) or "—"}）分属不同厂商。'
        )
        if not ri.get("strict_cross_vendor"):
            L.append("")
            L.append("注意：审查方与**只做规划**的成员同厂商，对方案本身的审查不构成完全独立意见。")
    else:
        L.append("**审查方与成果产出方同厂商，交叉审查只是形式上的，本结论不构成独立质量背书。**")
    L.append("")
    L.append("## 任务与验收")
    L.append("")
    L.append(f'完成 {j["task_done"]}/{j["task_total"]}。')
    L.append("")
    for t in m["tasks"]:
        L.append(f'### {t["title"]}')
        L.append("")
        L.append(
            f'- 状态：{t["status"]} · 负责：{t["assignee"] or "—"} · '
            f'审查：{t["reviewer"] or "—"} · 返工 {t["attempts"]}/{t["max_attempts"]}'
        )
        if t["acceptance"]:
            L.append("- 验收标准：")
            for a in t["acceptance"]:
                L.append(f"  - {a}")
        if t["outputs"]:
            L.append("- 声明产出：" + "、".join(f"`{o}`" for o in t["outputs"]))
        if t["review_note"]:
            L.append("- 审查意见：")
            L.append("")
            L.append("  ```")
            for line in t["review_note"].splitlines()[:40]:
                L.append("  " + line)
            L.append("  ```")
        L.append("")
    if m["decisions"]:
        L.append("## 决策记录")
        L.append("")
        for d in m["decisions"]:
            L.append(f'- **{d["code"]}**（{d["status"]}）{d["topic"]}')
            if d["rationale"]:
                L.append(f'  - 理由：{d["rationale"]}')
            if d["risk"]:
                L.append(f'  - 风险：{d["risk"]}')
        L.append("")
    L.append("## 成本")
    L.append("")
    L.append(
        f'- 实际花费 ${p["spent_usd"]} / 预算 ${p["budget_usd"]} · '
        f'模型调用 {p["model_calls"]} 次'
    )
    L.append("")
    L.append("## 复现方式")
    L.append("")
    L.append("本包含 `manifest.json`（机读清单，含完整 sha256）。校验产物未被改动：")
    L.append("")
    L.append("```powershell")
    L.append("Get-FileHash .\\<文件路径> -Algorithm SHA256")
    L.append("```")
    L.append("")
    return "\n".join(L)


def export_bundle(db: Session, project_id: str) -> dict[str, Any]:
    """真实打包：产物文件 + DELIVERY.md + manifest.json 写进 zip，返回落盘信息。"""
    m = build_manifest(db, project_id)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{project_id}-{stamp}.zip"
    dest = EXPORT_DIR / name
    root = project_root(project_id)
    md = render_delivery_md(m)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for f in m["files"]:
            src = root / f["path"]
            if src.is_file():
                z.write(src, arcname=f["path"])
        z.writestr("DELIVERY.md", md.encode("utf-8"))
        z.writestr("manifest.json", json.dumps(m, ensure_ascii=False, indent=2).encode("utf-8"))
    return {
        "filename": name,
        "bytes": dest.stat().st_size,
        "path": str(dest),
        "file_count": len(m["files"]),
        "verdict": m["judgement"]["verdict"],
        "deliverable": m["judgement"]["deliverable"],
        "download": f"/api/projects/{project_id}/export/{name}",
        "generated_at": m["generated_at"],
    }


def safe_export_path(project_id: str, filename: str) -> Path:
    """只允许下载本项目、本导出目录内的 zip，防目录穿越。"""
    if "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("非法文件名")
    if not filename.startswith(project_id + "-") or not filename.endswith(".zip"):
        raise ValueError("文件名与项目不匹配")
    p = (EXPORT_DIR / filename).resolve()
    if EXPORT_DIR.resolve() not in p.parents:
        raise ValueError("越界路径")
    if not p.is_file():
        raise FileNotFoundError(filename)
    return p