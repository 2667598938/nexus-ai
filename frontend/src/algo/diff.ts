/**
 * Myers O(ND) 行级差分。
 *
 * 为什么自己写而不是引库：返工前后到底改了什么，是这个平台最核心的可见证据。
 * 引 diff 库要多背几十 KB 依赖，而 Myers 本身只有几十行，且能顺带产出
 * 统一的 hunk 结构供折叠展示。这里实现的是 1986 年 Myers 论文里的贪心 LCS 变体，
 * 带 trace 回溯，复杂度 O((N+M)D)，D 为编辑距离。
 */

export type DiffType = "eq" | "add" | "del";

export interface DiffOp {
  type: DiffType;
  text: string;
  aLine: number; // 1-based，add 时为 0
  bLine: number; // 1-based，del 时为 0
}

export interface Hunk {
  aStart: number;
  bStart: number;
  ops: DiffOp[];
}

const MAX_EDIT_DISTANCE = 4000;

/** 超出编辑距离上限时退化为整块替换，避免超大文件把浏览器算死。 */
function fallback(a: string[], b: string[]): DiffOp[] {
  const out: DiffOp[] = [];
  a.forEach((t, i) => out.push({ type: "del", text: t, aLine: i + 1, bLine: 0 }));
  b.forEach((t, i) => out.push({ type: "add", text: t, aLine: 0, bLine: i + 1 }));
  return out;
}

export function diffLines(a: string[], b: string[]): DiffOp[] {
  const N = a.length;
  const M = b.length;
  if (!N && !M) return [];
  if (!N) return b.map((t, i) => ({ type: "add" as DiffType, text: t, aLine: 0, bLine: i + 1 }));
  if (!M) return a.map((t, i) => ({ type: "del" as DiffType, text: t, aLine: i + 1, bLine: 0 }));

  const max = N + M;
  const v = new Map<number, number>();
  v.set(1, 0);
  const trace: Map<number, number>[] = [];

  for (let d = 0; d <= Math.min(max, MAX_EDIT_DISTANCE); d++) {
    trace.push(new Map(v));
    for (let k = -d; k <= d; k += 2) {
      const down = k === -d || (k !== d && (v.get(k - 1) ?? -1) < (v.get(k + 1) ?? -1));
      let x = down ? v.get(k + 1) ?? 0 : (v.get(k - 1) ?? 0) + 1;
      let y = x - k;
      while (x < N && y < M && a[x] === b[y]) {
        x++;
        y++;
      }
      v.set(k, x);
      if (x >= N && y >= M) return backtrack(trace, a, b);
    }
  }
  return fallback(a, b);
}

function backtrack(trace: Map<number, number>[], a: string[], b: string[]): DiffOp[] {
  let x = a.length;
  let y = b.length;
  const ops: DiffOp[] = [];
  for (let d = trace.length - 1; d >= 0; d--) {
    const v = trace[d];
    const k = x - y;
    const down = k === -d || (k !== d && (v.get(k - 1) ?? -1) < (v.get(k + 1) ?? -1));
    const prevK = down ? k + 1 : k - 1;
    const prevX = v.get(prevK) ?? 0;
    const prevY = prevX - prevK;
    while (x > prevX && y > prevY) {
      ops.push({ type: "eq", text: a[x - 1], aLine: x, bLine: y });
      x--;
      y--;
    }
    if (d > 0) {
      if (x === prevX) {
        ops.push({ type: "add", text: b[prevY] ?? "", aLine: 0, bLine: prevY + 1 });
      } else {
        ops.push({ type: "del", text: a[prevX] ?? "", aLine: prevX + 1, bLine: 0 });
      }
    }
    x = prevX;
    y = prevY;
  }
  return ops.reverse();
}

/** 把编辑脚本切成带上下文的 hunk，便于"只看改动"而不是滚整份文件。 */
export function toHunks(ops: DiffOp[], context = 3): Hunk[] {
  const changed: number[] = [];
  ops.forEach((o, i) => {
    if (o.type !== "eq") changed.push(i);
  });
  if (!changed.length) return [];
  const ranges: [number, number][] = [];
  let start = Math.max(0, changed[0] - context);
  let end = Math.min(ops.length - 1, changed[0] + context);
  for (const i of changed.slice(1)) {
    if (i - context <= end + 1) {
      end = Math.min(ops.length - 1, i + context);
    } else {
      ranges.push([start, end]);
      start = Math.max(0, i - context);
      end = Math.min(ops.length - 1, i + context);
    }
  }
  ranges.push([start, end]);
  return ranges.map(([s, e]) => {
    const slice = ops.slice(s, e + 1);
    const firstA = slice.find((o) => o.aLine > 0)?.aLine ?? 0;
    const firstB = slice.find((o) => o.bLine > 0)?.bLine ?? 0;
    return { aStart: firstA, bStart: firstB, ops: slice };
  });
}

export function diffStats(ops: DiffOp[]) {
  let add = 0;
  let del = 0;
  for (const o of ops) {
    if (o.type === "add") add++;
    else if (o.type === "del") del++;
  }
  return { add, del, same: ops.length - add - del };
}

export function splitLines(text: string): string[] {
  return (text ?? "").replace(/\r\n/g, "\n").split("\n");
}