"""评测指标。"""
from __future__ import annotations

import itertools
from typing import Dict, Iterable, List, Sequence, Tuple

from ..catalog import Catalog


def precision(hits: Sequence[bool]) -> float:
    return sum(1 for h in hits if h) / len(hits) if hits else 0.0


def mean(values: Iterable[float]) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def artist_diversity(track_ids: Sequence[str], catalog: Catalog) -> float:
    """不同艺人占比。"""
    artists = {catalog.get(t).artist_id for t in track_ids if catalog.get(t)}
    return len(artists) / len(track_ids) if track_ids else 0.0


def subgenre_count(track_ids: Sequence[str], catalog: Catalog) -> int:
    return len({catalog.get(t).subgenre for t in track_ids if catalog.get(t)})


def max_per_artist(track_ids: Sequence[str], catalog: Catalog) -> int:
    counts: Dict[str, int] = {}
    for t in track_ids:
        track = catalog.get(t)
        if track:
            counts[track.artist_id] = counts.get(track.artist_id, 0) + 1
    return max(counts.values(), default=0)


def top_subgenre_share(track_ids: Sequence[str], catalog: Catalog) -> float:
    """推荐列表里占比最高的子流派占多少（越低越不“越推越窄”）。"""
    counts: Dict[str, int] = {}
    for t in track_ids:
        track = catalog.get(t)
        if track:
            counts[track.subgenre] = counts.get(track.subgenre, 0) + 1
    return max(counts.values(), default=0) / len(track_ids) if track_ids else 0.0


def novelty(track_ids: Sequence[str], popularity: Dict[str, float]) -> float:
    """平均不热门程度 1 - popularity。"""
    return mean([1.0 - popularity.get(t, 0.0) for t in track_ids])


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    union = sa | sb
    return len(sa & sb) / len(union) if union else 1.0


def mean_pairwise_jaccard(lists: Sequence[Sequence[str]]) -> float:
    if len(lists) < 2:
        return 1.0
    return mean([jaccard(a, b) for a, b in itertools.combinations(lists, 2)])


def auc(values: Sequence[float]) -> float:
    """曲线下面积（梯形积分，按步长归一），用于比较整条收敛曲线而不只是终点。"""
    if len(values) < 2:
        return values[0] if values else 0.0
    return sum((values[i] + values[i + 1]) / 2.0 for i in range(len(values) - 1)) / (len(values) - 1)


def coverage(lists: Sequence[Sequence[str]], universe: int) -> float:
    seen = set()
    for lst in lists:
        seen.update(lst)
    return len(seen) / universe if universe else 0.0


def bootstrap_ci(values: Sequence[float], seed: int = 20261205, n: int = 1000, alpha: float = 0.05
                 ) -> Tuple[float, float]:
    """均值的 bootstrap 置信区间（百分位法）。"""
    import random

    if not values:
        return (0.0, 0.0)
    rng = random.Random(seed)
    k = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(k)) / k for _ in range(n))
    return (round(means[int(n * alpha / 2)], 4), round(means[min(n - 1, int(n * (1 - alpha / 2)))], 4))


def paired_diff_ci(a: Sequence[float], b: Sequence[float], seed: int = 20261205, n: int = 1000,
                   alpha: float = 0.05) -> Tuple[float, Tuple[float, float]]:
    """配对差的均值与置信区间（a、b 必须一一对应，例如同一批种子）。区间不含 0 说明差异显著。"""
    import random

    diffs = [x - y for x, y in zip(a, b)]
    if not diffs:
        return (0.0, (0.0, 0.0))
    rng = random.Random(seed)
    k = len(diffs)
    means = sorted(sum(rng.choice(diffs) for _ in range(k)) / k for _ in range(n))
    return (round(sum(diffs) / k, 4),
            (round(means[int(n * alpha / 2)], 4), round(means[min(n - 1, int(n * (1 - alpha / 2)))], 4)))


def subgenre_coverage(lists: Sequence[Sequence[str]], catalog: Catalog) -> int:
    seen = set()
    for lst in lists:
        for t in lst:
            track = catalog.get(t)
            if track:
                seen.add(track.subgenre)
    return len(seen)
