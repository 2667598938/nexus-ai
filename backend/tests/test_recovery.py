"""场景三的状态恢复验证：RUNNING 回到 READY，COMPLETED 不重跑。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Project, SessionLocal, Task, init_db  # noqa: E402
from app.engine import recover_on_boot  # noqa: E402


def test_recover_resets_running_and_keeps_completed():
    init_db()
    with SessionLocal() as db:
        p = Project(name="__recovery_test__", brief="临时", budget_usd=0.1, status="paused")
        db.add(p)
        db.flush()
        running = Task(project_id=p.id, title="running-task", goal="", status="RUNNING")
        done = Task(project_id=p.id, title="done-task", goal="", status="COMPLETED")
        db.add_all([running, done])
        db.commit()
        pid, running_id, done_id = p.id, running.id, done.id

    fixed = recover_on_boot()
    assert fixed >= 1

    with SessionLocal() as db:
        assert db.get(Task, running_id).status == "READY", "执行中的任务必须回到可执行"
        assert db.get(Task, done_id).status == "COMPLETED", "已完成任务不允许重跑"
        for tid in (running_id, done_id):
            db.delete(db.get(Task, tid))
        db.delete(db.get(Project, pid))
        db.commit()
