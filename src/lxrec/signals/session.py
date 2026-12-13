"""会话聚合、时间衰减、饱和保护、软/硬排除与用户偏好向量。

流程（与需求文档“会话聚合 / 衰减与饱和”一致）：
1. 事件按时间排序，相邻事件间隔 > gap_minutes 视为新会话；
2. 每个会话内：正负分离累计 → 单曲 → 单艺人 → 单流派 三级正向饱和上限；
3. 每条信号按时间衰减（半衰期 half_life_days）加权；衰减在每次重建时按“当前时间”计算；
4. 负向信号单独累计，进入软排除；同一首被跳过 ≥ hard_skip_count 次升级为硬排除；
5. 各会话分别得到偏好向量，再做带权合并为长期偏好；最近一个会话单独保留作为“情境”向量。

注意：会话缓存里存的是**未衰减**的分数。衰减必须随“现在”推进而变化，
如果把衰减后的向量缓存起来，已结束的会话就会永远停在结束那一刻的权重上。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..catalog import Catalog
from ..config import Config
from ..linalg import Vector, add_scaled, cosine, norm, normalize, zeros
from .rules import EV_REVOKE_EXCLUSION, LoopState, score_event

SKIP_SIGNALS = ("quick_skip", "mid_switch")


def split_sessions(events: Sequence[Dict[str, Any]], gap_seconds: float) -> List[List[Dict[str, Any]]]:
    """按事件时间戳切成连续播放会话（间隔超过 gap_seconds 开新会话）。"""
    ordered = sorted(events, key=lambda e: float(e.get("ts") or 0.0))
    sessions: List[List[Dict[str, Any]]] = []
    last_ts: Optional[float] = None
    for ev in ordered:
        ts = float(ev.get("ts") or 0.0)
        if last_ts is None or ts - last_ts > gap_seconds:
            sessions.append([])
        sessions[-1].append(ev)
        last_ts = ts
    return [s for s in sessions if s]


def decay_factor(ts: float, now: float, half_life_days: float) -> float:
    age_days = max(now - ts, 0.0) / 86400.0
    return 0.5 ** (age_days / half_life_days) if half_life_days > 0 else 1.0


class ExclusionState:
    """软排除（降权）与硬排除（不再进 Top N）；可撤销、有留存期限。

    进入软排除的两种方式：被跳过过（quick_skip / mid_switch），或被标记“不喜欢”；
    同一首被跳过 ≥ hard_skip_count 次才升级为硬排除。“不喜欢”按需求只做软排除（-6 进偏好向量的负向分量）。
    """

    def __init__(self, skip_count: Optional[Dict[str, int]] = None, last_skip_ts: Optional[Dict[str, float]] = None,
                 dislike_ts: Optional[Dict[str, float]] = None):
        self.skip_count: Dict[str, int] = dict(skip_count or {})
        self.last_skip_ts: Dict[str, float] = dict(last_skip_ts or {})
        self.dislike_ts: Dict[str, float] = dict(dislike_ts or {})

    def note_skip(self, track_id: str, ts: float, hard_ttl_days: float, now: float) -> None:
        last = self.last_skip_ts.get(track_id)
        if last is not None and now - last > hard_ttl_days * 86400:
            self.skip_count[track_id] = 0        # 留存期已过，重新计数
        self.skip_count[track_id] = self.skip_count.get(track_id, 0) + 1
        self.last_skip_ts[track_id] = ts

    def note_dislike(self, track_id: str, ts: float) -> None:
        self.dislike_ts[track_id] = ts

    def revoke(self, track_id: str) -> None:
        """撤销排除：用户显式喜欢该歌，或在看板手动撤销。"""
        self.skip_count.pop(track_id, None)
        self.last_skip_ts.pop(track_id, None)
        self.dislike_ts.pop(track_id, None)

    def is_hard(self, track_id: str, now: float, hard_skip_count: int, hard_ttl_days: float) -> bool:
        if self.skip_count.get(track_id, 0) < hard_skip_count:
            return False
        last = self.last_skip_ts.get(track_id)
        return last is not None and now - last <= hard_ttl_days * 86400

    def penalty(self, track_id: str, now: float, cfg: Config) -> float:
        """返回排序降权系数 0~1（越高降得越多）。硬排除由 is_hard 单独判断。

        软排除的留存期 soft_ttl_days：窗口内被跳过过、或被标记过不喜欢，都按 soft_penalty 降权。
        """
        if self.is_hard(track_id, now, int(cfg.get("session.exclusion.hard_skip_count", 3)),
                        float(cfg.get("session.exclusion.hard_ttl_days", 90))):
            return 1.0
        soft_ttl = float(cfg.get("session.exclusion.soft_ttl_days", 30)) * 86400
        last = self.last_skip_ts.get(track_id)
        skipped_recently = (self.skip_count.get(track_id, 0) > 0 and last is not None
                            and 0.0 <= now - last <= soft_ttl)
        disliked_at = self.dislike_ts.get(track_id)
        disliked_recently = disliked_at is not None and 0.0 <= now - disliked_at <= soft_ttl
        if skipped_recently or disliked_recently:
            return float(cfg.get("session.exclusion.soft_penalty", 0.5))
        return 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"skip_count": dict(self.skip_count), "last_skip_ts": dict(self.last_skip_ts),
                "dislike_ts": dict(self.dislike_ts)}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ExclusionState":
        return cls(d.get("skip_count") or {}, d.get("last_skip_ts") or {}, d.get("dislike_ts") or {})


class PreferenceModel:
    """单个用户的偏好状态：长期偏好向量 + 情境（最近会话）向量 + 各维度偏置 + 排除状态。"""

    def __init__(self, catalog: Catalog, cfg: Config, features: Optional[Dict[str, Vector]] = None,
                 user_id: str = "default", dim: Optional[int] = None):
        self.catalog = catalog
        self.cfg = cfg
        self.user_id = user_id
        self.features = features if features is not None else catalog.audio
        self.dim = int(dim or (len(next(iter(self.features.values()))) if self.features else 32))
        self.events: List[Dict[str, Any]] = []
        self.vector: Vector = zeros(self.dim)
        self.session_vector: Vector = zeros(self.dim)
        self.bias: Dict[str, Dict[str, float]] = {"artist": {}, "subgenre": {}, "genre": {}, "tag": {}}
        self.track_scores: Dict[str, Dict[str, float]] = {}
        self.signal_counts: Counter = Counter()
        self.impressions: Dict[str, Dict[str, Any]] = {}
        self.exclusion = ExclusionState()
        self.loop = LoopState()
        self.last_ts: Optional[float] = None
        self._session_cache: Dict[Tuple[str, str, int], Dict[str, Any]] = {}

    # ---------- 写入 ----------
    def apply(self, events: Iterable[Dict[str, Any]], now: Optional[float] = None) -> int:
        """吸收一批事件并重建偏好；返回吸收的事件数。"""
        new = [e for e in events if e]
        if not new:
            return 0
        self.events.extend(new)
        self.rebuild(now)
        return len(new)

    def rebuild(self, now: Optional[float] = None) -> None:
        if self.features:       # 第一首歌的特征到来之前维度只是占位值（32）：按真实特征的维度对齐，否则会越界
            dim = len(next(iter(self.features.values())))
            if dim != self.dim:
                self.dim = dim
                self.vector, self.session_vector = zeros(dim), zeros(dim)
        if not self.events:
            return
        gap = float(self.cfg.get("session.gap_minutes", 30)) * 60.0
        sessions = split_sessions(self.events, gap)
        if now is None:
            now = max(float(e.get("ts") or 0.0) for e in self.events)
        half_life = float(self.cfg.get("session.half_life_days", 30))
        neg_vec_w = float(self.cfg.get("signals.negative_vector_weight", 0.3))
        hard_count = int(self.cfg.get("session.exclusion.hard_skip_count", 3))
        hard_ttl = float(self.cfg.get("session.exclusion.hard_ttl_days", 90))

        long_vec = zeros(self.dim)
        biases: Dict[str, Dict[str, float]] = {k: defaultdict(float) for k in self.bias}
        track_scores: Dict[str, Dict[str, float]] = defaultdict(lambda: {"pos": 0.0, "neg": 0.0})
        exclusion, loop = ExclusionState(), LoopState()
        counts: Counter = Counter()
        impressions: Dict[str, Dict[str, float]] = {}
        fresh: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        session_vec = zeros(self.dim)

        for session in sessions:
            # 缓存键必须能唯一确定会话内容。只看（首事件, 末事件）时，时间上落在会话**中间**的迟到事件
            # 不改变键，缓存被原样复用，这条事件就永远不计分（并发上报 / 补传时会偶发少计）。
            # 事件只增不减且按时间稳定排序，所以（首, 末, 条数）足以判定会话是否变化。
            key = (str(session[0].get("event_id")), str(session[-1].get("event_id")), len(session))
            # 排除状态与循环状态依赖事件顺序，逐次回放（不能缓存）
            for ev in session:
                if ev.get("type") == EV_REVOKE_EXCLUSION:
                    exclusion.revoke(str(ev.get("track_id") or ""))
                    continue
                for sig in score_event(ev, self.cfg, loop):
                    if sig.name in SKIP_SIGNALS:
                        exclusion.note_skip(sig.track_id, sig.ts, hard_ttl, now)
                    elif sig.name == "like":
                        exclusion.revoke(sig.track_id)
                    elif sig.name == "dislike":
                        exclusion.note_dislike(sig.track_id, sig.ts)
            cached = self._session_cache.get(key)
            if cached is None:                        # 会话已结束、未再变化：只缓存“未衰减”的分数
                cached = self._score_session(session)
            fresh[key] = cached                       # 复用的也要写回，否则下次重建又会把它丢掉、重新计分
            for name, rec in cached["impressions"].items():
                agg = impressions.setdefault(name, {"count": 0.0, "ts": 0.0, "times": []})
                agg["count"] += rec["count"]
                agg["ts"] = max(agg["ts"], rec["ts"])
                agg["times"].extend(rec.get("times", []))
            counts.update(cached["counts"])
            vec_s = zeros(self.dim)
            for tid, weight, ts in cached["items"]:
                w = weight * decay_factor(ts, now, half_life)      # 衰减在每次重建时按“现在”计算
                feat = self.features.get(tid)
                if feat is not None:
                    add_scaled(vec_s, feat, w)
                track_scores[tid]["pos"] += max(w, 0.0)
                track_scores[tid]["neg"] += max(-w, 0.0)
                track = self.catalog.get(tid)
                if track is not None:
                    for scope, name in (("artist", track.artist_name), ("subgenre", track.subgenre),
                                        ("genre", track.genre)):
                        if name:
                            biases[scope][name] += w
                    for tag in dict.fromkeys(track.tags):
                        biases["tag"][tag] += w
            add_scaled(long_vec, vec_s, 1.0)        # 带权合并：各会话向量相加（权重已含衰减）
            session_vec = vec_s

        self.vector = long_vec
        self.session_vector = session_vec
        self.bias = {scope: dict(table) for scope, table in biases.items()}
        self.track_scores = dict(track_scores)
        self.exclusion = exclusion
        self.loop = loop
        self.signal_counts = counts
        self.impressions = impressions
        self._session_cache = fresh
        self.last_ts = max(float(e.get("ts") or 0.0) for e in self.events)

    def _score_session(self, session: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """在一个会话内结算：正负分离累计 → 三级饱和。返回**未衰减**的 (歌曲, 权重, 时间)。"""
        caps = self.cfg.get("session.saturation", {})
        neg_vec_w = float(self.cfg.get("signals.negative_vector_weight", 0.3))
        loop = LoopState()
        pos: Dict[str, float] = defaultdict(float)
        neg: Dict[str, float] = defaultdict(float)
        ts_of: Dict[str, float] = {}
        counts: Counter = Counter()
        impressions: Dict[str, Dict[str, Any]] = {}

        for ev in session:
            for sig in score_event(ev, self.cfg, loop):
                counts[sig.name] += 1
                if sig.name == "impression":           # 曝光未播：只用于排序微调，不进偏好向量
                    rec = impressions.setdefault(sig.track_id, {"count": 0.0, "ts": sig.ts, "times": []})
                    rec["count"] += 1.0
                    rec["ts"] = max(rec["ts"], sig.ts)
                    rec["times"].append(sig.ts)        # 保留每次曝光的时间：降权只看窗口期内的曝光
                    continue
                if sig.weight >= 0:
                    pos[sig.track_id] += sig.weight
                else:
                    neg[sig.track_id] += -sig.weight
                ts_of[sig.track_id] = max(ts_of.get(sig.track_id, 0.0), sig.ts)

        # 饱和保护：单曲 → 单艺人 → 单流派（只约束正向）
        capped = {tid: min(v, float(caps.get("track", 12))) for tid, v in pos.items()}
        capped = _cap_group(capped, lambda tid: self.catalog.get(tid).artist_id if self.catalog.get(tid) else tid,
                            float(caps.get("artist", 24)))
        capped = _cap_group(capped, lambda tid: (self.catalog.get(tid).genre if self.catalog.get(tid) else tid) or tid,
                            float(caps.get("genre", 60)))
        items = [(tid, capped.get(tid, 0.0) - neg_vec_w * neg.get(tid, 0.0), ts_of[tid])
                 for tid in ts_of if tid in capped or tid in neg]
        return {"items": items, "counts": dict(counts), "impressions": impressions}

    # ---------- 读取 ----------
    def contextual_vector(self) -> Vector:
        """长期偏好与最近会话（情境）向量的带权组合，用于“夜里听的安静歌不代表通勤也想听”。"""
        w = float(self.cfg.get("session.context_session_weight", 0.3))
        return normalize([(1 - w) * a + w * b for a, b in zip(self.vector, self.session_vector)])

    def soft_penalty(self, track_id: str, now: float) -> float:
        return self.exclusion.penalty(track_id, now, self.cfg)

    def is_excluded(self, track_id: str, now: float) -> bool:
        return self.exclusion.is_hard(track_id, now, int(self.cfg.get("session.exclusion.hard_skip_count", 3)),
                                      float(self.cfg.get("session.exclusion.hard_ttl_days", 90)))

    def revoke_exclusion(self, track_id: str) -> None:
        self.exclusion.revoke(track_id)

    def top(self, scope: str, n: int = 10) -> List[Tuple[str, float]]:
        return sorted(self.bias.get(scope, {}).items(), key=lambda kv: -kv[1])[:n]

    def similarity_to(self, other: Sequence[float]) -> float:
        return cosine(self.vector, other)

    def summary(self, n: int = 10) -> Dict[str, Any]:
        return {
            "user_id": self.user_id, "n_events": len(self.events), "last_ts": self.last_ts,
            "vector_norm": norm(self.vector),
            "top_artists": self.top("artist", n), "top_subgenres": self.top("subgenre", n),
            "top_tags": self.top("tag", n), "signal_counts": dict(self.signal_counts),
            "soft_excluded": {t: c for t, c in self.exclusion.skip_count.items()},
            "long_term_vs_session": cosine(self.vector, self.session_vector),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {"user_id": self.user_id, "events": self.events, "exclusion": self.exclusion.to_dict()}

    @classmethod
    def from_dict(cls, d: Dict[str, Any], catalog: Catalog, cfg: Config,
                  features: Optional[Dict[str, Vector]] = None) -> "PreferenceModel":
        model = cls(catalog, cfg, features, d.get("user_id", "default"))
        model.apply(d.get("events", []))
        return model


def _cap_group(scores: Dict[str, float], group_of, cap: float) -> Dict[str, float]:
    totals: Dict[str, float] = defaultdict(float)
    for tid, v in scores.items():
        totals[group_of(tid)] += v
    over = {g: cap / t for g, t in totals.items() if t > cap and t > 0}
    if not over:
        return scores
    return {tid: v * over.get(group_of(tid), 1.0) for tid, v in scores.items()}
