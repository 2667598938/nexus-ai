"""动态团队组建：按项目目标挑角色，而不是让所有项目适应预设六角色。

v0.5 的问题不是"默认六角色"，而是引擎按固定字符串取人，
游戏策划 / 文献研究员 / 数值策划这些角色根本进不来。

这里做两件事：
1. 从项目目标推断领域（软件 / 游戏 / 学术 / 数据 / 商业）
2. 从角色库挑出**覆盖必需能力的最小团队**，覆盖不到任何需求的成员不予组建

刻意做成零成本的确定性组建：不调用模型、不花钱、可单测、结果可复现。
需要模型提议团队时再走上层接口，且必须显式授权花钱。
"""
from __future__ import annotations

import re
from typing import Any

from . import registry

# 领域信号词。命中即计分，取得分最高者；全不命中回落 software。
_SIGNALS: dict[str, tuple[str, ...]] = {
    "game": ("游戏", "玩法", "关卡", "数值策划", "策划案", "副本", "战斗", "抽卡",
             "game", "gameplay", "level design", "roguelike", "mmo"),
    "research": ("论文", "文献", "综述", "课题", "研究", "实验", "审稿", "sci", "假设",
                 "方法论", "可复现", "paper", "literature", "survey", "doi", "引用"),
    "data": ("数据分析", "数据集", "清洗", "取数", "统计", "显著性", "回归", "指标口径",
             "报表", "bi", "dashboard", "sql", "etl", "置信区间"),
    "business": ("商业", "市场", "赛道", "竞品", "财务", "测算", "商业计划", "融资",
                 "定价", "营收", "bp", "market", "revenue", "business plan"),
    "software": ("网站", "网页", "应用", "app", "前端", "后端", "接口", "api", "代码",
                 "脚本", "部署", "组件", "数据库", "登录", "页面", "python", "javascript",
                 "react", "vue", "node", "软件", "工具"),
}


def infer_kind(brief: str) -> tuple[str, dict[str, int]]:
    """返回 (领域, 各领域得分)。得分透明可查，便于用户纠正误判。"""
    text = (brief or "").lower()
    scores: dict[str, int] = {}
    for kind, words in _SIGNALS.items():
        scores[kind] = sum(1 for w in words if w in text)
    best = max(scores, key=lambda k: scores[k])
    if scores[best] == 0:
        return "software", scores
    return best, scores


def to_template(spec: dict[str, Any]) -> dict[str, Any]:
    """角色库条目 → ensure_team 需要的模板形状，提示词由职责契约生成。"""
    caps = "、".join(spec.get("capabilities") or [])
    prompt = (
        f'你是{spec["label"]}。\n'
        f'职责边界：{spec["charter"]}。超出边界的请求必须拒绝并说明应由谁负责。\n'
        f'你的能力：{caps}。只做这些能力范围内的事。\n'
        f'输入输出契约：{spec["io_contract"]}。\n'
        f'你的验收标准：{spec["acceptance"]}。\n'
        "禁止空话与鼓励性措辞。禁止自评为通过——产出必须能被独立审查方回查到证据。\n"
        "被要求输出结构化结果时只输出 JSON，不要附加解释。"
    )
    return {
        "key": spec["role_key"], "name": spec["role_key"], "role": spec["label"],
        "tools": list(spec.get("tools") or []), "prompt": prompt,
        "capabilities": list(spec.get("capabilities") or []),
        "charter": spec["charter"],
    }


def compose(kind: str, brief: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    """挑出覆盖必需能力的最小团队。返回 (角色条目, 剔除说明)。

    最小化原则：先按必需能力逐个挑人，再补必要产出角色；
    库里覆盖不到任何必需能力、且不是产出/审查角色的成员直接不组建。
    """
    lib = registry.library_for(kind)
    need = set(registry.required_caps(kind))
    picked: list[dict[str, Any]] = []
    dropped: list[str] = []
    covered: set[str] = set()

    # 主持与独立审查是硬约束，先锁定。
    # 审查方必须优先选**不产出**的纯审查角色：让方法论专家兼审稿人，
    # 等于让他审自己写的方案，独立性就没了（单测 test_compose_* 抓到过这个缺陷）。
    chair = next((m for m in lib if registry.CAP_CHAIR in m["capabilities"]), None)
    if chair:
        picked.append(chair)
        covered |= set(chair["capabilities"])
    reviewers = [m for m in lib if registry.CAP_REVIEW in m["capabilities"]
                 and m["role_key"] not in {p["role_key"] for p in picked}]
    reviewers.sort(key=lambda m: bool(set(m["capabilities"]) & registry.PRODUCING))
    if reviewers:
        picked.append(reviewers[0])
        covered |= set(reviewers[0]["capabilities"])

    # 再按剩余必需能力补人，优先挑能一次覆盖多项的
    while need - covered:
        rest = [m for m in lib if m["role_key"] not in {p["role_key"] for p in picked}]
        cand = max(rest, key=lambda m: len((set(m["capabilities"]) & need) - covered), default=None)
        if cand is None or not ((set(cand["capabilities"]) & need) - covered):
            break
        picked.append(cand)
        covered |= set(cand["capabilities"])

    for m in lib:
        if m["role_key"] not in {p["role_key"] for p in picked}:
            dropped.append(f'{m["label"]}：本项目不需要其独有能力，未组建')

    missing = need - covered
    if missing:
        dropped.append(f"警告：角色库无法覆盖必需能力 {sorted(missing)}")
    return picked, dropped


def plan_team(brief: str, kind: str | None = None) -> dict[str, Any]:
    """完整组建方案：领域判定 + 得分 + 团队 + 剔除说明 + 硬约束校验结果。"""
    inferred, scores = infer_kind(brief)
    use = kind or inferred
    members, dropped = compose(use, brief)
    ok, errs = registry.validate_team(members)
    return {
        "kind": use, "inferred": inferred, "scores": scores,
        "members": members, "templates": [to_template(m) for m in members],
        "dropped": dropped, "valid": ok, "errors": errs,
        "required_caps": sorted(registry.required_caps(use)),
    }