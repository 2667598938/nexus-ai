import sqlite3, sys
from pathlib import Path
c = sqlite3.connect(Path(__file__).resolve().parents[1] / "data" / "nexus.db")
c.row_factory = sqlite3.Row
pid = "p_98c70d954c0942"
for t in c.execute("select id,title,status,attempts from tasks where project_id=? order by rowid", (pid,)):
    print("==", t["title"], t["status"], "attempts=", t["attempts"])
    for a in c.execute("select attempt_no,status,substr(output,1,90),cost_usd from task_attempts where task_id=? order by rowid", (t["id"],)):
        print("   ", tuple(a))