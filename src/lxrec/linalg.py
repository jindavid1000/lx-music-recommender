"""纯标准库的稠密/稀疏向量运算（项目不依赖 numpy，保证零依赖本地可运行）。"""
from __future__ import annotations

import math
from operator import mul
from typing import Dict, Iterable, List, Sequence, Tuple, TypeVar

Vector = List[float]
K = TypeVar("K")


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(map(mul, a, b))


def norm(a: Sequence[float]) -> float:
    return math.sqrt(dot(a, a))


def normalize(a: Sequence[float]) -> Vector:
    n = norm(a)
    return [x / n for x in a] if n > 1e-12 else list(a)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    na, nb = norm(a), norm(b)
    if na < 1e-12 or nb < 1e-12:
        return 0.0
    return dot(a, b) / (na * nb)


def zeros(n: int) -> Vector:
    return [0.0] * n


def add_scaled(target: Vector, vec: Sequence[float], scale: float) -> None:
    """target += scale * vec（原地）。长度不一致直接报错，不静默截断。"""
    if len(vec) != len(target):
        raise ValueError(f"向量长度不一致：{len(target)} vs {len(vec)}")
    for i, v in enumerate(vec):
        target[i] += scale * v


def combine(vecs: Iterable[Sequence[float]], weights: Iterable[float]) -> Vector:
    out: Vector = []
    for vec, w in zip(vecs, weights):
        if not out:
            out = [w * v for v in vec]
        else:
            add_scaled(out, vec, w)
    return out


def mean_vector(vecs: Iterable[Sequence[float]]) -> Vector:
    total: Vector = []
    count = 0
    for vec in vecs:
        count += 1
        if not total:
            total = list(vec)
        else:
            add_scaled(total, vec, 1.0)
    return [v / count for v in total] if count else total


def normalize_sparse(d: Dict[K, float]) -> Dict[K, float]:
    n = math.sqrt(sum(v * v for v in d.values()))
    return {k: v / n for k, v in d.items()} if n > 1e-12 else dict(d)


def minmax(values: Iterable[float]) -> Tuple[float, float]:
    lo = hi = None
    for v in values:
        lo = v if lo is None or v < lo else lo
        hi = v if hi is None or v > hi else hi
    return (0.0 if lo is None else lo), (0.0 if hi is None else hi)


def lerp_to_unit(value: float, lo: float, hi: float) -> float:
    return 0.0 if hi - lo < 1e-12 else (value - lo) / (hi - lo)
