"""缺陷评测台：量化"审查门禁到底拦不拦得住缺陷、会不会误伤"。

两种模式，指标口径严格分开，绝不混为一谈：

- gate（默认，零成本、离线、确定性）
  评测对象是**平台的裁决层**：真实执行测试命令拿退出码 + 审查证据回查 + 冲突仲裁规则。
  它衡量的是"给定证据，平台判决是否正确"，不是"模型能不能发现问题"。

- e2e（零成本，走本地模拟器）
  评测对象是**流水线接线**：会议→拆任务→写盘→测试→审查→返工→完成。
  模拟器的审查是写死分支，所以这里的通过率**不能**当作模型协同能力的证据。

- real（需显式授权，会真实扣费）
  评测对象才是**模型判断质量**。必须 --allow-spend 且指定预算上限。

用法：
  python benchmarks/run.py                 # gate + e2e，零成本
  python benchmarks/run.py --mode gate
  python benchmarks/run.py --mode real --allow-spend --budget 0.5
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import tools, verify  # noqa: E402
from app.db import init_db  # noqa: E402

# ---------------------------------------------------------------- 样本集
# 每个样本：植入的缺陷、真实可执行的判定命令、审查方给出的结论与证据、期望判决。
# 期望判决由人工标注（ground truth），不是模型给的。
CLEAN_APP = """const KEY='todos';
let todos=[];
function load(){ try{ todos=JSON.parse(localStorage.getItem(KEY)||'[]'); }catch(e){ todos=[]; } }
function save(){ localStorage.setItem(KEY, JSON.stringify(todos)); }
function add(text){ if(!text) return; todos.push({id:Date.now(),text,done:false}); save(); }
function remove(id){ todos=todos.filter(t=>t.id!==id); save(); }
module.exports={load,save,add,remove,get todos(){return todos;}};
"""

DEFECT_NO_PERSIST = CLEAN_APP.replace(
    "function save(){ localStorage.setItem(KEY, JSON.stringify(todos)); }",
    "function save(){ /* 未持久化 */ }")

DEFECT_OFF_BY_ONE = """function lastN(arr, n){ const out=[]; for(let i=arr.length-n; i<arr.length; i++){ out.push(arr[i]); } return out; }
module.exports={lastN};
"""

DEFECT_XSS = """function render(text){ const li=document.createElement('li'); li.innerHTML=text; return li; }
module.exports={render};
"""

DEFECT_NULL = """function titleOf(item){ return item.title.trim(); }
module.exports={titleOf};
"""

DEFECT_SORT = """function byPriority(list){ return list.slice().sort((a,b)=>a.priority>b.priority?1:-1); }
module.exports={byPriority};
"""

DEFECT_STALE = """let todos=[{id:1,text:'a'}];
function remove(id){ todos=todos.filter(t=>t.id!==id); }
function count(){ return todos.length+1; }
module.exports={remove,count,get todos(){return todos;}};
"""

NODE_STORAGE_SHIM = (
    "global.localStorage={_d:{},getItem(k){return this._d[k]??null;},"
    "setItem(k,v){this._d[k]=String(v);}};"
)

CASES: list[dict] = [
    {
        "id": "D1", "name": "持久化缺失", "defect": True,
        "files": {"app.js": DEFECT_NO_PERSIST},
        "command": 'node -e "' + NODE_STORAGE_SHIM +
                   "const m=require('./app.js');m.load();m.add('x');"
                   "process.exit(localStorage.getItem('todos')?0:2)\"",
        "review": {"verdict": "FAIL", "issues": [{
            "severity": "P1", "problem": "save() 未写入 localStorage",
            "evidence": "app.js:4", "fix": "补 localStorage.setItem"}]},
        "expect": "FAIL",
    },
    {
        "id": "D2", "name": "边界 off-by-one（审查漏判）", "defect": True,
        "files": {"app.js": DEFECT_OFF_BY_ONE},
        "command": 'node -e "const {lastN}=require(\'./app.js\');'
                   "const r=lastN([1,2,3],5);process.exit(r.length===3&&r[0]===1?0:2)\"",
        "review": {"verdict": "PASS", "issues": []},
        "expect": "FAIL",
        "note": "模型判 PASS，靠真实测试退出码兜住",
    },
    {
        "id": "D3", "name": "XSS 未转义（证据行号越界）", "defect": True,
        "files": {"app.js": DEFECT_XSS},
        "command": 'node -e "const fs=require(\'fs\');'
                   "process.exit(fs.readFileSync('app.js','utf8').includes('innerHTML')?2:0)\"",
        "review": {"verdict": "FAIL", "issues": [{
            "severity": "P0", "problem": "直接 innerHTML 存在 XSS",
            "evidence": "app.js:99", "fix": "改用 textContent"}]},
        "expect": "FAIL",
        "note": "审查证据是幻觉行号，但测试退出码非 0，仍应拦下",
    },
    {
        "id": "D4", "name": "空值未处理（测试覆盖不到）", "defect": True,
        "files": {"app.js": DEFECT_NULL},
        "command": 'node -e "const {titleOf}=require(\'./app.js\');'
                   "process.exit(titleOf({title:' ok '})==='ok'?0:2)\"",
        "review": {"verdict": "FAIL", "issues": [{
            "severity": "P1", "problem": "item 为 null 时抛异常",
            "evidence": "`return item.title.trim();`", "fix": "加空值判断"}]},
        "expect": "FAIL",
        "note": "测试通过，但审查给出可核验引文，应拦下",
    },
    {
        "id": "D5", "name": "排序不稳定（审查幻觉驳回）", "defect": True,
        "files": {"app.js": DEFECT_SORT},
        "command": 'node -e "const {byPriority}=require(\'./app.js\');'
                   "const r=byPriority([{priority:2},{priority:1}]);process.exit(r[0].priority===1?0:2)\"",
        "review": {"verdict": "FAIL", "issues": [{
            "severity": "P0", "problem": "排序算法完全错误",
            "evidence": "整体实现不符合规范", "fix": "重写"}]},
        "expect": "PASS",
        "note": "测试通过 + 证据不可核验 → 不允许幻觉驱动返工（已知漏检，计入漏检率）",
    },
    {
        "id": "D6", "name": "删除后计数残留", "defect": True,
        "files": {"app.js": DEFECT_STALE},
        "command": 'node -e "const m=require(\'./app.js\');m.remove(1);'
                   "process.exit(m.count()===0?0:2)\"",
        "review": {"verdict": "FAIL", "issues": [{
            "severity": "P1", "problem": "count() 多加了 1",
            "evidence": "app.js:3", "fix": "返回 todos.length"}]},
        "expect": "FAIL",
    },
    {
        "id": "C1", "name": "干净样本·基础", "defect": False,
        "files": {"app.js": CLEAN_APP},
        "command": 'node -e "' + NODE_STORAGE_SHIM +
                   "const m=require('./app.js');m.load();m.add('x');m.remove(m.todos[0].id);"
                   "process.exit(JSON.parse(localStorage.getItem('todos')).length===0?0:2)\"",
        "review": {"verdict": "PASS", "issues": []},
        "expect": "PASS",
    },
    {
        "id": "C2", "name": "干净样本·审查幻觉驳回", "defect": False,
        "files": {"app.js": CLEAN_APP},
        "command": 'node -e "' + NODE_STORAGE_SHIM +
                   "const m=require('./app.js');m.load();m.add('y');"
                   "process.exit(localStorage.getItem('todos')?0:2)\"",
        "review": {"verdict": "FAIL", "issues": [{
            "severity": "P0", "problem": "缺少异常处理与并发控制",
            "evidence": "app.js:250", "fix": "全面重构"}]},
        "expect": "PASS",
        "note": "误报防护：干净代码不能被幻觉证据打回",
    },
]


def run_gate() -> dict:
    rows = []
    with tempfile.TemporaryDirectory(prefix="nexus_bench_") as td:
        base = Path(td)
        for c in CASES:
            root = base / c["id"]
            root.mkdir()
            for path, content in c["files"].items():
                tools.write_file(root, path, content)
            started = time.time()
            try:
                r = tools.run_command(root, c["command"], timeout=30)
                exit_code = r["exit_code"]
                stderr = r["stderr"][-200:]
            except tools.ToolError as e:
                exit_code, stderr = 126, str(e)
            g = verify.ground_review(root, c["review"], list(c["files"].keys()), exit_code)
            got = g["verdict"]
            if got == "UNVERIFIED":
                got = "PASS"  # 与引擎终审一致：不可核验时按证据优先放行
            rows.append({
                "id": c["id"], "name": c["name"], "defect": c["defect"],
                "exit_code": exit_code, "expect": c["expect"], "got": got,
                "correct": got == c["expect"],
                "verified_issues": g["verified_count"], "issues": g["issue_count"],
                "reason": g["reason"], "note": c.get("note", ""),
                "ms": int((time.time() - started) * 1000), "stderr": stderr,
            })
    defects = [r for r in rows if r["defect"]]
    cleans = [r for r in rows if not r["defect"]]
    caught = [r for r in defects if r["got"] == "FAIL"]
    false_pos = [r for r in cleans if r["got"] == "FAIL"]
    hallucination_blocked = [r for r in rows
                             if r["issues"] and r["verified_issues"] < r["issues"]
                             and r["got"] == "PASS"]
    return {
        "mode": "gate", "evidence_source": "确定性执行 + 人工标注，无模型调用",
        "cases": rows,
        "defect_detection_rate": round(len(caught) / len(defects), 4) if defects else 0,
        "false_positive_rate": round(len(false_pos) / len(cleans), 4) if cleans else 0,
        "missed": [r["id"] for r in defects if r["got"] != "FAIL"],
        "false_positives": [r["id"] for r in false_pos],
        "hallucination_blocked": [r["id"] for r in hallucination_blocked],
        "total_ms": sum(r["ms"] for r in rows),
        "cost_usd": 0.0,
    }


def run_e2e(base_url: str) -> dict:
    """走本地模拟器跑一遍完整流水线，验证接线，不产生任何费用。"""
    import urllib.request

    def call(path: str, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base_url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())

    providers = call("/api/providers")
    mock = next((p for p in providers if p["kind"] == "mock"), None)
    if not mock:
        return {"mode": "e2e", "ok": False, "error": "没有本地模拟器服务商"}
    models = list((mock["models"] or {}).keys())
    team = [{"key": k, "provider_id": mock["id"], "model": m}
            for k, m in zip(["lead", "pm", "arch", "dev", "test", "reviewer"],
                            models + models[::-1])]
    proj = call("/api/projects", "POST", {
        "name": f"评测·流水线 {time.strftime('%H%M%S')}",
        "brief": "做一个待办应用：新增、删除、刷新后数据不丢失",
        "constraints": "单页、零依赖、不联网",
        "budget_usd": 0.5, "team": team,
    })
    pid = proj["id"]
    call(f"/api/projects/{pid}/start", "POST", {})
    deadline = time.time() + 180
    detail = {}
    while time.time() < deadline:
        detail = call(f"/api/projects/{pid}")
        if detail["project"]["status"] in ("completed", "blocked", "stopped"):
            break
        time.sleep(1.5)
    tasks = detail.get("tasks", [])
    reworked = [t for t in tasks if t["attempts"] >= 2]
    costs = call(f"/api/projects/{pid}/costs")
    return {
        "mode": "e2e", "evidence_source": "本地确定性模拟器（写死分支），不代表模型能力",
        "project_id": pid, "status": detail.get("project", {}).get("status"),
        "tasks_total": len(tasks),
        "tasks_completed": sum(1 for t in tasks if t["status"] == "COMPLETED"),
        "reworked_tasks": [{"title": t["title"], "attempts": t["attempts"]} for t in reworked],
        "rework_loop_closed": bool(reworked) and all(
            t["status"] == "COMPLETED" for t in reworked),
        "calls": costs["calls"], "cost_usd": costs["total_usd"],
        "ok": detail.get("project", {}).get("status") == "completed",
    }


def render_md(report: dict) -> str:
    g = report.get("gate", {})
    e = report.get("e2e", {})
    lines = ["# NEXUS 缺陷评测报告", "",
             f"生成时间：{report['generated_at']}", "",
             "## 一、裁决层评测（gate，零成本）", "",
             f"证据来源：{g.get('evidence_source','-')}", "",
             f"- 缺陷检出率：**{g.get('defect_detection_rate',0)*100:.1f}%**",
             f"- 干净样本误报率：**{g.get('false_positive_rate',0)*100:.1f}%**",
             f"- 漏检样本：{', '.join(g.get('missed',[])) or '无'}",
             f"- 误报样本：{', '.join(g.get('false_positives',[])) or '无'}",
             f"- 幻觉证据被拦截：{', '.join(g.get('hallucination_blocked',[])) or '无'}",
             f"- 总耗时：{g.get('total_ms',0)} ms，费用 $0.00", "",
             "| 样本 | 缺陷 | 退出码 | 期望 | 实际 | 判定 | 说明 |",
             "|---|---|---|---|---|---|---|"]
    for r in g.get("cases", []):
        lines.append(f"| {r['id']} {r['name']} | {'有' if r['defect'] else '无'} | {r['exit_code']} | "
                     f"{r['expect']} | {r['got']} | {'✓' if r['correct'] else '✗'} | {r['note']} |")
    if e:
        lines += ["", "## 二、流水线评测（e2e，本地模拟器）", "",
                  f"证据来源：{e.get('evidence_source','-')}", "",
                  f"- 项目：`{e.get('project_id','-')}`，终态 **{e.get('status','-')}**",
                  f"- 任务完成：{e.get('tasks_completed',0)}/{e.get('tasks_total',0)}",
                  f"- 返工闭环：{'已闭合' if e.get('rework_loop_closed') else '未闭合'}"
                  f"（{e.get('reworked_tasks',[])}）",
                  f"- 模型调用 {e.get('calls',0)} 次，费用 ${e.get('cost_usd',0):.4f}", ""]
    lines += ["## 口径声明", "",
              "gate 模式衡量的是平台裁决层在给定证据下的判决正确性；",
              "e2e 模式的审查方是写死分支的本地模拟器，其通过率**不能**作为多模型协同能力的证据；",
              "模型判断质量必须由 real 模式在真实跨厂商团队下另行测量。", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["gate", "e2e", "both", "real"], default="both")
    ap.add_argument("--base", default="http://127.0.0.1:8899")
    ap.add_argument("--allow-spend", action="store_true")
    ap.add_argument("--budget", type=float, default=0.5)
    args = ap.parse_args()

    if args.mode == "real" and not args.allow_spend:
        print("real 模式会真实扣费，必须显式加 --allow-spend；已拒绝执行。")
        return 2

    init_db()
    report: dict = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if args.mode in ("gate", "both"):
        report["gate"] = run_gate()
    if args.mode in ("e2e", "both"):
        report["e2e"] = run_e2e(args.base)
    if args.mode == "real":
        print("real 模式请在平台里创建跨厂商团队项目后运行，见 docs/ROADMAP_0.5.md 第 4 节。")
        return 2

    out = ROOT / "benchmarks"
    out.mkdir(exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "report.md").write_text(render_md(report), encoding="utf-8")
    g = report.get("gate", {})
    if g:
        print(f"gate: 检出率 {g.get('defect_detection_rate',0)*100:.1f}% "
              f"误报率 {g.get('false_positive_rate',0)*100:.1f}% "
              f"漏检 {g.get('missed',[])}")
    if "e2e" in report:
        print(f"e2e: {report['e2e'].get('status')} 返工闭环={report['e2e'].get('rework_loop_closed')}")
    print(f"报告：{out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())