"""结果过滤与重排：去重、软/硬排除、最近听过降权、曝光未播微调、同歌手限制（含合作曲合并计数）、MMR 多样性、可控探索与自定义推荐配方（MixProfile）。"""
from __future__ import annotations

import math
import random
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..catalog import Catalog, Track, normalize_key, to_simplified
from ..config import Config
from ..linalg import Vector, dot

_ARTIST_SPLIT_RX = re.compile(r"\s*(?:、|&|;|；|/|，|,|\||×|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*", re.I)
_TITLE_FEAT_RX = re.compile(r"[\(\[（【]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^)\]）】]+)[\)\]）】]", re.I)


MIX_PRESETS: Dict[str, Dict[str, Any]] = {
    "balanced": {
        "label": "日常均衡",
        "discover_ratio": 0.70,
        "max_per_artist": 2,
        "new_artist_ratio": 0.40,
        "explore_ratio": 0.20,
    },
    "less_familiar": {
        "label": "少推熟人",
        "discover_ratio": 0.80,
        "max_per_artist": 1,
        "new_artist_ratio": 0.65,
        "explore_ratio": 0.25,
    },
    "fresh": {
        "label": "大胆挖新",
        "discover_ratio": 0.90,
        "max_per_artist": 1,
        "new_artist_ratio": 0.75,
        "explore_ratio": 0.35,
    },
    "nostalgia": {
        "label": "曲库怀旧",
        "discover_ratio": 0.20,
        "max_per_artist": 2,
        "new_artist_ratio": 0.10,
        "explore_ratio": 0.10,
    },
}


def _clamp_float(val: Any, lo: float, hi: float, name: str) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是数值：{val!r}") from exc
    if math.isnan(num) or math.isinf(num):
        raise ValueError(f"{name} 不能是 NaN/Inf")
    return round(max(lo, min(hi, num)), 3)


def _clamp_int(val: Any, lo: int, hi: int, name: str) -> int:
    try:
        num = int(round(float(val)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数：{val!r}") from exc
    return max(lo, min(hi, num))


@dataclass
class MixProfile:
    """可持久化自定义推荐配方：控制新旧歌比例、同歌手上限、陌生歌手占比与跨风格探索度。"""
    discover_ratio: float = 0.70     # 0.0–1.0（库外发现新歌占比；1.0=纯发现，0.0=纯曲库）
    max_per_artist: int = 2          # 1–5（单批同一歌手上限，合作曲按拆分后歌手合并计数）
    new_artist_ratio: float = 0.40   # 0.0–1.0（陌生歌手硬性席位占比）
    explore_ratio: float = 0.20      # 0.0–0.5（跨子流派探索/惊喜位占比）

    def __post_init__(self) -> None:
        self.discover_ratio = _clamp_float(self.discover_ratio, 0.0, 1.0, "discover_ratio")
        self.max_per_artist = _clamp_int(self.max_per_artist, 1, 5, "max_per_artist")
        self.new_artist_ratio = _clamp_float(self.new_artist_ratio, 0.0, 1.0, "new_artist_ratio")
        self.explore_ratio = _clamp_float(self.explore_ratio, 0.0, 0.5, "explore_ratio")

    @property
    def preset(self) -> str:
        for name, spec in MIX_PRESETS.items():
            if (
                abs(self.discover_ratio - float(spec["discover_ratio"])) <= 1e-3
                and int(self.max_per_artist) == int(spec["max_per_artist"])
                and abs(self.new_artist_ratio - float(spec["new_artist_ratio"])) <= 1e-3
                and abs(self.explore_ratio - float(spec["explore_ratio"])) <= 1e-3
            ):
                return name
        return "custom"

    @property
    def preset_label(self) -> str:
        p = self.preset
        return str(MIX_PRESETS[p]["label"]) if p in MIX_PRESETS else "自定义"

    def signature(self) -> str:
        return f"{self.discover_ratio:.3f}|{self.max_per_artist}|{self.new_artist_ratio:.3f}|{self.explore_ratio:.3f}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "preset": self.preset,
            "preset_label": self.preset_label,
            "discover_ratio": round(self.discover_ratio, 2),
            "max_per_artist": int(self.max_per_artist),
            "new_artist_ratio": round(self.new_artist_ratio, 2),
            "explore_ratio": round(self.explore_ratio, 2),
        }

    @classmethod
    def from_preset(cls, name: str) -> "MixProfile":
        key = str(name or "").strip().lower()
        if key not in MIX_PRESETS:
            raise ValueError(f"未知配方预设：{name!r}，可选：{', '.join(MIX_PRESETS.keys())}")
        spec = MIX_PRESETS[key]
        return cls(
            discover_ratio=spec["discover_ratio"],
            max_per_artist=spec["max_per_artist"],
            new_artist_ratio=spec["new_artist_ratio"],
            explore_ratio=spec["explore_ratio"],
        )

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]], base: Optional["MixProfile"] = None) -> "MixProfile":
        cur = base if base is not None else cls()
        if not isinstance(data, dict):
            return cls(cur.discover_ratio, cur.max_per_artist, cur.new_artist_ratio, cur.explore_ratio)
        if data.get("reset"):
            cur = cls.from_preset("balanced")
        elif data.get("preset") not in (None, "", "custom"):
            cur = cls.from_preset(str(data["preset"]))
        return cls(
            discover_ratio=data["discover_ratio"] if data.get("discover_ratio") is not None else cur.discover_ratio,
            max_per_artist=data["max_per_artist"] if data.get("max_per_artist") is not None else cur.max_per_artist,
            new_artist_ratio=data["new_artist_ratio"] if data.get("new_artist_ratio") is not None else cur.new_artist_ratio,
            explore_ratio=data["explore_ratio"] if data.get("explore_ratio") is not None else cur.explore_ratio,
        )


def split_artist_keys(singer: str) -> List[str]:
    """拆分合作艺人并归一化（繁简统一、去标点小写），如 '林俊杰、蔡卓妍' -> ['林俊杰', '蔡卓妍']。"""
    text = to_simplified(singer or "").strip()
    if not text:
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for part in _ARTIST_SPLIT_RX.split(text):
        key = normalize_key(part)
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def track_artist_keys(track: Optional[Track]) -> Tuple[str, ...]:
    """提取曲目涉及的全部归一化艺人键（含多艺人合作串与标题中的 feat./with 嘉宾）。"""
    if track is None:
        return ()
    keys = split_artist_keys(track.artist_name)
    seen = set(keys)
    for m in _TITLE_FEAT_RX.finditer(track.title or ""):
        for k in split_artist_keys(m.group(1)):
            if k not in seen:
                seen.add(k)
                keys.append(k)
    if not keys and track.artist_id:
        keys.append(normalize_key(track.artist_id) or str(track.artist_id))
    return tuple(keys)


def familiar_artists_from(catalog: Catalog, pref: Any = None) -> Set[str]:
    """识别「熟悉歌手集合」：用户曲库已有艺人（非合成库） + 历史有 like/playlist_add/listen_complete 正向记录的艺人。"""
    familiar: Set[str] = set()
    synthetic = bool(catalog.meta.get("synthetic", False))
    if not synthetic:
        for tr in catalog.tracks.values():
            if tr.origin != "discover":
                familiar.update(track_artist_keys(tr))
    if pref is not None:
        pos_tids = getattr(pref, "positive_tracks", None)
        if pos_tids is not None:
            for tid in pos_tids:
                tr = catalog.get(str(tid))
                if tr is not None:
                    familiar.update(track_artist_keys(tr))
        else:
            for ev in getattr(pref, "events", ()) or ():
                et = ev.get("type")
                tid = str(ev.get("track_id") or "")
                if not tid:
                    continue
                if et in ("like", "playlist_add"):
                    tr = catalog.get(tid)
                    if tr is not None:
                        familiar.update(track_artist_keys(tr))
                elif et == "play_end":
                    dur = float(ev.get("duration") or 0.0)
                    listened = float(ev.get("listened") or 0.0)
                    if dur > 0 and listened >= 30.0 and listened / dur >= 0.9:
                        tr = catalog.get(tid)
                        if tr is not None:
                            familiar.update(track_artist_keys(tr))
    return familiar


def is_new_artist_track(track: Optional[Track], familiar_artists: Set[str]) -> bool:
    """只要曲目任一主/合作艺人属于熟悉歌手即视为熟人曲，全部不在熟悉集合中才是陌生歌手新面孔。"""
    keys = track_artist_keys(track)
    return bool(keys) and not any(k in familiar_artists for k in keys)


def artist_display_map(track: Optional[Track]) -> Dict[str, str]:
    """歌手归一化键 → 展示名：合作曲按参与歌手逐个映射并保留原始写法（含标题里的 feat./with 嘉宾），
    供看板「最近已播歌手」、滚动窗口统计与配方分布统计使用；每个键只映射到自己，绝不会把嘉宾算到主打歌手头上。"""
    if track is None:
        return {}
    out: Dict[str, str] = {}
    for part in _ARTIST_SPLIT_RX.split(track.artist_name or ""):
        part = part.strip()
        key = normalize_key(to_simplified(part))
        if key and part:
            out.setdefault(key, part)
    for m in _TITLE_FEAT_RX.finditer(track.title or ""):
        for part in _ARTIST_SPLIT_RX.split(m.group(1)):
            part = part.strip()
            key = normalize_key(to_simplified(part))
            if key and part:
                out.setdefault(key, part)
    return out


@dataclass
class ArtistWindow:
    """跨刷新生效的「同歌手滚动窗口」约束（由 Auto-DJ 维护的已播 / 已预排序列生成）。

    seed_counts：滚动窗口内各歌手（归一化键，合作曲拆分计数）已出现次数，与本次新生成的队列合计不得超过
    配方的 max_per_artist（即「最近 N 首已播 + 已预排 + 当前队列内同一歌手不超过配方上限」）；
    head_banned：刚交付 / 刚播完、处于冷却中的歌手，候选充足时不得出现在新生成队列的第 1 首。
    """
    seed_counts: Dict[str, int] = field(default_factory=dict)
    head_banned: Set[str] = field(default_factory=set)


def summarize_mix(
    rows: Sequence[Dict[str, Any]],
    catalog: Catalog,
    familiar_artists: Set[str],
) -> Dict[str, Any]:
    """统计一批推荐列表的真实配比分布（新旧歌、陌生歌手、唯一歌手数、单歌手最高出现次数）。"""
    total = len(rows)
    discover = 0
    explore = 0
    new_artists = 0
    artist_counts: Counter = Counter()
    artist_display: Dict[str, str] = {}
    primary_artists: Set[str] = set()

    for row in rows:
        tid = str(row.get("track_id") or "")
        tr = catalog.get(tid)
        origin = tr.origin if tr is not None else str(row.get("origin") or "library")
        if origin == "discover":
            discover += 1
        if row.get("recommend_source") == "explore":
            explore += 1
        if tr is not None:
            if is_new_artist_track(tr, familiar_artists):
                new_artists += 1
            keys = track_artist_keys(tr)
            names = artist_display_map(tr)
            for k in keys:
                artist_counts[k] += 1
                if k not in artist_display:
                    artist_display[k] = names.get(k, k)
            if keys:
                primary_artists.add(keys[0])
        else:
            singer = str(row.get("singer") or "")
            keys = tuple(split_artist_keys(singer))
            if keys and not any(k in familiar_artists for k in keys):
                new_artists += 1
            for k in keys:
                artist_counts[k] += 1
                artist_display.setdefault(k, singer or k)
            if keys:
                primary_artists.add(keys[0])

    top_key, max_cnt = ("", 0)
    if artist_counts:
        top_key, max_cnt = max(artist_counts.items(), key=lambda kv: (kv[1], kv[0]))
    return {
        "total": total,
        "discover": discover,
        "library": total - discover,
        "new_artists": new_artists,
        "familiar_artists": total - new_artists,
        "explore": explore,
        "unique_artists": len(primary_artists),
        "max_artist_count": int(max_cnt),
        "top_artist": artist_display.get(top_key, "") if max_cnt > 0 else "",
    }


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


def _round_half_up(x: float) -> int:
    return int(math.floor(float(x) + 0.5))


def _interleave_recs(
    main_recs: List[Recommendation],
    explore_recs: List[Recommendation],
    catalog: Catalog,
    max_consecutive: int,
    prefer_discover_first: bool = True,
    head_banned: Optional[Set[str]] = None,
) -> List[Recommendation]:
    """将主推荐与探索位平滑编排：按新旧歌占比自然交替（高新歌配方由发现新歌领衔、怀旧配方由曲库领衔）、避免同歌手相邻、探索位均匀穿插。

    head_banned：处于冷却中的歌手（刚交付 / 刚播完）；第 1 首在候选允许时避开他们，避免「上一首刚是他、下一首又是他」。"""
    disc_pool = sorted(
        [r for r in main_recs if catalog.get(r.track_id) is not None and catalog.get(r.track_id).origin == "discover"],
        key=lambda r: (-r.score, r.track_id),
    )
    lib_pool = sorted(
        [r for r in main_recs if catalog.get(r.track_id) is None or catalog.get(r.track_id).origin != "discover"],
        key=lambda r: (-r.score, r.track_id),
    )

    ordered_main: List[Recommendation] = []
    last_keys: Set[str] = set()
    first_pick = True

    def pop_best_non_consecutive(pool: List[Recommendation]) -> Optional[Recommendation]:
        nonlocal first_pick
        if not pool:
            return None
        pick_idx = 0
        avoid: Set[str] = set()
        if first_pick and head_banned:
            avoid |= set(head_banned)             # 队首冷却：刚交付 / 刚播完的歌手不领衔
        if max_consecutive < 2 and last_keys:
            avoid |= last_keys
        if avoid:
            for i, rec in enumerate(pool):
                ks = set(track_artist_keys(catalog.get(rec.track_id)))
                if not (ks & avoid):
                    pick_idx = i
                    break
        first_pick = False
        return pool.pop(pick_idx)

    if disc_pool and lib_pool:
        total_m = len(disc_pool) + len(lib_pool)
        target_d_share = len(disc_pool) / float(total_m)
        picked_d = 0
        picked_l = 0
        while disc_pool or lib_pool:
            if not disc_pool:
                chosen = pop_best_non_consecutive(lib_pool)
                picked_l += 1
            elif not lib_pool:
                chosen = pop_best_non_consecutive(disc_pool)
                picked_d += 1
            else:
                if picked_d == 0 and picked_l == 0:
                    want_d = prefer_discover_first
                else:
                    # 追踪比例误差：哪一侧落后于目标占比就优先取哪一侧
                    want_d = (picked_d / float(picked_d + picked_l)) < target_d_share
                if want_d:
                    chosen = pop_best_non_consecutive(disc_pool)
                    picked_d += 1
                else:
                    chosen = pop_best_non_consecutive(lib_pool)
                    picked_l += 1
            if chosen is None:
                break
            ordered_main.append(chosen)
            last_keys = set(track_artist_keys(catalog.get(chosen.track_id)))
    else:
        remaining = disc_pool or lib_pool
        while remaining:
            chosen = pop_best_non_consecutive(remaining)
            if chosen is None:
                break
            ordered_main.append(chosen)
            last_keys = set(track_artist_keys(catalog.get(chosen.track_id)))

    if not explore_recs:
        return ordered_main
    if not ordered_main:
        return list(explore_recs)

    total = len(ordered_main) + len(explore_recs)
    # 保证第 1 首为高置信主推荐；其余探索位按步长均匀穿插在队列中后段
    slots: List[Optional[Recommendation]] = [None] * total
    n_exp = len(explore_recs)
    step = (total - 1) / float(n_exp)
    exp_positions: List[int] = []
    used: Set[int] = set()
    for i in range(n_exp):
        pos = min(total - 1, max(1, _round_half_up(1 + (i + 1) * step - 0.5)))
        while pos in used and pos > 1:
            pos -= 1
        while pos in used and pos < total - 1:
            pos += 1
        used.add(pos)
        exp_positions.append(pos)
    exp_positions.sort()

    for pos, erec in zip(exp_positions, explore_recs):
        slots[pos] = erec
    m_iter = iter(ordered_main)
    for idx in range(total):
        if slots[idx] is None:
            slots[idx] = next(m_iter)
    return [r for r in slots if r is not None]


def _rerank_with_mix(
    catalog: Catalog,
    scores: Dict[str, float],
    n: int,
    cfg: Config,
    vectors: Dict[str, Vector],
    rng: random.Random,
    strategy_id: str,
    priority: Optional[Sequence[Tuple[str, str]]],
    mix: MixProfile,
    familiar_artists: Set[str],
    scope: str,
    existing_ids: Sequence[str],
    artist_window: Optional[ArtistWindow] = None,
) -> List[Recommendation]:
    """按 MixProfile 配额重排：精确分配新旧歌比例、陌生歌手硬席位、跨子流派探索位，且全批严守同歌手上限（含合作曲）。

    传入 artist_window 时同歌手上限从「单批」扩展到「滚动窗口」：窗口内已播 / 已预排的歌手计数先于本批占位，
    本批新选曲目与窗口合计不得超过 max_per_artist；若因此候选不足以填满本批（小曲库 / 单歌手占比极高），
    再放宽窗口计数补齐（仍严守单批上限），绝不留空位。"""
    order = sorted(scores, key=lambda t: (-scores[t], t))
    cap_pool = int(cfg.get("rec.candidate_pool", 300))
    lam = float(cfg.get("rec.mmr_lambda", 0.7))
    max_consec = int(cfg.get("rec.max_consecutive_same_artist", 1))
    artist_max = int(mix.max_per_artist)
    window_counts: Counter = Counter(dict(artist_window.seed_counts) if artist_window is not None else {})
    head_banned: Set[str] = set(artist_window.head_banned) if artist_window is not None else set()
    strict_window = bool(window_counts)

    # 预计算艺人键、来源与陌生歌手标记
    akeys: Dict[str, Tuple[str, ...]] = {}
    is_disc: Dict[str, bool] = {}
    is_new: Dict[str, bool] = {}
    disc_new: List[str] = []
    disc_all: List[str] = []
    lib_new: List[str] = []
    lib_all: List[str] = []

    for tid in order:
        tr = catalog.get(tid)
        if tr is None:
            continue
        ks = track_artist_keys(tr)
        akeys[tid] = ks
        d = (tr.origin == "discover")
        nw = bool(ks) and not any(k in familiar_artists for k in ks)
        is_disc[tid] = d
        is_new[tid] = nw
        if d:
            if len(disc_all) < cap_pool:
                disc_all.append(tid)
            if nw and len(disc_new) < cap_pool:
                disc_new.append(tid)
        else:
            if len(lib_all) < cap_pool:
                lib_all.append(tid)
            if nw and len(lib_new) < cap_pool:
                lib_new.append(tid)

    # 预归一化 MMR 向量（覆盖全部入池曲目及已有曲目）
    unit: Dict[str, Vector] = {}
    for tid in list(existing_ids) + disc_all + lib_all:
        if tid in unit:
            continue
        v = vectors.get(tid)
        if v is not None:
            nv = math.sqrt(dot(v, v))
            unit[tid] = [x / nv for x in v] if nv > 1e-12 else list(v)

    # 从已有队列条目预置计数（保障 RecQueue.refill 补位同样严守整批配比与同歌手上限）
    artist_counts: Counter = Counter()
    existing_disc = 0
    existing_lib = 0
    existing_new = 0
    selected_vecs: List[str] = []
    for etid in existing_ids:
        et = catalog.get(etid)
        if et is None:
            continue
        for ak in track_artist_keys(et):
            artist_counts[ak] += 1
        if et.origin == "discover":
            existing_disc += 1
        else:
            existing_lib += 1
        if is_new_artist_track(et, familiar_artists):
            existing_new += 1
        selected_vecs.append(etid)

    total_n = len(existing_ids) + n
    eff_disc = 1.0 if scope == "discover" else (0.0 if scope == "library" else float(mix.discover_ratio))
    total_disc_target = _round_half_up(total_n * eff_disc)
    total_lib_target = total_n - total_disc_target
    total_new_target = _round_half_up(total_n * float(mix.new_artist_ratio))

    want_disc = max(0, min(n, total_disc_target - existing_disc))
    want_lib = max(0, min(n - want_disc, total_lib_target - existing_lib))
    if want_disc + want_lib < n:
        rem = n - (want_disc + want_lib)
        if eff_disc >= 0.5:
            want_disc += rem
        else:
            want_lib += rem
    want_new = max(0, min(n, total_new_target - existing_new))
    n_explore = min(_round_half_up(n * float(mix.explore_ratio)), max(n - 1, 0)) if (mix.explore_ratio > 0 and n > 1) else 0

    chosen: Set[str] = set()
    main_recs: List[Recommendation] = []
    explore_recs: List[Recommendation] = []

    def can_take(tid: str) -> bool:
        if tid in chosen:
            return False
        ks = akeys.get(tid)
        if not ks:
            return True
        if any(artist_counts[k] >= artist_max for k in ks):
            return False                               # 单批上限（含已在队列里的曲目）
        if strict_window and any(window_counts[k] + artist_counts[k] >= artist_max for k in ks):
            return False                               # 滚动窗口 + 本批合计不超过配方上限
        return True

    def commit(tid: str, rec: Recommendation, is_exp: bool = False) -> None:
        chosen.add(tid)
        selected_vecs.append(tid)
        for k in akeys.get(tid, ()):
            artist_counts[k] += 1
        if is_exp:
            explore_recs.append(rec)
        else:
            main_recs.append(rec)

    def pick_mmr(pool: Sequence[str]) -> Optional[str]:
        best_tid: Optional[str] = None
        best_key: Optional[Tuple[float, float, str]] = None
        for tid in pool:
            if not can_take(tid):
                continue
            v = unit.get(tid)
            ms = 0.0
            if v is not None:
                for s in selected_vecs:
                    sv = unit.get(s)
                    if sv is not None:
                        sim = dot(v, sv)
                        if sim > ms:
                            ms = sim
            util = lam * scores[tid] - (1.0 - lam) * ms
            key = (util, scores[tid], "")
            if best_tid is None or (util > best_key[0] + 1e-12) or (
                abs(util - best_key[0]) <= 1e-12 and (scores[tid] > best_key[1] + 1e-12 or (abs(scores[tid] - best_key[1]) <= 1e-12 and tid < best_tid))
            ):
                best_tid = tid
                best_key = key
        return best_tid

    # 探索位优先从发现池配额中划拨（若发现池配额不足则落到曲库池）
    exp_disc_quota = min(n_explore, want_disc)
    exp_lib_quota = n_explore - exp_disc_quota
    main_disc_quota = want_disc - exp_disc_quota
    main_lib_quota = want_lib - exp_lib_quota

    rem_new = want_new
    rem_disc_main = main_disc_quota
    rem_lib_main = main_lib_quota

    # 阶段 1：主推荐中的陌生歌手硬席位（发现池优先，其次曲库池）
    while rem_new > 0 and rem_disc_main > 0:
        tid = pick_mmr(disc_new)
        if tid is None:
            break
        commit(tid, Recommendation(tid, scores[tid], 0, "similar", strategy_id))
        rem_new -= 1
        rem_disc_main -= 1

    while rem_new > 0 and rem_lib_main > 0:
        tid = pick_mmr(lib_new)
        if tid is None:
            break
        commit(tid, Recommendation(tid, scores[tid], 0, "similar", strategy_id))
        rem_new -= 1
        rem_lib_main -= 1

    # 阶段 2：补足主推荐的发现池与曲库池剩余席位（高分优先，顺带自然消耗 rem_new）
    while rem_disc_main > 0:
        tid = pick_mmr(disc_all)
        if tid is None:
            break
        commit(tid, Recommendation(tid, scores[tid], 0, "similar", strategy_id))
        rem_disc_main -= 1
        if is_new.get(tid) and rem_new > 0:
            rem_new -= 1

    while rem_lib_main > 0:
        tid = pick_mmr(lib_all)
        if tid is None:
            break
        commit(tid, Recommendation(tid, scores[tid], 0, "similar", strategy_id))
        rem_lib_main -= 1
        if is_new.get(tid) and rem_new > 0:
            rem_new -= 1

    # 阶段 3：跨子流派探索位（按 explore_ratio 分配，同时兼顾剩余陌生歌手配额与发现/曲库配额）
    if n_explore > 0:
        sub_counts = Counter(
            (catalog.get(r.track_id).subgenre or catalog.get(r.track_id).genre or "")
            for r in main_recs if catalog.get(r.track_id) is not None
        )
        dominant_subs = {s for s, _ in sub_counts.most_common(1) if s}
        start = int(cfg.get("rec.exploration.explore_rank_min", 30))
        prio_list = [(tid, note) for tid, note in (priority or []) if tid in scores and catalog.get(tid)]

        def pick_explore_from(pool: Sequence[str]) -> Optional[Tuple[str, str]]:
            # 3a) 若有协同惊喜候选且在当前子池内，优先按分加权抽取
            pool_set = set(pool)
            prio_cands = [(tid, note) for tid, note in prio_list if tid in pool_set and can_take(tid)]
            if prio_cands:
                total_w = sum(max(scores[t], 1e-6) for t, _ in prio_cands)
                roll = rng.random() * total_w
                for tid, note in prio_cands:
                    roll -= max(scores[tid], 1e-6)
                    if roll <= 0:
                        return tid, f"serendipity[{note}]"
                return prio_cands[-1][0], f"serendipity[{prio_cands[-1][1]}]"

            # 3b) 真实模式无 CF 时：优先从“非主推荐高频子流派”的跨风格高分候选中按分加权抽取
            cross = [
                tid for tid in pool
                if can_take(tid)
                and (catalog.get(tid).subgenre or catalog.get(tid).genre or "") not in dominant_subs
            ]
            if cross:
                window = cross[: min(len(cross), 48)]
                total_w = sum(max(scores[t], 1e-6) for t in window)
                roll = rng.random() * total_w
                for tid in window:
                    roll -= max(scores[tid], 1e-6)
                    if roll <= 0:
                        sub = catalog.get(tid).subgenre or catalog.get(tid).genre or "跨风格"
                        return tid, f"explore_cross[{sub}]"
                tid = window[-1]
                sub = catalog.get(tid).subgenre or catalog.get(tid).genre or "跨风格"
                return tid, f"explore_cross[{sub}]"

            # 3c) 同子流派兜底：从排序靠后的深度候选中随机抽取
            deep = [tid for tid in pool[min(start, len(pool) // 2):] if can_take(tid)]
            if not deep:
                deep = [tid for tid in pool if can_take(tid)]
            if not deep:
                return None
            return rng.choice(deep), f"explore(mix={mix.explore_ratio:g})"

        for origin_need, primary_pool, new_pool in (
            (exp_disc_quota, disc_all, disc_new),
            (exp_lib_quota, lib_all, lib_new),
        ):
            left_e = origin_need
            while left_e > 0:
                picked = pick_explore_from(new_pool) if rem_new > 0 else None
                if picked is None:
                    picked = pick_explore_from(primary_pool)
                if picked is None:
                    break
                tid, strat = picked
                commit(tid, Recommendation(tid, scores[tid], 0, "explore", strat), is_exp=True)
                left_e -= 1
                if is_new.get(tid) and rem_new > 0:
                    rem_new -= 1

    def fill_from_pools() -> None:
        """按新旧歌占比从两池补位（陌生歌手剩余配额优先），直到填满本批或候选耗尽。"""
        nonlocal rem_new
        while len(main_recs) + len(explore_recs) < n:
            tid = None
            if rem_new > 0:
                tid = pick_mmr(disc_new) or pick_mmr(lib_new)
            if tid is None:
                pools = (disc_all, lib_all) if eff_disc >= 0.5 else (lib_all, disc_all)
                for p in pools:
                    tid = pick_mmr(p)
                    if tid is not None:
                        break
            if tid is None:
                break
            commit(tid, Recommendation(tid, scores[tid], 0, "similar", strategy_id))
            if is_new.get(tid) and rem_new > 0:
                rem_new -= 1

    # 阶段 4：某池候选不足时由另一池自然补齐，绝不空位（仍严格遵守 max_per_artist 与滚动窗口）
    fill_from_pools()

    # 阶段 5：滚动窗口约束下候选不足以填满本批（小曲库 / 单歌手占比极高）→ 放宽窗口计数补齐，
    # 仍严守单批上限，保证队列不留空位（队首冷却仍在编排阶段尽量生效）
    if strict_window and len(main_recs) + len(explore_recs) < n:
        strict_window = False
        fill_from_pools()

    result = _interleave_recs(
        main_recs, explore_recs, catalog, max_consec, prefer_discover_first=(eff_disc >= 0.5),
        head_banned=head_banned or None,
    )
    for i, rec in enumerate(result, start=1):
        rec.rank = i
    return result


def rerank(catalog: Catalog, scores: Dict[str, float], n: int, cfg: Config, ctx: Optional[RecContext] = None,
           vectors: Optional[Dict[str, Vector]] = None, rng: Optional[random.Random] = None,
           exclude: Iterable[str] = (), now: float = 0.0, strategy_id: str = "similar",
           epsilon: Optional[float] = None,
           priority: Optional[Sequence[Tuple[str, str]]] = None,
           mix: Optional[MixProfile] = None,
           familiar_artists: Optional[Set[str]] = None,
           scope: str = "mixed",
           existing_ids: Sequence[str] = (),
           artist_window: Optional[ArtistWindow] = None) -> List[Recommendation]:
    """完整的过滤与重排流程。未传 mix 时保持经典重排路径（离线评测零回退）；传入 mix 时启用精确配方重排，
    再传入 artist_window 时同歌手上限 / 队首冷却扩展到「已播 + 已预排」滚动窗口。"""
    ctx = ctx or RecContext.empty()
    rng = rng or random.Random()
    scores = apply_context(catalog, scores, ctx, cfg, now, exclude)
    if not scores:
        return []
    if mix is not None:
        return _rerank_with_mix(
            catalog, scores, n, cfg, vectors or {}, rng, strategy_id, priority,
            mix, set(familiar_artists or ()), scope, existing_ids, artist_window,
        )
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
