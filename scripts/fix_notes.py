"""修复历史数据：已完成任务挂着上一轮 FAIL 原文。

0.5.0 之前 `_set_task(db, task, "COMPLETED")` 没传 note，导致任务卡显示"已完成"
却配一段驳回意见。代码已修，这里把已入库的历史记录按最后一轮 TaskAttempt 的真实
输出回填——数据来源是库里已有的执行记录，不是编造结论。
"""
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "nexus.db"
c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
fixed = 0
for t in c.execute("select id,title,review_note from tasks where status='COMPLETED'"):
    note = t["review_note"] or ""
    if "PASS" in note.split("\n")[0]:
        continue
    row = c.execute(
        "select output from task_attempts where task_id=? order by rowid desc limit 1",
        (t["id"],)).fetchone()
    if not row or not row["output"]:
        continue
    c.execute("update tasks set review_note=? where id=?", (row["output"][:4000], t["id"]))
    print("回填", t["title"], "→", row["output"].split("\n")[0][:80])
    fixed += 1
c.commit()
print("共回填", fixed, "条")