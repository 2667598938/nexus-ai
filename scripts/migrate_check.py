"""在真实库上执行 v0.7 迁移并核对数据完整性。

用法（cwd=backend）：
    python ../scripts/migrate_check.py
输出：迁移前后行数对比、integrity、版本、回填抽样、备份路径。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, ".")

from app.config import DATA_DIR, DB_PATH  # noqa: E402


def counts() -> dict[str, int]:
    out: dict[str, int] = {}
    if not DB_PATH.exists():
        return out
    con = sqlite3.connect(str(DB_PATH))
    try:
        for (name,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            try:
                out[name] = con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            except Exception:
                out[name] = -1
    finally:
        con.close()
    return out


def probe(sql: str) -> list[tuple]:
    con = sqlite3.connect(str(DB_PATH))
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def main() -> int:
    print(f"DB: {DB_PATH}  ({DB_PATH.stat().st_size if DB_PATH.exists() else 0:,} 字节)")
    before = counts()
    print(f"迁移前表数: {len(before)}")

    from app import db as dbm  # 导入即建 engine；迁移要显式调用
    dbm.init_db()

    after = counts()
    print("\n=== 行数对比（有变化的表） ===")
    changed = 0
    for k in sorted(after):
        b = before.get(k, 0)
        a = after[k]
        if a != b:
            print(f"  {k:<20} {b:>7} → {a:>7}")
            changed += 1
    if not changed:
        print("  无变化（原有表行数全部保留）")

    print("\n=== 新建表 ===")
    for k in ("deliveries", "model_calls", "schema_version", "migration_logs"):
        print(f"  {k:<20} {after.get(k, '缺失')}")

    version = probe("SELECT MAX(version) FROM schema_version")[0][0]
    integrity = probe("PRAGMA integrity_check")[0][0]
    print(f"\nschema_version = {version}")
    print(f"integrity_check = {integrity}")

    print("\n=== 回填抽样 ===")
    print("  messages 缺 channel_id 的条数:",
          probe("SELECT COUNT(*) FROM messages WHERE channel_id IS NULL OR channel_id=''")[0][0])
    print("  messages seq=0 的条数:",
          probe("SELECT COUNT(*) FROM messages WHERE seq=0")[0][0])
    print("  agents 缺 display_name 的条数:",
          probe("SELECT COUNT(*) FROM agents WHERE display_name IS NULL OR display_name=''")[0][0])
    print("  projects 未标 legacy 的条数:",
          probe("SELECT COUNT(*) FROM projects WHERE legacy_pipeline=0")[0][0])
    print("  projects 状态分布:", probe("SELECT status, COUNT(*) FROM projects GROUP BY status"))

    print("\n=== 迁移日志（失败的步骤） ===")
    fails = probe("SELECT step, error FROM migration_logs WHERE status='failed'")
    print("  无" if not fails else "\n".join(f"  {s}: {e}" for s, e in fails))

    backups = sorted(DATA_DIR.glob("nexus.db.pre-migrate-*"))
    print("\n=== 备份 ===")
    print("  无" if not backups else "\n".join(f"  {p.name}  {p.stat().st_size:,} 字节" for p in backups))

    report = DATA_DIR / "migration_report.json"
    if report.exists():
        data = json.loads(report.read_text(encoding="utf-8"))
        print("\n=== report ===")
        print(f"  run_id={data['run_id']} integrity {data['integrity_before']} → {data['integrity_after']}")

    ok = integrity == "ok" and not fails and all(
        probe(f"SELECT COUNT(*) FROM {t}")[0][0] == before.get(t, 0)
        for t in before if t in ("projects", "messages", "agents", "tasks"))
    print("\n结论:", "PASS 数据完整" if ok else "FAIL 需检查")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
