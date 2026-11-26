/**
 * 子序列模糊匹配打分（命令面板用）。
 *
 * 规则：必须按顺序命中全部字符；连续命中、词首命中、驼峰边界命中给加分，
 * 命中位置越靠前越好。相比 indexOf 全词匹配，它能容忍 "tmc" → "team config"。
 */

export interface FuzzyResult {
  score: number;
  positions: number[];
}

const WORD_BOUNDARY = /[\s\-_/.,:：·]/;

export function fuzzyMatch(query: string, target: string): FuzzyResult | null {
  if (!query) return { score: 0, positions: [] };
  const q = query.toLowerCase();
  const t = target.toLowerCase();
  const positions: number[] = [];
  let score = 0;
  let ti = 0;
  let streak = 0;
  for (let qi = 0; qi < q.length; qi++) {
    const ch = q[qi];
    let found = -1;
    while (ti < t.length) {
      if (t[ti] === ch) {
        found = ti;
        break;
      }
      ti++;
    }
    if (found < 0) return null;
    const prev = found > 0 ? target[found - 1] : " ";
    let bonus = 1;
    if (found === 0 || WORD_BOUNDARY.test(prev)) bonus += 6;
    else if (prev >= "a" && prev <= "z" && target[found] >= "A" && target[found] <= "Z") bonus += 4;
    if (positions.length && positions[positions.length - 1] === found - 1) {
      streak++;
      bonus += 4 + streak * 2;
    } else {
      streak = 0;
    }
    bonus += Math.max(0, 4 - found * 0.05);
    score += bonus;
    positions.push(found);
    ti = found + 1;
  }
  // 目标越短、命中越密集，排名越高
  score -= Math.max(0, target.length - query.length) * 0.12;
  return { score, positions };
}

export interface Ranked<T> {
  item: T;
  score: number;
  positions: number[];
}

export function rank<T>(query: string, items: T[], key: (x: T) => string, limit = 30): Ranked<T>[] {
  const out: Ranked<T>[] = [];
  for (const item of items) {
    const r = fuzzyMatch(query, key(item));
    if (r) out.push({ item, score: r.score, positions: r.positions });
  }
  out.sort((a, b) => b.score - a.score);
  return out.slice(0, limit);
}