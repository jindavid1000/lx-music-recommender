"""第二层：公开协同关系表（Last.fm 公开数据集 / Million Song Dataset 风格的“谁听过什么”）。

做法：item-item kNN 协同过滤（共听余弦 + 显著性收缩 + 截断到 top-K 邻居）。
- 公开协同表按条目组织（HetRec 这类数据集本身就是**艺人粒度**，歌曲通过别名映射到艺人）；
- 两个条目的相似度 = 听众集合余弦：|听众(A) ∩ 听众(B)| / √(|听众(A)|·|听众(B)|)；
- 显著性收缩：只共现 1 个听众的“邻居”很可能是噪声，乘以 n/(n+shrink) 降权（Karypis, 2001 的经典做法）；
- 每个条目只保留相似度最高的 top_k 个邻居（0 表示不截断）；
- 权重口径 weighting：binary = 只看“听过没”；count = 播放次数在用户内做 L2 归一后作为权重；
- 查询：用户喜欢的条目按权重把这些条目的邻居分数累加。

为什么这些都要可选：两个数据集的最优设置并不一样。
HetRec 平均每个艺人只有约 4 个听众，播放次数权重会放大噪声，binary + 收缩最好（验证集 Recall@10
从约 0.006 提到 0.167）；合成基准每个艺人听众更多、播放次数本身带信息，count + top-20 更好。
所以 weighting / shrink / top_k 都是超参数，**换一个曲库就应在验证集上重选**，不碰测试集。
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..config import Config

Sparse = Dict[str, float]


class CFLayer:
    name = "cf"

    def __init__(self, overlap: Dict[str, Dict[str, int]], listeners: Dict[str, Dict[str, float]],
                 alias: Optional[Dict[str, str]] = None, shrink: float = 1.0, top_k: int = 100,
                 overlap_w: Optional[Dict[str, Dict[str, float]]] = None,
                 weight_norm: Optional[Dict[str, float]] = None, weighting: str = "binary"):
        self.overlap = overlap                    # key -> {其它条目: 共同听众数}
        self.overlap_w = overlap_w or {}           # key -> {其它条目: 播放次数加权后的共同听众权重和}
        self.weight_norm = weight_norm or {}
        self.weighting = weighting
        # 听众分布（单位化）：给子流派听众质心（惊喜度）用
        self.vectors: Dict[str, Sparse] = {k: {u: 1.0 / math.sqrt(len(v)) for u in v} for k, v in listeners.items()}
        self.alias = dict(alias or {})
        self.tracks_of: Dict[str, List[str]] = defaultdict(list)
        for tid, key in self.alias.items():
            self.tracks_of[key].append(tid)
        self.n_users = len({u for v in listeners.values() for u in v})
        self.item_norm: Dict[str, float] = {k: (math.sqrt(len(v)) or 1.0) for k, v in listeners.items()}
        self.neighbors: Dict[str, Dict[str, float]] = {}
        self.configure(shrink, top_k, weighting)

    @classmethod
    def build(cls, interactions: Iterable[Dict[str, Any]], cfg: Optional[Config] = None,
              alias: Optional[Dict[str, str]] = None) -> "CFLayer":
        """统计每对条目的共同听众数：开销 ∝ Σ_用户(历史长度²)。播放次数只用来判断“听过”，不作为权重。"""
        user_items: Dict[str, Dict[str, float]] = defaultdict(dict)
        for row in interactions:
            if row.get("track") is None or row.get("user") is None:
                continue
            key = str((alias or {}).get(str(row["track"]), row["track"]))
            user_items[str(row["user"])][key] = float(row.get("weight") or 1.0)
        listeners: Dict[str, Dict[str, float]] = defaultdict(dict)
        overlap: Dict[str, Dict[str, int]] = defaultdict(dict)          # 共同听众数
        overlap_w: Dict[str, Dict[str, float]] = defaultdict(dict)      # 播放次数（用户内 L2 归一）加权的共现
        weight_norm: Dict[str, float] = defaultdict(float)
        for user, items in user_items.items():
            keys = list(items)
            norm = math.sqrt(sum(w * w for w in items.values())) or 1.0
            for key in keys:
                listeners[key][user] = 1.0
                weight_norm[key] += (items[key] / norm) ** 2
            for i, a in enumerate(keys):
                row, row_w = overlap[a], overlap_w[a]
                wa = items[a] / norm
                for b in keys[i + 1:]:
                    wb = items[b] / norm
                    row[b] = row.get(b, 0) + 1
                    row_w[b] = row_w.get(b, 0.0) + wa * wb
                    back, back_w = overlap[b], overlap_w[b]
                    back[a] = back.get(a, 0) + 1
                    back_w[a] = back_w.get(a, 0.0) + wa * wb
        weight_norm = {k: math.sqrt(v) or 1.0 for k, v in weight_norm.items()}
        shrink = float(cfg.get("rec.cf.shrink", 1.0)) if cfg else 1.0
        top_k = int(cfg.get("rec.cf.top_k", 100)) if cfg else 100
        weighting = str(cfg.get("rec.cf.weighting", "binary")) if cfg else "binary"
        return cls(dict(overlap), dict(listeners), alias, shrink, top_k, dict(overlap_w), weight_norm, weighting)

    def configure(self, shrink: float, top_k: int, weighting: Optional[str] = None) -> "CFLayer":
        """按给定的权重口径、收缩系数与邻居数生成分数表（复用已统计好的共现，不重新统计）。"""
        self.shrink, self.top_k = float(shrink), int(top_k)
        self.weighting = weighting or self.weighting
        use_w = self.weighting == "count" and self.overlap_w
        neighbors: Dict[str, Dict[str, float]] = {}
        for key, row in self.overlap.items():
            if use_w:
                na, row_sim = self.weight_norm.get(key, 1.0), self.overlap_w.get(key, {})
            else:
                na, row_sim = self.item_norm.get(key, 1.0), row
            nb_of = self.weight_norm if use_w else self.item_norm
            scored: Dict[str, float] = {}
            for other, value in row_sim.items():
                n = row.get(other, 0)
                if n <= 0:
                    continue
                sim = value / (na * nb_of.get(other, 1.0))
                if self.shrink > 0:
                    sim *= n / (n + self.shrink)       # 显著性收缩
                scored[other] = sim
            if self.top_k and len(scored) > self.top_k:
                scored = dict(sorted(scored.items(), key=lambda kv: -kv[1])[: self.top_k])
            neighbors[key] = scored
        self.neighbors = neighbors
        return self

    def key_of(self, track_id: str) -> Optional[str]:
        key = self.alias.get(track_id, track_id)
        return key if key in self.vectors else None

    def scores(self, query_items: Iterable[Tuple[str, float]]) -> Dict[str, float]:
        """query_items: [(track_id, 权重)] → {track_id: 共听相似度}（只含能映射到协同表的歌曲）。"""
        agg: Dict[str, float] = defaultdict(float)
        for tid, w in query_items:
            key = self.key_of(tid)
            if key is None or w == 0.0:
                continue
            for other, sim in self.neighbors.get(key, {}).items():
                agg[other] += w * sim
        # 把条目分数还原到歌曲：有别名时同一艺人的所有歌共享该艺人的共听分
        return {tid: value for key, value in agg.items() for tid in self.tracks_of.get(key, [key])}

    def vector(self, key: str) -> Optional[Sparse]:
        return self.vectors.get(key)

    def centroid(self, keys: Iterable[str]) -> Sparse:
        """一组条目的听众质心（稀疏、单位化），用于子流派层面的关联分析。"""
        acc: Dict[str, float] = defaultdict(float)
        count = 0
        for key in keys:
            vec = self.vectors.get(key)
            if vec:
                count += 1
                for u, w in vec.items():
                    acc[u] += w
        if not count:
            return {}
        n = math.sqrt(sum((w / count) ** 2 for w in acc.values()))
        return {u: w / count / n for u, w in acc.items()} if n > 1e-12 else {}

    def describe(self) -> Dict[str, Any]:
        pairs = sum(len(r) for r in self.overlap.values()) // 2
        return {"n_users": self.n_users, "n_items": len(self.vectors), "n_alias": len(self.alias),
                "weighting": self.weighting, "shrink": self.shrink,
                "top_k": self.top_k if self.top_k else "inf", "co_occurring_pairs": pairs,
                "method": "item-knn(cosine, significance shrink, top-k)"}


def sparse_cosine(a: Sparse, b: Sparse) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(w * b[u] for u, w in a.items() if u in b)   # 两侧都已单位化
