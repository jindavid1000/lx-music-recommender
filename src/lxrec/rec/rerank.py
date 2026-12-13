"""结果过滤与重排：去重、软/硬排除、最近听过降权、曝光未播微调、同歌手限制、MMR 多样性、可控探索。"""
from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..catalog import Catalog
from ..config import Config
from ..linalg import Vector, dot


@dataclass
class Recommendation:
    """一条推荐结果。recommend_source / strategy_id / rank_position 全程携带，用于推荐归因。"""
    track_id: str
    score: float
    rank: int
    recommend_source: str          # similar / explore
    strategy_id: str
    parts: Dict[str, float] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)

    def to_dict(self, catalog: Catalog) -> Dict[str, Any]:
        track = catalog.get(self.track_id)
        base = {
            "track_id": self.track_id, "rank": self.rank, "score": round(self.score, 4),
            "recommend_source": self.recommend_source, "strategy_id": self.strategy_id,
            "parts": {k: round(v, 4) for k, v in self.parts.items()}, "reasons": self.reasons,
            "title": track.title if track else None,
            "singer": track.artist_name if track else None,
            "album": track.album if track else None,
            "mbid": track.mbid if track else None,
            "tags": list(track.tags) if track else [],
            "genre": track.genre if track else None, "subgenre": track.subgenre if track else None,
            "bpm": track.bpm if track else None, "energy_db": track.energy_db if track else None,
            "origin": track.origin if track else "library",
        }
        return base


@dataclass
class RecContext:
    """用户状态快照（由偏好模型生成，解耦信号模块与推荐模块）。"""
    soft_penalty: Dict[str, float] = field(default_factory=dict)
    hard_excluded: Set[str] = field(default_factory=set)
    recent_plays: Dict[str, float] = field(default_factory=dict)   # track_id -> 上次播放时间
    impressions: Dict[str, float] = field(default_factory=dict)    # track_id -> 曝光次数
    skip_cooldown: Dict[str, float] = field(default_factory=dict)  # track_id -> 短期跳过冷却降权（0~1）

    @classmethod
    def from_pref(cls, pref, cfg: Config, now: float) -> "RecContext":
        hard = set()
        soft = {}
        cooldown = {}
        for tid in sorted(set(pref.exclusion.skip_count) | set(pref.exclusion.dislike_ts)):
            if pref.is_excluded(tid, now):
                hard.add(tid)
            else:
                p = pref.soft_penalty(tid, now)
                if p > 0:
                    soft[tid] = p
        for tid in sorted(pref.exclusion.cooldown_ts):
            if tid in hard or tid in soft:
                continue
            cp = pref.cooldown_penalty(tid, now)
            if cp > 0:
                cooldown[tid] = cp
        recent = {}
        horizon = float(cfg.get("rec.recent_play_penalty_days", 7)) * 86400
        for ev in pref.events:
            if ev.get("type") == "play_end" and ev.get("track_id"):
                recent[ev["track_id"]] = max(recent.get(ev["track_id"], 0.0), float(ev.get("ts") or 0.0))
        recent = {t: ts for t, ts in recent.items() if now - ts <= horizon}
        # 曝光未播：只统计窗口期内的曝光（rec.impression_window_days）。窗口外的旧曝光不再降权，
        # 否则一首歌几个月前被展示过没点，就永远排在后面
        horizon_i = float(cfg.get("rec.impression_window_days", 3)) * 86400
        impressions: Dict[str, float] = {}
        for tid, rec in pref.impressions.items():
            times = rec.get("times")
            fresh = (lambda t: 0.0 <= now - t <= horizon_i)          # 窗口内（不含未来时间戳）
            n = (sum(1 for t in times if fresh(t)) if times is not None
                 else (float(rec.get("count", 0)) if fresh(float(rec.get("ts", 0.0))) else 0.0))
            if n > 0:
                impressions[tid] = float(n)
        return cls(soft, hard, recent, impressions, cooldown)

    @classmethod
    def empty(cls) -> "RecContext":
        return cls()


def apply_context(catalog: Catalog, scores: Dict[str, float], ctx: RecContext, cfg: Config,
                  now: float, exclude: Iterable[str] = ()) -> Dict[str, float]:
    """负反馈/短期冷却降权、最近听过降权、曝光未播微调；硬排除与指定排除直接剔除。"""
    banned = set(ctx.hard_excluded) | set(exclude)
    recent_w = float(cfg.get("rec.recent_play_penalty", 0.5))
    # 曝光未播：需求里的权重（impression_not_played）标明它是“弱负、仅用于排序微调”；实际强度由 rec.impression_floor / impression_tolerance 控制
    impression_floor = float(cfg.get("rec.impression_floor", 0.0))
    tolerance = float(cfg.get("rec.impression_tolerance", 0.10))
    out: Dict[str, float] = {}
    for tid, score in scores.items():
        if tid in banned or not catalog.get(tid):
            continue
        value = score
        penalty = max(ctx.soft_penalty.get(tid, 0.0), ctx.skip_cooldown.get(tid, 0.0))
        if penalty > 0:
            value *= (1.0 - penalty)
        if tid in ctx.recent_plays:
            value *= recent_w
        if tid in ctx.impressions:          # 曝光未播：窗口期内展示过没播 → 在同一分数档内让位给还没展示过的
            value = press_toward_tier_floor(value, impression_floor, tolerance)
        out[tid] = value
    return out


def press_toward_tier_floor(score: float, factor: float, tolerance: float) -> float:
    """把分数压向它所在“分数档”的底部（档位按 (1 − tolerance) 的幂划分；factor = 0 即压到档底）。

    这是“曝光未播仅用于排序微调”的落地方式：降权只在同一档内改变先后——展示过没播的歌会排在
    分数相近、还没展示过的歌后面，但永远不会掉到明显更不相关的档位里。

    为什么不能直接乘一个系数（第一版是 ×0.7 / ×0.4）：同一子流派的候选分数几乎相等，乘一下就把上一批
    整体埋掉，用户每刷新一次看板，最好的那批歌就掉一层。闭环仿真里这种“埋”会把累计召回刷高
    （每步往排名更深处扫一批），但每张列表的留出命中率低 37%——那是指标假象，不是推荐变好了。
    覆盖与探索由 ε 探索位和惊喜位负责，曝光降权只负责“换一批同样相关的歌”。
    """
    if score <= 0.0 or tolerance <= 0.0 or tolerance >= 1.0:
        return score * factor
    base = 1.0 - tolerance
    k = math.floor(math.log(score) / math.log(base))
    floor = base ** (k + 1)
    return floor + (score - floor) * factor


def mmr_select(order: Sequence[str], scores: Dict[str, float], vectors: Dict[str, Vector],
               catalog: Catalog, lam: float, artist_max: int, max_consecutive: int,
               n: int) -> List[str]:
    """MMR 贪心：λ·相关性 − (1−λ)·与已选集合的最大相似度；同时限制同一艺人的数量与连续出现。

    用惰性求值加速：max_sim 只会随选择进行而增大，所以“用过期 max_sim 算出的效用”是上界；
    只有上界最高的候选才需要精确重算，其余不必每步全量更新。结果与逐步精确贪心完全一致。
    """
    import heapq

    unit: Dict[str, Vector] = {}
    for tid in order:
        v = vectors.get(tid)
        if v is not None:
            nv = math.sqrt(dot(v, v))
            unit[tid] = [x / nv for x in v] if nv > 1e-12 else list(v)

    def upper_bound(tid: str) -> float:
        return lam * scores[tid] - (1.0 - lam) * max_sim[tid]

    max_sim: Dict[str, float] = {tid: 0.0 for tid in order}
    heap = [(-upper_bound(tid), i, tid) for i, tid in enumerate(order)]
    heapq.heapify(heap)
    artist_counts: Counter = Counter()
    selected: List[str] = []

    def refresh(tid: str) -> None:
        v = unit.get(tid)
        best = 0.0
        for s in selected:
            sv = unit.get(s)
            if v is not None and sv is not None:
                best = max(best, dot(v, sv))
        max_sim[tid] = best

    while heap and len(selected) < n:
        parked: List[Tuple[str, int]] = []      # 因“同艺人不能连续”暂缓的候选
        chosen = None
        while heap:
            _neg_ub, order_idx, cand = heapq.heappop(heap)
            track = catalog.get(cand)
            if track is None or artist_counts[track.artist_id] >= artist_max:
                continue                        # 艺人额度已满：之后也不会再满足，直接丢弃
            refresh(cand)
            util = upper_bound(cand)
            if heap and util < -heap[0][0] - 1e-15:
                heapq.heappush(heap, (-util, order_idx, cand))   # 还轮不到它
                continue
            last_artist = catalog.get(selected[-1]).artist_id if selected else None
            if track.artist_id == last_artist and max_consecutive < 2 and (heap or parked):
                parked.append((cand, order_idx))    # 同一艺人不连续出现；本轮先让给别的候选
                continue
            chosen = cand
            break
        for cand, order_idx in parked:
            heapq.heappush(heap, (-upper_bound(cand), order_idx, cand))
        if chosen is None:
            break
        selected.append(chosen)
        artist_counts[catalog.get(chosen).artist_id] += 1
    # 只剩同一艺人时不限数量补齐
    if len(selected) < n:
        left = [t for t in order if t not in set(selected) and catalog.get(t)]
        left.sort(key=lambda t: -scores[t])
        selected.extend(left[: n - len(selected)])
    return selected


def rerank(catalog: Catalog, scores: Dict[str, float], n: int, cfg: Config, ctx: Optional[RecContext] = None,
           vectors: Optional[Dict[str, Vector]] = None, rng: Optional[random.Random] = None,
           exclude: Iterable[str] = (), now: float = 0.0, strategy_id: str = "similar",
           epsilon: Optional[float] = None,
           priority: Optional[Sequence[Tuple[str, str]]] = None) -> List[Recommendation]:
    """完整的过滤与重排流程。返回的每条结果都带归因字段。"""
    ctx = ctx or RecContext.empty()
    rng = rng or random.Random()
    scores = apply_context(catalog, scores, ctx, cfg, now, exclude)
    if not scores:
        return []
    # 并列一律按 track_id 定先后：让位到档底的歌分数完全相同，如果靠“谁先出现在字典里”定顺序，
    # 结果就会随进程的哈希种子变化（tests/test_reproducibility.py）
    order = sorted(scores, key=lambda t: (-scores[t], t))
    pool = order[: int(cfg.get("rec.candidate_pool", 300))]
    vectors = vectors or {}
    lam = float(cfg.get("rec.mmr_lambda", 0.7))
    eps = float(cfg.get("rec.exploration.epsilon", 0.1)) if epsilon is None else float(epsilon)
    n_explore = min(int(round(n * eps)), max(n - 1, 0))

    main = mmr_select(pool, scores, vectors, catalog, lam,
                      int(cfg.get("rec.same_artist_max", 2)),
                      int(cfg.get("rec.max_consecutive_same_artist", 1)), n - n_explore)
    result = [Recommendation(tid, scores[tid], 0, "similar", strategy_id) for tid in main]

    # 可控探索（两类来源，合起来不超过 epsilon 的预算）：
    #   1) 协同子流派图给出的跨流派候选（“听 X 的人也在听 Y”）→ 惊喜度；
    #      在候选里按融合分**加权随机**取，保证同一输入多次请求不会每次完全一样；
    #   2) 其余从排序靠后的候选里随机取 → 防止推荐越推越窄。
    if n_explore > 0:
        start = int(cfg.get("rec.exploration.explore_rank_min", 30))
        ratio = float(cfg.get("rec.serendipity.ratio", 0.1))
        quota = min(n_explore, int(round(n * ratio))) if ratio > 0 else 0    # ratio=0 即关闭惊喜位
        counts = Counter(catalog.get(t).artist_id for t in main)
        chosen = set(main)
        artist_max = int(cfg.get("rec.same_artist_max", 2))
        pool_s = [(tid, note) for tid, note in (priority or [])
                  if tid in scores and tid not in chosen and catalog.get(tid)]
        while quota > 0 and pool_s:
            roll = rng.random() * sum(max(scores[t], 1e-6) for t, _ in pool_s)
            idx = 0
            for i, (tid, _note) in enumerate(pool_s):
                roll -= max(scores[tid], 1e-6)
                if roll <= 0:
                    idx = i
                    break
            tid, note = pool_s.pop(idx)
            artist = catalog.get(tid).artist_id
            if counts[artist] >= artist_max:
                continue
            counts[artist] += 1
            chosen.add(tid)
            quota -= 1
            result.append(Recommendation(tid, scores[tid], 0, "explore", f"serendipity[{note}]"))
        candidates = [t for t in pool[start:] if t not in chosen]
        rng.shuffle(candidates)
        for tid in candidates:
            if len(result) >= n:
                break
            artist = catalog.get(tid).artist_id
            if counts[artist] >= artist_max:
                continue
            counts[artist] += 1
            result.append(Recommendation(tid, scores[tid], 0, "explore", f"explore(eps={eps:g})"))
    for i, rec in enumerate(result, start=1):
        rec.rank = i
    return result
