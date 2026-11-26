import json, urllib.request, pathlib
BASE = "http://127.0.0.1:8899/api"
def get(p):
    with urllib.request.urlopen(BASE + p, timeout=60) as r: return json.loads(r.read())
def post(p):
    req = urllib.request.Request(BASE + p, data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r: return json.loads(r.read())

print("health:", get("/health"))
pid = pathlib.Path("data/last_real_project.txt").read_text(encoding="utf-8").strip()
m = get(f"/projects/{pid}/delivery")
print("真实项目:", m["project"]["name"], "| 领域:", repr(m["project"]["kind"]))
j = m["judgement"]
print("交付结论:", j["verdict"], "| 任务", j["task_done"], "/", j["task_total"], "| 文件", j["file_count"], "|", j["total_bytes"], "字节")
print("阻塞项:", j["blockers"])
print("审查独立性:", m["review_independence"])
print("成本: $%s / $%s，%d 次调用" % (m["project"]["spent_usd"], m["project"]["budget_usd"], m["project"]["model_calls"]))
for f in m["files"]:
    print("  ", f["path"], f["lines"], "行", f["bytes"], "B", f["sha256"][:12])
info = post(f"/projects/{pid}/export")
print("导出:", info["filename"], info["bytes"], "字节 ->", info["download"])
