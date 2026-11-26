"""审查证据可核验性校验：防止审查方凭幻觉驳回。

实测问题：审查模型会写出"app.js 第 42 行缺少异常处理"，而文件根本没有 42 行。
如果直接采信，返工就是被幻觉驱动的，既烧钱又改不出东西。

策略（证据优先）：
- 每条 issue 的 evidence 必须能在磁盘文件里回查到：显式 path:line、或原文片段
- 至少一条可核验 issue（或测试退出码非 0）才允许判 FAIL
- 全部不可核验时，追问一次要求给出准确引文；仍不可核验则不予驳回，并留审计
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import tools

_LOC = re.compile(r"([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,6})\s*[:：#]\s*(\d+)")
_LOC_CN = re.compile(r"([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,6})[^\d]{0,8}第\s*(\d+)\s*行")
_QUOTED = re.compile(r"[`\"'「『]([^`\"'」』]{6,120})[`\"'」』]")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def verify_issue(root: Path, issue: dict[str, Any], files: list[str]) -> dict[str, Any]:
    ev = str(issue.get("evidence") or "")
    problem = str(issue.get("problem") or "")
    cache: dict[str, str] = {}

    def read(rel: str) -> str:
        if rel not in cache:
            try:
                cache[rel] = tools.read_file(root, rel)
            except tools.ToolError:
                cache[rel] = ""
        return cache[rel]

    # 1) 显式行号定位
    for pat in (_LOC, _LOC_CN):
        m = pat.search(ev)
        if m:
            rel, lineno = m.group(1).replace("\\", "/"), int(m.group(2))
            target = next((f for f in files if f.replace("\\", "/").endswith(rel)), None)
            if target:
                text = read(target)
                lines = text.splitlines()
                if 1 <= lineno <= len(lines):
                    return {"verified": True, "how": f"{target}:{lineno}",
                            "line": lines[lineno - 1].strip()[:160]}
                return {"verified": False,
                        "how": f"{target} 只有 {len(lines)} 行，引用了第 {lineno} 行"}
    # 2) 引号内的原文片段
    for frag in _QUOTED.findall(ev):
        nf = _norm(frag)
        if len(nf) < 6:
            continue
        for f in files:
            if nf in _norm(read(f)):
                return {"verified": True, "how": f"{f} 命中引文片段", "line": frag[:160]}
    # 3) evidence 里任意较长连续片段能在文件中找到
    for chunk in re.split(r"[，。；,;\n]", ev):
        nc = _norm(chunk)
        if len(nc) < 12:
            continue
        for f in files:
            if nc in _norm(read(f)):
                return {"verified": True, "how": f"{f} 命中原文片段", "line": chunk.strip()[:160]}
    # 4) 断言"缺失"类问题：缺失本身无法用引文证明，但只要点名了真实文件就接受，
    #    因为"文件里没有 X"是可证伪的，且测试通常会独立覆盖。
    if re.search(r"缺失|未实现|没有|不存在|未处理|缺少", problem + ev):
        named = [f for f in files if f in ev or Path(f).name in ev]
        if named:
            return {"verified": True, "how": f"缺失类断言，已点名真实文件 {named[0]}", "line": ""}
    return {"verified": False, "how": "证据无法在交付文件中回查到", "line": ""}


def ground_review(root: Path, payload: dict[str, Any], files: list[str],
                  exit_code: int | None) -> dict[str, Any]:
    """给审查结论加可核验性判定，返回 verdict / issues / 说明。"""
    issues = [i for i in (payload.get("issues") or []) if isinstance(i, dict)]
    checked = []
    for i in issues:
        v = verify_issue(root, i, files)
        checked.append({**i, **v})
    verified = [i for i in checked if i["verified"]]
    raw_verdict = str(payload.get("verdict") or "").upper()
    test_failed = exit_code not in (None, 0)
    if raw_verdict not in ("PASS", "FAIL"):
        raw_verdict = "FAIL"
    if test_failed:
        verdict, reason = "FAIL", "测试退出码非 0，证据优先"
    elif raw_verdict == "FAIL" and verified:
        verdict, reason = "FAIL", f"{len(verified)}/{len(checked)} 条问题证据可核验"
    elif raw_verdict == "FAIL" and not verified:
        verdict, reason = "UNVERIFIED", "判 FAIL 但没有任何一条证据能在文件里回查到"
    else:
        verdict, reason = "PASS", "无可核验的阻断问题"
    return {"verdict": verdict, "issues": checked, "reason": reason,
            "verified_count": len(verified), "issue_count": len(checked),
            "test_failed": test_failed}