"""真实跨厂商团队跑一次完整返工闭环，并把证据落成报告。

花钱前必须显式 --allow-spend。预算是硬闸门：引擎在每次调用前预留额度，
超限立刻 blocked 并生成审批，不会偷偷超支。

用法：
  python scripts/real_run.py --allow-spend --budget 0.5
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8899"

BRIEF = (
    "做一个纯前端待办应用（零依赖、单页、不联网）。必须满足："
    "1) 新增待办；2) 标记完成/取消完成；3) 删除待办；"
    "4) 刷新页面后数据与完成状态都保留（localStorage）；"
    "5) 空白或纯空格输入不得入库；"
    "6) 待办文本渲染必须转义，禁止 innerHTML 直接拼接用户输入；"
    "7) 顶部显示未完成数量，删除后计数必须同步正确。"
)
CONSTRAINTS = "只用 index.html + app.js + styles.css，不引入任何构建工具与第三方库；命令在 Windows cmd 下执行"


def call(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-spend", action="store_true")
    ap.add_argument("--budget", type=float, default=0.5)
    ap.add_argument("--minutes", type=float, default=18)
    ap.add_argument("--report-only", metavar="PID", default="",
                    help="只对已有项目重新出报告，不发起任何调用、不花钱")
    args = ap.parse_args()
    if args.report_only:
        return build_report(args.report_only, args.budget)
    if not args.allow_spend:
        print("这会真实扣费，必须显式 --allow-spend")
        return 2

    providers = {p["name"]: p for p in call("/api/providers")}
    want = {
        "lead": ("豆包方舟", "doubao-seed-2-1-turbo-260628"),
        "pm": ("智谱 GLM", "glm-4-flash"),
        "arch": ("智谱 GLM", "glm-4.5-air"),
        "dev": ("DeepSeek", "deepseek-flash"),
        "test": ("豆包方舟", "doubao-seed-2-1-turbo-260628"),
        "reviewer": ("智谱 GLM", "glm-4.6"),
    }
    team = []
    for key, (pname, model) in want.items():
        p = providers.get(pname)
        if not p:
            print(f"缺少服务商 {pname}")
            return 1
        team.append({"key": key, "provider_id": p["id"], "model": model})
    print("团队：", ", ".join(f"{t['key']}={want[t['key']][0]}/{want[t['key']][1]}" for t in team))

    proj = call("/api/projects", "POST", {
        "name": f"真实闭环 {time.strftime('%m%d-%H%M')}",
        "brief": BRIEF, "constraints": CONSTRAINTS,
        "budget_usd": args.budget, "team": team,
    })
    pid = proj["id"]
    (ROOT / "data" / "last_real_project.txt").write_text(pid, encoding="utf-8")
    print("项目", pid, "预算", args.budget)
    call(f"/api/projects/{pid}/start", "POST", {})

    deadline = time.time() + args.minutes * 60
    last = ""
    detail = {}
    while time.time() < deadline:
        detail = call(f"/api/projects/{pid}")
        p = detail["project"]
        tasks = detail["tasks"]
        line = (f"{p['status']:9s} ${p['spent_usd']:.4f}/${p['budget_usd']:.2f} "
                f"任务 {sum(1 for t in tasks if t['status']=='COMPLETED')}/{len(tasks)} "
                + " ".join(f"{t['title'][:8]}:{t['status']}({t['attempts']})" for t in tasks))
        if line != last:
            print(time.strftime("%H:%M:%S"), line, flush=True)
            last = line
        if p["status"] in ("completed", "blocked", "stopped"):
            break
        time.sleep(6)

    return build_report(pid, args.budget)


def build_report(pid: str, budget: float) -> int:
    detail = call(f"/api/projects/{pid}")
    costs = call(f"/api/projects/{pid}/costs")
    traces = call(f"/api/projects/{pid}/traces")
    files = call(f"/api/projects/{pid}/files")
    tasks = detail.get("tasks", [])
    reworked = [t for t in tasks if t["attempts"] >= 2]
    closed = [t for t in reworked if t["status"] == "COMPLETED"]
    vendors = {a["key"]: a.get("vendor", "") for a in detail.get("agents", [])}
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "project_id": pid, "status": detail.get("project", {}).get("status"),
        "budget_usd": budget, "spent_usd": detail.get("project", {}).get("spent_usd"),
        "calls": costs["calls"], "total_tokens": costs["total_tokens"],
        "team_vendors": vendors,
        "cross_vendor_review": vendors.get("dev") != vendors.get("reviewer"),
        "tasks": [{"title": t["title"], "status": t["status"], "attempts": t["attempts"],
                   "outputs": t.get("outputs", []), "wave": t.get("wave"),
                   "cost_usd": t["cost_usd"], "review_note": t["review_note"][:1200]} for t in tasks],
        "reworked": [{"title": t["title"], "attempts": t["attempts"], "status": t["status"]} for t in reworked],
        "rework_closed_count": len(closed),
        "rework_loop_closed": bool(reworked) and len(closed) == len(reworked),
        "files": files["files"],
        "max_file_lines": 0,
        "spans": len(traces.get("spans", [])),
        "total_ms": traces.get("total_ms"),
        "by_agent": costs["by_agent"],
    }
    for f in files["files"]:
        try:
            c = call(f"/api/projects/{pid}/file?path={urllib.parse.quote(f['path'])}")
            report["max_file_lines"] = max(report["max_file_lines"], len(c["content"].splitlines()))
        except Exception:
            pass
    out = ROOT / "benchmarks" / "real_report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== 结果 ===")
    print("状态", report["status"], "花费", report["spent_usd"], "调用", report["calls"])
    print("返工闭环", report["rework_loop_closed"], f"{len(closed)}/{len(reworked)}", report["reworked"])
    print("跨厂商审查", report["cross_vendor_review"], vendors)
    print("最大文件行数", report["max_file_lines"])
    print("报告", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())