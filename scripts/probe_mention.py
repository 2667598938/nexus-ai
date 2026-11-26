"""实证 @ 是否真路由：真发一条点名两位成员的消息，看有无新模型调用与成员回复。零成本（mock 项目）。"""
import json, time, urllib.request, pathlib

BASE = "http://127.0.0.1:8899/api"
pid = pathlib.Path("data/last_research_project.txt").read_text(encoding="utf-8").strip()

def get(p):
    with urllib.request.urlopen(BASE + p, timeout=30) as r:
        return json.loads(r.read())

def post(p, body):
    req = urllib.request.Request(BASE + p, data=json.dumps(body).encode(),
                                headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())

d0 = get(f"/projects/{pid}")
u0 = get(f"/projects/{pid}/usage")
n_msg0 = len(d0.get("messages", []))
n_use0 = len(u0) if isinstance(u0, list) else u0.get("total", 0)
names = [a["name"] for a in d0["agents"]]
print("项目:", d0["project"]["name"], "| 状态:", d0["project"]["status"])
print("团队:", names)
print("发消息前：消息", n_msg0, "条 / 模型调用", n_use0, "次")

target = names[-1] if names else "成员"
second = names[1] if len(names) > 1 else target
text = f"@{target} 你为什么这样组织证据？请 @{second} 也说明效度威胁。"
print("发送:", text)
print("接口返回:", post(f"/projects/{pid}/say", {"content": text}))

time.sleep(4)
d1 = get(f"/projects/{pid}")
u1 = get(f"/projects/{pid}/usage")
n_msg1 = len(d1.get("messages", []))
n_use1 = len(u1) if isinstance(u1, list) else u1.get("total", 0)
print("发消息后：消息", n_msg1, "条 / 模型调用", n_use1, "次")
new = d1.get("messages", [])[n_msg0:]
print("新增消息的发送者:", [m.get("sender_name") for m in new])
print("=== 结论 ===")
print("被点名成员是否回复:", any(m.get("sender_name") in (target, second) for m in new))
print("是否产生新模型调用:", n_use1 > n_use0)
