"""WP2 验收：成员间真实投递（AI→AI），幂等、深度、配额、重投。

这里用 mock 仅证明**调度链路**真实：B 的模型调用是由 A 的消息触发的。
真实模型下的同一链路在 WP7 用 accept_P2.py 跑。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text

from app import collab, engine
from app.db import (
    Agent, Delivery, Message, Project, Provider, SessionLocal, SessionRow, init_db,
)
from app.gateway import ChatResult


@pytest.fixture()
def db():
    init_db()
    s = SessionLocal()
    yield s
    s.close()


def _u() -> str:
    return datetime.now(timezone.utc).isoformat(sep=" ")


class ScriptedProvider:
    """按成员 key 返回不同台词，用来模拟"一个 AI 点名另一个 AI"。"""

    def __init__(self, lines: dict[str, str], cost: float = 0.0):
        self.lines = lines
        self.cost = cost
        self.calls: list[str] = []
        self.prompts: list[list[dict[str, str]]] = []

    async def chat(self, messages, model, temperature=0.3, max_tokens=2048, json_mode=False):
        self.calls.append(model)
        self.prompts.append(messages)
        # 用系统提示里的职责名判断是谁在说
        sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
        who = "开发工程师" if "开发工程师" in sys_txt else (
            "技术架构师" if "技术架构师" in sys_txt else "项目主控")
        return ChatResult(text=self.lines.get(who, "我同意"), model=model, provider="scripted",
                          prompt_tokens=10, completion_tokens=10, cost_usd=self.cost,
                          latency_ms=5, is_estimate=False, raw={})


def _team(db, *, status="running", budget=1.0, legacy=False, depth="D0"):
    prov = Provider(name="脚本厂商", kind="mock", base_url="local", models={"m-1": {}})
    db.add(prov)
    db.flush()
    p = Project(name="路由测试", brief="目标", budget_usd=budget, status=status,
                legacy_pipeline=legacy, max_depth=3, depth_level=depth)
    db.add(p)
    db.flush()
    agents = {}
    for key, role, caps in [("lead", "项目主控", ["chair"]),
                            ("arch", "技术架构师", ["plan", "review"]),
                            ("dev", "开发工程师", ["write_files"])]:
        a = Agent(project_id=p.id, key=key, name=key, display_name=role, role=role,
                  system_prompt=f"你是{role}", provider_id=prov.id, model="m-1",
                  capabilities=caps, charter=role)
        db.add(a)
        db.flush()
        agents[key] = a
    ch = SessionRow(project_id=p.id, topic="主群", kind="public", title="主群")
    db.add(ch)
    db.commit()
    return p, agents, ch.id, prov


def _user_msg(db, p, ch, content: str):
    m = Message(project_id=p.id, session_id=ch, channel_id=ch, sender_agent_id="user",
                sender_name="你", sender_type="user", msg_type="decision", content=content)
    db.add(m)
    db.commit()
    return m


def _patch(monkeypatch, lines, cost=0.0):
    sp = ScriptedProvider(lines, cost)

    def fake_provider_for(db, agent):
        cfg = db.get(Provider, agent.provider_id)
        return sp, cfg, agent.model

    monkeypatch.setattr(engine, "provider_for", fake_provider_for)
    return sp


def test_member_mentions_member_triggers_real_second_call(db, monkeypatch):
    """V9 的核心：用户只说了「请对方讨论」，B 是被 A 点名唤醒的。"""
    p, agents, ch, _prov = _team(db)
    sp = _patch(monkeypatch, {
        "技术架构师": "我建议纯前端方案。@开发工程师 请确认浏览器存储容量是否够用。",
        "开发工程师": "确认够用：localStorage 单域约 5MB，本项目只需存文本清单。",
    })
    um = _user_msg(db, p, ch, "@技术架构师 你先说方案")
    collab.emit(db, p.id, "user_message", addressees=[agents["arch"].id],
                payload={"text": um.content, "message_id": um.id})

    asyncio.run(collab.drain(p.id))

    # 两条真实调用：A 一次、B 一次
    assert len(sp.calls) == 2
    with SessionLocal() as s:
        rows = s.scalars(select(Delivery).where(Delivery.project_id == p.id)
                         .order_by(Delivery.created_at)).all()
        assert len(rows) == 2
        assert rows[0].recipient_id == agents["arch"].id
        assert rows[1].recipient_id == agents["dev"].id
        assert "mention" in rows[1].reasons
        # B 的义务挂在 A 的消息上，而不是用户那条消息上
        assert rows[1].msg_id != um.id
        a_msg = s.get(Message, rows[1].msg_id)
        assert a_msg.sender_agent_id == agents["arch"].id
        # 两条消息都在，且 B 的回答引用 A
        msgs = s.scalars(select(Message).where(Message.project_id == p.id)
                         .order_by(Message.seq)).all()
        assert [m.sender_type for m in msgs if m.sender_type != "system"] == ["user", "agent", "agent"]
        assert msgs[2].meta["in_reply_to"] == a_msg.id
        # 每条都能追到真实调用
        assert all(m.meta.get("call_id") for m in msgs[1:] if m.sender_type != "system")


def test_same_message_same_person_only_one_obligation(db):
    p, agents, ch, _ = _team(db)
    m = _user_msg(db, p, ch, "hi")
    dl1 = collab.create_deliveries(db, project_id=p.id, channel_id=ch, msg_id=m.id,
                                   recipients=[agents["dev"].id], reason="mention", priority=1)
    dl2 = collab.create_deliveries(db, project_id=p.id, channel_id=ch, msg_id=m.id,
                                   recipients=[agents["dev"].id], reason="role", priority=4)
    dl3 = collab.create_deliveries(db, project_id=p.id, channel_id=ch, msg_id=m.id,
                                   recipients=[agents["dev"].id], reason="invited", priority=3)
    db.commit()
    assert dl3[0].id == dl1[0].id
    row = db.get(Delivery, dl1[0].id)
    assert sorted(row.reasons) == ["invited", "mention", "role"]
    assert row.priority == 1
    assert db.execute(text("SELECT COUNT(*) FROM deliveries WHERE project_id=:p"),
                      {"p": p.id}).scalar() == 1


def test_depth_limit_does_not_pretend_conclusion(db):
    p, agents, ch, _ = _team(db)
    # 把触发消息的深度顶到上限，且它仍然 @ 了人
    m = _user_msg(db, p, ch, "起点 @开发工程师 继续")
    m.depth = 3
    db.commit()

    with SessionLocal() as s:
        proj = s.get(Project, p.id)
        msg = s.get(Message, m.id)
        out = collab._derive_deliveries(s, proj, msg, ch)
        s.commit()
    assert out == []
    with SessionLocal() as s:
        note = s.scalars(select(Message).where(Message.project_id == p.id,
                                               Message.msg_type == "limit_reached")).first()
        assert note is not None
        assert note.meta["reason"] == "depth_limit"
        assert "收敛" not in note.content  # 不允许把"达上限"写成"已收敛"


def test_pair_quota_stops_and_reports(db):
    p, agents, ch, _ = _team(db)
    # 先制造两次 A→B 点名
    for i in range(collab.PAIR_QUOTA):
        m = Message(project_id=p.id, session_id=ch, channel_id=ch,
                    sender_agent_id=agents["arch"].id, sender_name="技术架构师",
                    sender_type="agent", msg_type="answer", content=f"@开发工程师 第{i}次")
        db.add(m)
        db.commit()
        collab.create_deliveries(db, project_id=p.id, channel_id=ch, msg_id=m.id,
                                 recipients=[agents["dev"].id], reason="mention", priority=2)
    db.commit()

    third = Message(project_id=p.id, session_id=ch, channel_id=ch,
                    sender_agent_id=agents["arch"].id, sender_name="技术架构师",
                    sender_type="agent", msg_type="answer", content="@开发工程师 第三次")
    db.add(third)
    db.commit()
    with SessionLocal() as s:
        proj = s.get(Project, p.id)
        out = collab._derive_deliveries(s, proj, s.get(Message, third.id), ch)
        s.commit()
    assert out == []
    with SessionLocal() as s:
        note = s.scalars(select(Message).where(Message.project_id == p.id,
                                               Message.msg_type == "limit_reached")).first()
        assert note and note.meta["reason"] == "quota_limit"


def test_legacy_project_never_derives_member_deliveries(db):
    p, agents, ch, _ = _team(db, legacy=True)
    m = Message(project_id=p.id, session_id=ch, channel_id=ch,
                sender_agent_id=agents["arch"].id, sender_name="技术架构师",
                sender_type="agent", msg_type="answer", content="@开发工程师 看看")
    db.add(m)
    db.commit()
    with SessionLocal() as s:
        proj = s.get(Project, p.id)
        out = collab._derive_deliveries(s, proj, s.get(Message, m.id), ch)
        s.commit()
    assert out == []


def test_requeue_reuses_record_without_new_row(db):
    p, agents, ch, _ = _team(db)
    m = _user_msg(db, p, ch, "hi")
    dl = collab.create_deliveries(db, project_id=p.id, channel_id=ch, msg_id=m.id,
                                  recipients=[agents["dev"].id], reason="mention", priority=1)[0]
    collab.settle_delivery(db, dl, "declined", "not_my_scope")
    n_before = db.execute(text("SELECT COUNT(*) FROM deliveries")).scalar()

    assert collab.requeue_delivery(db, dl, "user") is True
    db.refresh(dl)
    assert dl.state == "pending" and dl.attempt == 1 and dl.reprocess_count == 1
    assert db.execute(text("SELECT COUNT(*) FROM deliveries")).scalar() == n_before  # 没新增行
    # pending 状态不允许再次重投
    assert collab.requeue_delivery(db, dl, "user") is False


def test_declined_reason_is_visible(db):
    p, agents, ch, _ = _team(db)
    m = _user_msg(db, p, ch, "hi")
    dl = collab.create_deliveries(db, project_id=p.id, channel_id=ch, msg_id=m.id,
                                  recipients=[agents["dev"].id], reason="mention", priority=1)[0]
    collab.settle_delivery(db, dl, "declined", "not_my_scope")
    rows = collab.list_deliveries(db, p.id)
    assert rows[0]["state"] == "declined" and rows[0]["decline_reason"] == "not_my_scope"


def test_budget_exhausted_creates_visible_system_card(db, monkeypatch):
    """D2：预算不足不能只弹一个前端 toast，群里必须留下可追溯的暂停说明。"""
    p, agents, ch, prov = _team(db, budget=0.0001)
    # 给它一个足够贵的单价，让"请求前预留"必然超额，而不是用 0 元模型空跑。
    prov.models = {"m-1": {"in": 1_000_000, "out": 1_000_000}}
    db.commit()
    sp = _patch(monkeypatch, {"技术架构师": "这条不应该被调用"})
    um = _user_msg(db, p, ch, "@技术架构师 说方案")
    collab.emit(db, p.id, "user_message", addressees=[agents["arch"].id],
                payload={"text": um.content, "message_id": um.id})
    asyncio.run(collab.drain(p.id))

    assert sp.calls == []
    with SessionLocal() as s:
        dl = s.scalars(select(Delivery).where(Delivery.project_id == p.id)).first()
        assert dl.state == "expired" and dl.decline_reason == "budget"
        note = s.scalars(select(Message).where(Message.project_id == p.id,
                                               Message.msg_type == "budget_paused")).first()
        assert note is not None
        assert "预算不足" in note.content and "已保留" in note.content
        assert note.meta["reason"] == "budget"


def test_completed_project_can_still_accept_new_message(db, monkeypatch):
    """V6 状态兼容：completed 只表示阶段结束，不等于群聊被封死。

    这是构造状态的兼容测试，不代表 P2 已验收真实交付能力（真实交付在 P4）。
    """

    p, agents, ch, _ = _team(db, status="completed")
    sp = _patch(monkeypatch, {"项目主控": "项目已完成，但我仍能回答你的追加问题。"})
    um = _user_msg(db, p, ch, "项目交付后还能继续讨论吗？")
    collab.emit(db, p.id, "user_message", payload={"text": um.content, "message_id": um.id})
    asyncio.run(collab.drain(p.id))

    assert len(sp.calls) == 1
    with SessionLocal() as s:
        reply = s.scalars(select(Message).where(Message.project_id == p.id,
                                               Message.sender_type == "agent")).first()
        assert reply is not None and "仍能回答" in reply.content


def test_pause_stops_autonomous_derivation_but_keeps_user_talk(db, monkeypatch):
    """V13：暂停只停自主派生；用户点名仍可交流；在途自主投递可解释地终止。"""
    p, agents, ch, _ = _team(db, status="paused")
    sp = _patch(monkeypatch, {"开发工程师": "收到，我按你的要求回答。"})

    # 1) 用户点名仍然执行
    um = _user_msg(db, p, ch, "@开发工程师 暂停后我还能问你吗")
    collab.emit(db, p.id, "user_message", addressees=[agents["dev"].id],
                payload={"text": um.content, "message_id": um.id})
    asyncio.run(collab.drain(p.id))
    assert len(sp.calls) == 1

    # 2) 成员自己的发言不再派生新投递
    am = Message(project_id=p.id, session_id=ch, channel_id=ch,
                 sender_agent_id=agents["arch"].id, sender_name="技术架构师",
                 sender_type="agent", msg_type="answer",
                 content="@开发工程师 我们继续自动讨论")
    db.add(am)
    db.commit()
    with SessionLocal() as s:
        proj = s.get(Project, p.id)
        assert collab._derive_deliveries(s, proj, s.get(Message, am.id), ch) == []
        s.commit()

    # 3) 暂停前已生成的成员自主投递：执行时终止，不再调模型
    with SessionLocal() as s:
        dl = collab.create_deliveries(
            s, project_id=p.id, channel_id=ch, msg_id=am.id,
            recipients=[agents["dev"].id], reason="mention", priority=2)[0]
    asyncio.run(collab.handle_delivery(p.id, dl.id))
    assert len(sp.calls) == 1  # 没有第二次调用
    with SessionLocal() as s:
        row = s.get(Delivery, dl.id)
        assert row.state == "expired" and row.decline_reason == "paused"


def test_plain_reply_never_dumps_commands_or_files(db):
    """P2 只讨论：模型想执行命令/写文件时只显示意图，不在群里铺命令或源码。"""
    assert collab._plain_reply('{"command": "node -e \\"console.log(1)\\"", "expect_exit": 0}') \
        == "准备执行一条命令。P2 不执行工具与代码，这里只记录意图。"
    r = collab._plain_reply('{"path": "index.html", "content": "<h1>x</h1>"}')
    assert "index.html" in r and "不写入文件" in r
    r2 = collab._plain_reply('{"summary": "做个页面", "files": [{"path": "a.html"}]}')
    assert "准备产出" in r2 and "P2 只讨论" in r2


def test_limit_and_natural_end_are_different(db, monkeypatch):
    """V15：安全上限与自然结束必须是两类消息、两种文案，不能互相冒充。"""
    p, agents, ch, _ = _team(db)
    sp = _patch(monkeypatch, {
        "技术架构师": "我先说方案。@开发工程师 你补充。",
        "开发工程师": "补充完毕，我没有更多问题。",
    })
    um = _user_msg(db, p, ch, "@技术架构师 说方案")
    collab.emit(db, p.id, "user_message", addressees=[agents["arch"].id],
                payload={"text": um.content, "message_id": um.id})
    asyncio.run(collab.drain(p.id))

    with SessionLocal() as s:
        c = s.scalars(select(Message).where(Message.project_id == p.id,
                                            Message.msg_type == "converged")).first()
        assert c is not None
        assert "自然结束" in c.content and "不代表项目完成" in c.content
        assert not s.scalars(select(Message).where(Message.project_id == p.id,
                                                   Message.msg_type == "limit_reached")).first()

    # 另一项目：深度上限先触发 → 只有 limit_reached，不能补一张 converged
    p2, agents2, ch2, _ = _team(db)
    p2.max_depth = 1
    db.commit()
    sp2 = _patch(monkeypatch, {"技术架构师": "@开发工程师 继续"})
    um2 = _user_msg(db, p2, ch2, "@技术架构师 开始")
    collab.emit(db, p2.id, "user_message", addressees=[agents2["arch"].id],
                payload={"text": um2.content, "message_id": um2.id})
    asyncio.run(collab.drain(p2.id))
    with SessionLocal() as s:
        lim = s.scalars(select(Message).where(Message.project_id == p2.id,
                                              Message.msg_type == "limit_reached")).first()
        conv = s.scalars(select(Message).where(Message.project_id == p2.id,
                                               Message.msg_type == "converged")).first()
        assert lim is not None and "深度上限" in lim.content and "暂停自动派生" in lim.content
        assert "收敛" not in lim.content
        assert conv is None


def test_member_receives_history_original_text(db, monkeypatch):
    """P2 history.read：成员在回答时能拿到本频道历史原文，而不是只看当前一句。"""
    p, agents, ch, _ = _team(db)
    hist = Message(project_id=p.id, session_id=ch, channel_id=ch,
                   sender_agent_id=agents["lead"].id, sender_name="项目主控",
                   sender_type="agent", msg_type="decision",
                   content="历史决定：采用纯前端方案，不引入后端数据库。")
    db.add(hist)
    db.commit()

    sp = _patch(monkeypatch, {"开发工程师": "我按历史决定执行纯前端方案。"})
    um = _user_msg(db, p, ch, "@开发工程师 请按之前定好的方案继续")
    collab.emit(db, p.id, "user_message", addressees=[agents["dev"].id],
                payload={"text": um.content, "message_id": um.id})
    asyncio.run(collab.drain(p.id))

    prompt_text = "\n".join(m["content"] for m in sp.prompts[0])
    assert "历史决定：采用纯前端方案" in prompt_text
    assert "@开发工程师" in prompt_text  # 当前指令也在


