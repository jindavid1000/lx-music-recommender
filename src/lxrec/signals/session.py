"""会话聚合、时间衰减、饱和保护、短期冷却、软/硬排除与用户偏好向量。

流程（与需求文档“会话聚合 / 衰减与饱和”及人性化跳过语义一致）：
1. 事件按时间排序，先识别并中性过滤三类噪音跳过：连切翻歌（burst_skip）、伴随音源报错的跳过（source_error_skip）、
   极短闪过（flash_skip）；
2. 相邻事件间隔 > gap_minutes 视为新会话；
3. 跳过语义分层（跳过 ≠ 不喜欢）：
   - 用户曲库曲目（origin == "library"）或已有正向历史（like / playlist_add / listen_complete）的曲目：
     主动跳过仅进入短期防复读冷却（skip_cooldown，默认 2 小时），零负向权重、不累计跳过、不进排除；
   - 库外非收藏曲目：1–2 次跳过仅短期冷却，不污染长期画像、不进软排除；
     跨不同会话（间隔 ≥ skip_min_gap_minutes，默认 30 分钟）累计跳过 ≥ soft_skip_count（默认 3 次），
     才进入温和的软排除（默认 7 天降权）；
   - 显式「不喜欢」按钮（dislike）：默认立即硬排除（90 天，可撤销）并记明确负向反馈（-6.0）；
4. 每个会话内：正负分离累计 → 单曲 → 单艺人 → 单流派 三级正向饱和上限；
5. 每条信号按时间衰减（半衰期 half_life_days）加权；衰减在每次重建时按“当前时间”计算；
6. 各会话分别得到偏好向量，再做带权合并为长期偏好；最近一个会话单独保留作为“情境”向量。

注意：会话缓存里存的是**未衰减**的分数。衰减必须随“现在”推进而变化，
如果把衰减后的向量缓存起来，已结束的会话就会永远停在结束那一刻的权重上。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..catalog import Catalog
from ..config import Config
from ..linalg import Vector, add_scaled, cosine, norm, normalize, zeros
from .rules import EV_REVOKE_EXCLUSION, LoopState, classify_filtered_skips, score_event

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
    """短期跳过冷却（skip_cooldown）、软排除（多次跨会话跳过暂避）与硬排除（明确不喜欢）；可撤销、有留存期限。"""

    def __init__(
        self,
        skip_count: Optional[Dict[str, int]] = None,
        last_skip_ts: Optional[Dict[str, float]] = None,
        dislike_ts: Optional[Dict[str, float]] = None,
        cooldown_ts: Optional[Dict[str, float]] = None,
    ):
        self.skip_count: Dict[str, int] = dict(skip_count or {})
        self.last_skip_ts: Dict[str, float] = dict(last_skip_ts or {})
        self.dislike_ts: Dict[str, float] = dict(dislike_ts or {})
        self.cooldown_ts: Dict[str, float] = dict(cooldown_ts or {})

    def note_cooldown(self, track_id: str, ts: float) -> None:
        """记录短期跳过冷却（仅短期避开，不计入排除、不污染长期画像）。"""
        self.cooldown_ts[track_id] = max(self.cooldown_ts.get(track_id, 0.0), ts)

    def note_skip(
        self,
        track_id: str,
        ts: float,
        hard_ttl_days: float,
        now: float,
        min_gap_seconds: float = 0.0,
    ) -> Tuple[int, bool]:
        """登记一次未受保护曲目的有效主动跳过。返回 (累计跨会话跳过次数, 本次是否新增计数)。"""
        self.note_cooldown(track_id, ts)
        last = self.last_skip_ts.get(track_id)
        if last is not None and hard_ttl_days > 0 and ts - last > hard_ttl_days * 86400:
            self.skip_count[track_id] = 0        # 留存期已过，重新计数
            last = None
        if last is not None and min_gap_seconds > 0 and ts - last < min_gap_seconds:
            # 同一会话内重复切走：只刷新短期冷却，不叠加跨会话跳过次数
            return self.skip_count.get(track_id, 0), False
        self.skip_count[track_id] = self.skip_count.get(track_id, 0) + 1
        self.last_skip_ts[track_id] = ts
        return self.skip_count[track_id], True

    def note_dislike(self, track_id: str, ts: float) -> None:
        self.dislike_ts[track_id] = ts

    def revoke(self, track_id: str) -> None:
        """撤销单曲全部排除与冷却：用户显式喜欢该歌，或在看板手动撤销。"""
        self.skip_count.pop(track_id, None)
        self.last_skip_ts.pop(track_id, None)
        self.dislike_ts.pop(track_id, None)
        self.cooldown_ts.pop(track_id, None)

    def revoke_skips(self, track_id: str) -> None:
        """撤销单曲因跳过产生的软排除与冷却（保留显式「不喜欢」硬排除）。"""
        self.skip_count.pop(track_id, None)
        self.last_skip_ts.pop(track_id, None)
        self.cooldown_ts.pop(track_id, None)

    def revoke_soft(self, ts: float, cfg: Config) -> int:
        """清空所有非硬排除的跳过软排除与冷却记录（保留显式「不喜欢」硬排除）。"""
        hard_skip = int(cfg.get("session.exclusion.hard_skip_count", 0))
        hard_ttl = float(cfg.get("session.exclusion.hard_ttl_days", 90))
        cleared = 0
        for tid in list(self.skip_count):
            is_hard_by_skip = (
                hard_skip > 0
                and self.skip_count.get(tid, 0) >= hard_skip
                and self.last_skip_ts.get(tid) is not None
                and 0.0 <= ts - self.last_skip_ts[tid] <= hard_ttl * 86400
            )
            if is_hard_by_skip:
                continue
            if self.is_soft(tid, ts, cfg):
                cleared += 1
            self.skip_count.pop(tid, None)
            self.last_skip_ts.pop(tid, None)
            self.cooldown_ts.pop(tid, None)
        for tid in list(self.cooldown_ts):
            if tid not in self.dislike_ts:
                self.cooldown_ts.pop(tid, None)
        return cleared

    def is_disliked(self, track_id: str, now: float, cfg: Config) -> bool:
        disliked_at = self.dislike_ts.get(track_id)
        if disliked_at is None:
            return False
        dislike_hard = bool(cfg.get("session.exclusion.dislike_hard", True))
        ttl_days = (float(cfg.get("session.exclusion.hard_ttl_days", 90)) if dislike_hard
                    else float(cfg.get("session.exclusion.soft_ttl_days", 7)))
        return 0.0 <= now - disliked_at <= ttl_days * 86400

    def is_hard(
        self,
        track_id: str,
        now: float,
        hard_skip_count: int = 0,
        hard_ttl_days: float = 90.0,
        dislike_hard: bool = True,
    ) -> bool:
        if dislike_hard:
            disliked_at = self.dislike_ts.get(track_id)
            if disliked_at is not None and 0.0 <= now - disliked_at <= hard_ttl_days * 86400:
                return True
        if hard_skip_count > 0 and self.skip_count.get(track_id, 0) >= hard_skip_count:
            last = self.last_skip_ts.get(track_id)
            if last is not None and 0.0 <= now - last <= hard_ttl_days * 86400:
                return True
        return False

    def is_hard_cfg(self, track_id: str, now: float, cfg: Config) -> bool:
        return self.is_hard(
            track_id,
            now,
            int(cfg.get("session.exclusion.hard_skip_count", 0)),
            float(cfg.get("session.exclusion.hard_ttl_days", 90)),
            bool(cfg.get("session.exclusion.dislike_hard", True)),
        )

    def is_soft(self, track_id: str, now: float, cfg: Config) -> bool:
        if self.is_hard_cfg(track_id, now, cfg):
            return False
        soft_skip_count = int(cfg.get("session.exclusion.soft_skip_count", 3))
        soft_ttl = float(cfg.get("session.exclusion.soft_ttl_days", 7)) * 86400
        last = self.last_skip_ts.get(track_id)
        skipped_enough = (
            soft_skip_count > 0
            and self.skip_count.get(track_id, 0) >= soft_skip_count
            and last is not None
            and 0.0 <= now - last <= soft_ttl
        )
        dislike_hard = bool(cfg.get("session.exclusion.dislike_hard", True))
        disliked_at = self.dislike_ts.get(track_id)
        disliked_soft = (not dislike_hard) and disliked_at is not None and 0.0 <= now - disliked_at <= soft_ttl
        return skipped_enough or disliked_soft

    def cooldown_penalty(self, track_id: str, now: float, cfg: Config) -> float:
        """短期防复读冷却降权（默认 2 小时内避开，不拉黑、不污染长期画像）。"""
        hours = float(cfg.get("session.exclusion.skip_cooldown_hours", 2.0))
        if hours <= 0.0:
            return 0.0
        ts = self.cooldown_ts.get(track_id)
        if ts is not None and 0.0 <= now - ts <= hours * 3600.0:
            return float(cfg.get("session.exclusion.skip_cooldown_penalty", 0.6))
        return 0.0

    def penalty(self, track_id: str, now: float, cfg: Config) -> float:
        """返回软/硬排除的排序降权系数 0~1（越高降得越多）。短期冷却由 cooldown_penalty 单独返回。"""
        if self.is_hard_cfg(track_id, now, cfg):
            return 1.0
        if self.is_soft(track_id, now, cfg):
            return float(cfg.get("session.exclusion.soft_penalty", 0.5))
        return 0.0

    def active_entries(self, now: float, cfg: Config) -> List[Dict[str, Any]]:
        """返回当前仍在有效期内的硬/软排除条目（不含短期冷却或已过期记录）。"""
        entries: List[Dict[str, Any]] = []
        candidates = sorted(set(self.skip_count) | set(self.dislike_ts))
        for tid in candidates:
            hard = self.is_hard_cfg(tid, now, cfg)
            soft = (not hard) and self.is_soft(tid, now, cfg)
            if not (hard or soft):
                continue
            disliked = self.is_disliked(tid, now, cfg)
            sc = int(self.skip_count.get(tid, 0))
            if hard and disliked:
                reason = "dislike"
            elif hard:
                reason = "hard_skip"
            elif disliked:
                reason = "dislike"
            else:
                reason = "repeated_skip"
            entries.append({
                "track_id": tid,
                "skip_count": sc,
                "disliked": disliked,
                "hard": hard,
                "level": "hard" if hard else "soft",
                "reason": reason,
            })
        entries.sort(key=lambda r: (0 if r["hard"] else 1, -r["skip_count"], r["track_id"]))
        return entries

    def to_dict(self) -> Dict[str, Any]:
        return {
            "skip_count": dict(self.skip_count),
            "last_skip_ts": dict(self.last_skip_ts),
            "dislike_ts": dict(self.dislike_ts),
            "cooldown_ts": dict(self.cooldown_ts),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ExclusionState":
        return cls(
            d.get("skip_count") or {},
            d.get("last_skip_ts") or {},
            d.get("dislike_ts") or {},
            d.get("cooldown_ts") or {},
        )


class PreferenceModel:
    """单个用户的偏好状态：长期偏好向量 + 情境（最近会话）向量 + 各维度偏置 + 排除/冷却状态。"""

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
        self.filtered_skip_counts: Counter = Counter()
        self.impressions: Dict[str, Dict[str, Any]] = {}
        self.positive_tracks: Set[str] = set()
        self.exclusion = ExclusionState()
        self.loop = LoopState()
        self.last_ts: Optional[float] = None
        self._session_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

    # ---------- 写入 ----------
    def apply(self, events: Iterable[Dict[str, Any]], now: Optional[float] = None) -> int:
        """吸收一批事件并重建偏好；返回吸收的事件数。"""
        new = [e for e in events if e]
        if not new:
            return 0
        self.events.extend(new)
        self.rebuild(now)
        return len(new)

    def _is_library_track(self, track_id: str) -> bool:
        if bool(self.catalog.meta.get("synthetic", False)):
            return False
        track = self.catalog.get(track_id)
        return track is not None and track.origin == "library"

    def rebuild(self, now: Optional[float] = None) -> None:
        if self.features:       # 第一首歌的特征到来之前维度只是占位值（32）：按真实特征的维度对齐，否则会越界
            dim = len(next(iter(self.features.values())))
            if dim != self.dim:
                self.dim = dim
                self.vector, self.session_vector = zeros(dim), zeros(dim)
        if not self.events:
            return
        ordered = sorted(self.events, key=lambda e: float(e.get("ts") or 0.0))
        filtered_by_idx = classify_filtered_skips(ordered, self.cfg)
        filtered_counts: Counter = Counter(filtered_by_idx.values())

        gap = float(self.cfg.get("session.gap_minutes", 30)) * 60.0
        indexed_sessions: List[List[Tuple[int, Dict[str, Any]]]] = []
        prev_ts: Optional[float] = None
        for idx, ev in enumerate(ordered):
            ts = float(ev.get("ts") or 0.0)
            if prev_ts is None or ts - prev_ts > gap:
                indexed_sessions.append([])
            indexed_sessions[-1].append((idx, ev))
            prev_ts = ts

        if now is None:
            now = max(float(e.get("ts") or 0.0) for e in ordered)
        half_life = float(self.cfg.get("session.half_life_days", 30))
        hard_ttl = float(self.cfg.get("session.exclusion.hard_ttl_days", 90))
        min_gap_sec = float(self.cfg.get("session.exclusion.skip_min_gap_minutes", 30)) * 60.0
        neg_min_count = int(self.cfg.get("session.exclusion.skip_negative_min_count", 3))
        protect_lib = bool(self.cfg.get("session.exclusion.protect_library_tracks", True))
        protect_pos = bool(self.cfg.get("session.exclusion.protect_positive_tracks", True))

        long_vec = zeros(self.dim)
        biases: Dict[str, Dict[str, float]] = {k: defaultdict(float) for k in self.bias}
        track_scores: Dict[str, Dict[str, float]] = defaultdict(lambda: {"pos": 0.0, "neg": 0.0})
        exclusion, loop = ExclusionState(), LoopState()
        liked_tracks: Set[str] = set()
        positive_history: Set[str] = set()
        counts: Counter = Counter()
        impressions: Dict[str, Dict[str, float]] = {}
        fresh: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        session_vec = zeros(self.dim)

        def is_protected(tid: str) -> bool:
            if protect_pos and (tid in liked_tracks or tid in positive_history):
                return True
            if protect_lib and self._is_library_track(tid):
                return True
            return False

        for sess in indexed_sessions:
            # 排除、保护、跨会话跳过与循环状态依赖严格事件顺序，逐条回放并生成本会话的跳过处置表
            skip_actions: Dict[int, str] = {}
            for pos, (idx, ev) in enumerate(sess):
                if ev.get("type") == EV_REVOKE_EXCLUSION:
                    if ev.get("scope") == "soft":
                        exclusion.revoke_soft(float(ev.get("ts") or 0.0), self.cfg)
                    else:
                        exclusion.revoke(str(ev.get("track_id") or ""))
                    continue
                if idx in filtered_by_idx:
                    skip_actions[pos] = "filtered"
                    continue
                for sig in score_event(ev, self.cfg, loop):
                    if sig.name == "like":
                        liked_tracks.add(sig.track_id)
                        exclusion.revoke(sig.track_id)
                    elif sig.name == "unlike":
                        liked_tracks.discard(sig.track_id)
                    elif sig.name in ("playlist_add", "listen_complete"):
                        positive_history.add(sig.track_id)
                        exclusion.revoke_skips(sig.track_id)
                    elif sig.name == "dislike":
                        liked_tracks.discard(sig.track_id)
                        positive_history.discard(sig.track_id)
                        exclusion.note_dislike(sig.track_id, sig.ts)
                    elif sig.name in SKIP_SIGNALS:
                        if is_protected(sig.track_id):
                            exclusion.note_cooldown(sig.track_id, sig.ts)
                            filtered_counts["protected_skip"] += 1
                            skip_actions[pos] = "protected"
                        else:
                            cnt, incremented = exclusion.note_skip(
                                sig.track_id, sig.ts, hard_ttl, now, min_gap_sec
                            )
                            if neg_min_count <= 1 or (cnt >= neg_min_count and incremented):
                                skip_actions[pos] = "negative"
                            else:
                                skip_actions[pos] = "cooldown_only"

            # 缓存键纳入本会话的跳过处置表：既保证迟到事件改变前置状态时自动重算，
            # 又保证已结束且未受影响的会话继续命中缓存。
            action_sig = tuple(sorted(skip_actions.items()))
            key = (str(sess[0][1].get("event_id")), str(sess[-1][1].get("event_id")), len(sess), action_sig)
            cached = self._session_cache.get(key)
            if cached is None:
                cached = self._score_session([ev for _i, ev in sess], skip_actions)
            fresh[key] = cached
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
        self.filtered_skip_counts = filtered_counts
        self.impressions = impressions
        self.positive_tracks = set(liked_tracks | positive_history)
        self._session_cache = fresh
        self.last_ts = max(float(e.get("ts") or 0.0) for e in ordered)

    def _score_session(
        self,
        session: Sequence[Dict[str, Any]],
        skip_actions: Optional[Dict[int, str]] = None,
    ) -> Dict[str, Any]:
        """在一个会话内结算：正负分离累计 → 三级饱和。返回**未衰减**的 (歌曲, 权重, 时间)。"""
        caps = self.cfg.get("session.saturation", {})
        neg_vec_w = float(self.cfg.get("signals.negative_vector_weight", 0.3))
        actions = skip_actions or {}
        loop = LoopState()
        pos: Dict[str, float] = defaultdict(float)
        neg: Dict[str, float] = defaultdict(float)
        ts_of: Dict[str, float] = {}
        counts: Counter = Counter()
        impressions: Dict[str, Dict[str, Any]] = {}

        for idx, ev in enumerate(session):
            action = actions.get(idx)
            if action == "filtered":
                continue
            for sig in score_event(ev, self.cfg, loop):
                if sig.name in SKIP_SIGNALS:
                    if action == "protected":
                        continue                        # 受保护曲目跳过：零负分、不记负向信号
                    if action == "cooldown_only":
                        counts[sig.name] += 1           # 单次/偶发跳过：仅短期冷却，不扣长期画像分
                        continue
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
        items = []
        for tid in ts_of:
            if tid in capped or tid in neg:
                net = capped.get(tid, 0.0) - neg_vec_w * neg.get(tid, 0.0)
                if abs(net) > 1e-12:
                    items.append((tid, net, ts_of[tid]))
        return {"items": items, "counts": dict(counts), "impressions": impressions}

    # ---------- 读取 ----------
    def contextual_vector(self) -> Vector:
        """长期偏好与最近会话（情境）向量的带权组合，用于“夜里听的安静歌不代表通勤也想听”。"""
        w = float(self.cfg.get("session.context_session_weight", 0.3))
        return normalize([(1 - w) * a + w * b for a, b in zip(self.vector, self.session_vector)])

    def soft_penalty(self, track_id: str, now: float) -> float:
        return self.exclusion.penalty(track_id, now, self.cfg)

    def cooldown_penalty(self, track_id: str, now: float) -> float:
        return self.exclusion.cooldown_penalty(track_id, now, self.cfg)

    def is_excluded(self, track_id: str, now: float) -> bool:
        return self.exclusion.is_hard_cfg(track_id, now, self.cfg)

    def revoke_exclusion(self, track_id: str) -> None:
        self.exclusion.revoke(track_id)

    def revoke_soft_exclusions(self, now: Optional[float] = None) -> int:
        ref_now = float(self.last_ts or 0.0) if now is None else float(now)
        return self.exclusion.revoke_soft(ref_now, self.cfg)

    def active_exclusions(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ref_now = float(self.last_ts or 0.0) if now is None else float(now)
        return self.exclusion.active_entries(ref_now, self.cfg)

    def active_cooldown_count(self, now: Optional[float] = None) -> int:
        ref_now = float(self.last_ts or 0.0) if now is None else float(now)
        return sum(
            1 for tid in self.exclusion.cooldown_ts
            if not self.is_excluded(tid, ref_now)
            and not self.exclusion.is_soft(tid, ref_now, self.cfg)
            and self.cooldown_penalty(tid, ref_now) > 0.0
        )

    def top(self, scope: str, n: int = 10) -> List[Tuple[str, float]]:
        return sorted(self.bias.get(scope, {}).items(), key=lambda kv: -kv[1])[:n]

    def similarity_to(self, other: Sequence[float]) -> float:
        return cosine(self.vector, other)

    def summary(self, n: int = 10, now: Optional[float] = None) -> Dict[str, Any]:
        ref_now = float(self.last_ts or 0.0) if now is None else float(now)
        active = self.active_exclusions(ref_now)
        return {
            "user_id": self.user_id, "n_events": len(self.events), "last_ts": self.last_ts,
            "vector_norm": norm(self.vector),
            "top_artists": self.top("artist", n), "top_subgenres": self.top("subgenre", n),
            "top_tags": self.top("tag", n), "signal_counts": dict(self.signal_counts),
            "filtered_skips": dict(self.filtered_skip_counts),
            "cooldown_count": self.active_cooldown_count(ref_now),
            "soft_excluded": {row["track_id"]: row["skip_count"] for row in active if not row["hard"]},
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
