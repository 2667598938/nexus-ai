"""定位分块续写接缝丢定义的根因：逐块比对 createReport 的出现位置与重复定义。"""
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
c = sqlite3.connect(ROOT / "data" / "nexus.db")
c.row_factory = sqlite3.Row
pid = "p_98c70d954c0942"

rows = list(c.execute(
    "select id,msg_type,content,created_at from messages "
    "where project_id=? order by rowid", (pid,)))

chunks = []
for r in rows:
    t = r["content"] or ""
    if '"path"' in t[:40] and "check.js" in t[:60]:
        try:
            j = json.loads(t)
            body, done = j.get("content", ""), j.get("done")
        except Exception:
            m = re.match(r'^\{\s*"path"\s*:\s*"([^"]+)"', t)
            body, done = t, "TRUNC"
        chunks.append((r["id"], len(body), done, body))

print("== check.js 各块 ==")
for i, (mid, n, done, body) in enumerate(chunks):
    hit = body.count("createReport")
    print(f"#{i} {mid} {n:>6}字符 done={done} createReport出现={hit} 首40={body[:40]!r}")

final = (ROOT / "workspace" / pid / "check.js").read_text(encoding="utf-8")
print("\n== 落盘文件 ==")
print("行数", final.count("\n") + 1, "createReport 出现", final.count("createReport"))
for m in re.finditer(r"createReport", final):
    ln = final[:m.start()].count("\n") + 1
    print("  行", ln, "|", final.splitlines()[ln - 1].strip()[:90])

names = re.findall(r"^\s*function\s+([A-Za-z_$][\w$]*)", final, re.M)
dup = {k: v for k, v in Counter(names).items() if v > 1}
print("\n函数定义数", len(names), "重复定义", dup)

# 找接缝：块2 的首行在落盘文件里的位置
if len(chunks) >= 2:
    tail_body = chunks[-1][3]
    first = tail_body.split("\n")[0]
    print("\n末块首行", repr(first[:70]))
    for i, line in enumerate(final.splitlines(), 1):
        if line == first:
            print("  在落盘文件命中行", i)