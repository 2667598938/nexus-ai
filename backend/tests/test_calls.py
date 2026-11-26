"""WP3 验收：调用生命周期、租约、预算预留、崩溃恢复、unknown 不重试。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app import calls
from app.db import (
    Agent, Message, ModelCall, Project, Provider, SessionLocal, SessionRow, init_db,
)
from app.gateway import ChatResult, GatewayError


class FakeProvider:
    """只用来证明"有没有真的再调一次"，不测网关协议。"""

    def __init__(self, text="我的回答", cost=0.002, raises: Exception | None = None):
        self.text = text
        self.cost = cost
        self.raises = raises
        self.n = 0

    async def chat(self, messages, model, temperature=0.3, max_tokens=2048, json_mode=False):
        self.n += 1
        if self.raises:
            raise self.raises
        return ChatResult(text=self.text, model=model, provider="fake",
                          prompt_tokens=100, completion_tokens=50,
                          cost_usd=self.cost, latency_ms=30, is_estimate=False, raw={})


@pytest.fixture()
def db():
    init_db()
    s = SessionLocal()
    yield s
    s.close()


def _setup(db, *, budget=1.0, spent=0.0):
    prov = Provider(name="厂商", kind="mock", base_url="local", models={"fake-1": {}})
    db.add(prov)
    db.flush()
    p = Project(name="调用测试", brief="目标", budget_usd=budget, spent_usd=spent, status="running")
    db.add(p)
    db.flush()
    a = Agent(project_id=p.id, key="dev", name="dev", display_name="开发工程师",
              role="开发工程师", system_prompt="职责", provider_id=prov.id, model="fake-1")
    db.add(a)
    db.flush()
    ch = SessionRow(project_id=p.id, topic="主群", kind="public", title="主群")
    db.add(ch)
    db.commit()
    return p, a, ch.id


def test_happy_path_commits_message_usage_budget(db):
    p, a, sid = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1",
                           msg_id="m_trigger")
    assert call.state == "queued"
    assert calls.claim(db, call, "worker-1") is True
    calls.reserve(db, p, call, 0.01)
    calls.mark_sent(db, call, {"q": "hi"})
    calls.mark_response(db, call, ChatResult(text="答", model="fake-1", provider="fake",
                                             prompt_tokens=100, completion_tokens=50,
                                             cost_usd=0.002, latency_ms=20, is_estimate=False))
    msg = calls.finalize(db, call, agent=a, session_id=sid, msg_type="answer")

    db.refresh(call)
    db.refresh(p)
    assert call.state == "committed" and call.output_msg_id == msg.id
    assert msg.content == "答" and msg.meta["call_id"] == call.id
    assert p.spent_usd == pytest.approx(0.002)
    assert p.reserved_usd == 0.0
    rows = db.execute(text("SELECT model_call_id, cost_usd FROM usage_records "
                           "WHERE project_id=:p"), {"p": p.id}).fetchall()
    assert rows and rows[0][0] == call.id


def test_claim_is_exclusive(db):
    p, a, _ = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    assert calls.claim(db, call, "w1") is True
    assert calls.claim(db, call, "w2") is False
    db.refresh(call)
    assert call.state == "claimed"


def test_reserve_rejects_before_spending(db):
    p, a, _ = _setup(db, budget=0.01, spent=0.0)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    calls.claim(db, call, "w1")
    with pytest.raises(GatewayError):
        calls.reserve(db, p, call, 0.02)
    db.refresh(call)
    db.refresh(p)
    assert call.state == "failed" and call.error_code == "budget"
    assert p.spent_usd == 0.0 and p.reserved_usd == 0.0


def test_sent_then_crash_becomes_unknown_and_keeps_reservation(db):
    p, a, _ = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    calls.claim(db, call, "w1")
    calls.reserve(db, p, call, 0.01)
    calls.mark_sent(db, call, {"q": "hi"})
    db.refresh(p)
    assert p.reserved_usd == pytest.approx(0.01)

    out = calls.recover_on_boot()
    db.refresh(call)
    db.refresh(p)
    assert out["unknown"] == 1
    assert call.state == "unknown"
    # 关键：预留不退、费用不记 0
    assert p.reserved_usd == pytest.approx(0.01)
    assert call.cost_usd == 0.0
    assert calls.unknown_queue(p.id)


def test_claimed_without_send_is_requeued_and_reservation_released(db):
    p, a, _ = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    calls.claim(db, call, "w1")
    calls.reserve(db, p, call, 0.01)
    # 模拟执行者崩溃：租约过期
    past = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)).isoformat(sep=" ")
    db.execute(text("UPDATE model_calls SET lease_expires_at=:e WHERE id=:id"), {"e": past, "id": call.id})
    db.commit()

    out = calls.recover_on_boot()
    db.refresh(call)
    db.refresh(p)
    assert out["requeued"] == 1
    assert call.state == "queued"
    assert p.reserved_usd == 0.0  # 请求没发出，不可能计费，释放是对的


def test_response_received_is_committed_without_recalling_model(db):
    p, a, sid = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    calls.claim(db, call, "w1")
    calls.reserve(db, p, call, 0.01)
    calls.mark_sent(db, call, {"q": "hi"})
    calls.mark_response(db, call, ChatResult(text="已存响应", model="fake-1", provider="fake",
                                             prompt_tokens=10, completion_tokens=5,
                                             cost_usd=0.001, latency_ms=10, is_estimate=False))
    # 这里模拟"响应已落库、提交前崩溃"：provider 一次都没被调
    before = db.execute(text("SELECT COUNT(*) FROM messages WHERE project_id=:p"), {"p": p.id}).scalar()

    out = calls.recover_on_boot()
    db.refresh(call)
    after = db.execute(text("SELECT COUNT(*) FROM messages WHERE project_id=:p"), {"p": p.id}).scalar()
    assert out["recovered_commit"] == 1
    assert call.state == "committed"
    assert after == before + 1
    assert db.execute(text("SELECT content FROM messages WHERE id=:m"),
                      {"m": call.output_msg_id}).scalar() == "已存响应"


def test_finalize_rollback_leaves_response_received(db):
    p, a, sid = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    calls.claim(db, call, "w1")
    calls.reserve(db, p, call, 0.01)
    calls.mark_sent(db, call, {"q": "hi"})
    calls.mark_response(db, call, ChatResult(text="答", model="fake-1", provider="fake",
                                             cost_usd=0.001))

    def boom(session, msg):
        raise RuntimeError("投递写入失败")

    with pytest.raises(RuntimeError):
        calls.finalize(db, call, agent=a, session_id=sid, deliveries=boom)

    db.rollback()
    fresh = db.get(ModelCall, call.id)
    assert fresh.state == "response_received"          # 没被标成 committed
    assert fresh.output_msg_id == ""
    assert db.execute(text("SELECT COUNT(*) FROM messages WHERE project_id=:p"),
                      {"p": p.id}).scalar() == 0    # 消息没落库
    db.refresh(p)
    assert p.reserved_usd == pytest.approx(0.01)       # 预留还在，未误结算

    # 恢复可重提，且不需要再调模型
    msg = calls.finalize(db, fresh, agent=a, session_id=sid)
    assert msg is not None and msg.content == "答"


def test_unknown_is_never_auto_retried(db):
    p, a, _ = _setup(db)
    call = calls.open_call(db, project_id=p.id, agent=a, provider="fake", model="fake-1")
    calls.claim(db, call, "w1")
    calls.reserve(db, p, call, 0.01)
    calls.mark_sent(db, call, {})
    calls.mark_unknown(db, call, "网络中断，无法确认")

    # 再跑一遍恢复：unknown 不在扫描范围（只有 claimed/request_sent/response_received）
    out = calls.recover_on_boot()
    db.refresh(call)
    assert call.state == "unknown"
    assert out["requeued"] == 0 and out["unknown"] == 0
