/**
 * DAG 分层布局：最长路径分层 + 重心排序减少交叉 + 三次贝塞尔连线。
 *
 * 这是 Sugiyama 框架的前两步（分层 / 交叉最小化）的轻量实现。
 * 不引 @vue-flow 之类的图库：本项目节点规模在几十以内，自绘 SVG 更可控，
 * 也便于把状态色、返工次数、跨厂商信息直接画进节点。
 */

export interface GraphNode {
  id: string;
  title: string;
  status: string;
  wave: number;
  assignee_key?: string;
  assignee_role?: string;
  attempts?: number;
  max_attempts?: number;
  cost_usd?: number;
  outputs?: string[];
}

export interface GraphEdge {
  from: string;
  to: string;
}

export interface LayoutNode extends GraphNode {
  x: number;
  y: number;
  w: number;
  h: number;
  order: number;
}

export interface LayoutEdge extends GraphEdge {
  path: string;
  cross: boolean;
}

export interface Layout {
  nodes: LayoutNode[];
  edges: LayoutEdge[];
  width: number;
  height: number;
  waves: number;
}

const NODE_W = 208;
const NODE_H = 66;
const GAP_X = 34;
const GAP_Y = 92;
const PAD = 28;

export function layout(nodes: GraphNode[], edges: GraphEdge[]): Layout {
  if (!nodes.length) return { nodes: [], edges: [], width: 0, height: 0, waves: 0 };
  const deps = new Map<string, string[]>();
  const children = new Map<string, string[]>();
  nodes.forEach((n) => {
    deps.set(n.id, []);
    children.set(n.id, []);
  });
  edges.forEach((e) => {
    if (deps.has(e.to) && children.has(e.from)) {
      deps.get(e.to)!.push(e.from);
      children.get(e.from)!.push(e.to);
    }
  });

  const byWave = new Map<number, GraphNode[]>();
  nodes.forEach((n) => {
    const w = n.wave ?? 0;
    if (!byWave.has(w)) byWave.set(w, []);
    byWave.get(w)!.push(n);
  });
  const waveKeys = [...byWave.keys()].sort((a, b) => a - b);
  waveKeys.forEach((w) => byWave.get(w)!.sort((a, b) => a.id.localeCompare(b.id)));

  // 重心排序：反复上下扫，让节点尽量落在其相邻节点的平均位置上
  for (let sweep = 0; sweep < 6; sweep++) {
    const downward = sweep % 2 === 0;
    const seq = downward ? waveKeys.slice(1) : waveKeys.slice(0, -1).reverse();
    for (const w of seq) {
      const refWave = downward ? w - 1 : w + 1;
      const ref = byWave.get(refWave) ?? [];
      const pos = new Map(ref.map((n, i) => [n.id, i]));
      if (!pos.size) continue;
      const arr = byWave.get(w)!;
      const bary = new Map<string, number>();
      arr.forEach((n, i) => {
        const rel = (downward ? deps.get(n.id) : children.get(n.id)) ?? [];
        const vals = rel.map((r) => pos.get(r)).filter((v): v is number => v !== undefined);
        bary.set(n.id, vals.length ? vals.reduce((s, v) => s + v, 0) / vals.length : i);
      });
      arr.sort((a, b) => (bary.get(a.id) ?? 0) - (bary.get(b.id) ?? 0));
    }
  }

  const maxRow = Math.max(...waveKeys.map((w) => byWave.get(w)!.length));
  const width = PAD * 2 + maxRow * NODE_W + (maxRow - 1) * GAP_X;
  const height = PAD * 2 + waveKeys.length * NODE_H + (waveKeys.length - 1) * GAP_Y;

  const placed: LayoutNode[] = [];
  const index = new Map<string, LayoutNode>();
  waveKeys.forEach((w, row) => {
    const arr = byWave.get(w)!;
    const rowWidth = arr.length * NODE_W + (arr.length - 1) * GAP_X;
    const offset = (width - rowWidth) / 2;
    arr.forEach((n, i) => {
      const ln: LayoutNode = {
        ...n,
        x: offset + i * (NODE_W + GAP_X),
        y: PAD + row * (NODE_H + GAP_Y),
        w: NODE_W,
        h: NODE_H,
        order: i,
      };
      placed.push(ln);
      index.set(n.id, ln);
    });
  });

  const laidEdges: LayoutEdge[] = edges.map((e) => {
    const a = index.get(e.from);
    const b = index.get(e.to);
    if (!a || !b) return { ...e, path: "", cross: false };
    const x1 = a.x + a.w / 2;
    const y1 = a.y + a.h;
    const x2 = b.x + b.w / 2;
    const y2 = b.y;
    const dy = Math.max(24, (y2 - y1) * 0.45);
    return {
      ...e,
      path: `M ${x1} ${y1} C ${x1} ${y1 + dy}, ${x2} ${y2 - dy}, ${x2} ${y2}`,
      cross: Math.abs(a.order - b.order) > 1,
    };
  });

  return { nodes: placed, edges: laidEdges, width, height, waves: waveKeys.length };
}

export const TASK_TONE: Record<string, { fill: string; stroke: string; text: string }> = {
  COMPLETED: { fill: "#12241d", stroke: "#2f7d5f", text: "#6fe3b0" },
  RUNNING: { fill: "#141d33", stroke: "#4d63d6", text: "#9fb0ff" },
  REWORK: { fill: "#2a1f12", stroke: "#a9762f", text: "#f0bd72" },
  FAILED: { fill: "#2b1618", stroke: "#a4444a", text: "#ff9b9b" },
  BLOCKED: { fill: "#2b1618", stroke: "#a4444a", text: "#ff9b9b" },
  READY: { fill: "#161b24", stroke: "#39445a", text: "#c3ccdd" },
  PENDING: { fill: "#12161e", stroke: "#2a3140", text: "#8b95a8" },
  CANCELLED: { fill: "#14161c", stroke: "#2a3140", text: "#6f7889" },
};

export function tone(status: string) {
  return TASK_TONE[status] ?? TASK_TONE.PENDING;
}