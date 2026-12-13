"""行为信号判定规则：把一次播放/一次显式操作转成带权重的信号。

所有数字（权重、阈值）都来自 config/default.json，本文件不出现任何魔法数。
判定规则与《任务需求文档 v4》信号清单一一对应。

互斥的“收听类”信号按下列优先级只取一个：
    快速跳过 > 中途切走 > 完整收听 > 有效收听 > 浅收听
（例：听了 20 秒、比例 0.3 然后切歌，判“中途切走”而不是“浅收听”。）

噪音过滤（一律不计入任何正负信号）：
- 音源解析失败/加载报错 → 只记 source_error，绝不算“这首歌不好听”
- 应用崩溃/异常退出 → 中性
- 暂停、失焦、拔耳机、系统音量归零、网络卡顿 → 对应时段不计入有效收听时长
"""
from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..config import Config

# 事件类型
EV_PLAY_END = "play_end"
EV_LIKE = "like"
EV_UNLIKE = "unlike"
EV_DISLIKE = "dislike"
EV_PLAYLIST_ADD = "playlist_add"
EV_IMPRESSION = "impression"
EV_SOURCE_ERROR = "source_error"
EV_REVOKE_EXCLUSION = "revoke_exclusion"

# 结束原因
END_NEXT = "next"          # 切到别的歌
END_ENDED = "ended"        # 自然播完
END_STOP = "stop"          # 用户停止/关闭
END_ABANDON = "abandon"    # 长时暂停后放弃
END_ERROR = "error"        # 音源失败
END_CRASH = "crash"        # 崩溃/异常退出

# 噪音标记
N_SOURCE_ERROR = "source_error"
N_CRASH = "crash"
N_PAUSED = "paused"
N_UNFOCUSED = "unfocused"
N_HEADPHONES_OFF = "headphones_off"
N_VOLUME_ZERO = "volume_zero"
N_STUTTER = "stutter"
NEUTRALIZING = (N_SOURCE_ERROR, N_CRASH)

RECOMMEND_SOURCES = ("manual", "similar", "explore", "queue", "none")


@dataclass
class PlayRecord:
    """一次播放实例（play_id 唯一，只结算一次）。"""
    play_id: str
    track_id: str
    duration: float = 0.0
    listened: float = 0.0        # 有效收听秒数（已剔除暂停/失焦/静音/卡顿时段）
    wall: float = 0.0            # 播放实例存在的墙钟秒数
    end_reason: str = END_NEXT
    loop_mode: bool = False      # 处于单曲循环模式
    replay_count: int = 0        # 同一实例内重放的次数
    seek_back_count: int = 0
    recommend_source: str = "queue"     # manual / similar / explore / queue / none
    strategy_id: str = "none"
    rank_position: Optional[int] = None
    album: str = ""             # 洛雪上报的专辑名（真实模式下用来补全目录元数据）
    noise: Tuple[str, ...] = ()
    ts: float = 0.0              # 结束时间
    user_id: str = "default"

    @property
    def listen_ratio(self) -> float:
        if self.duration <= 0:
            return 0.0
        return min(self.listened / self.duration, 1.0)

    def to_event(self) -> Dict[str, Any]:
        return {
            "event_id": f"{self.play_id}:{EV_PLAY_END}",   # play_id 决定幂等
            "type": EV_PLAY_END, "ts": self.ts, "user_id": self.user_id,
            "track_id": self.track_id, "play_id": self.play_id,
            "recommend_source": self.recommend_source, "strategy_id": self.strategy_id,
            "rank_position": self.rank_position, "album": self.album,
            "duration": self.duration, "listened": self.listened, "wall": self.wall,
            "end_reason": self.end_reason, "loop_mode": self.loop_mode,
            "replay_count": self.replay_count, "seek_back_count": self.seek_back_count,
            "noise": list(self.noise),
        }

    @classmethod
    def from_event(cls, ev: Dict[str, Any]) -> "PlayRecord":
        return cls(
            play_id=ev["play_id"], track_id=ev.get("track_id", ""),
            duration=float(ev.get("duration") or 0.0), listened=float(ev.get("listened") or 0.0),
            wall=float(ev.get("wall") or 0.0), end_reason=ev.get("end_reason", END_NEXT),
            loop_mode=bool(ev.get("loop_mode", False)), replay_count=int(ev.get("replay_count") or 0),
            seek_back_count=int(ev.get("seek_back_count") or 0),
            recommend_source=ev.get("recommend_source", "queue"),
            strategy_id=ev.get("strategy_id", "none"), rank_position=ev.get("rank_position"),
            album=str(ev.get("album") or ""),
            noise=tuple(ev.get("noise") or ()), ts=float(ev.get("ts") or 0.0),
            user_id=ev.get("user_id", "default"),
        )


@dataclass
class ScoredSignal:
    """一条已计分信号。kind: explicit（显式反馈）/ implicit（隐式）。"""
    name: str
    weight: float
    kind: str
    track_id: str
    ts: float
    play_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "weight": self.weight, "kind": self.kind,
                "track_id": self.track_id, "ts": self.ts, "play_id": self.play_id}


def explicit_event(event_type: str, track_id: str, ts: float, user_id: str = "default",
                   recommend_source: str = "queue", strategy_id: str = "none",
                   rank_position: Optional[int] = None, play_id: Optional[str] = None) -> Dict[str, Any]:
    """构造显式事件（喜欢/取消收藏/不喜欢/加入歌单/曝光未播）。event_id 随机，调用方可用自定义 id 保证幂等。"""
    return {
        "event_id": f"{event_type}:{uuid.uuid4().hex}", "type": event_type, "ts": ts,
        "user_id": user_id, "track_id": track_id, "play_id": play_id,
        "recommend_source": recommend_source, "strategy_id": strategy_id, "rank_position": rank_position,
    }


def classify_listen(rec: PlayRecord, th: Dict[str, Any]) -> Optional[str]:
    """返回收听类信号名（互斥取一个），没有信号返回 None。"""
    ratio = rec.listen_ratio
    switched = rec.end_reason == END_NEXT
    # 负向信号要求“确实切到别的歌”，并且观察过至少一个完整采样：刚被替换掉的暂停歌曲（wall = listened = 0）
    # 不能判成“快速跳过”——我们对它一无所知。另外，播放实例多数时间处于不可收听状态时也不算
    # （例如 40 秒里有 30 秒在暂停，不能算用户主动跳过）
    neutral = max(rec.wall - rec.listened, 0.0)
    observed = rec.wall > 0 or rec.listened > 0
    negative_ok = switched and observed and (
        rec.wall <= 0 or neutral <= float(th["negative_max_neutral_fraction"]) * rec.wall)

    flash_sec = float(th.get("flash_skip_seconds", 3.0))
    quick = rec.listened < float(th["quick_skip_seconds"]) or ratio < float(th["quick_skip_ratio"])
    if quick and not rec.loop_mode:
        # 极短闪过（如 < 3s 误触/切歌过渡）：中性，不计负向、不计跳过、不排除
        if switched and flash_sec > 0.0 and rec.listened < flash_sec:
            return None
        return "quick_skip" if negative_ok else None
    if (switched and negative_ok and not rec.loop_mode
            and float(th["mid_switch_min_seconds"]) <= rec.listened < float(th["mid_switch_max_seconds"])
            and ratio < float(th["effective_min_ratio"])):
        return "mid_switch"
    if ratio >= float(th["complete_ratio"]) and rec.listened >= float(th["complete_min_seconds"]):
        return "listen_complete"
    if ratio >= float(th["effective_min_ratio"]):
        return "listen_effective"
    if ratio >= float(th["shallow_min_ratio"]):
        return "listen_shallow"
    return None


def is_rapid_switch(rec: PlayRecord, th: Dict[str, Any]) -> bool:
    """是否为一次快速切走（含 < flash_skip_seconds 的极短闪过），用于连切翻歌与音源故障关联识别。"""
    if any(n in NEUTRALIZING for n in rec.noise) or rec.end_reason == END_ABANDON or rec.loop_mode:
        return False
    if rec.end_reason != END_NEXT:
        return False
    observed = rec.wall > 0 or rec.listened > 0
    if not observed:
        return False
    neutral = max(rec.wall - rec.listened, 0.0)
    if rec.wall > 0 and neutral > float(th.get("negative_max_neutral_fraction", 0.5)) * rec.wall:
        return False
    return (rec.listened < float(th.get("quick_skip_seconds", 15))
            or rec.listen_ratio < float(th.get("quick_skip_ratio", 0.10)))


def classify_filtered_skips(ordered_events: Sequence[Dict[str, Any]], cfg: Config) -> Dict[int, str]:
    """从按时间排序的事件序列中识别应被中性过滤的跳过事件，返回 {事件索引: 过滤原因}。

    三类中性跳过（零负分、不计跳过、不冷却、不排除）：
    1. source_error_skip：切走前 source_error_skip_window_seconds 内该曲刚报过音源错；
    2. burst_skip（连切翻歌）：短窗口内（burst_skip_window_seconds）连续快速切走 ≥ burst_skip_min_count 首；
    3. flash_skip：停留 < flash_skip_seconds 的极短闪过/误触。
    """
    th = cfg.get("signals.thresholds", {})
    err_window = float(th.get("source_error_skip_window_seconds", 20.0))
    burst_window = float(th.get("burst_skip_window_seconds", 30.0))
    burst_min = int(th.get("burst_skip_min_count", 2))
    flash_sec = float(th.get("flash_skip_seconds", 3.0))
    quick_sec = float(th.get("quick_skip_seconds", 15.0))

    # 1) 收集每首歌的 source_error 时间戳
    err_times: Dict[str, List[float]] = {}
    for ev in ordered_events:
        if ev.get("type") == EV_SOURCE_ERROR and ev.get("track_id"):
            err_times.setdefault(str(ev["track_id"]), []).append(float(ev.get("ts") or 0.0))

    filtered: Dict[int, str] = {}
    chain: List[Tuple[int, float]] = []

    def flush_chain() -> None:
        if burst_min > 0 and burst_window > 0.0 and len(chain) >= burst_min:
            for c_idx, _c_ts in chain:
                filtered.setdefault(c_idx, "burst_skip")
        chain.clear()

    # 2) 单遍扫描：识别 source_error_skip 与连切翻歌（burst_skip）
    for idx, ev in enumerate(ordered_events):
        etype = ev.get("type")
        if etype in (EV_LIKE, EV_DISLIKE, EV_PLAYLIST_ADD):
            flush_chain()
            continue
        if etype != EV_PLAY_END:
            continue
        rec = PlayRecord.from_event(ev)
        ts = float(ev.get("ts") or 0.0)
        rapid = is_rapid_switch(rec, th)
        cls_name = classify_listen(rec, th) if not (any(n in NEUTRALIZING for n in rec.noise) or rec.end_reason == END_ABANDON) else None

        # 伴随音源报错的跳过（同曲切走前 err_window 秒内有 source_error；允许 ≤1s 异步落盘抖动）
        if err_window > 0.0 and (rapid or cls_name in ("quick_skip", "mid_switch")):
            tid = rec.track_id
            if any(-1.0 <= ts - ets <= err_window for ets in err_times.get(tid, ())):
                filtered[idx] = "source_error_skip"

        if rapid:
            if chain and ts - chain[-1][1] > burst_window:
                flush_chain()
            chain.append((idx, ts))
        else:
            # 真正坐下来听完或听了 ≥ quick_skip_seconds 才中断当前翻歌连切链；
            # 未观察到的暂停替换、音源失败 error 等噪音不打断连切链
            meaningful = (
                rec.end_reason == END_ENDED
                or rec.listened >= quick_sec
                or cls_name in ("listen_complete", "listen_effective", "listen_shallow", "mid_switch")
            )
            if meaningful:
                flush_chain()
    flush_chain()

    # 3) 剩余未归类的极短闪过（< flash_skip_seconds）
    if flash_sec > 0.0:
        for idx, ev in enumerate(ordered_events):
            if idx in filtered or ev.get("type") != EV_PLAY_END:
                continue
            rec = PlayRecord.from_event(ev)
            if is_rapid_switch(rec, th) and rec.listened < flash_sec:
                filtered[idx] = "flash_skip"

    return filtered


def detect_filtered_skips(events: Sequence[Dict[str, Any]], cfg: Config) -> Dict[str, str]:
    """公开便捷函数：对任意事件序列按时间排序后识别中性跳过，返回 {event_id: reason}。"""
    ordered = sorted(events, key=lambda e: float(e.get("ts") or 0.0))
    by_idx = classify_filtered_skips(ordered, cfg)
    return {str(ordered[idx].get("event_id") or f"#{idx}"): reason for idx, reason in by_idx.items()}


class LoopState:
    """单曲循环的跨播放状态：连续播放计数、每首歌累计已发放的循环加成（有上限）。"""

    def __init__(self, last_track: Optional[str] = None, consecutive: int = 0,
                 qual_count: Optional[Dict[str, int]] = None, granted: Optional[Dict[str, float]] = None):
        self.last_track = last_track
        self.consecutive = consecutive
        self.qual_count = Counter(qual_count or {})
        self.granted = Counter(granted or {})

    def qualifies(self, rec: PlayRecord, listen_signal: Optional[str], th: Dict[str, Any]) -> bool:
        if rec.track_id == self.last_track:
            self.consecutive += 1
        else:
            self.last_track = rec.track_id
            self.consecutive = 1
        by_replay = rec.replay_count >= 1
        by_consecutive = self.consecutive >= int(th["loop_consecutive_plays"])
        by_loop_mode = rec.loop_mode and listen_signal == "listen_complete"
        if not (by_replay or by_consecutive or by_loop_mode):
            return False
        self.qual_count[rec.track_id] += 1
        return True

    def bonus(self, track_id: str, rec: PlayRecord, w: Dict[str, Any]) -> float:
        """首次循环 +loop；之后每次 +loop_extra；单曲累计不超过 loop_cap_per_track。"""
        # 首次 +loop；此后每结算一次 +loop_extra；同一次播放实例内的额外重放各 +loop_extra
        # （连续播放的每一次都是一次独立结算，不再在这里重复计入）
        base = float(w["loop"]) if self.qual_count[track_id] <= 1 else float(w["loop_extra"])
        extra = float(w["loop_extra"]) * rec.replay_count
        room = float(w["loop_cap_per_track"]) - self.granted[track_id]
        amount = max(0.0, min(base + extra, room))
        self.granted[track_id] += amount
        return amount

    def to_dict(self) -> Dict[str, Any]:
        return {"last_track": self.last_track, "consecutive": self.consecutive,
                "qual_count": dict(self.qual_count), "granted": dict(self.granted)}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "LoopState":
        return cls(d.get("last_track"), int(d.get("consecutive") or 0),
                   d.get("qual_count") or {}, d.get("granted") or {})


def score_play(rec: PlayRecord, cfg: Config, loop: Optional[LoopState] = None
               ) -> List[ScoredSignal]:
    """对一次播放结算信号。调用前必须保证 play_id 未结算过（由 SignalProcessor/存储层保证幂等）。"""
    if any(n in NEUTRALIZING for n in rec.noise):
        return []                       # 音源失败 / 崩溃：不计任何信号
    if rec.end_reason == END_ABANDON:
        return []                       # 长时暂停后放弃：中性，不计分（连正向也不计）
    w = cfg.get("signals.weights", {})
    th = cfg.get("signals.thresholds", {})
    kind_of = _kind_lookup(cfg)
    sigs: List[ScoredSignal] = []

    name = classify_listen(rec, th)
    if name:
        sigs.append(ScoredSignal(name, float(w[name]), kind_of(name), rec.track_id, rec.ts, rec.play_id))

    if loop is not None and loop.qualifies(rec, name, th):
        sigs.append(ScoredSignal("loop", loop.bonus(rec.track_id, rec, w), "implicit",
                                rec.track_id, rec.ts, rec.play_id))

    if rec.seek_back_count >= 1:
        # 回退重听：每次播放最多结算 seek_back_max_per_play 次
        times = min(rec.seek_back_count, int(th["seek_back_max_per_play"]))
        sigs.append(ScoredSignal("seek_back", float(w["seek_back"]) * times, "implicit",
                                 rec.track_id, rec.ts, rec.play_id))

    if rec.recommend_source in (cfg.get("signals.manual_sources") or []):
        sigs.append(ScoredSignal("manual_play", float(w["manual_play"]), "explicit",
                                 rec.track_id, rec.ts, rec.play_id))
    return sigs


def score_event(event: Dict[str, Any], cfg: Config, loop: Optional[LoopState] = None
                ) -> List[ScoredSignal]:
    """对任意事件结算；返回的信号列表可能为空（中性事件）。"""
    etype = event.get("type")
    w = cfg.get("signals.weights", {})
    kind_of = _kind_lookup(cfg)
    tid = event.get("track_id", "")
    ts = float(event.get("ts") or 0.0)
    pid = event.get("play_id")

    if etype == EV_PLAY_END:
        sigs = score_play(PlayRecord.from_event(event), cfg, loop)
    elif etype in (EV_LIKE, EV_UNLIKE, EV_DISLIKE, EV_PLAYLIST_ADD):
        name = {"like": "like", "unlike": "unlike", "dislike": "dislike", "playlist_add": "playlist_add"}[etype]
        sigs = [ScoredSignal(name, float(w[name]), kind_of(name), tid, ts, pid)]
    elif etype == EV_IMPRESSION:
        sigs = [ScoredSignal("impression", float(w["impression_not_played"]), "implicit", tid, ts, pid)]
    else:
        sigs = []            # source_error / abandon / 未知类型：中性
    # 权重为 0 的信号视为“关闭”：不计分、不计数，也不触发软/硬排除（消融“仅显式反馈”时需要）
    return [sig for sig in sigs if sig.weight != 0.0]


def _kind_lookup(cfg: Config):
    explicit = set(cfg.get("signals.explicit_signals", []))
    implicit = set(cfg.get("signals.implicit_signals", []))

    def kind_of(name: str) -> str:
        if name in explicit:
            return "explicit"
        if name in implicit:
            return "implicit"
        return "implicit"

    return kind_of


def profile_weights(cfg: Config, profile: Dict[str, Any]) -> Config:
    """返回一份把 signals.weights 与给定方案合并后的配置（用于权重消融）。"""
    return cfg.override("signals.weights", {**cfg.get("signals.weights", {}), **profile})
