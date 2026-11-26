"""场景 B 验收（真实模型）：@ 点名 -> 被点名成员真实调模型回答。
判据只认接口原文 + usage 真实记账 + 成员回答内容，不认页面与单测。"""
import json, time, urllib.request, urllib.error, pathlib, datetime

BASE = "http://127.0.0.1:8899/api"
DEEPSEEK, ZHIPU = "mp_c456b3c665f942", "mp_992b0602a97246"
MOCK = "本地确定性模拟器"

def call(p, body=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + p, data=data, headers={"Content-Type": "application/json"},
                                 method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=180) as r: return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"_http_error": e.code, "_body": e.read().decode("utf-8", "replace")}

out = {"scenario": "B", "started_at": datetime.datetime.now().isoformat(timespec="seconds"), "checks": {}}
created = call("/projects", {
    "name": "验收B-真路由-clean", "brief": "做一个帮我背单词的小工具，要能记录复习进度，离线可用。",
    "constraints": "必须离线可用；不引入后端服务；单人使用。",
    "budget_usd": 2.0, "provider_ids": [DEEPSEEK, ZHIPU], "kind": "software",
    "dynamic_team": True, "auto_mode": True,
    "team": [{"key": "lead", "provider_id": ZHIPU, "model": "glm-4-flash"},
             {"key": "pm", "provider_id": ZHIPU, "model": "glm-4.5-air"},
             {"key": "dev", "provider_id": DEEPSEEK, "model": "deepseek-flash"},
             {"key": "reviewer", "provider_id": ZHIPU, "model": "glm-4.5-air"}],
})
pid = created.get("id")
assert pid, f"创建失败: {created}"
pathlib.Path("data/last_accept_b.txt").write_text(pid, encoding="utf-8")
out["project_id"] = pid

d0 = call(f"/projects/{pid}")
out["team"] = [{"role": a["role"], "caps": a["capabilities"], "vendor": a["vendor"], "model": a["model"]} for a in d0["agents"]]
print("团队:", [(a["role"], a["vendor"], a["model"]) for a in d0["agents"]])
n0 = len(d0.get("messages", []))
planner = next(a for a in d0["agents"] if "plan" in a["capabilities"])
writer = next(a for a in d0["agents"] if "write_files" in a["capabilities"])

text = (f"@{planner['role']} 这个离线背单词工具你打算用什么技术方案？为什么这样选？"
        f"请 @{writer['role']} 说明实现难点。")
resp = call(f"/projects/{pid}/say", {"content": text})
print("发送:", text); print("响应:", resp)
out["say_request"] = {"content": text}; out["say_response"] = resp
out["checks"]["B1_addressees_returned"] = set(resp.get("addressees") or []) == {planner["id"], writer["id"]}

deadline = time.time() + 240
while time.time() < deadline:
    evs = call(f"/projects/{pid}/events")
    um = [e for e in evs if e["kind"] == "user_message"]
    if um and um[0]["status"] in ("handled", "dropped"): break
    time.sleep(3)

d1 = call(f"/projects/{pid}")
new = d1.get("messages", [])[n0:]
senders = [m.get("sender_agent_id") for m in new]
out["new_messages"] = [{"sender": m.get("sender_name"), "sender_id": m.get("sender_agent_id"),
                        "type": m.get("msg_type")} for m in new]
out["checks"]["B2_named_agents_replied"] = planner["id"] in senders and writer["id"] in senders
out["checks"]["B2b_no_forced_all_speak"] = len([s for s in senders if s != "user"]) <= 3

u = call(f"/projects/{pid}/usage")
by = u.get("by_model", {})
real_calls = sum(v.get("calls", 0) for k, v in by.items() if not k.startswith(MOCK))
out["usage"] = u
out["checks"]["B3_real_model_calls"] = real_calls > 0 and u.get("spent_usd", 0) > 0
print("真实调用:", real_calls, "费用: $", u.get("spent_usd"))

texts = {m.get("sender_agent_id"): (m.get("content") or "") for m in new}
pt, wt = texts.get(planner["id"], ""), texts.get(writer["id"], "")
out["replies"] = {planner["role"]: pt[:1500], writer["role"]: wt[:1500]}
kw = ["方案", "因为", "理由", "存储", "离线", "IndexedDB", "localStorage", "难点", "复习"]
out["keyword_hits"] = sum(1 for k in kw if k in pt or k in wt)
out["checks"]["B4_answers_the_question"] = out["keyword_hits"] >= 3 and len(pt) > 120 and len(wt) > 120
# B5：是否表达了邀请他人的意图（R1 只做用户->成员路由，成员间路由属 R2）
out["invite_expressed"] = ("@" in pt) or ("@" in wt)
out["checks"]["B5_invite_routed"] = False  # R2 才实现，如实记 False，不冒充通过

evs = call(f"/projects/{pid}/events")
out["events"] = [{"seq": e["seq"], "kind": e["kind"], "status": e["status"], "note": e["note"]} for e in evs][:12]
core = ("B1_addressees_returned", "B2_named_agents_replied", "B2b_no_forced_all_speak",
        "B3_real_model_calls", "B4_answers_the_question")
out["pass_core_R1"] = all(out["checks"][k] for k in core)
out["pass_full_B"] = out["pass_core_R1"] and out["checks"]["B5_invite_routed"]
out["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
pathlib.Path("benchmarks/accept_B.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print("=== 判据 ==="); [print(" ", k, v) for k, v in out["checks"].items()]
print("R1 核心判据:", "PASS" if out["pass_core_R1"] else "FAIL")
print("场景 B 完整（含成员间路由 B5）:", "PASS" if out["pass_full_B"] else "FAIL（B5 属 R2）")
print("--- 规划方 ---"); print(pt[:450])
print("--- 产出方 ---"); print(wt[:450])
