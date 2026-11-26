"""新建协作的零成本团队预演：不建项目、不调模型、给出可编辑的模型建议。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import collab
from app.db import Project, Provider, SessionLocal, init_db
from app.main import app


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(collab, "wake", lambda pid: True)
    init_db()
    with TestClient(app) as c:
        yield c


def _two_vendors():
    with SessionLocal() as db:
        for name, model in [("预演厂商A", "model-a"), ("预演厂商B", "model-b")]:
            exists = db.scalars(select(Provider).where(Provider.name == name)).first()
            if exists:
                continue
            db.add(Provider(
                name=name, kind="openai", base_url="https://example.invalid", enabled=True,
                models={model: {"in": 0.2, "out": 0.6}},
            ))
        db.commit()


def test_plan_is_zero_cost_and_returns_suggestions(client):
    _two_vendors()
    with SessionLocal() as db:
        before = len(db.scalars(select(Project)).all())
    r = client.post("/api/team/plan", json={
        "brief": "我想开发一个考研学习平台，包含学习计划、计时、错题管理和模拟测试",
        "kind": "",
        "provider_ids": [],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["valid"] is True
    assert body["kind"] == "software"
    assert len(body["members"]) >= 4
    assert len(body["suggested"]) == len(body["members"])
    assert all(x["provider_id"] and x["model"] for x in body["suggested"])
    # 审查方必须尽量与产出方不同厂商（测试/主持不属于产出能力）
    caps = {m["role_key"]: set(m["capabilities"]) for m in body["members"]}
    producing = {"write_files", "research", "analyze", "plan"}
    review = next(x for x in body["suggested"] if x["key"] == "reviewer")
    producers = {x["provider_id"] for x in body["suggested"]
                 if caps.get(x["key"], set()) & producing}
    assert review["provider_id"] not in producers
    with SessionLocal() as db:
        after = len(db.scalars(select(Project)).all())
    assert after == before, "预演不得创建项目"


def test_create_project_with_plan_assignments(client):
    """新建协作页最终提交的 payload：团队建议原样写进项目。"""
    _two_vendors()
    plan = client.post("/api/team/plan", json={
        "brief": "开发一个带登录、任务列表和本地持久化的待办应用",
    }).json()
    team = [{"key": x["key"], "provider_id": x["provider_id"], "model": x["model"]}
            for x in plan["suggested"]]
    r = client.post("/api/projects", json={
        "name": "预演创建测试", "brief": "开发一个带登录、任务列表和本地持久化的待办应用",
        "budget_usd": 0.01, "provider_ids": sorted({x["provider_id"] for x in team}),
        "team": team, "auto_mode": True, "kind": plan["kind"], "dynamic_team": True,
    })
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    detail = client.get(f"/api/projects/{pid}").json()
    assert detail["project"]["mode"] == "chat"
    got = {a["key"]: (a["provider_id"], a["model"]) for a in detail["agents"]}
    assert set(got) == {x["key"] for x in team}
    for x in team:
        assert got[x["key"]] == (x["provider_id"], x["model"])


def test_plan_rejects_empty_goal(client):
    r = client.post("/api/team/plan", json={"brief": "  "})
    assert r.status_code == 400
