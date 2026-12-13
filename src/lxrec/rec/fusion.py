"""三层融合：每层分数归一化后按权重加权，再叠加很小的热度先验。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..linalg import lerp_to_unit, minmax

LAYER_NAMES = ("audio", "tag", "cf")
SPARSE_POSITIVE_LAYERS = ("tag", "cf")


def minmax_unit(scores: Dict[str, float], zero_floor: bool = False) -> Dict[str, float]:
    """将单层分数归一到 [0, 1]。

    - 稀疏正值层（tag / cf）：未命中的候选隐含为 0.0，因此按 [0.0, hi] 缩放，
      避免所有命中项分数相等时（lo == hi > 0）被压成 0.0，也避免最低命中项与未命中项无差别；
    - 稠密余弦层（audio）：按 [lo, hi] 缩放；若所有候选等值且为正，保留 1.0。
    """
    if not scores:
        return {}
    if zero_floor:
        hi = max(scores.values())
        if hi <= 1e-12:
            return {tid: 0.0 for tid in scores}
        return {tid: max(v, 0.0) / hi for tid, v in scores.items()}
    lo, hi = minmax(scores.values())
    if hi - lo < 1e-12:
        val = 1.0 if hi > 1e-12 else 0.0
        return {tid: val for tid in scores}
    return {tid: lerp_to_unit(v, lo, hi) for tid, v in scores.items()}


def fuse(layer_scores: Dict[str, Dict[str, float]], weights: Dict[str, float],
         popularity: Optional[Dict[str, float]] = None, pop_weight: float = 0.0
         ) -> Tuple[Dict[str, float], Dict[str, Dict[str, float]]]:
    """返回 (融合分, {track_id: {层名: 该层贡献}})。

    - 权重为 0、空字典或全零的层自动跳过，其余层的权重重新归一；
    - 音频层覆盖稀疏时（覆盖率 < 50%，例如真实模式仅少数歌算了 CLAP 向量），没有音频向量的候选
      按其余有效层重归一权重，防止已算向量的少数歌曲仅凭“有向量”就碾压整个曲库；
      音频层高覆盖时保留完整三层对齐，避免奖励特征缺失条目；
    - 有热度先验时，层权重合计缩放到 (1 - pop_weight)。
    """
    active = [name for name in LAYER_NAMES
              if float(weights.get(name, 0.0)) > 0
              and layer_scores.get(name)
              and any(abs(v) > 1e-12 for v in layer_scores[name].values())]
    if not active:
        if popularity:
            return dict(popularity), {}
        return {}, {}

    # 保持 [lo, hi] 满量程以匹配 MMR 的相关性/多样性权衡；等值正分（hi == lo > 0）保留 1.0 不归零
    unit = {name: minmax_unit(layer_scores[name], zero_floor=False) for name in active}
    total_w = sum(float(weights[name]) for name in active)
    content_budget = 1.0 - pop_weight if popularity else 1.0
    scaled = {name: float(weights[name]) / total_w * content_budget for name in active}

    ids = set()
    for name in active:
        ids.update(unit[name])

    has_audio = "audio" in active
    audio_coverage = (len(unit["audio"]) / len(ids)) if (has_audio and ids) else 1.0
    sparse_audio = has_audio and audio_coverage < 0.5
    non_audio = [name for name in active if name != "audio"]
    non_audio_w = sum(float(weights[name]) for name in non_audio)
    scaled_no_audio = ({name: float(weights[name]) / non_audio_w * content_budget for name in non_audio}
                       if sparse_audio and non_audio and non_audio_w > 0 else {})

    fused: Dict[str, float] = {}
    parts: Dict[str, Dict[str, float]] = {}
    for tid in ids:
        if sparse_audio and tid not in unit["audio"] and scaled_no_audio:
            contrib = {name: scaled_no_audio[name] * unit[name].get(tid, 0.0) for name in non_audio}
        else:
            contrib = {name: scaled[name] * unit[name].get(tid, 0.0) for name in active}
        value = sum(contrib.values())
        if popularity and pop_weight > 0:
            contrib["popularity"] = pop_weight * popularity.get(tid, 0.0)
            value += contrib["popularity"]
        fused[tid] = value
        parts[tid] = contrib
    return fused, parts
