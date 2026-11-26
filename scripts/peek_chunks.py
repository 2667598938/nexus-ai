import sqlite3
from pathlib import Path
c = sqlite3.connect(Path(__file__).resolve().parents[1] / "data" / "nexus.db")
c.row_factory = sqlite3.Row
pid = "p_98c70d954c0942"
print("== code.* 审计 ==")
for r in c.execute("select action,detail from audit_logs where project_id=? and action like 'code%' order by rowid", (pid,)):
    print(r["action"], "|", r["detail"][:170])
print("== check.js 的交付消息 ==")
for r in c.execute("select id,length(content),substr(content,1,60) from messages where project_id=? and content like '%check.js%' order by rowid", (pid,)):
    print(tuple(r))