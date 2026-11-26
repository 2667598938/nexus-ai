"""全链路追踪：把模型调用、工具执行、任务尝试串成父子 span 树。

设计对齐 OpenTelemetry 的最小语义（trace_id / span_id / parent_span_id / status），
但不引入 SDK 依赖：本项目是单机 SQLite，直接落表即可，导出 OTLP 是后续扩展点。
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Iterator

from sqlalchemy.orm import Session

from .db import Span, new_id


def now_ms() -> float:
    return time.time() * 1000.0


class Tracer:
    """一个项目一条 trace；span 用栈维护父子关系，异步并行时按 task 分支显式传 parent。"""

    def __init__(self, db: Session, project_id: str, trace_id: str = ""):
        self.db = db
        self.project_id = project_id
        self.trace_id = trace_id or new_id("tr_")

    @contextmanager
    def span(self, kind: str, name: str, *, parent_id: str = "", agent_key: str = "",
             task_id: str = "", attrs: dict[str, Any] | None = None) -> Iterator[Span]:
        s = Span(
            project_id=self.project_id, trace_id=self.trace_id, parent_id=parent_id,
            kind=kind, name=name[:200], agent_key=agent_key, task_id=task_id,
            started_ms=now_ms(), attrs=attrs or {},
        )
        self.db.add(s)
        self.db.commit()
        try:
            yield s
        except Exception as e:  # noqa: BLE001
            s.status = "error"
            a = dict(s.attrs or {})
            a["error"] = f"{type(e).__name__}: {e}"[:400]
            s.attrs = a
            raise
        finally:
            s.ended_ms = now_ms()
            self.db.commit()


def waterfall(rows: list[Span]) -> dict[str, Any]:
    """把 span 列表整理成瀑布图数据：相对起点、深度、耗时占比。"""
    if not rows:
        return {"spans": [], "total_ms": 0, "started_ms": 0}
    rows = sorted(rows, key=lambda r: (r.started_ms, r.id))
    t0 = rows[0].started_ms
    t1 = max(r.ended_ms or r.started_ms for r in rows)
    depth: dict[str, int] = {}
    out = []
    for r in rows:
        d = depth.get(r.parent_id, -1) + 1 if r.parent_id else 0
        depth[r.id] = d
        end = r.ended_ms or r.started_ms
        out.append({
            "id": r.id, "parent_id": r.parent_id, "kind": r.kind, "name": r.name,
            "agent_key": r.agent_key, "task_id": r.task_id, "status": r.status,
            "offset_ms": round(r.started_ms - t0, 1), "duration_ms": round(end - r.started_ms, 1),
            "depth": d, "tokens": r.tokens, "cost_usd": r.cost_usd, "attrs": r.attrs or {},
        })
    return {"spans": out, "total_ms": round(t1 - t0, 1), "started_ms": t0}