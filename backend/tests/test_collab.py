"""协作事件与 @ 真路由单测。锁死：解析、未匹配报错、完成后仍可交流、自主关闭仍交流。"""
from __future__ import annotations

import pytest

from app import collab
from app.db import Agent, CollabEvent, Message, Project, Provider, SessionLocal, init_db


@pytest.fixture()
def db():
    init_db()
    s = SessionLocal()
    yield s
    s.close()


def _team(db, status="running", auto=True, budget=1.0, spent=0.0):
    prov = Provider(name="厂商甲", kind="mock", base_url="local", models={"mock-chair": {}})
    db.add(prov)
    db.flush()
    p = Project(name="交流测试", brief="做个小工具", budget_usd=budget, spent_usd=spent,
                status=status, auto_mode=auto)
    db.add(p)
    db.flush()
    specs = [("lead", "项目主控", ["chair"]), ("arch", "技术架构师", ["plan", "review"]),
             ("dev", "开发工程师", ["write_files"])]
    ids = {}
    for k, role, caps in specs:
        a = Agent(project_id=p.id, key=k, name=k, role=role, system_prompt="职责",
                  provider_id=prov.id, model="mock-chair", capabilities=caps, charter=role)
        db.add(a)
        db.flush()
        ids[k] = a.id
    db.commit()
    return p, ids


def test_limit_note_is_deduplicated_in_same_channel(db):
    p, _ = _team(db)
    note = "讨论链已达深度上限（3 层）"
    collab._system_note(db, p, "limit_reached", note, "s1", {"reason": "depth_limit"})
    collab._system_note(db, p, "limit_reached", note, "s1", {"reason": "depth_limit"})
    assert db.query(Message).filter(Message.project_id == p.id,
                                    Message.channel_id == "s1",
                                    Message.msg_type == "limit_reached").count() == 1


def test_parse_single_and_multiple_mentions(db):
    p, ids = _team(db)
    hit, unknown = collab.parse_mentions(db, p.id, "@技术架构师 为什么这样选？让 @开发工程师 也说说")
    assert hit == [ids["arch"], ids["dev"]] and unknown == []


def test_unknown_mention_is_reported_not_silently_dropped(db):
    p, _ = _team(db)
    hit, unknown = collab.parse_mentions(db, p.id, "@不存在的人 你说呢")
    assert hit == [] and unknown == ["不存在的人"]


def test_dedup_repeated_mention(db):
    p, ids = _team(db)
    hit, _ = collab.parse_mentions(db, p.id, "@技术架构师 再说一次 @技术架构师")
    assert hit == [ids["arch"]]


def test_emit_assigns_increasing_seq(db):
    p, ids = _team(db)
    a = collab.emit(db, p.id, "user_message", payload={"text": "一"})
    b = collab.emit(db, p.id, "user_message", addressees=[ids["arch"]], payload={"text": "二"})
    assert (a.seq, b.seq) == (1, 2) and b.addressees == [ids["arch"]]


def test_unknown_event_kind_rejected(db):
    p, _ = _team(db)
    with pytest.raises(ValueError):
        collab.emit(db, p.id, "made_up_kind")


def test_explicit_mention_wins_over_chair(db):
    p, ids = _team(db)
    ev = collab.emit(db, p.id, "user_message", addressees=[ids["dev"]], payload={"text": "问你"})
    picked = collab.pick_responders(db, p, ev)
    assert [a.id for a in picked] == [ids["dev"]]


def test_no_mention_only_chair_speaks_not_everyone(db):
    p, ids = _team(db)
    ev = collab.emit(db, p.id, "user_message", payload={"text": "大家怎么看"})
    picked = collab.pick_responders(db, p, ev)
    assert [a.id for a in picked] == [ids["lead"]]


def test_responder_cap(db):
    p, ids = _team(db)
    ev = collab.emit(db, p.id, "user_message",
                     addressees=[ids["lead"], ids["arch"], ids["dev"], ids["lead"]],
                     payload={"text": "都说说"})
    assert len(collab.pick_responders(db, p, ev)) <= collab.MAX_RESPONDERS


def test_completed_project_still_allows_chat(db):
    """场景 H：完成后必须还能交流，任务守卫的 stop 语义不能套用到交流。"""
    p, _ = _team(db, status="completed")
    assert collab.chat_guard(db, p) == "go"


def test_paused_project_still_allows_chat(db):
    """场景 F：暂停自主推进但保留交流。"""
    p, _ = _team(db, status="paused", auto=False)
    assert collab.chat_guard(db, p) == "go"


def test_budget_exhausted_blocks_chat_and_keeps_reason(db):
    p, _ = _team(db, budget=0.5, spent=0.5)
    assert collab.chat_guard(db, p) == "budget"
    db.refresh(p)
    assert p.status == "blocked"


def test_emergency_stop_blocks_chat(db):
    p, _ = _team(db)
    p.emergency_stop = True
    db.commit()
    assert collab.chat_guard(db, p) == "stopped"


def test_json_fence_reply_becomes_readable_prose():
    """真跑实测 glm-4.5-air 会返回 ```json 代码块，默认界面不得出现 JSON 墙。"""
    raw = '```json\n{"技术方案": "纯前端 + IndexedDB", "选择理由": "离线无后端"}\n```'
    out = collab._plain_reply(raw)
    assert "```" not in out and "{" not in out
    assert "技术方案：纯前端 + IndexedDB" in out
    assert "选择理由：离线无后端" in out


def test_plain_reply_keeps_normal_text_untouched():
    txt = "我倾向纯前端静态页面 + 浏览器本地存储。\n\n理由：无后端、无网络依赖。"
    assert collab._plain_reply(txt) == txt


def test_plain_reply_handles_nested_and_list():
    raw = '{"要点": ["甲", "乙"], "细节": {"容量": "5MB"}}'
    out = collab._plain_reply(raw)
    assert "要点：甲；乙" in out and "细节：容量：5MB" in out


def test_plain_reply_does_not_crash_on_broken_json():
    raw = "{不是合法 JSON"
    assert collab._plain_reply(raw) == raw
