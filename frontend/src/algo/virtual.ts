/**
 * 动态高度虚拟滚动的高度缓存与窗口计算。
 *
 * 消息卡高度差异极大（一行状态 vs 折叠的交付卡），固定高度估算会让滚动条乱跳。
 * 这里用前缀和 + 二分定位：渲染后回填真实高度，只重建受影响的后缀偏移。
 * 千条消息时 DOM 里始终只有二十几个节点。
 */

export class HeightCache {
  private heights: number[] = [];
  private offsets: number[] = [0];
  private measured: boolean[] = [];

  constructor(private estimate = 132) {}

  setCount(n: number) {
    if (n === this.heights.length) return;
    if (n < this.heights.length) {
      this.heights.length = n;
      this.measured.length = n;
    } else {
      while (this.heights.length < n) {
        this.heights.push(this.estimate);
        this.measured.push(false);
      }
    }
    this.rebuild(0);
  }

  set(i: number, h: number) {
    if (i < 0 || i >= this.heights.length) return;
    if (Math.abs(this.heights[i] - h) < 1) return;
    this.heights[i] = h;
    this.measured[i] = true;
    this.rebuild(i);
  }

  private rebuild(from: number) {
    this.offsets.length = this.heights.length + 1;
    this.offsets[0] = 0;
    const start = Math.max(0, from);
    if (start > 0 && this.offsets[start] === undefined) {
      for (let i = 0; i < start; i++) this.offsets[i + 1] = this.offsets[i] + this.heights[i];
    }
    for (let i = start; i < this.heights.length; i++) {
      this.offsets[i + 1] = (this.offsets[i] ?? 0) + this.heights[i];
    }
  }

  get total(): number {
    return this.offsets[this.heights.length] ?? 0;
  }

  offsetOf(i: number): number {
    return this.offsets[Math.max(0, Math.min(i, this.heights.length))] ?? 0;
  }

  /** 二分找到第一个底部超过 scrollTop 的项 */
  indexAt(scrollTop: number): number {
    let lo = 0;
    let hi = this.heights.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if ((this.offsets[mid + 1] ?? 0) <= scrollTop) lo = mid + 1;
      else hi = mid;
    }
    return Math.min(lo, Math.max(0, this.heights.length - 1));
  }

  isMeasured(i: number): boolean {
    return !!this.measured[i];
  }
}

export interface Window {
  start: number;
  end: number;
  padTop: number;
  padBottom: number;
}

export function windowRange(
  cache: HeightCache,
  scrollTop: number,
  viewport: number,
  count: number,
  overscan = 6,
): Window {
  if (!count) return { start: 0, end: 0, padTop: 0, padBottom: 0 };
  const first = cache.indexAt(Math.max(0, scrollTop));
  const start = Math.max(0, first - overscan);
  let end = first;
  let acc = 0;
  while (end < count && acc < viewport + overscan * 140) {
    acc += cache.offsetOf(end + 1) - cache.offsetOf(end);
    end++;
  }
  end = Math.min(count, end + overscan);
  return {
    start,
    end,
    padTop: cache.offsetOf(start),
    padBottom: Math.max(0, cache.total - cache.offsetOf(end)),
  };
}