"""/say 幂等与旧项目禁言（WP4 前置，问题 01 的直接验收）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import collab
from app.db import (
    Agent, CollabEvent, Delivery, Message, ModelCall, Project, Provider, SessionLocal, SessionRow, init_db,
)
from app.main import app


@pytest.fixture()
def client(monkeypatch):
    # 不真的起后台协作循环，避免测试事件循环关闭时任务被取消
    monkeypatch.setattr(collab, "wake", lambda pid: True)
    init_db()
    with TestClient(app) as c:
        yield c


def _project(*, legacy=False, budget=1.0):
    with SessionLocal() as db:
        p = Project(name="接口测试", brief="目标", budget_usd=budget, status="running",
                    legacy_pipeline=legacy)
        db.add(p)
        db.flush()
        prov = Provider(name="测试模拟器", kind="mock", base_url="mock://local",
                        models={"mock-generic": {"in": 0.0, "out": 0.0}})
        db.add(prov)
        db.flush()
        for key, role in [("lead", "项目主控"), ("dev", "开发工程师")]:
            db.add(Agent(project_id=p.id, key=key, name=key, display_name=role, role=role,
                         system_prompt=f"你是{role}", provider_id=prov.id, model="mock-generic",
                         capabilities=["chair"]))
        db.commit()
        return p.id


def test_same_client_id_returns_original_message(client):
    pid = _project()
    body = {"content": "@开发工程师 先看登录页", "client_message_id": "req-001"}
    r1 = client.post(f"/api/projects/{pid}/say", json=body)
    assert r1.status_code == 200, r1.text
    first = r1.json()
    assert first["id"] and first.get("dup") is not True

    r2 = client.post(f"/api/projects/{pid}/say", json=body)
    assert r2.status_code == 200
    second = r2.json()
    assert second["dup"] is True
    assert second["id"] == first["id"]

    with SessionLocal() as db:
        msgs = db.scalars(select(Message).where(Message.project_id == pid,
                                                Message.sender_type == "user")).all()
        events = db.scalars(select(CollabEvent).where(CollabEvent.project_id == pid)).all()
    assert len(msgs) == 1          # 网络重试没有产生第二条消息
    assert len(events) == 1        # 也没有第二次调度


def test_missing_client_id_still_works_but_cannot_dedupe(client):
    pid = _project()
    client.post(f"/api/projects/{pid}/say", json={"content": "第一句"})
    client.post(f"/api/projects/{pid}/say", json={"content": "第一句"})
    with SessionLocal() as db:
        assert len(db.scalars(select(Message).where(Message.project_id == pid,
                                                    Message.sender_type == "user")).all()) == 2


def test_legacy_project_is_read_only(client):
    pid = _project(legacy=True)
    r = client.post(f"/api/projects/{pid}/say", json={"content": "还能说话吗"})
    assert r.status_code == 409
    assert "旧执行引擎" in r.json()["detail"]


def test_unknown_mention_is_rejected_with_member_list(client):
    pid = _project()
    r = client.post(f"/api/projects/{pid}/say", json={"content": "@产品经理 你来"})
    assert r.status_code == 400
    assert "开发工程师" in r.json()["detail"]  # 明确告诉用户当前有谁


def test_message_carries_channel_seq_and_addressees(client):
    pid = _project()
    r = client.post(f"/api/projects/{pid}/say",
                    json={"content": "@开发工程师 看这里", "client_message_id": "req-9"})
    mid = r.json()["id"]
    with SessionLocal() as db:
        m = db.get(Message, mid)
        assert m.channel_id and int(m.seq) >= 1
        assert m.sender_type == "user" and m.depth == 0
        assert len(m.addressee_ids) == 1
        assert m.client_message_id == "req-9"


def test_calls_and_budget_endpoints_serialize_unknown(client):
    pid = _project()
    with SessionLocal() as db:
        db.add(ModelCall(project_id=pid, agent_id="a_x", provider="p", model="m-1",
                         state="unknown", reserved_usd=0.012, error_code="timeout",
                         error_note="请求已发出但无结论"))
        db.commit()
    r = client.get(f"/api/projects/{pid}/calls")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unknown"] == 1
    assert body["calls"][0]["error_code"] == "timeout"

    b = client.get(f"/api/projects/{pid}/budget").json()
    assert b["unknown_calls"] == 1
    assert abs(b["unknown_reserved_usd"] - 0.012) < 1e-9
    assert "不记零" in b["note"]


def test_first_chat_message_moves_draft_to_running(client):
    """新建聊天项目第一条消息后不能还显示“待开始”。"""
    pid = _project()
    with SessionLocal() as db:
        p = db.get(Project, pid)
        p.status = "draft"
        p.mode = "chat"
        db.commit()
    r = client.post(f"/api/projects/{pid}/say", json={"content": "先说说你的计划"})
    assert r.status_code == 200, r.text
    assert r.json()["scheduled"] is True
    with SessionLocal() as db:
        assert db.get(Project, pid).status == "running"


def test_chat_project_can_resume_after_pause(client):
    """聊天项目暂停后点“恢复自主派生”不应被 P2 的 _can_run 拦住。"""
    pid = _project()
    with SessionLocal() as db:
        p = db.get(Project, pid)
        p.mode = "chat"
        p.status = "paused"
        db.commit()
    r = client.post(f"/api/projects/{pid}/resume")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "running"
    assert r.json()["started"] is True
    with SessionLocal() as db:
        assert db.get(Project, pid).status == "running"


def test_stopped_project_rejects_say_without_storing_message(client):
    """急停后发言应直接 409，不能先落一条没有回应的用户消息。"""
    pid = _project()
    with SessionLocal() as db:
        p = db.get(Project, pid)
        p.status = "stopped"
        p.emergency_stop = True
        db.commit()
    with SessionLocal() as db:
        before = db.scalars(select(Message).where(Message.project_id == pid)).all()
    r = client.post(f"/api/projects/{pid}/say", json={"content": "还能说话吗"})
    assert r.status_code == 409
    assert "停止" in r.text
    with SessionLocal() as db:
        after = db.scalars(select(Message).where(Message.project_id == pid)).all()
    assert len(after) == len(before)


def test_budget_exhausted_rejects_say_without_storing_message(client):
    """预算耗尽同样先拒绝，不把用户消息写进历史。"""
    pid = _project(budget=1.0)
    with SessionLocal() as db:
        p = db.get(Project, pid)
        p.spent_usd = 1.0
        p.mode = "chat"
        db.commit()
    with SessionLocal() as db:
        before = len(db.scalars(select(Message).where(Message.project_id == pid)).all())
    r = client.post(f"/api/projects/{pid}/say", json={"content": "预算用完了吗"})
    assert r.status_code == 409
    assert "预算" in r.text
    with SessionLocal() as db:
        p = db.get(Project, pid)
        assert p.status == "blocked"
        assert len(db.scalars(select(Message).where(Message.project_id == pid)).all()) == before


def test_stop_expires_open_chat_deliveries(client):
    """急停后不能留下永远“待处理”的聊天投递。"""
    pid = _project()
    with SessionLocal() as db:
        lead = db.scalars(select(Agent).where(Agent.project_id == pid)).first()
        dl = collab.create_deliveries(db, project_id=pid, channel_id="", msg_id="m_x",
                                      recipients=[lead.id], reason="mention", priority=1)[0]
        dl_id = dl.id
    r = client.post(f"/api/projects/{pid}/stop")
    assert r.status_code == 200
    assert r.json()["expired_deliveries"] >= 1
    with SessionLocal() as db:
        assert db.get(Delivery, dl_id).state == "expired"


def test_deliveries_endpoint_and_requeue(client):
    pid = _project()
    with SessionLocal() as db:
        dls = collab.create_deliveries(
            db, project_id=pid, channel_id="", msg_id="m_x", recipients=["a_x"],
            reason="mention", priority=1)
        dls[0].state = "declined"
        dls[0].decline_reason = "not_my_scope"
        db.commit()
    r = client.get(f"/api/projects/{pid}/deliveries")
    assert r.status_code == 200
    assert r.json()["deliveries"][0]["state"] == "declined"
    # 重投不新增行
    rr = client.post(f"/api/projects/{pid}/deliveries/{r.json()['deliveries'][0]['id']}/requeue")
    assert rr.status_code == 200 and rr.json()["attempt"] == 1
    assert client.get(f"/api/projects/{pid}/deliveries").json()["deliveries"][0]["state"] == "pending"


def test_supersede_marks_old_conclusion_and_links_new(client):
    """V5：旧结论标 superseded，新结论带 supersedes 链，原文仍可查。"""
    pid = _project()
    with SessionLocal() as db:
        ch = SessionRow(project_id=pid, topic="主群", kind="public", title="主群")
        db.add(ch)
        db.flush()
        old = Message(project_id=pid, session_id=ch.id, channel_id=ch.id,
                      sender_agent_id="a_old", sender_name="项目主控",
                      sender_type="agent", msg_type="answer",
                      content="旧结论：第一版用方案甲", state="visible")
        db.add(old)
        db.commit()
        old_id = old.id

    r = client.post(f"/api/projects/{pid}/say", json={
        "content": "改为方案乙，以此为准", "quote_of": old_id, "supersede": True,
        "client_message_id": "sup-1",
    })
    assert r.status_code == 200, r.text
    new_id = r.json()["id"]
    with SessionLocal() as db:
        old = db.get(Message, old_id)
        new = db.get(Message, new_id)
        assert old.state == "superseded"
        assert old.meta["superseded_by"] == new_id
        assert old.content == "旧结论：第一版用方案甲"  # 原文保留
        assert new.quote_of == old_id
        assert new.meta["supersedes"] == old_id
    # 没有引用却声明取代 → 明确拒绝，不静默乱标
    bad = client.post(f"/api/projects/{pid}/say", json={"content": "空口取代", "supersede": True})
    assert bad.status_code == 400
