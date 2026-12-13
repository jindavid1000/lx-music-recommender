"""模拟用户：根据其真实口味向量，把“播放某首歌”变成一次具体的收听结果 + 显式操作。

这是离线评测的闭环关键：推荐结果 → 模拟用户产生细粒度行为 → 真实的信号管线计分 → 更新偏好 → 下一轮推荐。
整条链路上只有“用户怎么反应”是模拟的，信号判定、会话聚合、偏好更新、推荐打分全部是线上同一份代码。

必须明说的局限：模拟规则假设“越合口味 → 越听得久、越会喜欢/循环/回放；不合口味 → 越快跳过、可能点不喜欢”。
这与文献和产品经验一致，但仍是**假设**。因此收敛实验证明的是“信号管线能正确利用这类行为”，
属于机制验证，不是对真实用户行为的证明；后者需要真人试用。
"""
from __future__ import annotations

import bisect
import math
import random
import uuid
import zlib
from typing import Any, Dict, List, Optional, Sequence

from ..catalog import Catalog
from ..config import Config
from ..linalg import add_scaled, dot, normalize
from ..signals import rules as R


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


class SimulatedUser:
    def __init__(self, uid: str, catalog: Catalog, truth: Dict[str, Any], cfg: Config, rng: random.Random):
        self.uid = uid
        self.catalog = catalog
        self.cfg = cfg
        self.rng = rng
        self.sim = cfg.get("eval.sim", {})
        self.truth = truth
        self.latent: Dict[str, Sequence[float]] = truth.get("latent", {})
        self.taste = truth["users"][uid]["taste"]
        self.aff = truth["users"][uid]["aff"]
        self._cdf, self._ids = self._taste_sampler(cfg)

    def _taste_sampler(self, cfg: Config):
        """用户“自己找歌听”时的选择分布（与数据生成器同一个模型）。"""
        p = cfg.get("dataset", {})
        temp = float(p.get("temperature", 0.1)) or 0.1
        scores = []
        for tid, track in self.catalog.tracks.items():
            z = self.latent.get(tid)
            a = dot(self.aff, z) if z else 0.0
            scores.append(a / temp + float(p.get("pop_weight", 0.15)) * math.log1p(100.0 * track.popularity))
        top = max(scores)
        weights = [math.exp(s - top) for s in scores]
        cdf = list(weights)
        for i in range(1, len(cdf)):
            cdf[i] += cdf[i - 1]
        return cdf, list(self.catalog.tracks.keys())

    def affinity(self, track_id: str) -> float:
        z = self.latent.get(track_id)
        return dot(self.aff, z) if z else 0.0

    def drift(self) -> str:
        """口味漂移：换一组全新的偏好子流派，重新生成选择分布。返回新的偏好子流派。"""
        self._drift_count = getattr(self, "_drift_count", 0) + 1
        rng = random.Random(zlib.crc32(f"{self.uid}:drift{self._drift_count}".encode()) & 0xFFFFFFFF)
        names = sorted(self.truth.get("sub_c", {}))
        picked = rng.sample(names, min(2, len(names)))
        taste = [0.0] * len(self.aff)
        for name in picked:
            add_scaled(taste, self.truth["sub_c"][name], 1.0)
        mood = self.truth.get("mood_c", {})
        if mood:
            add_scaled(taste, mood[rng.choice(sorted(mood))], 0.35)
        self.taste = normalize(taste)
        hidden_weight = float(self.cfg.get("dataset.hidden_weight", 0.45))
        hidden = normalize([rng.gauss(0.0, 1.0) for _ in taste])     # 与生成器一致：单位隐藏因子
        self.aff = normalize([t + hidden_weight * h for t, h in zip(self.taste, hidden)])
        self._cdf, self._ids = self._taste_sampler(self.cfg)
        return "+".join(n.split("|")[1] for n in picked)

    def pick_own_track(self, rng: Optional[random.Random] = None) -> str:
        idx = bisect.bisect(self._cdf, (rng or self.rng).random() * self._cdf[-1])
        return self._ids[min(idx, len(self._ids) - 1)]

    def play(self, track_id: str, now: float, recommend_source: str = "manual", strategy_id: str = "none",
            rank_position: Optional[int] = None) -> List[Dict[str, Any]]:
        """模拟播放一首歌，返回行为事件（play_end + 可能的显式反馈）。"""
        rng = self.rng
        s = self.sim
        track = self.catalog.get(track_id)
        duration = float(track.duration or 240)
        aff = self.affinity(track_id)

        p_skip = _clip(float(s["p_skip_base"]) - float(s["p_skip_slope"]) * aff, 0.03, 0.75)
        p_complete = _clip(float(s["p_complete_base"]) + float(s["p_complete_slope"]) * aff, 0.02, 0.97)
        roll = rng.random()
        if roll < p_skip:
            ratio, end_reason, complete = rng.uniform(0.01, 0.09), R.END_NEXT, False
        elif roll < p_skip + p_complete:
            ratio, end_reason, complete = rng.uniform(0.92, 1.0), R.END_ENDED, True
        else:
            ratio, end_reason, complete = rng.uniform(0.18, 0.88), R.END_NEXT, False
        listened = duration * ratio
        wall = listened
        noise: List[str] = []
        loop_mode = False

        # 与口味无关的噪音事件：正确的管线必须把它们判为中性
        roll = rng.random()
        base = 0.0
        for prob, kind in (("p_source_error", "source_error"), ("p_crash", "crash"),
                           ("p_abandon", "abandon"), ("p_stutter", "stutter")):
            base += float(s[prob])
            if roll < base:
                if kind in ("source_error", "crash"):
                    end_reason = R.END_ERROR if kind == "source_error" else R.END_CRASH
                    noise.append(R.N_SOURCE_ERROR if kind == "source_error" else R.N_CRASH)
                elif kind == "abandon":
                    end_reason = R.END_ABANDON
                    wall += float(self.cfg.get("signals.thresholds.long_pause_minutes", 10)) * 60 + 120
                else:
                    wall += rng.uniform(20.0, 90.0)      # 卡顿/暂停：墙钟时间变长，有效收听不变
                    noise.append(R.N_STUTTER)
                break

        false_skip = False
        if getattr(self, "naive_noise", False):
            # 消融用：还原成“没做噪音过滤的朴素采集器”会产生的事件——
            # 音源失败被看成“放了几秒就切走”，卡顿时间被算成有效收听，长暂停后切歌照常算负反馈。
            if R.N_SOURCE_ERROR in noise:
                end_reason, listened, wall, noise = R.END_NEXT, min(8.0, duration), min(8.0, duration), []
                false_skip = True
            elif R.N_CRASH in noise:
                return []                       # 异常退出：这条播放根本没被记录
            elif end_reason == R.END_ABANDON:
                end_reason = R.END_NEXT
            if R.N_STUTTER in noise:
                listened, wall, noise = wall, wall, []

        events: List[Dict[str, Any]] = []
        if end_reason == R.END_ENDED:
            p_like = _clip(float(s["p_like_base"]) + float(s["p_like_slope"]) * max(aff - 0.25, 0.0), 0.0, 0.25)
            loop_mode = aff > 0.45 and rng.random() < float(s["p_loop_slope"]) * (aff - 0.45)
        else:
            p_like = 0.0

        play_id = uuid.uuid4().hex
        record = R.PlayRecord(
            play_id=play_id, track_id=track_id, duration=duration, listened=listened, wall=wall,
            end_reason=end_reason, loop_mode=loop_mode,
            seek_back_count=1 if (aff > 0.3 and rng.random() < 0.24 * (aff - 0.3)) else 0,
            recommend_source=recommend_source, strategy_id=strategy_id, rank_position=rank_position,
            noise=tuple(noise), ts=now, user_id=self.uid,
        )
        play_event = record.to_event()
        if false_skip:
            play_event["sim_origin"] = "source_error"      # 只供评测统计“被误记为跳过”的次数
        events.append(play_event)
        if R.N_SOURCE_ERROR in noise:
            events.append({"event_id": f"{play_id}:{R.EV_SOURCE_ERROR}", "type": R.EV_SOURCE_ERROR,
                           "ts": now, "user_id": self.uid, "track_id": track_id, "play_id": play_id})

        if p_like and rng.random() < p_like:
            events.append(R.explicit_event(R.EV_LIKE, track_id, now + 1, self.uid, recommend_source,
                                          strategy_id, rank_position, play_id))
        if p_like and rng.random() < p_like * 0.5:
            events.append(R.explicit_event(R.EV_PLAYLIST_ADD, track_id, now + 2, self.uid, recommend_source,
                                           strategy_id, rank_position, play_id))
        if not complete and ratio < 0.5 and aff < -0.05 and rng.random() < float(s["p_dislike"]):
            events.append(R.explicit_event(R.EV_DISLIKE, track_id, now + 1, self.uid, recommend_source,
                                           strategy_id, rank_position, play_id))
        return events


def impression_events(step: int, track_ids: Sequence[str], now: float, user_id: str,
                      strategy_id: str) -> List[Dict[str, Any]]:
    """推荐位曝光但未点击：只用于排序微调。event_id 带 user/step，保证幂等。"""
    return [{"event_id": f"imp:{user_id}:{step}:{tid}", "type": R.EV_IMPRESSION, "ts": now,
             "user_id": user_id, "track_id": tid, "recommend_source": "similar",
             "strategy_id": strategy_id, "rank_position": i + 1}
            for i, tid in enumerate(track_ids)]
