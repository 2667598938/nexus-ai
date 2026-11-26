"""在真实库副本上演练迁移/备份恢复，不触碰正式 data/nexus.db。

用法（cwd=backend）：
    python ../scripts/rehearsal_migrate.py

步骤：
1. SQLite Backup API 把正式库复制到 data/_rehearsal/nexus.db（一致性快照）。
2. 指向副本执行 init_db（重复迁移幂等）。
3. 比对表行数、integrity、schema_version。
4. 模拟迁移中途失败：删掉一个索引后，用副本备份整体恢复，验证结构与数据回来。
输出 data/rehearsal_report.json。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
SRC = BASE / "data" / "nexus.db"
REH = BASE / "data" / "_rehearsal"
REH_DB = REH / "nexus.db"


def snapshot(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(src)) as a, sqlite3.connect(str(dst)) as b:
        a.backup(b)


def counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(str(path)) as con:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}


def scalar(path: Path, sql: str):
    with sqlite3.connect(str(path)) as con:
        return con.execute(sql).fetchone()[0]


def main() -> int:
    if not SRC.exists():
        print("正式库不存在，跳过演练")
        return 1
    if REH.exists():
        shutil.rmtree(REH)
    REH.mkdir(parents=True)

    snapshot(SRC, REH_DB)                      # 1. 副本（不是 cp，避免 WAL 撕裂）
    before = counts(REH_DB)
    version_before = scalar(REH_DB, "SELECT MAX(version) FROM schema_version")

    os.environ["NEXUS_DATA_DIR"] = str(REH)    # 2. 让 app 只看到副本
    sys.path.insert(0, ".")
    from app import db as dbm                   # noqa: E402

    dbm.init_db()                               # 重复迁移，必须幂等
    dbm.engine.dispose()

    after = counts(REH_DB)
    version_after = scalar(REH_DB, "SELECT MAX(version) FROM schema_version")
    integrity = scalar(REH_DB, "PRAGMA integrity_check")

    # 3. 留一份"已迁移"快照，供恢复演练
    good = REH / "nexus.good.db"
    snapshot(REH_DB, good)

    # 4. 模拟中途损坏：删掉 v0.7 关键索引，再用快照恢复
    with sqlite3.connect(str(REH_DB)) as con:
        con.execute("DROP INDEX IF EXISTS ux_messages_client_id")
        con.commit()
    damaged_index = scalar(
        REH_DB, "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='ux_messages_client_id'")

    dbm.engine.dispose()
    shutil.copy2(good, REH_DB)
    restored_index = scalar(
        REH_DB, "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='ux_messages_client_id'")
    restored_integrity = scalar(REH_DB, "PRAGMA integrity_check")
    restored = counts(REH_DB)

    ok = (
        integrity == "ok"
        and restored_integrity == "ok"
        and version_after == dbm.LATEST_VERSION
        and all(after.get(k) == before.get(k) for k in before)
        and damaged_index == 0
        and restored_index == 1
        and all(restored.get(k) == after.get(k) for k in after)
    )
    report = {
        "at": datetime.now(timezone.utc).isoformat(),
        "source": str(SRC),
        "rehearsal_db": str(REH_DB),
        "source_bytes": SRC.stat().st_size,
        "tables": len(before),
        "version_before": version_before,
        "version_after": version_after,
        "integrity": integrity,
        "row_counts_preserved": all(after.get(k) == before.get(k) for k in before),
        "migration_idempotent": version_before == version_after,
        "damaged_index_removed": damaged_index == 0,
        "restored_index": restored_index,
        "restored_integrity": restored_integrity,
        "restored_counts_equal": all(restored.get(k) == after.get(k) for k in after),
        "ok": ok,
    }
    (BASE / "data" / "rehearsal_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
