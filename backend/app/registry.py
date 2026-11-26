"""智能体能力注册中心：让引擎不再认识角色名。

v0.5 的引擎写死 agents.get("dev") / ("reviewer")，六个角色名是硬编码。
后果不是"默认六角色但可以改"，而是**换个角色名引擎直接取不到人**，
平台只能做软件开发。游戏策划、文献研究员、数值策划这些角色进不来。

v0.6 的改法不是把 6 个角色扩成 60 个，而是让引擎只依赖能力：
    引擎需要"能写文件的成员" → pick(agents, "write_files")
谁来写由团队组建决定，引擎不关心他叫开发还是叫程序还是叫实验员。

每个智能体必须声明：职责边界、能力、工具权限、输入输出契约、验收标准。
没有明确职责的成员不予组建 —— 防止为了显得热闹而堆砌无意义智能体。
"""
from __future__ import annotations

from typing import Any, Iterable

# 引擎调度只认这些能力，不认角色名
CAP_CHAIR = "chair"            # 主持、裁决、拆任务
CAP_PLAN = "plan"              # 把目标变成可验证范围
CAP_WRITE = "write_files"      # 产出磁盘文件
CAP_TEST = "run_tests"         # 设计并执行验证
CAP_REVIEW = "review"          # 独立审查（厂商必须独立）
CAP_RESEARCH = "research"      # 检索与资料取证
CAP_ANALYZE = "analyze"        # 数据/数值/财务分析

CAPABILITIES = {CAP_CHAIR, CAP_PLAN, CAP_WRITE, CAP_TEST, CAP_REVIEW, CAP_RESEARCH, CAP_ANALYZE}

# 产出型能力：这些成员产出的东西需要被独立审查
PRODUCING = {CAP_WRITE, CAP_RESEARCH, CAP_ANALYZE, CAP_PLAN}

# 老库里的六个角色没有 capabilities 字段，按历史含义补全，保证既有项目仍可跑
LEGACY_CAPS: dict[str, set[str]] = {
    "lead": {CAP_CHAIR},
    "pm": {CAP_PLAN},
    "arch": {CAP_PLAN, CAP_REVIEW},
    "dev": {CAP_WRITE},
    "test": {CAP_TEST},
    "reviewer": {CAP_REVIEW},
}

MAX_TEAM_SIZE = 8


def caps_of(agent: Any) -> set[str]:
    """取成员能力。新记录读 capabilities 字段，老记录按 key 回退。"""
    raw = getattr(agent, "capabilities", None)
    if isinstance(raw, (list, tuple, set)) and raw:
        return {str(c) for c in raw} & CAPABILITIES
    if isinstance(raw, dict) and raw:
        return {k for k, v in raw.items() if v} & CAPABILITIES
    return set(LEGACY_CAPS.get(getattr(agent, "key", ""), set()))


def has(agent: Any, cap: str) -> bool:
    return cap in caps_of(agent)


def pick(agents: dict[str, Any], cap: str, *, exclude: Iterable[str] = ()) -> Any | None:
    """按能力取一名成员。exclude 传 agent.id 集合，用于保证独立性。"""
    ex = set(exclude)
    for a in agents.values():
        if a is not None and getattr(a, "id", "") not in ex and has(a, cap):
            return a
    return None


def holders(agents: dict[str, Any], cap: str) -> list[Any]:
    return [a for a in agents.values() if a is not None and has(a, cap)]


def speakers(agents: dict[str, Any]) -> list[Any]:
    """参与独立立场发言的成员：除主持外全部。

    不再写死 pm/arch/test/reviewer 四个人 —— 团队里有几个专家就该有几个人发言。
    """
    return [a for a in agents.values() if a is not None and not has(a, CAP_CHAIR)]


def validate_team(members: list[dict[str, Any]], vendor_of: Any = None) -> tuple[bool, list[str]]:
    """团队组建硬约束。返回 (是否通过, 拒绝理由列表)。

    约束目的不是限制自由度，而是保证"多智能体互相纠错"这件事仍然成立：
    没有独立审查方的团队，无论有多少成员，都退化成单模型自说自话。
    """
    errs: list[str] = []
    if not members:
        return False, ["团队为空"]
    if len(members) > MAX_TEAM_SIZE:
        errs.append(f"团队规模 {len(members)} 超过上限 {MAX_TEAM_SIZE}，需说明理由并走审批")

    caps = [set(m.get("capabilities") or []) for m in members]
    chairs = [i for i, c in enumerate(caps) if CAP_CHAIR in c]
    if len(chairs) != 1:
        errs.append(f"必须有且仅有 1 名主持（chair），当前 {len(chairs)} 名")

    reviewers = [i for i, c in enumerate(caps) if CAP_REVIEW in c]
    if not reviewers:
        errs.append("必须至少 1 名独立审查成员（review），否则退化为单模型自评")

    for i, m in enumerate(members):
        unknown = set(m.get("capabilities") or []) - CAPABILITIES
        if unknown:
            errs.append(f"{m.get('label') or m.get('role_key')} 声明了未知能力 {sorted(unknown)}")
        if not (caps[i] & CAPABILITIES):
            errs.append(f"{m.get('label') or m.get('role_key')} 没有任何有效能力，不予组建")
        if not str(m.get("charter") or "").strip():
            errs.append(f"{m.get('label') or m.get('role_key')} 缺少职责边界说明")

    # 审查方厂商必须与所有产出型成员不同
    if vendor_of is not None:
        prod_vendors = {vendor_of(members[i]) for i, c in enumerate(caps) if c & PRODUCING}
        prod_vendors.discard(None)
        independent = [i for i in reviewers
                       if vendor_of(members[i]) not in prod_vendors]
        if not independent:
            errs.append("审查成员与产出成员来自同一厂商，交叉审查只是形式，必须换一家")

    return (not errs), errs


# ---------------- 角色库：跨领域，可扩展 ----------------
# 这只是**候选目录**，不是固定团队。组建时按项目目标挑选，也允许用户自定义新角色。

def _spec(key: str, label: str, caps: list[str], tools: list[str],
          charter: str, io: str, acceptance: str) -> dict[str, Any]:
    return {"role_key": key, "label": label, "capabilities": caps, "tools": tools,
            "charter": charter, "io_contract": io, "acceptance": acceptance}


ROLE_LIBRARY: dict[str, list[dict[str, Any]]] = {
    "software": [
        _spec("lead", "项目主控", [CAP_CHAIR], ["files"],
              "只裁决与拆任务，不替团队写方案", "入：目标与各方立场；出：任务图 JSON", "每条任务有可测验收标准"),
        _spec("pm", "产品经理", [CAP_PLAN], ["files"],
              "砍需求、定优先级、写可测验收标准", "入：模糊需求；出：范围与验收", "验收标准必须可执行验证"),
        _spec("arch", "技术架构师", [CAP_PLAN, CAP_REVIEW], ["files"],
              "技术选型、模块边界、失败模式", "入：范围；出：结构与接口", "给出具体数据结构与接口签名"),
        _spec("dev", "开发工程师", [CAP_WRITE], ["files", "shell"],
              "只写实现，不自评通过", "入：任务与验收；出：磁盘文件", "文件过语法门禁且能被独立回查"),
        _spec("test", "测试工程师", [CAP_TEST], ["files", "shell"],
              "设计并执行验证，不修改实现", "入：产出文件；出：命令与退出码", "命令真实执行并留退出码"),
        _spec("reviewer", "独立质量审查员", [CAP_REVIEW], ["files"],
              "只依据可回查证据判定，禁止编造行号", "入：文件与测试输出；出：PASS/FAIL 与证据", "每条证据能回查到磁盘"),
    ],
    "game": [
        _spec("lead", "项目主控", [CAP_CHAIR], ["files"], "裁决与拆任务", "入：玩法目标；出：任务图", "任务有可测验收"),
        _spec("game_designer", "游戏策划", [CAP_PLAN], ["files"],
              "只产出玩法与系统方案，不写实现代码", "入：品类与目标；出：玩法文档", "核心循环可被验证"),
        _spec("numeric_designer", "数值策划", [CAP_ANALYZE], ["files"],
              "只负责数值曲线与平衡，不改玩法", "入：玩法；出：数值表与推导", "数值可复算，给出公式"),
        _spec("game_artist", "美术需求方", [CAP_PLAN], ["files"],
              "只定义美术规格与资源清单，不生成图", "入：玩法；出：资源规格", "规格可直接交付美术执行"),
        _spec("gameplay_dev", "客户端程序", [CAP_WRITE], ["files", "shell"],
              "只写实现", "入：策划案；出：可运行代码", "过语法门禁并可运行"),
        _spec("game_qa", "游戏测试", [CAP_TEST], ["files", "shell"],
              "只验证玩法与数值是否符合策划案，不改实现", "入：可运行产物；出：验证命令与结果", "真实执行并留退出码"),
        _spec("game_reviewer", "独立评审", [CAP_REVIEW], ["files"],
              "独立厂商，审查玩法自洽与数值可复算", "入：文档与代码；出：判定与证据", "证据可回查"),
    ],
    "research": [
        _spec("lead", "课题主控", [CAP_CHAIR], ["files"], "裁决研究路径与拆任务", "入：课题；出：任务图", "每项任务有可核验产出"),
        _spec("lit_reviewer", "文献研究员", [CAP_RESEARCH], ["files"],
              "只做检索与出处取证，不下结论", "入：研究问题；出：带出处的文献清单", "每条引用可溯源，禁止编造 DOI"),
        _spec("methodologist", "方法论专家", [CAP_PLAN, CAP_REVIEW], ["files"],
              "只负责方法设计与效度威胁", "入：问题与文献；出：方法方案", "写明可证伪的假设"),
        _spec("experimenter", "实验员", [CAP_WRITE, CAP_TEST], ["files", "shell"],
              "只实现与执行实验，不解释结论", "入：方法；出：脚本与原始结果", "结果可复现，保留原始输出"),
        _spec("referee", "审稿人", [CAP_REVIEW], ["files"],
              "独立厂商，按证据审稿", "入：稿件与数据；出：判定与逐条证据", "证据可回查到文件"),
    ],
    "data": [
        _spec("lead", "分析主控", [CAP_CHAIR], ["files"], "裁决口径与拆任务", "入：业务问题；出：任务图", "口径明确可验证"),
        _spec("data_engineer", "数据工程师", [CAP_WRITE], ["files", "shell"],
              "只做取数与清洗，不下业务结论", "入：数据源；出：清洗脚本与数据集", "口径与缺失处理写明"),
        _spec("statistician", "统计专家", [CAP_ANALYZE, CAP_REVIEW], ["files"],
              "只负责方法与显著性，不写业务建议", "入：数据；出：检验与置信区间", "给出检验前提与效应量"),
        _spec("analyst", "业务分析师", [CAP_ANALYZE, CAP_PLAN], ["files"],
              "把统计结论转成可执行建议", "入：检验结果；出：结论与建议", "每条建议挂到具体数据"),
        _spec("data_reviewer", "独立审查员", [CAP_REVIEW], ["files"],
              "独立厂商，查口径与推断错误", "入：全链路产出；出：判定与证据", "证据可回查"),
    ],
    "business": [
        _spec("lead", "项目主控", [CAP_CHAIR], ["files"], "裁决与拆任务", "入：商业目标；出：任务图", "任务有可测验收"),
        _spec("market_researcher", "市场研究员", [CAP_RESEARCH], ["files"],
              "只做市场取证，不做财务测算", "入：赛道；出：带出处的市场事实", "每条数据有出处"),
        _spec("financial_analyst", "财务分析师", [CAP_ANALYZE], ["files"],
              "只做测算与敏感性分析", "入：假设；出：模型与区间", "假设显式列出，可复算"),
        _spec("biz_pm", "商业产品经理", [CAP_PLAN], ["files"],
              "把研究结论转成方案与里程碑", "入：研究与测算；出：方案", "里程碑可验证"),
        _spec("biz_reviewer", "独立审查员", [CAP_REVIEW], ["files"],
              "独立厂商，查假设与测算漏洞", "入：方案；出：判定与证据", "证据可回查"),
    ],
}


def library_for(kind: str) -> list[dict[str, Any]]:
    return list(ROLE_LIBRARY.get(kind, ROLE_LIBRARY["software"]))


def required_caps(kind: str) -> set[str]:
    """该类项目最少需要覆盖的能力，用于组建时剔除无贡献成员。"""
    base = {CAP_CHAIR, CAP_REVIEW}
    if kind == "research":
        return base | {CAP_RESEARCH, CAP_PLAN}
    if kind in ("data", "business"):
        return base | {CAP_ANALYZE, CAP_PLAN}
    return base | {CAP_WRITE, CAP_TEST, CAP_PLAN}