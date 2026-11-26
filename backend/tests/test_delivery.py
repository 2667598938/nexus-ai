"""交付中心单测：清单真实性、验收判定不粉饰、导出可复现、下载防穿越。"""
from __future__ import annotations

import json
import zipfile

import pytest

from app import delivery
from app.db import Agent, Project, Provider, SessionLocal, Task, UsageRecord, init_db


@pytest.fixture()
def db():
    init_db()
    s = SessionLocal()
    yield s
    s.close()


def _mk(db, *, status="completed", task_status="COMPLETED", write_file=True):
    prov = Provider(name="厂商甲", kind="mock", base_url="local", models={"mock-plan": {}})
    db.add(prov)
    db.flush()
    p = Project(name="交付测试", brief="做一份数据分析报告", budget_usd=1.0, status=status, kind="data")
    db.add(p)
    db.flush()
    db.add(Agent(project_id=p.id, key="lead", name="主控", role="主控", system_prompt="主持",
                 provider_id=prov.id, model="mock-plan", capabilities=["chair"], charter="裁决"))
    db.add(Agent(project_id=p.id, key="analyst", name="分析师", role="分析师", system_prompt="分析",
                 provider_id=prov.id, model="mock-plan", capabilities=["analyze"], charter="只分析"))
    db.add(Agent(project_id=p.id, key="referee", name="审稿人", role="审稿人", system_prompt="审查",
                 provider_id=prov.id, model="mock-plan", capabilities=["review"], charter="独立审"))
    db.add(Task(project_id=p.id, title="产出报告", goal="写报告", status=task_status,
                attempts=1, max_attempts=3, acceptance=["有结论"], outputs=["report.md"]))
    db.add(UsageRecord(project_id=p.id, agent_id="x", provider="厂商甲", model="mock-plan",
                       prompt_tokens=10, completion_tokens=20, cost_usd=0.0123))
    db.commit()
    root = delivery.project_root(p.id)
    root.mkdir(parents=True, exist_ok=True)
    if write_file:
        (root / "report.md").write_text("# 报告\n\n结论一行\n", encoding="utf-8")
    return p


def test_manifest_hashes_are_recomputed_from_disk(db):
    import hashlib
    p = _mk(db)
    m = delivery.build_manifest(db, p.id)
    f = m["files"][0]
    raw = (delivery.project_root(p.id) / "report.md").read_bytes()
    assert f["sha256"] == hashlib.sha256(raw).hexdigest()
    assert f["lines"] == 3 and f["bytes"] == len(raw)


def test_deliverable_when_all_done(db):
    p = _mk(db)
    j = delivery.build_manifest(db, p.id)["judgement"]
    assert j["deliverable"] is True and j["verdict"] == "可交付" and j["blockers"] == []


def test_unfinished_task_blocks_delivery(db):
    p = _mk(db, task_status="REWORK")
    j = delivery.build_manifest(db, p.id)["judgement"]
    assert j["deliverable"] is False
    assert any("未完成" in b for b in j["blockers"])


def test_empty_workspace_blocks_delivery(db):
    p = _mk(db, write_file=False)
    j = delivery.build_manifest(db, p.id)["judgement"]
    assert j["deliverable"] is False
    assert any("没有任何产物" in b for b in j["blockers"])


def test_same_vendor_review_is_flagged_not_hidden(db):
    p = _mk(db)
    m = delivery.build_manifest(db, p.id)
    assert m["review_independence"]["cross_vendor"] is False
    md = delivery.render_delivery_md(m)
    assert "交叉审查只是形式上的" in md


def test_export_zip_contains_files_and_manifest(db):
    p = _mk(db)
    info = delivery.export_bundle(db, p.id)
    assert info["file_count"] == 1 and info["bytes"] > 0
    with zipfile.ZipFile(info["path"]) as z:
        names = set(z.namelist())
        assert {"report.md", "DELIVERY.md", "manifest.json"} <= names
        man = json.loads(z.read("manifest.json"))
        assert man["schema"] == "nexus.delivery/1"
        assert man["project"]["kind"] == "data"
        assert z.read("report.md").decode("utf-8").startswith("# 报告")


def test_download_path_rejects_traversal(db):
    p = _mk(db)
    info = delivery.export_bundle(db, p.id)
    assert delivery.safe_export_path(p.id, info["filename"]).is_file()
    for bad in ["../nexus.db", "..\\nexus.db", "other-20260101-000000.zip", "x.txt"]:
        with pytest.raises(ValueError):
            delivery.safe_export_path(p.id, bad)


def test_slot_prefers_declared_capability_order():
    from app.api import _slot_for

    class A:
        key = "methodologist"
        capabilities = ["plan", "review"]

    models = ["mock-lead", "mock-reviewer", "mock-plan", "mock-research"]
    assert _slot_for(models, A(), 0) == "mock-plan"


def test_uses_duty_label_not_person_name(db):
    """历史项目 name 存人名，交付物必须用职责名。"""
    p = _mk(db)
    a = db.query(Agent).filter(Agent.project_id == p.id, Agent.key == "lead").one()
    a.name = "程制"
    a.role = "项目主控"
    db.commit()
    m = delivery.build_manifest(db, p.id)
    assert [t["name"] for t in m["team"] if t["key"] == "lead"] == ["项目主控"]
    assert "程制" not in delivery.render_delivery_md(m)


def test_independence_separates_artifact_from_planning(db):
    """审查方与写文件方不同厂商即算独立，即使与规划方同厂商；严格级另报。"""
    p = _mk(db)
    prov2 = Provider(name="厂商乙", kind="mock", base_url="local", models={"mock-review": {}})
    db.add(prov2)
    db.flush()
    # 审稿人换到厂商乙；规划成员也放厂商乙（与审查同厂商），产出成果的分析师留在厂商甲
    ref = db.query(Agent).filter(Agent.project_id == p.id, Agent.key == "referee").one()
    ref.provider_id = prov2.id
    db.add(Agent(project_id=p.id, key="planner", name="规划", role="范围规划", system_prompt="规划",
                 provider_id=prov2.id, model="mock-review", capabilities=["plan"], charter="只规划"))
    db.commit()
    ri = delivery.build_manifest(db, p.id)["review_independence"]
    assert ri["cross_vendor"] is True
    assert ri["strict_cross_vendor"] is False
