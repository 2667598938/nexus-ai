"""任务图：环检测、最长路径分层、重心排序。

0.4.x 的 deps 只是"能不能跑"的过滤条件，执行仍然串行，图结构没有被真正使用。
这里把它变成真正的 DAG 调度基础：
- 建图时检测环（有环的任务集永远无法完成，必须在入口拒绝）
- 最长路径分层决定并行波次
- 重心排序减少前端画图的连线交叉（Sugiyama 布局的第二步）
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Iterable


class CycleError(ValueError):
    pass


def detect_cycle(nodes: Iterable[str], edges: dict[str, list[str]]) -> list[str]:
    """返回构成环的节点序列；无环返回空列表。edges: node -> 依赖的前驱列表。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in nodes}
    stack: list[str] = []
    found: list[str] = []

    def dfs(n: str) -> bool:
        color[n] = GRAY
        stack.append(n)
        for dep in edges.get(n, []):
            if dep not in color:
                continue
            if color[dep] == GRAY:
                idx = stack.index(dep)
                found.extend(stack[idx:] + [dep])
                return True
            if color[dep] == WHITE and dfs(dep):
                return True
        stack.pop()
        color[n] = BLACK
        return False

    for n in list(color):
        if color[n] == WHITE and dfs(n):
            break
    return found


def layers(nodes: list[str], edges: dict[str, list[str]]) -> dict[str, int]:
    """最长路径分层：wave(n) = 1 + max(wave(dep))，无前驱为 0。

    同一 wave 内的任务彼此无依赖，可以并行；wave 号也直接用于前端纵向排布。
    """
    memo: dict[str, int] = {}
    visiting: set[str] = set()

    def depth(n: str) -> int:
        if n in memo:
            return memo[n]
        if n in visiting:  # 兜底：调用方应先做环检测
            return 0
        visiting.add(n)
        deps = [d for d in edges.get(n, []) if d in nodes]
        memo[n] = 0 if not deps else 1 + max(depth(d) for d in deps)
        visiting.discard(n)
        return memo[n]

    return {n: depth(n) for n in nodes}


def topo_order(nodes: list[str], edges: dict[str, list[str]]) -> list[str]:
    indeg = {n: len([d for d in edges.get(n, []) if d in nodes]) for n in nodes}
    children: dict[str, list[str]] = defaultdict(list)
    for n in nodes:
        for d in edges.get(n, []):
            if d in nodes:
                children[d].append(n)
    q = deque(sorted([n for n in nodes if indeg[n] == 0]))
    out: list[str] = []
    while q:
        n = q.popleft()
        out.append(n)
        for c in children[n]:
            indeg[c] -= 1
            if indeg[c] == 0:
                q.append(c)
    if len(out) != len(nodes):
        raise CycleError("任务依赖存在环，无法拓扑排序")
    return out


def barycenter_order(waves: dict[str, int], edges: dict[str, list[str]],
                     sweeps: int = 4) -> dict[int, list[str]]:
    """重心法排序：每个节点取其前驱在上一层位置的平均值作为排序键，反复上下扫。

    这是减少 DAG 连线交叉的标准启发式，比按创建时间排布可读性高得多。
    """
    by_wave: dict[int, list[str]] = defaultdict(list)
    for n, w in waves.items():
        by_wave[w].append(n)
    for w in by_wave:
        by_wave[w].sort()
    children: dict[str, list[str]] = defaultdict(list)
    for n, deps in edges.items():
        for d in deps:
            children[d].append(n)
    max_w = max(by_wave) if by_wave else 0
    for s in range(sweeps):
        rng = range(1, max_w + 1) if s % 2 == 0 else range(max_w - 1, -1, -1)
        for w in rng:
            ref = by_wave.get(w - 1 if s % 2 == 0 else w + 1, [])
            pos = {n: i for i, n in enumerate(ref)}
            if not pos:
                continue

            def key(n: str) -> float:
                rel = edges.get(n, []) if s % 2 == 0 else children.get(n, [])
                vals = [pos[x] for x in rel if x in pos]
                return sum(vals) / len(vals) if vals else float(pos.get(n, 0))

            by_wave[w].sort(key=key)
    return dict(by_wave)


def build_graph(tasks: list[Any]) -> dict[str, Any]:
    """把 ORM 任务列表转成前端可直接渲染的图结构。"""
    ids = [t.id for t in tasks]
    edges = {t.id: [d for d in (t.deps or []) if d in ids] for t in tasks}
    cyc = detect_cycle(ids, edges)
    w = layers(ids, edges)
    ordered = barycenter_order(w, edges)
    return {
        "cycle": cyc,
        "nodes": [{
            "id": t.id, "title": t.title, "status": t.status, "wave": w.get(t.id, 0),
            "assignee_id": t.assignee_id, "attempts": t.attempts,
            "max_attempts": t.max_attempts, "cost_usd": t.cost_usd,
            "outputs": list(getattr(t, "outputs", []) or []),
        } for t in tasks],
        "edges": [{"from": d, "to": n} for n, deps in edges.items() for d in deps],
        "waves": [{"wave": k, "ids": v} for k, v in sorted(ordered.items())],
    }