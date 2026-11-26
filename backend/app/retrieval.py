"""上下文工程：BM25 记忆检索 + 抽取式摘要压缩。

为什么不用向量库：本机没有 embedding 服务，调远端 embedding 要花钱且引入网络依赖。
BM25 是纯本地、可复现、可解释的经典概率检索模型，在中文短文本记忆召回上足够用，
而且每一条召回都能说清"命中了哪些词、 IDF 多少"，便于审计。

为什么不用模型做摘要：压缩发生在每次组装上下文时，用模型压缩等于每轮多花一次钱。
抽取式摘要零成本、确定性、不会引入新的幻觉。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?")
_STOP = {
    "的", "了", "和", "是", "在", "我", "有", "就", "不", "人", "都", "一", "一个",
    "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "for", "on", "with", "that",
}


def tokenize(text: str) -> list[str]:
    """英文按词、中文按二元组切分。

    中文没有空格，单字切分会让"持久化"命中所有含"化"的文档；
    二元组既保留局部语义又不需要词典依赖。单字也保留，避免单字查询召回为空。
    """
    if not text:
        return []
    out: list[str] = [w.lower() for w in _WORD.findall(text)]
    runs = re.findall(r"[\u4e00-\u9fff]+", text)
    for run in runs:
        if len(run) == 1:
            out.append(run)
            continue
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return [t for t in out if t not in _STOP]


@dataclass
class Hit:
    index: int
    score: float
    matched: list[str]


class BM25:
    """Okapi BM25，k1=1.5、b=0.75（Robertson 经典取值）。"""

    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.docs = docs
        self.tokens = [tokenize(d) for d in docs]
        self.lengths = [len(t) for t in self.tokens]
        self.avgdl = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0
        self.tf = [Counter(t) for t in self.tokens]
        df: Counter[str] = Counter()
        for t in self.tokens:
            df.update(set(t))
        n = len(docs)
        # BM25 的 IDF 变体，保证非负
        self.idf = {term: math.log(1 + (n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()}

    def search(self, query: str, limit: int = 5, boost: list[float] | None = None) -> list[Hit]:
        q = tokenize(query)
        if not q or not self.docs:
            return []
        hits: list[Hit] = []
        for i, tf in enumerate(self.tf):
            dl = self.lengths[i] or 1
            norm = self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1))
            score, matched = 0.0, []
            for term in set(q):
                f = tf.get(term, 0)
                if not f:
                    continue
                score += self.idf.get(term, 0.0) * (f * (self.k1 + 1)) / (f + norm)
                matched.append(term)
            if boost and i < len(boost):
                score *= boost[i]
            if score > 0:
                hits.append(Hit(i, round(score, 4), sorted(matched)[:8]))
        hits.sort(key=lambda h: -h.score)
        return hits[:limit]


_SENT = re.compile(r"(?<=[。！？!?；;\n])")


def extractive_summary(text: str, max_chars: int = 600) -> str:
    """句频加权 + 位置权重的抽取式摘要，保持原句顺序输出。

    截断式压缩会把最早的决策直接丢掉，而决策恰恰是最不能丢的。
    这里按信息密度挑句子，长讨论压成短摘要，语义损失可控且零成本。
    """
    if not text or len(text) <= max_chars:
        return text
    sents = [s.strip() for s in _SENT.split(text) if s.strip()]
    if len(sents) <= 2:
        return text[:max_chars]
    # 去重后再统计词频：会议记录里同一句话被复读几十遍是常态，
    # 不去重的话"重复"会被当成"重要"，真正的决策反而被挤出去。
    seen: set[str] = set()
    uniq: list[tuple[int, str]] = []
    for i, s in enumerate(sents):
        key = re.sub(r"\s+", "", s)
        if key in seen:
            continue
        seen.add(key)
        uniq.append((i, s))
    freq: Counter[str] = Counter()
    for _, s in uniq:
        freq.update(tokenize(s))
    if not freq:
        return text[:max_chars]
    top = max(freq.values())
    scored: list[tuple[int, float]] = []
    for i, s in uniq:
        toks = tokenize(s)
        if not toks:
            continue
        base = sum(freq[t] / top for t in toks) / math.sqrt(len(toks))
        position = 1.25 if i == 0 else (1.1 if i < 3 else 1.0)
        # 含明确结论词的句子优先保留：决策的信息价值远高于过程闲聊
        keyword = 2.5 if re.search(r"必须|禁止|决定|采用|否决|验收|不做|结论|冻结", s) else 1.0
        scored.append((i, base * position * keyword))
    scored.sort(key=lambda x: -x[1])
    picked: list[int] = []
    used = 0
    for i, _ in scored:
        if used + len(sents[i]) > max_chars:
            continue
        picked.append(i)
        used += len(sents[i])
        if used >= max_chars * 0.85:
            break
    if not picked:
        return text[:max_chars]
    picked.sort()
    return "".join(sents[i] for i in picked)[:max_chars]