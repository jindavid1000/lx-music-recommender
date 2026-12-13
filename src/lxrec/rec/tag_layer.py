"""第三层：标签图谱（MusicBrainz / Last.fm 风格的流派、情绪、乐器、年代等标签）。

- 目录侧：每首歌的标签做成 TF-IDF 向量，并建倒排索引；
- 图谱侧：用目录内标签共现的提升度（lift）建“相关标签”边，查询时做一跳扩展，
  解决种子歌标签很少或缺失时的召回。
- 打分：查询标签向量与候选标签向量的余弦相似度。
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Sequence, Tuple

from ..config import Config
from ..linalg import normalize_sparse

TAG_UNKNOWN = "__none__"


class TagLayer:
    name = "tag"

    def __init__(self, tagsets: Dict[str, Sequence[str]], cfg: Config):
        self.cfg = cfg
        n = max(len(tagsets), 1)
        df: Counter = Counter()
        for tags in tagsets.values():
            for tag in dict.fromkeys(tags):     # 去重但保持出现顺序：set 的迭代顺序每个进程都不同
                df[tag] += 1
        self.idf: Dict[str, float] = {t: math.log((1.0 + n) / (1.0 + c)) + 1.0 for t, c in df.items()}
        self.vecs: Dict[str, Dict[str, float]] = {}
        self.inverted: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
        for tid, tags in tagsets.items():
            # 向量归一化要对浮点求和：遍历顺序必须与哈希种子无关，否则同标签的两首歌分数会差最后一位，
            # 并列的先后随进程变化（评测结果就不可复现）
            counts = Counter(dict.fromkeys(tags, 1))
            vec = normalize_sparse({t: self.idf[t] for t in counts})
            self.vecs[tid] = vec
            for tag, w in vec.items():
                self.inverted[tag].append((tid, w))
        self.related = self._build_graph(tagsets)
        self.n_tagged = sum(1 for v in self.vecs.values() if v)

    def _build_graph(self, tagsets: Dict[str, Sequence[str]]) -> Dict[str, List[Tuple[str, float]]]:
        """标签共现图：lift = P(a|b) / P(a)，只保留共现 ≥ 3 次的前 5 个邻居。"""
        df: Counter = Counter()
        co: Dict[str, Counter] = defaultdict(Counter)
        for tags in tagsets.values():
            uniq = sorted(set(tags))
            for tag in uniq:
                df[tag] += 1
            for i, a in enumerate(uniq):
                for b in uniq[i + 1:]:
                    co[a][b] += 1
                    co[b][a] += 1
        n = max(len(tagsets), 1)
        related: Dict[str, List[Tuple[str, float]]] = {}
        for a, partners in co.items():
            ranked = []
            for b, c in partners.items():
                if c < 3 or df[b] == 0:
                    continue
                lift = (c / df[a]) / (df[b] / n)
                ranked.append((b, lift))
            ranked.sort(key=lambda x: -x[1])
            related[a] = ranked[:5]
        return related

    def expand(self, tags: Iterable[str]) -> Dict[str, float]:
        """查询标签 → 加权并做一跳图谱扩展。"""
        # 标签 -> IDF 权重。用 dict.fromkeys 去重并保持顺序：下面的累加是浮点求和，
        # 顺序随 set 的哈希变化会让分数在最后一位抖动
        raw = {t: self.idf.get(t, 1.0) for t in dict.fromkeys(tags) if t}
        if not raw:
            return {}
        expand_w = float(self.cfg.get("rec.tag.expand_weight", 0.3))
        top_k = int(self.cfg.get("rec.tag.expand_top_k", 3))
        query = dict(raw)
        if expand_w > 0:
            additions: Dict[str, float] = {}
            for tag, w in raw.items():
                for other, _lift in self.related.get(tag, [])[:top_k]:
                    if other not in raw:
                        additions[other] = max(additions.get(other, 0.0), w * expand_w)
            for tag, w in additions.items():
                query[tag] = w
        total = math.sqrt(sum(w * w for w in query.values()))
        return {t: w / total for t, w in query.items()} if total > 0 else query

    def scores(self, tags: Iterable[str]) -> Dict[str, float]:
        """返回 {track_id: 余弦相似度}；没有任何标签时返回空（由融合层自动跳过本层）。"""
        query = self.expand(tags)
        if not query:
            return {}
        acc: Dict[str, float] = defaultdict(float)
        for tag, qw in query.items():
            for tid, tw in self.inverted.get(tag, ()):  # 已在倒排索引里
                acc[tid] += qw * tw
        return dict(acc)

    def shared_tags(self, query_tags: Sequence[str], track_tags: Sequence[str]) -> List[str]:
        qs = set(query_tags)
        return [t for t in dict.fromkeys(track_tags) if t in qs]

    def describe(self) -> Dict[str, Any]:
        return {"n_tags": len(self.idf), "n_tagged": self.n_tagged, "graph_edges": len(self.related)}
