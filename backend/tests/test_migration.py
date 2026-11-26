"""WP1 验收：迁移、重复迁移、回滚、客户端幂等。

这些用例必须能在"旧库"上跑——不是只测空库建表。
旧库用最小 DDL 手工构造，模拟 v0.6 的真实表结构（无 v0.7 新列）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from app.config import DATA_DIR, DB_PATH
from app import db as dbm


LEGACY_DDL = """
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, brief TEXT, constraints TEXT,
  budget_usd REAL, spent_usd REAL, reserved_usd REAL, status TEXT, auto_mode INTEGER,
  emergency_stop INTEGER, memory_digest TEXT, kind TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE agents (id TEXT PRIMARY KEY, project_id TEXT, key TEXT, name TEXT, role TEXT,
  system_prompt TEXT, provider_id TEXT, model TEXT, tools TEXT, capabilities TEXT,
  charter TEXT, file_scope TEXT, max_calls INTEGER, calls_used INTEGER, enabled INTEGER,
  created_at TEXT);
CREATE TABLE conversations (id TEXT PRIMARY KEY, project_id TEXT, topic TEXT, mode TEXT,
  status TEXT, created_at TEXT);
CREATE TABLE messages (id TEXT PRIMARY KEY, project_id TEXT, session_id TEXT,
  sender_agent_id TEXT, sender_name TEXT, msg_type TEXT, content TEXT, model TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL, task_id TEXT,
  artifact_refs TEXT, created_at TEXT);
CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT, title TEXT, goal TEXT,
  status TEXT, created_at TEXT);
CREATE TABLE model_providers (id TEXT PRIMARY KEY, name TEXT, kind TEXT, base_url TEXT,
  api_key_enc TEXT, enabled INTEGER, models TEXT, capabilities TEXT, created_at TEXT);
CREATE TABLE usage_records (id TEXT PRIMARY KEY, project_id TEXT, agent_id TEXT,
  task_id TEXT, provider TEXT, model TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
  cost_usd REAL, ok INTEGER, latency_ms INTEGER, is_estimate INTEGER, created_at TEXT);
CREATE TABLE collab_events (id TEXT PRIMARY KEY, project_id TEXT, seq INTEGER, kind TEXT,
  actor TEXT, addressees TEXT, payload TEXT, status TEXT, note TEXT, created_at TEXT);
"""


def _build_legacy_db(path: Path) -> dict[str, int]:
    """构造旧库并返回迁移前各表行数。"""
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    conn.executescript(LEGACY_DDL)
    conn.execute("INSERT INTO model_providers VALUES "
                 "('mp_x','模拟','mock','','',1,'{}','{}','2026-01-01')")
    # 项目 A：无任务 → 应判 D0；项目 B：有任务 → 应判 D2
    conn.execute("INSERT INTO projects VALUES ('p_a','A','目标A','',10,0,0,'completed',1,0,'',"
                 "'software','2026-01-01','2026-01-01')")
    conn.execute("INSERT INTO projects VALUES ('p_b','B','目标B','',10,0,0,'completed',1,0,'',"
                 "'software','2026-01-01','2026-01-01')")
    conn.execute("INSERT INTO tasks VALUES ('t_1','p_b','任务','目标','COMPLETED','2026-01-01')")
    conn.execute("INSERT INTO agents VALUES "
                 "('a_1','p_a','pm','张三','产品经理','提示','mp_x','mock-1','[]','[]','',"
                 "'[]',200,0,1,'2026-01-01')")
    conn.execute("INSERT INTO agents VALUES "
                 "('a_2','p_a','dev','李四','开发工程师','提示','mp_x','mock-2','[]','[]','',"
                 "'[]',200,0,1,'2026-01-01')")
    conn.execute("INSERT INTO conversations VALUES ('s_1','p_a','主群','roundtable','open','2026-01-01')")
    # 三条消息：session_id 一致，created_at 递增
    conn.execute("INSERT INTO messages VALUES ('m_1','p_a','s_1','user','用户','proposal','一','',0,0,0,'','[]','2026-01-01 10:00:00')")
    conn.execute("INSERT INTO messages VALUES ('m_2','p_a','s_1','a_1','张三','proposal','二','',0,0,0,'','[]','2026-01-01 10:01:00')")
    conn.execute("INSERT INTO messages VALUES ('m_3','p_a','s_1','a_2','李四','proposal','三','',0,0,0,'','[]','2026-01-01 10:02:00')")
    # 历史遗留：decision 类消息写入时没有 session_id（真实库里 12 条这样）
    conn.execute("INSERT INTO messages VALUES ('m_4','p_a','',  'a_1','张三','decision','四','',0,0,0,'','[]','2026-01-01 10:03:00')")
    conn.commit()
    counts = {
        "projects": conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0],
        "messages": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        "agents": conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0],
    }
    conn.close()
    return counts


def _cols(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        conn.close()


def _rows(path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _reset_engine_and_db() -> Path:
    """丢掉连接池，删除库文件，给每个用例干净的起步状态。"""
    dbm.engine.dispose()
    for p in DATA_DIR.glob("nexus.db*"):
        if p.is_file():
            p.unlink()
    return DB_PATH


def test_fresh_db_migrates_to_latest():
    _reset_engine_and_db()
    dbm.init_db()
    assert _rows(DB_PATH, "SELECT MAX(version) FROM schema_version")[0][0] == dbm.LATEST_VERSION
    for t in ("deliveries", "model_calls", "migration_logs", "schema_version"):
        assert t in {r[0] for r in _rows(DB_PATH, "SELECT name FROM sqlite_master WHERE type='table'")}
    # 空库不应产生备份文件
    assert not list(DATA_DIR.glob("nexus.db.pre-migrate-*"))


def test_legacy_db_backfill_and_backup():
    before = _build_legacy_db(_reset_engine_and_db())
    dbm.init_db()

    # 备份必须存在且是一致快照（用 Backup API 生成）
    backups = list(DATA_DIR.glob("nexus.db.pre-migrate-*"))
    assert len(backups) == 1
    assert _rows(backups[0], "SELECT COUNT(*) FROM messages")[0][0] == before["messages"]

    # 行数不丢
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM messages")[0][0] == before["messages"]
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM projects")[0][0] == before["projects"]

    # channel_id 回填自 session_id；seq 按时间重排为 1..n
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM messages WHERE channel_id != session_id")[0][0] == 0
    assert _rows(DB_PATH, "SELECT seq FROM messages ORDER BY seq") == [(1,), (2,), (3,), (4,)]
    # 无频道的遗留 decision 也被收编到该项目的主频道
    assert _rows(DB_PATH, "SELECT session_id, channel_id FROM messages WHERE id='m_4'")[0] == ("s_1", "s_1")

    # 人名不再作为主标识
    assert _rows(DB_PATH, "SELECT display_name FROM agents ORDER BY id") == [("产品经理",), ("开发工程师",)]
    assert _rows(DB_PATH, "SELECT name FROM agents ORDER BY id") == [("张三",), ("李四",)]  # 历史列保留不改

    # 历史项目打 legacy，深度按有无任务判定
    assert _rows(DB_PATH, "SELECT legacy_pipeline FROM projects WHERE id='p_a'")[0][0] == 1
    assert _rows(DB_PATH, "SELECT depth_level FROM projects WHERE id='p_a'")[0][0] == "D0"
    assert _rows(DB_PATH, "SELECT depth_level FROM projects WHERE id='p_b'")[0][0] == "D2"
    assert _rows(DB_PATH, "SELECT mode FROM projects WHERE id='p_a'")[0][0] == "controlled"

    # 完整性
    assert _rows(DB_PATH, "PRAGMA integrity_check")[0][0] == "ok"
    assert (DATA_DIR / "migration_report.json").exists()
    # 每一步都留了日志
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM migration_logs WHERE status='failed'")[0][0] == 0
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM migration_logs")[0][0] >= 5


def test_second_run_is_idempotent():
    _build_legacy_db(_reset_engine_and_db())
    dbm.init_db()
    first = {
        "messages": _rows(DB_PATH, "SELECT COUNT(*) FROM messages")[0][0],
        "logs": _rows(DB_PATH, "SELECT COUNT(*) FROM migration_logs")[0][0],
        "seq": _rows(DB_PATH, "SELECT seq FROM messages ORDER BY seq"),
    }

    dbm.engine.dispose()
    dbm.init_db()
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM messages")[0][0] == first["messages"]
    assert _rows(DB_PATH, "SELECT seq FROM messages ORDER BY seq") == first["seq"]
    # 第二遍不应重复加列/重复打标记
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM migration_logs")[0][0] == first["logs"]


def test_rollback_restores_legacy_state():
    """实际回滚演练：用备份覆盖 → 行数、旧结构、完整性全部回到迁移前。"""
    before = _build_legacy_db(_reset_engine_and_db())
    dbm.init_db()
    backup = next(DATA_DIR.glob("nexus.db.pre-migrate-*"))

    # 回滚：先断连接，再覆盖（WAL 关联文件一并清掉）
    dbm.engine.dispose()
    for p in DATA_DIR.glob("nexus.db-wal"):
        p.unlink()
    for p in DATA_DIR.glob("nexus.db-shm"):
        p.unlink()
    DB_PATH.write_bytes(backup.read_bytes())

    assert _rows(DB_PATH, "SELECT COUNT(*) FROM messages")[0][0] == before["messages"]
    assert "channel_id" not in _cols(DB_PATH, "messages")  # 旧结构回来了
    assert _rows(DB_PATH, "SELECT COUNT(*) FROM projects")[0][0] == before["projects"]
    assert _rows(DB_PATH, "PRAGMA integrity_check")[0][0] == "ok"


def test_client_message_id_is_unique_per_project():
    _reset_engine_and_db()
    dbm.init_db()
    with dbm.SessionLocal() as s:
        s.add(dbm.Project(id="p_x", name="X", brief="b"))
        s.commit()
        s.add(dbm.Message(id="m_x1", project_id="p_x", session_id="s_x", channel_id="s_x",
                          content="一", client_message_id="cid-1"))
        s.commit()
        s.add(dbm.Message(id="m_x2", project_id="p_x", session_id="s_x", channel_id="s_x",
                          content="二", client_message_id="cid-1"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_empty_client_message_id_does_not_collide():
    """历史行与新行都可以为空 client_message_id，不触发唯一索引。"""
    _reset_engine_and_db()
    dbm.init_db()
    with dbm.SessionLocal() as s:
        s.add(dbm.Project(id="p_y", name="Y", brief="b"))
        s.commit()
        for i in range(3):
            s.add(dbm.Message(id=f"m_y{i}", project_id="p_y", session_id="s_y", channel_id="s_y",
                              content=str(i)))
        s.commit()
        assert s.query(dbm.Message).filter(dbm.Message.project_id == "p_y").count() == 3


def test_seq_assigned_on_insert():
    _reset_engine_and_db()
    dbm.init_db()
    with dbm.SessionLocal() as s:
        s.add(dbm.Project(id="p_z", name="Z", brief="b"))
        s.commit()
        for i in range(3):
            s.add(dbm.Message(project_id="p_z", session_id="s_z", channel_id="s_z", content=str(i)))
            s.commit()
    rows = _rows(DB_PATH, "SELECT seq FROM messages WHERE project_id='p_z' ORDER BY seq")
    assert rows == [(1,), (2,), (3,)]
