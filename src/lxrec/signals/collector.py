"""洛雪开放 API 采集器。

事实依据（官方文档 https://lxmusic.toside.cn/desktop/open-api ，v2.7.0 起支持）：
- SSE 端点 /subscribe-player-status?filter=... 连接后先推一次全量状态，之后只推**变更字段**；
- 可用字段：status(playing/paused/error/stoped)、name、singer、albumName、duration、progress、
  playbackRate、collect、volume、mute 等；
- 没有“播放模式/循环模式”字段，也没有“是否窗口失焦/是否拔耳机”字段。

因此：
- 进度每 sample_seconds(默认 3 秒) 采样一次，据此累计有效收听时长与 listen_ratio；
- 循环模式靠“同一首歌紧接着再次从开头播放 / 连续播放 ≥ 2 次 / 自然播完后又播同一首”推断；
- 失焦、拔耳机等开放 API 拿不到的噪音，由外部辅助脚本通过 /api/noise 上报（见 docs/04）；
- 音源失败表现为 status=error，单独记 source_error，绝不算负反馈。
"""
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..catalog import normalize_key
from ..config import Config
from ..lx.openapi import FILTER, SSEClient
from .rules import (END_ABANDON, END_CRASH, END_ENDED, END_ERROR, END_NEXT, END_STOP, EV_LIKE,
                    EV_PLAY_END, EV_SOURCE_ERROR, EV_UNLIKE, N_CRASH, N_HEADPHONES_OFF, N_PAUSED,
                    N_SOURCE_ERROR, N_STUTTER, N_UNFOCUSED, N_VOLUME_ZERO, explicit_event)

class PlayTracker:
    """把播放器状态样本变成行为事件（纯状态机，便于单测与离线回放）。

    resolver(title, singer) -> (track_id, attribution dict | None)
        把“歌名+歌手”解析成目录里的歌曲，并带上推荐归因（recommend_source / strategy_id / rank_position）。
    """
    def __init__(self, cfg: Config, resolver: Optional[Callable[[str, str], Tuple[Optional[str], Optional[Dict[str, Any]]]]] = None,
                 user_id: str = "default"):
        self.cfg = cfg
        self.sample = float(cfg.get("lx.sample_seconds", 3))
        self.th = cfg.get("signals.thresholds", {})
        # 状态机的几个容差（与采样粒度有关），全部来自配置；含义见 docs/03 第 9 节
        self.t_replay_start = float(cfg.get("lx.replay_start_window_seconds", 0.5))
        self.t_replay_end = float(cfg.get("lx.replay_end_window_factor", 2.5)) * self.sample \
            + float(cfg.get("lx.replay_end_window_seconds", 1.0))
        self.t_max_gap = float(cfg.get("lx.max_sample_gap_factor", 2.5)) * self.sample
        self.t_stutter_hold = float(cfg.get("lx.stutter_hold_fraction", 0.8)) * self.sample
        self.t_progress_eps = float(cfg.get("lx.progress_epsilon_seconds", 0.15))
        self.t_forward_seek = float(cfg.get("lx.forward_seek_tolerance_seconds", 2.0))
        # 收藏状态的两个保护（真机联调发现洛雪的 collect 会抖动）：
        #  - 刚切歌的几秒内 collect 可能先 true 后 false（歌明明在收藏里），这段时间不结算；
        #  - 连接刚建立时收藏列表可能还没加载完，由采集器在 tick 里把 collect 字段先屏蔽掉。
        self.collect_settle = float(cfg.get("lx.collect_settle_seconds", 5))
        self.user_id = user_id
        self.resolver = resolver or (lambda t, s: (None, None))
        self.current: Optional[Dict[str, Any]] = None
        self.fields: Dict[str, Any] = {}
        self.external_noise: set = set()
        # 带租约的外部噪音：上报方必须定期续约，到期自动失效——外部脚本崩掉时不会把“人不在”永久钉住
        self.noise_until: Dict[str, float] = {}
        self.last_key: Optional[Tuple[str, str]] = None
        self.last_end_reason: Optional[str] = None
        self._error_key: Optional[Tuple[str, str]] = None     # 正在报 status=error 的那首（同一首只记一次 source_error）
        self.stats = {"samples": 0, "plays": 0, "reconnects": 0}

    # ---------- 外部输入 ----------
    def set_noise(self, kind: str, active: bool, ttl_seconds: Optional[float] = None,
                 now: Optional[float] = None) -> None:
        """开放 API 拿不到的噪音（失焦 / 拔耳机 / 人不在）由外部上报。

        ttl_seconds 是租约：带租约的噪音到期即失效，上报方需要持续续约；不带租约的一直有效，直到被显式关闭。
        """
        if not active:
            self.external_noise.discard(kind)
            self.noise_until.pop(kind, None)
            return
        self.external_noise.add(kind)
        if ttl_seconds is None:
            self.noise_until.pop(kind, None)
        else:
            self.noise_until[kind] = (time.time() if now is None else now) + float(ttl_seconds)

    def active_external_noise(self, now: float) -> set:
        """当前仍在外部噪音状态里的种类（顺手清掉已过期的租约）。"""
        for kind in [k for k, until in self.noise_until.items() if now >= until]:
            self.external_noise.discard(kind)
            self.noise_until.pop(kind, None)
        return set(self.external_noise)

    def on_sample(self, state: Dict[str, Any], now: float) -> List[Dict[str, Any]]:
        """每 sample_seconds 调用一次；state 是 SSE 累积出来的最新字段。返回新产生的事件。"""
        if not state:
            return []
        self.stats["samples"] += 1
        events: List[Dict[str, Any]] = []
        name, singer = str(state.get("name") or ""), str(state.get("singer") or "")
        duration = float(state.get("duration") or 0.0)
        progress = float(state.get("progress") or 0.0)
        status = str(state.get("status") or "")
        rate = float(state.get("playbackRate") or 1.0) or 1.0

        key = (normalize_key(name), normalize_key(singer))
        if not name or duration <= 0 or status in ("stoped",):
            if status == "error" and name:
                # 真机：音源解析失败时洛雪报 status=error、duration=0，这首歌根本没开始播。
                # 不开播放实例（绝不会算成“不喜欢”），但记一条 source_error，排错时能看到音源失败率。
                events.extend(self._note_source_error(key, name, singer, now))
            if status == "stoped" and self.current is not None:
                events.extend(self._close(now, END_STOP))
            return events
        self._error_key = None
        # 单曲循环时洛雪上报的仍是同一首歌（name/singer 不变），只有进度跳回开头：
        # 上一遍已播到结尾、现在进度回到起点且处于播放态 → 结算上一遍，并开一个新的播放实例（标记循环模式）。
        replay = (self.current is not None and key == self.current["key"]
                  and status == "playing"
                  and progress <= self.sample * rate + self.t_replay_start
                  and self.current["duration"] - self.current["last_progress"] <= self.t_replay_end)
        if self.current is None or key != self.current["key"] or replay:
            prev = self.current
            events.extend(self._close(now, END_ENDED if replay else None))
            init_collect = state.get("collect") if isinstance(state.get("collect"), bool) else None
            cur = self._open(key, name, singer, duration, progress, status, now,
                             str(state.get("albumName") or ""), collect=init_collect)
            # 紧接着又播同一首（且上一首是自然结束）：视为循环模式
            if prev is not None and prev["key"] == key and replay:
                cur["loop_mode"] = True
            self.current = cur
            self.stats["plays"] += 1
            return events

        cur = self.current
        dt = max(0.0, min(now - cur["last_ts"], self.t_max_gap))
        # volume 未上报（None）时不按静音处理，避免 SSE 首帧缺失 volume 时误记 volume_zero 导致收听时长归零
        vol = state.get("volume")
        muted = bool(state.get("mute")) or (vol is not None and float(vol) <= 0.0)
        active_noise = self.active_external_noise(now)
        if status == "paused":
            active_noise.add(N_PAUSED)
        if muted:
            active_noise.add(N_VOLUME_ZERO)

        if status == "playing" and not active_noise:
            delta = progress - cur["last_progress"]
            expected = dt * rate
            if delta <= -float(self.th["seek_back_seconds"]):
                cur["seek_back_count"] += 1          # 回退 ≥ 10 秒：回退重听
                cur["listened"] += dt
            elif abs(delta) < self.t_progress_eps and dt >= self.t_stutter_hold:
                active_noise.add(N_STUTTER)         # 进度不动：缓冲/卡顿，不计收听
                cur["neutral"] += dt
            elif delta > expected + self.t_forward_seek:
                cur["listened"] += dt                # 向前拖动：仍在听
            else:
                cur["listened"] += dt
        else:
            cur["neutral"] += dt
        cur["wall"] += dt
        cur["noise"].update(active_noise)
        if status == "paused" and cur.get("paused_since") is None:
            cur["paused_since"] = now
        if status != "paused":
            cur["paused_since"] = None

        # 收藏状态变化（只对当前这首歌生效）
        collect = state.get("collect")
        if isinstance(collect, bool):
            if now - cur["start"] < self.collect_settle:
                # 稳定期内静默跟随基线（不发射事件），避免稳定期刚过但下一次采样未到时红心被吞
                cur["collect"] = collect
            else:
                if cur["collect"] is True and collect is False:
                    events.append(explicit_event(EV_UNLIKE, cur["track_id"], now, self.user_id,
                                                 cur["recommend_source"], cur["strategy_id"],
                                                 cur["rank_position"], cur["play_id"]))
                elif cur["collect"] is False and collect is True:
                    events.append(explicit_event(EV_LIKE, cur["track_id"], now, self.user_id,
                                                 cur["recommend_source"], cur["strategy_id"],
                                                 cur["rank_position"], cur["play_id"]))
                cur["collect"] = collect

        cur["last_progress"], cur["last_ts"], cur["status"] = progress, now, status
        if status == "error":
            events.extend(self._close(now, END_ERROR))
        return events

    def catch_up_before_switch(self, name: str, singer: str, progress: float, status: str,
                               muted: bool, now: float) -> None:
        """切歌瞬间把上一拍到切歌之间的有效播放尾段补齐到当前实例。

        解决两类真实丢失：
        1) 用户开播 1–2.8 秒就快切（尚未等到首个 3s 采样），此前 wall=0 导致 quick_skip 被静默丢弃；
        2) 歌曲自然播完前的最后 0–3 秒未及采样，补齐进度后可准确识别 END_ENDED 与完播率。
        仅在确认播放中、无噪音且进度确实前进时补记；暂停/静音曲目绝不误判为快切。
        """
        cur = self.current
        if cur is None:
            return
        if cur["key"] != (normalize_key(name), normalize_key(singer)):
            return
        if status != "playing" or muted or self.active_external_noise(now):
            return
        prog = float(progress or 0.0)
        if prog <= cur["last_progress"] + 0.05:
            return
        dt = max(0.0, min(now - cur["last_ts"], self.t_max_gap))
        if dt <= 0.05:
            return
        cur["listened"] += dt
        cur["wall"] += dt
        cur["last_progress"] = min(cur["duration"], max(cur["last_progress"], prog))
        cur["last_ts"] = now
        cur["status"] = status

    def flush(self, now: float) -> List[Dict[str, Any]]:
        """采集器停止时调用：当前播放按“用户停止”结算（不产生负向信号）。"""
        return self._close(now, END_STOP)

    def interrupted(self, now: float) -> List[Dict[str, Any]]:
        """重连成功但中间断过：上一条播放实例按异常退出结算（中性，不计分）。"""
        self.stats["reconnects"] += 1
        return self._close(now, END_CRASH)

    def settle(self, now: float, end_reason: Optional[str] = None) -> List[Dict[str, Any]]:
        """显式结算当前播放实例（供 web 播放器在 ended 时以 END_ENDED 自然结束）。"""
        return self._close(now, end_reason)

    def on_collect(self, collect: Any, now: float) -> List[Dict[str, Any]]:
        """SSE 的 collect 字段变化（收藏 / 取消收藏）一到就结算，不等下一次采样。

        用户点完“喜欢”马上切歌是常见动作：按 3 秒采样会在切歌时把还没看到的收藏变化丢掉。
        """
        cur = self.current
        if cur is None or not isinstance(collect, bool):
            return []
        if now - cur["start"] < self.collect_settle:      # 刚切歌：洛雪的 collect 状态可能还在抖动
            return []
        if cur["collect"] is None:            # 这首歌收藏状态的基线
            cur["collect"] = collect
            return []
        if collect == cur["collect"]:
            return []
        cur["collect"] = collect
        return [explicit_event(EV_LIKE if collect else EV_UNLIKE, cur["track_id"], now, self.user_id,
                               cur["recommend_source"], cur["strategy_id"], cur["rank_position"], cur["play_id"])]

    # ---------- 内部 ----------
    def note_source_error(self, name: str, singer: str, now: float) -> List[Dict[str, Any]]:
        """读线程里看到 status=error：记一条 source_error（同一首连续报错只记一次）。"""
        return self._note_source_error((normalize_key(name), normalize_key(singer)), name, singer, now)

    def clear_source_error(self) -> None:
        self._error_key = None

    def _note_source_error(self, key: Tuple[str, str], name: str, singer: str, now: float) -> List[Dict[str, Any]]:
        """洛雪报 status=error 且时长为 0：这首歌根本没开始播。不开播放实例，只记一条 source_error；同一首连续报错只记一次。"""
        if key == self._error_key:
            return []
        self._error_key = key
        track_id, attribution = self.resolver(name, singer)
        attribution = attribution or {}
        return [{"event_id": f"srcerr:{uuid.uuid4().hex}", "type": EV_SOURCE_ERROR, "ts": now, "user_id": self.user_id,
                 "track_id": track_id or f"unknown:{name}|{singer}",
                 "recommend_source": attribution.get("recommend_source", "queue"),
                 "strategy_id": attribution.get("strategy_id", "none"), "rank_position": attribution.get("rank_position")}]

    def _open(self, key, name, singer, duration, progress, status, now, album: str = "",
              collect: Optional[bool] = None) -> Dict[str, Any]:
        track_id, attribution = self.resolver(name, singer)
        attribution = attribution or {}
        return {
            "key": key, "name": name, "singer": singer, "album": album, "play_id": uuid.uuid4().hex,
            "track_id": track_id or f"unknown:{name}|{singer}",
            # 洛雪里分不清“用户主动点播”和“队列自动播到下一首”，来源不明一律记 queue（不给 +4）；
            # manual 只用于能确认由用户主动发起的播放（看板点播、外部显式上报）
            "recommend_source": attribution.get("recommend_source", "queue"),
            "strategy_id": attribution.get("strategy_id", "none"),
            "rank_position": attribution.get("rank_position"),
            "duration": duration, "start": now, "last_ts": now, "last_progress": progress,
            "status": status, "listened": 0.0, "neutral": 0.0, "wall": 0.0,
            "seek_back_count": 0, "replay_count": 0, "loop_mode": False,
            "paused_since": None, "collect": collect if isinstance(collect, bool) else None, "noise": set(),
        }

    def _close(self, now: float, end_reason: Optional[str] = None) -> List[Dict[str, Any]]:
        cur, self.current = self.current, None
        if cur is None:
            return []
        if end_reason is None:
            remaining = cur["duration"] - cur["last_progress"]
            paused_long = (cur["status"] == "paused" and cur.get("paused_since") is not None
                           and now - cur["paused_since"] > float(self.th["long_pause_minutes"]) * 60)
            if remaining <= self.t_replay_end:
                end_reason = END_ENDED
            elif paused_long:
                end_reason = END_ABANDON
            else:
                end_reason = END_NEXT
        self.last_key, self.last_end_reason = cur["key"], end_reason
        noise = set(cur["noise"])
        if end_reason == END_ERROR:
            noise.add(N_SOURCE_ERROR)
        if end_reason == END_CRASH:
            noise.add(N_CRASH)
        cur.update({"end_reason": end_reason, "ts": now, "noise": noise})
        ev = {
            "event_id": f"{cur['play_id']}:{EV_PLAY_END}", "type": EV_PLAY_END, "ts": now, "user_id": self.user_id,
            "track_id": cur["track_id"], "play_id": cur["play_id"],
            "recommend_source": cur["recommend_source"], "strategy_id": cur["strategy_id"],
            "rank_position": cur["rank_position"], "album": cur.get("album", ""),
            "duration": cur["duration"], "listened": cur["listened"], "wall": cur["wall"],
            "end_reason": end_reason, "loop_mode": cur["loop_mode"], "replay_count": cur["replay_count"],
            "seek_back_count": cur["seek_back_count"], "noise": sorted(noise),
        }
        events = [ev]
        if end_reason == END_ERROR and self._error_key != cur["key"]:      # 读线程已经为这首歌记过就不再重复
            self._error_key = cur["key"]
            events.append({"event_id": f"{cur['play_id']}:{EV_SOURCE_ERROR}", "type": EV_SOURCE_ERROR,
                           "ts": now, "user_id": self.user_id, "track_id": cur["track_id"],
                           "play_id": cur["play_id"]})
        return events


class Collector:
    """后台采集：一个线程读 SSE，一个线程按固定粒度采样。

    start() 之后两个线程都在跑；stop() 结束并把当前播放按“用户停止”结算。
    （曾经 start() 只起了读线程，采样循环只在命令行 collect 的阻塞 run() 里——看板里的“开始采集”其实从不采样。）
    """

    def __init__(self, cfg: Config, tracker: PlayTracker,
                 on_events: Callable[[List[Dict[str, Any]]], None],
                 host: Optional[str] = None, port: Optional[int] = None,
                 on_state_change: Optional[Callable[[Dict[str, Any]], None]] = None):
        self.cfg = cfg
        self.host = host or cfg.get("lx.openapi_host", "127.0.0.1")
        self.port = int(port or cfg.get("lx.openapi_port", 23330))
        self.sample_seconds = float(cfg.get("lx.sample_seconds", 3))
        # 收藏状态的两个保护（真机联调发现洛雪的 collect 会抖动）：
        #  - 连接刚建立的头几秒收藏列表可能还没加载完，collect 不可信 → tick 里先屏蔽；
        #  - 切歌那一批事件里洛雪把新歌的 collect 排在 name 前面连着推，那不是用户操作。
        self.collect_grace = float(cfg.get("lx.collect_grace_seconds", 15))
        self.collect_batch_gap = float(cfg.get("lx.collect_batch_gap_seconds", 0.5))
        # 洛雪源码核实（usePlayEvent.ts / core/player/action.ts / core/music/utils.ts）：
        # 1) <audio> 报错会立刻向开放 API 推 status=error，但洛雪内部紧接着执行 retryNum<2 的 URL 刷新与
        #    getOtherSource() 跨源换源（耗时 3–9 秒），期间开放 API 的 status 不会变为 loading 而是一直停留在 error；
        # 2) 因此 error_debounce 默认给足 10 秒宽限，绝不抢在洛雪自行换源前误判失败；
        # 3) 若洛雪确认全源失败并在 5 秒后通过 addDelayNextTimeout 自动跳走（name 变化且持续 error ≥ 3.5 秒），
        #    切歌瞬间也会准确补记一次 source_error，避免漏报。
        self.error_debounce = float(cfg.get("lx.source_error_debounce_seconds", 10.0))
        self.error_skip_confirm = float(cfg.get("lx.source_error_skip_confirm_seconds", 3.5))
        self.switch_settle_delay = float(cfg.get("lx.switch_settle_delay_seconds", 0.35))
        self._error_epoch = 0
        self._error_since = 0.0
        self._error_target: Optional[Tuple[str, str]] = None
        self._connected_at = 0.0
        self._pending_collect: List[Tuple[float, Any]] = []      # 自上次采样以来收到的 collect 事件（到达时间, 值）
        self._last_valid_progress: Optional[Dict[str, Any]] = None
        self._zero_progress_at = 0.0
        self.tracker = tracker
        self.on_events = on_events
        self.on_state_change = on_state_change
        self.latest: Dict[str, Any] = {}
        self.lock = threading.Lock()                 # 保护 latest（读线程写、采样线程读）
        self._tracker_lock = threading.Lock()        # 保护 tracker：采样、重连结算、停止结算可能同时发生
        self._wake = threading.Event()
        self._switch_timer: Optional[threading.Timer] = None
        self.running = False
        self.last_read = 0.0
        self.last_error: Optional[str] = None
        self._reader: Optional[threading.Thread] = None
        self._ticker: Optional[threading.Thread] = None
        self._client: Optional[SSEClient] = None

    def _read_loop(self) -> None:
        client = SSEClient(self.host, self.port, query=FILTER)      # 不设读超时：洛雪暂停时不推事件，靠连接关闭感知断开
        self._client = client
        backoff = 1.0
        while self.running:
            try:
                client.connect()
                self._connected_at = time.time()
                was_down = time.time() - self.last_read > self.sample_seconds * 3
                if was_down and self.last_read > 0:
                    self._emit(self.interrupted(time.time()))
                with self.lock:
                    self._pending_collect.clear()
                for event, value in client.iter_events():
                    now_ev = time.time()
                    prev_name = None
                    prev_duration = 0.0
                    prev_progress = 0.0
                    if event == "name":                   # 要切歌了：先把“切歌之前就到了”的收藏变化、尾段时长与已确认的出错跳走结算掉
                        with self.lock:
                            prev_name = self.latest.get("name")
                        if prev_name and value != prev_name:
                            self._catch_up_before_switch(now_ev)
                            self._settle_error_before_switch(now_ev)
                        self._settle_collect_before_switch(now_ev)
                    elif event == "status":               # 出错可能只持续一两秒，采样会漏：事件一到就记
                        self._on_status(value, now_ev)
                    with self.lock:
                        prev_duration = float(self.latest.get("duration") or 0.0)
                        prev_progress = float(self.latest.get("progress") or 0.0)
                        self.latest[event] = value
                        if event == "collect":
                            self._pending_collect.append((now_ev, value))
                        elif event == "progress":
                            prog_val = float(value or 0.0)
                            cur_dur = float(self.latest.get("duration") or 0.0)
                            cur_name = str(self.latest.get("name") or "")
                            if prog_val > 0.0 and cur_dur > 0.0 and cur_name:
                                vol = self.latest.get("volume")
                                muted = bool(self.latest.get("mute")) or (vol is not None and float(vol) <= 0.0)
                                self._last_valid_progress = {
                                    "name": cur_name,
                                    "singer": str(self.latest.get("singer") or ""),
                                    "progress": prog_val,
                                    "status": str(self.latest.get("status") or ""),
                                    "muted": muted,
                                    "ts": now_ev,
                                }
                            elif prog_val == 0.0 and cur_dur > 0.0 and prev_progress > 2.0:
                                # 洛雪 setProgress(0, 0) 会先把 progress 置 0、微秒后再把 duration 置 0
                                self._zero_progress_at = now_ev
                        snapshot = dict(self.latest)
                    self.last_read = now_ev
                    backoff = 1.0
                    # 检测到曲目切换或新歌/循环歌音频时长就绪（0 -> >0）：立即唤醒采样线程结算上一首并开新实例
                    if event == "name" and prev_name and value != prev_name:
                        self._schedule_switch_tick()
                    elif event == "duration" and prev_duration <= 0.0 and float(value or 0.0) > 0.0:
                        self._schedule_switch_tick()
                    if self.on_state_change is not None:
                        try:
                            self.on_state_change(snapshot)
                        except Exception:                 # noqa: BLE001
                            pass
            except Exception as exc:  # 网络断开 / 洛雪未启动：退避后重连
                if self.running:       # 主动停止时的“连接已关闭”不算错误
                    self.last_error = str(exc)
                client.close()
                if not self.running:
                    return
                time.sleep(min(backoff, 15.0))
                backoff = min(backoff * 2, 15.0)

    def _catch_up_before_switch(self, now: float) -> None:
        with self.lock:
            lvp = dict(self._last_valid_progress) if self._last_valid_progress else None
            self._last_valid_progress = None
        if not lvp:
            return
        with self._tracker_lock:
            self.tracker.catch_up_before_switch(
                lvp["name"], lvp["singer"], lvp["progress"], lvp["status"], lvp["muted"], lvp["ts"]
            )

    def _settle_collect_before_switch(self, now: float) -> None:
        """读到 name 变化（要切歌了）。用户“点了喜欢 / 取消收藏，然后才切歌”时，3 秒采样看不到中间状态，
        所以在这里用读线程记下的 collect 事件补结算。三条防护：

        - 连接刚建立的头 collect_grace 秒不结算（洛雪启动时收藏列表可能还没加载完）；
        - 与这次切歌几乎同时到达（不足 collect_batch_gap 秒）的 collect 属于切歌那一批，是**新歌**的状态，不算；
        - 只结算给状态里仍是当前实例的那首歌。
        """
        with self.lock:
            key = (normalize_key(str(self.latest.get("name") or "")), normalize_key(str(self.latest.get("singer") or "")))
            pending, self._pending_collect = self._pending_collect, []
        if not pending or now < self._connected_at + self.collect_grace:
            return
        with self._tracker_lock:
            cur = self.tracker.current
            if cur is None or key != cur["key"]:
                return
            events: List[Dict[str, Any]] = []
            for ts, value in pending:
                if now - ts < self.collect_batch_gap:
                    continue
                events += self.tracker.on_collect(value, ts)
        self._emit(events)

    def _settle_error_before_switch(self, now: float) -> None:
        """洛雪在 getMusicPlayUrl 全源失败后会发 status=error 并在 5 秒后自动跳到下一首（addDelayNextTimeout）。
        此时若停留 error 已超过 error_skip_confirm（默认 3.5s）且时长仍为 0，在切走瞬间补记 source_error；
        短于 3.5s 的瞬时切歌 error 则直接忽略。
        """
        with self.lock:
            target = self._error_target
            since = self._error_since
            cur_status = str(self.latest.get("status") or "")
            cur_name = str(self.latest.get("name") or "")
            cur_singer = str(self.latest.get("singer") or "")
            cur_dur = float(self.latest.get("duration") or 0.0)
            if not target or cur_status != "error" or cur_dur > 0.0 or target[0] != cur_name:
                return
            if now - since < self.error_skip_confirm:
                self._error_epoch += 1
                self._error_target = None
                self._error_since = 0.0
                return
            self._error_epoch += 1
            self._error_target = None
            self._error_since = 0.0
        with self._tracker_lock:
            cur = self.tracker.current
            if cur is not None and cur["key"] == (normalize_key(cur_name), normalize_key(cur_singer)):
                return
            events = self.tracker.note_source_error(cur_name, cur_singer, now)
        self._emit(events)

    def _on_status(self, value: Any, now: float) -> None:
        """洛雪的 status 事件。error = 音源解析失败或音频报错。

        洛雪在播放出错时会自行刷新 URL 并通过 getOtherSource() 切换其它音源（耗时 3–9 秒），
        期间开放 API 的 status 停留在 error；直到恢复 playing/paused/加载文字才作废本次出错。
        因此必须等待完整的 error_debounce 宽限窗口，绝不抢在洛雪自行换源前误判失败。
        """
        if value != "error":
            # 任何非 error 状态（playing / paused / 加载中…）都说明洛雪已恢复或进入新状态——取消待确认出错。
            with self.lock:
                self._error_epoch += 1
                self._error_since = 0.0
                self._error_target = None
            if value in ("playing", "paused"):
                with self._tracker_lock:
                    self.tracker.clear_source_error()
            return
        with self.lock:
            name, singer = str(self.latest.get("name") or ""), str(self.latest.get("singer") or "")
            if not name:
                return
            self._error_epoch += 1
            epoch = self._error_epoch
            if self._error_target != (name, singer) or self._error_since <= 0.0:
                self._error_target = (name, singer)
                self._error_since = now
        timer = threading.Timer(self.error_debounce, self._confirm_error, args=(name, singer, epoch))
        timer.daemon = True
        timer.start()

    def _confirm_error(self, name: str, singer: str, epoch: int) -> None:
        with self.lock:
            # 真正“没开始播”且洛雪自行换源也未恢复的失败：仍在出错、还是这首歌、且时长为 0。
            still_error = (epoch == self._error_epoch and str(self.latest.get("status")) == "error"
                           and str(self.latest.get("name") or "") == name
                           and float(self.latest.get("duration") or 0) <= 0)
            if still_error:
                self._error_target = None
                self._error_since = 0.0
        if not still_error:
            return                                     # 洛雪已自行换源恢复，或已切到别的歌
        with self._tracker_lock:
            cur = self.tracker.current
            if cur is not None and cur["key"] == (normalize_key(name), normalize_key(singer)):
                return                                 # 当前播放实例自己的错：留给采样路径
            events = self.tracker.note_source_error(name, singer, time.time())
        self._emit(events)

    def _schedule_switch_tick(self) -> None:
        """切歌后短暂等待同批 SSE 字段（singer / duration / albumName）到齐，随即唤醒采样线程结算。"""
        old = self._switch_timer
        if old is not None:
            old.cancel()
        delay = max(0.05, self.switch_settle_delay)
        timer = threading.Timer(delay, self._wake.set)
        timer.daemon = True
        self._switch_timer = timer
        timer.start()

    def _emit(self, events: List[Dict[str, Any]]) -> None:
        if events:
            self.on_events(events)

    def start(self) -> None:
        """启动读线程与采样线程（重复调用无效果）。"""
        if self.running:
            return
        self.running = True
        self.last_read = 0.0
        self._wake.clear()
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="lxrec-sse")
        self._ticker = threading.Thread(target=self._tick_loop, daemon=True, name="lxrec-tick")
        self._reader.start()
        self._ticker.start()

    def stop(self) -> None:
        self.running = False
        if self._switch_timer is not None:
            self._switch_timer.cancel()
            self._switch_timer = None
        self._wake.set()
        if self._client is not None:
            self._client.abort()                # 唤醒阻塞在 readline 上的读线程并关闭连接（直接 close 会卡住）
        with self._tracker_lock:
            self._emit(self.tracker.flush(time.time()))

    def _tick_loop(self) -> None:
        while self.running:
            try:
                self.tick()
            except Exception as exc:  # 采样或入库出错不能让线程死掉：记下来，看板上能看到
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._wake.wait(self.sample_seconds)
            self._wake.clear()

    def tick(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """采样一次并返回产生的事件（也供外部定时器 / 测试调用）。"""
        now = time.time() if now is None else now
        with self.lock:
            state = dict(self.latest)
            zero_at = self._zero_progress_at
            error_since = self._error_since
            self._pending_collect.clear()             # 这一拍以采样到的状态为准
        # 避开洛雪 setProgress(0, 0) 与 duration=0 之间微秒级的半帧窗口，防止切歌瞬间误判 seek_back / replay
        if (zero_at > 0.0 and 0.0 <= now - zero_at < 0.25
                and float(state.get("progress") or 0.0) == 0.0
                and float(state.get("duration") or 0.0) > 0.0):
            return []
        # 严格遵守 error_debounce：切歌启动期（duration<=0，0.35s switch_tick 或 3s 采样）洛雪常短暂上报 status=error，
        # 绝不能让 PlayTracker.on_sample 绕过 Collector 的 10s 防抖提前发射虚假 source_error 击穿音源健康与连播！
        if str(state.get("status") or "") == "error":
            err_age = (now - error_since) if error_since > 0.0 else 0.0
            if float(state.get("duration") or 0.0) <= 0.0:
                if err_age < self.error_debounce:
                    return []                         # 启动加载期 error：统一交给 _confirm_error / _settle_error_before_switch 确认
            elif err_age < 1.0:
                state["status"] = "paused"            # 播到一半 <1s 瞬时 error 脉冲：暂按缓冲过渡，≥1s 持续报错仍由采样路径结算 END_ERROR
        if now < self._connected_at + self.collect_grace:
            state.pop("collect", None)                # 连接刚建立：洛雪的收藏列表可能还没加载完，collect 不可信
        with self._tracker_lock:
            events = self.tracker.on_sample(state, now)
        self._emit(events)
        return events

    def interrupted(self, now: float) -> List[Dict[str, Any]]:
        """重连成功但中间断过：上一条播放实例按异常退出结算（中性，不计分）。"""
        with self._tracker_lock:
            return self.tracker.interrupted(now)

    def run(self) -> None:
        """阻塞运行到 stop()（或 Ctrl-C）。"""
        self.start()
        try:
            while self.running:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def describe(self) -> Dict[str, Any]:
        return {"running": self.running, "sample_seconds": self.sample_seconds,
                "stats": dict(self.tracker.stats), "last_error": self.last_error,
                "sse_last_event_age": round(time.time() - self.last_read, 1) if self.last_read else None}
