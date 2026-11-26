import sqlite3, sys
from pathlib import Path
pid = sys.argv[1] if len(sys.argv) > 1 else Path("data/last_real_project.txt").read_text().strip()
c = sqlite3.connect("data/nexus.db"); c.row_factory = sqlite3.Row
print("== usage_records ==")
for r in c.execute("select * from usage_records where project_id=? order by rowid", (pid,)):
    d = dict(r)
    print({k: d[k] for k in d if k in ("agent_id", "model", "ok", "error", "prompt_tokens",
                                        "completion_tokens", "cost_usd", "duration_ms", "purpose")})
print("== audit tail ==")
for r in c.execute("select * from audit_logs where project_id=? order by rowid desc limit 8", (pid,)):
    d = dict(r)
    print({k: str(d[k])[:200] for k in d if k not in ("id", "project_id")})
print("== messages ==")
for r in c.execute("select sender_name,msg_type,substr(content,1,70) from messages where project_id=? order by rowid", (pid,)):
    print(tuple(r))