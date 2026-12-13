"""无感自动续播（Auto-DJ）：在当前歌曲接近尾声时静默预排下一首匹配实时口味的歌曲。

洛雪桌面版 v2.12.7 源码核实依据：
- `lxmusic://music/searchPlay?data={name, singer, albumName, interval, playLater: true}`
  将曲目追加至 `tempPlayList`（稍后播放），绝不打断当前曲目；
- 当前曲目播完触发 `handleEnded -> playNext(true)` 时，洛雪优先检查 `tempPlayList.length`，
  即使处于列表循环 / 随机 / 单曲循环模式也会优先无缝续播该曲目；
- 剩余不足 10 秒时洛雪 `usePreloadNextMusic` 会自动预加载 `tempPlayList[0]` 的音频 URL，
  因此在剩余 ≤ 25 秒预排可获得几乎零间隙的续播体验；
- macOS 上 `open -g` 后台派发且洛雪 `open-url` / `useMusicAction.js` 的 `searchPlay` 与 `play`
  分支均不调用 `showWindow()` / `focusWindow()`，不抢占前台焦点。
"""
from __future__ import annotations

import random
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..catalog import Track, normalize_key
from ..rec.rerank import RecContext
from ..signals.rules import END_ERROR, EV_DISLIKE, EV_LIKE, EV_PLAY_END, EV_PLAYLIST_ADD, EV_SOURCE_ERROR, explicit_event

VALID_SCOPES = ("discover", "mixed", "library")
STATE_KEY = "autodj"


class AutoDJController:
    """无感自动续播控制器：持久化配置、尾声静默预排、坏源自动补推与「下一首预告」。"""

    def __init__(self, app: Any):
        self.app = app
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        acfg = app.cfg.get("autodj", {}) or {}
        self.enabled: bool = bool(acfg.get("enabled", False))
        self.scope: str = str(acfg.get("scope", "mixed"))
        if self.scope not in VALID_SCOPES:
            self.scope = "mixed"
        self.prequeue_seconds: float = float(acfg.get("prequeue_seconds", 25.0))
        self.prequeue_ratio: float = float(acfg.get("prequeue_ratio", 0.75))
        self.min_played_seconds: float = float(acfg.get("min_played_seconds", 15.0))
        self.poll_seconds: float = max(0.5, float(acfg.get("poll_seconds", 2.0)))
        self.error_cooldown_seconds: float = float(acfg.get("error_cooldown_minutes", 30.0)) * 60.0
        self.max_consecutive_errors: int = int(acfg.get("max_consecutive_errors", 5))
        self.context_blend_weight: float = float(acfg.get("context_blend_weight", 0.35))
        self.recovery_grace_seconds: float = float(app.cfg.get("lx.error_recovery_grace_seconds", 6.0))
        self.seed_ids: List[str] = []

        # 运行期状态（不落盘）
        self.phase: str = "off"
        self.phase_label: str = "已关闭"
        self.next_up: Optional[Dict[str, Any]] = None
        self.queued_count: int = 0
        self.recovered_count: int = 0
        self.same_song_rescued_count: int = 0
        self.last_action: str = ""
        self.last_action_ts: Optional[float] = None

        self._last_play_id: Optional[str] = None
        self._play_seen_at: float = 0.0
        self._play_start_progress: float = 0.0
        self._prequeued_for_play_id: Optional[str] = None
        self._active_prequeued_track: Optional[Dict[str, Any]] = None
        self._playing_autodj_track: Optional[Dict[str, Any]] = None
        self._last_recovered: Optional[Tuple[str, float]] = None
        self._recovering_tid: Optional[str] = None
        self._song_tried_sources: Dict[str, set] = {}
        self._last_push_attempt: Dict[str, Dict[str, Any]] = {}
        self._context_track_id: Optional[str] = None
        self._next_up_pref_events: int = -1
        self._manual_reroll: bool = False
        self._recent_history: List[str] = []
        self._rerolled_ids: set = set()
        self._failed_ids: Dict[str, float] = {}
        self._consecutive_errors: int = 0

        self._load_state()
        if self.enabled:
            self.phase = "waiting_playback"
            self.phase_label = "等待播放中"

    # ---------- 持久化 ----------
    def _persisted_dict(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "scope": self.scope,
            "prequeue_seconds": round(float(self.prequeue_seconds), 2),
            "prequeue_ratio": round(float(self.prequeue_ratio), 3),
            "min_played_seconds": round(float(self.min_played_seconds), 2),
            "seed_ids": list(self.seed_ids),
        }

    def _load_state(self) -> None:
        store = getattr(self.app, "store", None)
        if store is None:
            return
        try:
            saved = store.load_state(STATE_KEY)
        except Exception:                                 # noqa: BLE001
            saved = None
        if not isinstance(saved, dict):
            return
        if "enabled" in saved:
            self.enabled = bool(saved["enabled"])
        scope = str(saved.get("scope") or self.scope)
        if scope in VALID_SCOPES:
            self.scope = scope
        if saved.get("prequeue_seconds") is not None:
            self.prequeue_seconds = max(5.0, min(90.0, float(saved["prequeue_seconds"])))
        if saved.get("prequeue_ratio") is not None:
            self.prequeue_ratio = max(0.5, min(0.95, float(saved["prequeue_ratio"])))
        if saved.get("min_played_seconds") is not None:
            self.min_played_seconds = max(3.0, min(60.0, float(saved["min_played_seconds"])))
        if isinstance(saved.get("seed_ids"), list):
            self.seed_ids = [str(s) for s in saved["seed_ids"] if s]

    def _save_state(self) -> None:
        store = getattr(self.app, "store", None)
        if store is None:
            return
        try:
            store.save_state(STATE_KEY, self._persisted_dict())
        except Exception as exc:                          # noqa: BLE001
            self.app.last_error = f"保存 Auto-DJ 状态失败：{exc}"

    # ---------- 后台生命周期 ----------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="lxrec-autodj")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)

    def wake(self) -> None:
        self._wake.set()

    def on_player_state(self, _snapshot: Dict[str, Any]) -> None:
        if self.enabled:
            self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.enabled:
                try:
                    self.evaluate_once()
                except Exception as exc:                  # noqa: BLE001
                    self.app.last_error = f"Auto-DJ 异常：{type(exc).__name__}: {exc}"
            self._wake.wait(self.poll_seconds)
            self._wake.clear()

    # ---------- 配置与对外接口 ----------
    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        scope: Optional[str] = None,
        prequeue_seconds: Optional[float] = None,
        prequeue_ratio: Optional[float] = None,
        min_played_seconds: Optional[float] = None,
        seed_ids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        need_collector = False
        refresh_preview = False
        with self._lock:
            if scope is not None:
                if scope not in VALID_SCOPES:
                    raise ValueError(f"scope 只能是 {VALID_SCOPES}")
                if scope != self.scope:
                    self.scope = scope
                    self._rerolled_ids.clear()
                    self.next_up = None
                    self._manual_reroll = False
                    refresh_preview = True
            if prequeue_seconds is not None:
                self.prequeue_seconds = max(5.0, min(90.0, float(prequeue_seconds)))
            if prequeue_ratio is not None:
                self.prequeue_ratio = max(0.5, min(0.95, float(prequeue_ratio)))
            if min_played_seconds is not None:
                self.min_played_seconds = max(3.0, min(60.0, float(min_played_seconds)))
            if seed_ids is not None:
                cleaned = list(dict.fromkeys(str(s) for s in seed_ids if s))
                with self.app.lock:
                    valid = [s for s in cleaned if self.app.catalog.get(s) is not None]
                if valid != self.seed_ids:
                    self.seed_ids = valid
                    self._rerolled_ids.clear()
                    self.next_up = None
                    self._manual_reroll = False
                    refresh_preview = True
            if enabled is not None:
                was = self.enabled
                self.enabled = bool(enabled)
                if self.enabled and not was:
                    self._consecutive_errors = 0
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                    self.phase = "waiting_playback"
                    self.phase_label = "等待播放中"
                    self.last_action = "已开启无感自动续播（不打断当前播放，播至尾声自动预排下一首）"
                    self.last_action_ts = time.time()
                    need_collector = True
                    refresh_preview = True
                elif not self.enabled:
                    self.phase = "off"
                    self.phase_label = "已关闭"
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                    if self.next_up is not None:
                        self.next_up["prequeued"] = False
                    self.last_action = "已关闭自动续播"
                    self.last_action_ts = time.time()
            self._save_state()

        if need_collector and not self.app.demo and self.app.collector is None:
            try:
                self.app.set_collecting(True)
            except Exception:                             # noqa: BLE001
                pass
        if self.enabled:
            self.start()
            if refresh_preview:
                self._refresh_preview_only(time.time())
            self._wake.set()
        self.app.notify_stream()
        return self.status()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            seed_labels: List[Dict[str, str]] = []
            with self.app.lock:
                for sid in self.seed_ids:
                    t = self.app.catalog.get(sid)
                    if t is not None:
                        seed_labels.append({"id": t.id, "title": t.title, "singer": t.artist_name})
            return {
                "enabled": self.enabled,
                "scope": self.scope,
                "prequeue_seconds": self.prequeue_seconds,
                "prequeue_ratio": self.prequeue_ratio,
                "min_played_seconds": self.min_played_seconds,
                "seed_ids": list(self.seed_ids),
                "seed_labels": seed_labels,
                "phase": self.phase,
                "phase_label": self.phase_label,
                "next_up": dict(self.next_up) if self.next_up else None,
                "prequeued_for_play_id": self._prequeued_for_play_id,
                "prequeued_track_id": self._active_prequeued_track["track_id"] if self._active_prequeued_track else None,
                "queued_count": self.queued_count,
                "recovered_count": self.recovered_count,
                "same_song_rescued_count": self.same_song_rescued_count,
                "last_action": self.last_action,
                "last_action_ts": self.last_action_ts,
                "recent_history": list(self._recent_history[-15:]),
            }

    # ---------- 用户快捷干预 ----------
    def action(self, name: str) -> Dict[str, Any]:
        now = time.time()
        if name == "clear_seeds":
            return self.configure(seed_ids=[])

        if name == "reroll":
            with self._lock:
                cur_next = self.next_up
                was_prequeued = bool(cur_next and cur_next.get("prequeued"))
                if cur_next and cur_next.get("track_id"):
                    self._rerolled_ids.add(cur_next["track_id"])
                self.next_up = None
                self._manual_reroll = True
                current_tid = self._current_track_id()
                fresh = self._pick_candidate(current_tid, now)
                if fresh is None and self._rerolled_ids:
                    self._rerolled_ids.clear()
                    fresh = self._pick_candidate(current_tid, now)
                self.next_up = fresh
                self._next_up_pref_events = len(self.app.processor.pref.events)
                if fresh:
                    note = f"已换下一首预告：《{fresh['title']} - {fresh['singer']}》"
                    if was_prequeued:
                        note += "（上一首已送入稍后队列，可点“立即播放”直接切到新预告）"
                        self._prequeued_for_play_id = None
                        self._active_prequeued_track = None
                    self.last_action = note
                else:
                    self.last_action = "当前范围下暂无更多候选可换"
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name == "dislike":
            tid = None
            title = ""
            with self._lock:
                if self.next_up and self.next_up.get("track_id"):
                    tid = str(self.next_up["track_id"])
                    title = str(self.next_up.get("title") or tid)
                    self._rerolled_ids.add(tid)
                    self.next_up = None
                    if self._active_prequeued_track and self._active_prequeued_track.get("track_id") == tid:
                        self._active_prequeued_track = None
                        self._prequeued_for_play_id = None
            if not tid:
                raise ValueError("当前没有可标记的下一首预告")
            self.app.ingest([explicit_event(EV_DISLIKE, tid, now, "default", "manual", "autodj_dislike", None)])
            with self._lock:
                current_tid = self._current_track_id()
                self._manual_reroll = False
                self.next_up = self._pick_candidate(current_tid, now)
                self._next_up_pref_events = len(self.app.processor.pref.events)
                self.last_action = f"已标记《{title}》不想听（软排除），已更新下一首预告"
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name == "play_now":
            with self._lock:
                cand = dict(self.next_up) if self.next_up else self._pick_candidate(self._current_track_id(), now)
                if cand is None:
                    raise ValueError("当前范围下没有可播放的候选歌曲")
                push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_now")
            res_list = self.app.push([push_item], play_later=False)
            opened = bool(res_list and res_list[0].get("opened"))
            with self._lock:
                if opened:
                    self._record_attempt(cand["track_id"], attempt_meta)
                    self._playing_autodj_track = cand
                    self._active_prequeued_track = None
                    self._prequeued_for_play_id = None
                    self._push_history(cand["track_id"])
                    self._manual_reroll = False
                    self.next_up = self._pick_candidate(cand["track_id"], now)
                    self._next_up_pref_events = len(self.app.processor.pref.events)
                    self.last_action = f"已立即播放：《{cand['title']} - {cand['singer']}》"
                else:
                    err = (res_list[0].get("error") if res_list else "") or "无法拉起洛雪"
                    self.last_action = f"立即播放失败：{err}"
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        raise ValueError(f"不支持的 Auto-DJ 操作：{name}")

    # ---------- 核心评估循环 ----------
    def _player_snapshot(self) -> Dict[str, Any]:
        col = getattr(self.app, "collector", None)
        if col is not None:
            lock = getattr(col, "lock", None)
            if lock is not None:
                with lock:
                    snap = dict(getattr(col, "latest", {}) or {})
            else:
                snap = dict(getattr(col, "latest", {}) or {})
            if snap:
                return snap
        cur = getattr(self.app.tracker, "current", None)
        if cur:
            return {
                "status": cur.get("status"),
                "name": cur.get("name"),
                "singer": cur.get("singer"),
                "duration": cur.get("duration"),
                "progress": cur.get("last_progress"),
                "mute": False,
                "volume": 100,
            }
        return {}

    def _current_track_id(self) -> Optional[str]:
        snap = self._player_snapshot()
        name, singer = str(snap.get("name") or ""), str(snap.get("singer") or "")
        if not name:
            return self._context_track_id
        with self.app.lock:
            track = self.app.catalog.lookup_key(name, singer)
            return track.id if track else self._context_track_id

    def _refresh_preview_only(self, now: float) -> None:
        """只计算「下一首预告」，绝不向洛雪发送任何推送指令。"""
        with self._lock:
            if not self.enabled:
                return
            current_tid = self._current_track_id()
            if self.next_up is None or self.next_up.get("track_id") == current_tid:
                self.next_up = self._pick_candidate(current_tid, now)
                self._next_up_pref_events = len(self.app.processor.pref.events)

    def evaluate_once(self, now: Optional[float] = None) -> Dict[str, Any]:
        """执行一次 Auto-DJ 状态评估；满足尾声条件时静默预排 1 首，绝不重复推送。"""
        now = time.time() if now is None else float(now)
        push_payload: Optional[Tuple[Dict[str, Any], str, Dict[str, Any]]] = None
        changed = False

        with self._lock:
            old_sig = (self.phase, self.phase_label, self.next_up["track_id"] if self.next_up else None,
                       bool(self.next_up and self.next_up.get("prequeued")))

            if not self.enabled:
                self.phase, self.phase_label = "off", "已关闭"
                return self.status()

            if self.app.radio.get("on"):
                self.phase = "standby"
                self.phase_label = "连续播放运行中（自动续播让位）"
                changed = old_sig != (self.phase, self.phase_label,
                                      self.next_up["track_id"] if self.next_up else None,
                                      bool(self.next_up and self.next_up.get("prequeued")))
            else:
                snap = self._player_snapshot()
                status = str(snap.get("status") or "")
                name = str(snap.get("name") or "")
                singer = str(snap.get("singer") or "")
                duration = float(snap.get("duration") or 0.0)
                progress = float(snap.get("progress") or 0.0)
                vol = snap.get("volume")
                muted = bool(snap.get("mute")) or (vol is not None and float(vol) <= 0.0)
                ext_noise = self.app.tracker.active_external_noise(now)

                if ext_noise or muted:
                    self.phase = "idle_noise"
                    self.phase_label = "静音中（安静等待）" if muted else "离开/空闲中（不打扰）"
                elif status == "paused":
                    self.phase = "paused"
                    self.phase_label = "已暂停（安静等待）"
                    # 暂停时仅刷新预告，绝不强行开播或入队
                    if self.next_up is None:
                        self.next_up = self._pick_candidate(self._current_track_id(), now)
                        self._next_up_pref_events = len(self.app.processor.pref.events)
                elif status != "playing" or not name or duration <= 0.0:
                    self.phase = "waiting_playback"
                    self.phase_label = "等待播放中"
                    if self.next_up is None:
                        self.next_up = self._pick_candidate(None, now)
                        self._next_up_pref_events = len(self.app.processor.pref.events)
                else:
                    # 正在正常播放
                    key = (normalize_key(name), normalize_key(singer))
                    cur = getattr(self.app.tracker, "current", None)
                    cur_matches = cur is not None and cur.get("key") == key
                    play_id = str(cur["play_id"]) if cur_matches else f"{key[0]}|{key[1]}|{round(duration, 1)}"
                    with self.app.lock:
                        cur_track = self.app.catalog.lookup_key(name, singer)
                    current_tid = cur_track.id if cur_track is not None else (cur.get("track_id") if cur_matches else None)

                    # 切歌检测（含用户手动选歌 & 预排歌曲顺利接播）
                    if play_id != self._last_play_id:
                        self._on_track_switched(key, name, singer, current_tid, play_id, progress, now)

                    # 若当前播放的正是 Auto-DJ 推送的歌且已正常播放 ≥ 10s，清零连续报错计数与同歌试源记录
                    if self._playing_autodj_track is not None:
                        elapsed_play = max(
                            float(cur["listened"]) if cur_matches else 0.0,
                            max(0.0, now - self._play_seen_at),
                        )
                        if elapsed_play >= 10.0:
                            self._consecutive_errors = 0
                            self._song_tried_sources.pop(str(self._playing_autodj_track.get("track_id") or ""), None)

                    # 维护/实时刷新「下一首预告」
                    pref_count = len(self.app.processor.pref.events)
                    need_pick = (
                        self.next_up is None
                        or (current_tid and self.next_up.get("track_id") == current_tid)
                        or self.app.processor.pref.is_excluded(str(self.next_up.get("track_id") or ""), now)
                        or (not self.next_up.get("prequeued") and not self._manual_reroll
                            and pref_count != self._next_up_pref_events)
                    )
                    if need_pick and self._prequeued_for_play_id != play_id:
                        self.next_up = self._pick_candidate(current_tid, now)
                        self._next_up_pref_events = pref_count

                    # 严格幂等：同一播放实例最多预排一次
                    if self._prequeued_for_play_id == play_id:
                        title = self.next_up["title"] if self.next_up else (
                            self._active_prequeued_track["title"] if self._active_prequeued_track else ""
                        )
                        self.phase = "prequeued"
                        self.phase_label = f"已预排《{title}》" if title else "已预排下一首"
                    else:
                        played_sec = self._estimate_played_seconds(cur if cur_matches else None, progress, now)
                        min_played = min(self.min_played_seconds, max(3.0, duration * 0.4))
                        remaining = max(0.0, duration - progress)
                        ratio = progress / duration if duration > 0 else 0.0
                        in_window = (remaining <= self.prequeue_seconds) or (ratio >= self.prequeue_ratio)

                        if played_sec >= min_played and in_window:
                            cand = self.next_up or self._pick_candidate(current_tid, now)
                            if cand is not None:
                                self.next_up = cand
                                self._next_up_pref_events = pref_count
                                push_payload = (self._to_push_item(cand, strategy_prefix="autodj"), play_id, dict(cand))
                            else:
                                self.phase = "standby"
                                self.phase_label = "待命中（当前范围暂无更多候选）"
                        else:
                            self.phase = "standby"
                            if remaining > self.prequeue_seconds:
                                wait_s = max(1, int(remaining - self.prequeue_seconds))
                                self.phase_label = f"待命中（约 {wait_s}s 后自动预排）"
                            else:
                                self.phase_label = "待命中（确认正常收听后预排）"

            new_sig = (self.phase, self.phase_label, self.next_up["track_id"] if self.next_up else None,
                       bool(self.next_up and self.next_up.get("prequeued")))
            changed = changed or (old_sig != new_sig)

        # 在锁外调用 app.push，避免与 app.lock / 外部 subprocess 形成锁竞争
        if push_payload is not None:
            push_item, play_id, cand = push_payload
            res_list = self.app.push([push_item], play_later=True)
            opened = bool(res_list and res_list[0].get("opened"))
            with self._lock:
                if opened and self.enabled and self._last_play_id == play_id:
                    self._record_attempt(cand["track_id"], {"mode": "search", "entry": None})
                    self._prequeued_for_play_id = play_id
                    self._active_prequeued_track = cand
                    if self.next_up and self.next_up.get("track_id") == cand["track_id"]:
                        self.next_up["prequeued"] = True
                        self.next_up["prequeued_at"] = now
                    self._push_history(cand["track_id"])
                    self.queued_count += 1
                    self.phase = "prequeued"
                    self.phase_label = f"已预排《{cand['title']}》"
                    self.last_action = f"已静默预排下一首：《{cand['title']} - {cand['singer']}》"
                    self.last_action_ts = now
                    changed = True
                elif not opened:
                    err = (res_list[0].get("error") if res_list else "") or "推送未打开"
                    self.last_action = f"自动预排失败：{err}"
                    self.last_action_ts = now
                    changed = True

        if changed:
            self.app.notify_stream()
        return self.status()

    def _on_track_switched(
        self,
        key: Tuple[str, str],
        name: str,
        singer: str,
        current_tid: Optional[str],
        play_id: str,
        progress: float,
        now: float,
    ) -> None:
        preq = self._active_prequeued_track
        matched_preq = (
            preq is not None
            and (
                (current_tid and preq.get("track_id") == current_tid)
                or (normalize_key(str(preq.get("title") or "")), normalize_key(str(preq.get("singer") or ""))) == key
            )
        )
        if matched_preq:
            # 预排的歌曲无缝接播成功
            self._playing_autodj_track = preq
            self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self.next_up = None
            self._manual_reroll = False
            self._context_track_id = current_tid
            self.last_action = f"已无缝接播：《{name} - {singer}》"
            self.last_action_ts = now
        else:
            # 用户手动切到其他歌或洛雪自身切歌：保持开启不退出，清空旧预排，以新歌作为最新兴趣线索
            was_tracking = self._last_play_id is not None
            self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self._playing_autodj_track = None
            self.next_up = None
            self._manual_reroll = False
            self._context_track_id = current_tid
            if was_tracking:
                self.last_action = f"跟随你刚点的《{name}》，播至尾声将续播匹配歌曲"
                self.last_action_ts = now

        self._last_play_id = play_id
        self._play_seen_at = now
        self._play_start_progress = progress

    def _estimate_played_seconds(self, cur: Optional[Dict[str, Any]], progress: float, now: float) -> float:
        # 防抖：绝不因用户刚开播就向前拖进度条而把 progress 跳跃误算为正常收听时长
        wall_elapsed = max(0.0, now - self._play_seen_at)
        observed = min(progress, wall_elapsed)
        if cur is not None:
            cur_listened = float(cur.get("listened") or 0.0)
            if cur.get("status") == "playing":
                cur_listened += max(0.0, min(now - float(cur.get("last_ts") or now), 5.0))
            return max(cur_listened, observed)
        return observed

    # ---------- 监听行为事件（先等洛雪自救 → 优先同歌换源 → 最后切下一首） ----------
    def handles_track(self, tid: str) -> bool:
        """该曲目当前是否由 Auto-DJ 管控（避免与 App._retry_watch 重复换源）。"""
        with self._lock:
            return self.enabled and (self._recovering_tid == tid or self._is_autodj_track(tid, time.time()))

    def _prepare_push(self, cand: Dict[str, Any], *, play_later: bool, strategy_prefix: str = "autodj",
                      source: Optional[str] = None, force_search: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        item = self._to_push_item(cand, strategy_prefix=strategy_prefix)
        if source:
            item["source"] = source
        entry = None
        mode = "search"
        if not play_later and not force_search:
            with self.app.lock:
                tr = self.app.catalog.get(cand["track_id"])
            if tr is not None and tr.playable_entries:
                entry = self.app.choose_entry(tr, source)
                if entry is not None:
                    mode = "exact"
                    item["source"] = entry["source"]
        return item, {"mode": mode, "entry": entry}

    def _record_attempt(self, tid: str, attempt: Dict[str, Any]) -> None:
        tried = self._song_tried_sources.setdefault(tid, set())
        if attempt.get("mode") == "exact" and attempt.get("entry"):
            e = attempt["entry"]
            tried.add(("exact", str(e.get("source") or ""), str(e.get("songmid") or "")))
        else:
            tried.add(("search",))
        self._last_push_attempt[tid] = dict(attempt)

    def _next_untried_entry(self, track: Track, tid: str, now: float) -> Optional[Dict[str, Any]]:
        """挑同一首歌尚未尝试过、且近期未失败的其他音源条目（按健康度排序）。"""
        tried = self._song_tried_sources.get(tid) or set()
        candidates = [
            e for e in track.playable_entries
            if ("exact", str(e.get("source") or ""), str(e.get("songmid") or "")) not in tried
            and not self.app._entry_failed_recently(tid, e, now)
        ]
        if not candidates:
            return None
        health = self.app.source_health_summary(now)
        priority = list(self.app.cfg.get("discover.source_priority", ["wy", "tx", "kg", "mg", "kw"]))
        status_rank = {"ok": 0, "unknown": 1, "warn": 2, "bad": 3}

        def sort_key(e: Dict[str, Any]) -> Tuple[int, float, int]:
            src = str(e.get("source") or "")
            h = health.get(src) or {}
            st = status_rank.get(h.get("status", "unknown"), 1)
            rate = h.get("rate")
            prio = priority.index(src) if src in priority else len(priority)
            return (st, -(rate if rate is not None else 0.5), prio)

        candidates.sort(key=sort_key)
        return candidates[0]

    def on_events(self, events: List[Dict[str, Any]]) -> None:
        if not self.enabled or not events:
            return
        now = time.time()
        recover_failed: Optional[Tuple[str, str]] = None
        should_wake = False

        with self._lock:
            for ev in events:
                etype = ev.get("type")
                tid = str(ev.get("track_id") or "")
                if etype in (EV_LIKE, EV_DISLIKE, EV_PLAY_END, EV_PLAYLIST_ADD):
                    should_wake = True
                is_err = (etype == EV_SOURCE_ERROR) or (etype == EV_PLAY_END and ev.get("end_reason") == END_ERROR)
                if not is_err or not tid:
                    continue
                if self._recovering_tid == tid:
                    continue
                if self._is_autodj_track(tid, now):
                    failed_title = tid
                    with self.app.lock:
                        tr = self.app.catalog.get(tid)
                        if tr is not None:
                            failed_title = tr.title
                    recover_failed = (tid, failed_title)

        if recover_failed is not None:
            self._handle_source_error(recover_failed[0], recover_failed[1], now)
        elif should_wake:
            self._wake.set()

    def _is_autodj_track(self, tid: str, now: float) -> bool:
        if self._active_prequeued_track and self._active_prequeued_track.get("track_id") == tid:
            return True
        if self._playing_autodj_track and self._playing_autodj_track.get("track_id") == tid:
            return True
        if self._last_recovered and self._last_recovered[0] == tid and now - self._last_recovered[1] <= 90.0:
            return True
        return False

    def _handle_source_error(self, failed_tid: str, failed_title: str, now: float) -> None:
        with self._lock:
            if not self.enabled or self._recovering_tid == failed_tid:
                return
            if self.app.tracker.active_external_noise(now):
                return
            snap = self._player_snapshot()
            if str(snap.get("status") or "") == "paused" and float(snap.get("duration") or 0.0) > 0.0:
                return
            self._recovering_tid = failed_tid
            grace = max(0.0, float(self.recovery_grace_seconds))
            self.phase = "recovering"
            self.phase_label = f"《{failed_title}》等待洛雪自行换源…"
        self.app.notify_stream()

        def _do_recover() -> None:
            try:
                with self.app.lock:
                    track = self.app.catalog.get(failed_tid)
                # 阶段 1：先给洛雪充足宽限，等待其内部 handleError -> getOtherSource 自动换源恢复
                outcome = self.app.wait_lx_recovery(track, grace)
                if outcome == "recovered":
                    with self._lock:
                        self._consecutive_errors = 0
                        self._song_tried_sources.pop(failed_tid, None)
                        self.phase = "standby"
                        self.phase_label = "待命中"
                        self.last_action = f"《{failed_title}》已由洛雪自行换源恢复播放"
                        self.last_action_ts = time.time()
                    self.app.notify_stream()
                    return
                if outcome == "paused" or not self.enabled:
                    with self._lock:
                        if self.enabled:
                            self.phase = "paused"
                            self.phase_label = "已暂停（安静等待）"
                    self.app.notify_stream()
                    return

                # 确认洛雪未能自行恢复：记录刚失败的精确条目，开始「优先同首歌换别的音源」阶梯
                now2 = time.time()
                with self._lock:
                    last_attempt = self._last_push_attempt.get(failed_tid)
                    if last_attempt and last_attempt.get("mode") == "exact" and last_attempt.get("entry"):
                        self.app._note_entry_failure(failed_tid, last_attempt["entry"])
                        self._record_attempt(failed_tid, last_attempt)
                    tried = self._song_tried_sources.setdefault(failed_tid, set())
                    alt_entry = self._next_untried_entry(track, failed_tid, now2) if track is not None else None
                    can_search_rescue = track is not None and ("search",) not in tried

                # 阶段 2：优先用同一首歌的其他健康曲库音源重推（绝不直接丢弃）
                if alt_entry is not None:
                    alt_src = str(alt_entry["source"])
                    same_item = {
                        "track_id": failed_tid,
                        "recommend_source": "similar",
                        "strategy_id": "autodj+same_song_source_switch",
                        "rank_position": 1,
                        "source": alt_src,
                    }
                    with self._lock:
                        self._record_attempt(failed_tid, {"mode": "exact", "entry": alt_entry})
                        self._last_recovered = (failed_tid, now2)
                        self.phase_label = f"《{failed_title}》正切换 {alt_src} 音源重播…"
                    res_list = self.app.push([same_item], play_later=False)
                    opened = bool(res_list and res_list[0].get("opened"))
                    with self._lock:
                        if opened:
                            self.same_song_rescued_count += 1
                            self.phase = "standby"
                            self.phase_label = "待命中"
                            self.last_action = f"《{failed_title}》音源失败，已自动切换 {alt_src} 音源重试同一首歌"
                        else:
                            self.last_action = f"《{failed_title}》切换 {alt_src} 音源失败"
                        self.last_action_ts = time.time()
                    self.app.notify_stream()
                    return

                # 阶段 3：单源曲库歌精确 ID 均失效时，再对同一首歌尝试一次跨源 searchPlay 抢救（仅一次，不死循环）
                if can_search_rescue:
                    same_search_item = {
                        "track_id": failed_tid,
                        "recommend_source": "similar",
                        "strategy_id": "autodj+same_song_search_rescue",
                        "rank_position": 1,
                    }
                    with self._lock:
                        self._record_attempt(failed_tid, {"mode": "search", "entry": None})
                        self._last_recovered = (failed_tid, now2)
                        self.phase_label = f"《{failed_title}》正跨源检索重试…"
                    res_list = self.app.push([same_search_item], play_later=False, force_search=True)
                    opened = bool(res_list and res_list[0].get("opened"))
                    with self._lock:
                        if opened:
                            self.same_song_rescued_count += 1
                            self.phase = "standby"
                            self.phase_label = "待命中"
                            self.last_action = f"《{failed_title}》精确音源失效，已跨源检索重试同一首歌"
                        else:
                            self.last_action = f"《{failed_title}》跨源检索重试失败"
                        self.last_action_ts = time.time()
                    self.app.notify_stream()
                    return

                # 阶段 4：该歌所有可用音源与跨源检索均确认耗尽，才平滑切换到下一首健康推荐
                with self._lock:
                    self._failed_ids[failed_tid] = now2
                    if self._active_prequeued_track and self._active_prequeued_track.get("track_id") == failed_tid:
                        self._active_prequeued_track = None
                    if self._playing_autodj_track and self._playing_autodj_track.get("track_id") == failed_tid:
                        self._playing_autodj_track = None
                    if self.next_up and self.next_up.get("track_id") == failed_tid:
                        self.next_up = None
                    self._consecutive_errors += 1
                    if self._consecutive_errors > self.max_consecutive_errors:
                        self.phase = "standby"
                        self.phase_label = "连续音源失败，已暂停补推"
                        self.last_action = f"连续 {self.max_consecutive_errors} 首音源失败，暂停自动补推，请检查洛雪音源"
                        self.last_action_ts = now2
                        self.app.notify_stream()
                        return
                    cand = self._pick_candidate(failed_tid, now2)
                    if cand is None:
                        self.phase = "standby"
                        self.phase_label = "待命中（暂无更多健康候选）"
                        self.last_action = f"《{failed_title}》全部音源失败，且当前无更多健康候选"
                        self.last_action_ts = now2
                        self.app.notify_stream()
                        return
                    push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_recover")
                    self._record_attempt(cand["track_id"], attempt_meta)
                    self._last_recovered = (cand["track_id"], now2)
                    self._playing_autodj_track = cand
                    self._push_history(cand["track_id"])

                res_list = self.app.push([push_item], play_later=False)
                opened = bool(res_list and res_list[0].get("opened"))
                with self._lock:
                    if opened:
                        self.recovered_count += 1
                        self.next_up = self._pick_candidate(cand["track_id"], time.time())
                        self._next_up_pref_events = len(self.app.processor.pref.events)
                        self.phase = "standby"
                        self.phase_label = "待命中"
                        self.last_action = f"《{failed_title}》所有可用音源均失败，已切换下一首《{cand['title']} - {cand['singer']}》"
                    else:
                        self.last_action = f"《{failed_title}》自动切换下一首失败"
                    self.last_action_ts = time.time()
                self.app.notify_stream()
            finally:
                with self._lock:
                    if self._recovering_tid == failed_tid:
                        self._recovering_tid = None

        if grace <= 0:
            _do_recover()
        else:
            threading.Thread(target=_do_recover, daemon=True, name="lxrec-autodj-recover").start()

    # ---------- 候选精选（实时偏好 + 当前上下文融合） ----------
    def _prune_failed(self, now: float) -> set:
        expired = [tid for tid, ts in self._failed_ids.items() if now - ts > self.error_cooldown_seconds]
        for tid in expired:
            self._failed_ids.pop(tid, None)
        return set(self._failed_ids.keys())

    def _push_history(self, track_id: str) -> None:
        self._recent_history = [t for t in self._recent_history if t != track_id]
        self._recent_history.append(track_id)
        if len(self._recent_history) > 30:
            self._recent_history = self._recent_history[-30:]

    def _to_push_item(self, cand: Dict[str, Any], strategy_prefix: str = "autodj") -> Dict[str, Any]:
        return {
            "track_id": cand["track_id"],
            "recommend_source": cand.get("recommend_source") or "similar",
            "strategy_id": f"{strategy_prefix}+{cand.get('strategy_id') or 'fusion'}",
            "rank_position": 1,
        }

    def _pick_candidate(self, current_track_id: Optional[str], now: float) -> Optional[Dict[str, Any]]:
        failed_ids = self._prune_failed(now)
        health = self.app.source_health_summary(now)

        with self.app.lock:
            scope_excl, _scope_note = self.app._scope_exclude(self.scope)
            exclude = set(scope_excl) | set(self._recent_history[-20:]) | set(self._rerolled_ids) | failed_ids
            if current_track_id:
                exclude.add(current_track_id)

            # 过滤掉全部已知音源均已失效/拉黑的条目
            for tid, tr in self.app.catalog.tracks.items():
                if tid in exclude or not tr.playable_entries:
                    continue
                if all(
                    self.app._entry_failed_recently(tid, e, now)
                    or health.get(str(e.get("source") or ""), {}).get("status") == "bad"
                    for e in tr.playable_entries
                ):
                    exclude.add(tid)

            pref = self.app.processor.pref
            ctx = RecContext.from_pref(pref, self.app.cfg, now)
            valid_seeds = [s for s in self.seed_ids if self.app.catalog.get(s) is not None]
            cur_track = self.app.catalog.get(current_track_id) if current_track_id else None
            cur_artist_id = cur_track.artist_id if cur_track else None

            if valid_seeds:
                query = self.app.engine.query_from_tracks(valid_seeds)
                recs = self.app.engine.similar_multi(valid_seeds, n=24, ctx=ctx, now=now,
                                                     rng=random.Random(), exclude=exclude)
                scored = [(r, r.score) for r in recs]
            elif self.app._has_taste(pref):
                query = self.app.engine.query_from_pref(pref)
                recs = self.app.engine.personalized(pref, n=24, now=now, exclude=exclude)
                ctx_scores: Dict[str, float] = {}
                if cur_track is not None and (cur_track.tags or cur_track.artist_name):
                    ctx_recs = self.app.engine.similar(cur_track.id, n=16, ctx=ctx, now=now,
                                                       rng=random.Random(), exclude=exclude)
                    ctx_scores = {r.track_id: r.score for r in ctx_recs}
                    # 将纯上下文高分曲目也并入候选池，让用户临时点播的新风格也能自然衔接
                    seen_ids = {r.track_id for r in recs}
                    for cr in ctx_recs[:6]:
                        if cr.track_id not in seen_ids:
                            recs.append(cr)
                            seen_ids.add(cr.track_id)
                blend_w = self.context_blend_weight if ctx_scores else 0.0
                scored = []
                for r in recs:
                    base = r.score
                    cs = ctx_scores.get(r.track_id, base * 0.6)
                    combined = (1.0 - blend_w) * base + blend_w * cs
                    scored.append((r, combined))
            else:
                # 冷启动：优先围绕当前正在听的歌衔接；其次用用户曲库风格；最后热度兜底
                if cur_track is not None:
                    query = self.app.engine.query_from_track(cur_track.id)
                    recs = self.app.engine.similar(cur_track.id, n=24, ctx=ctx, now=now,
                                                   rng=random.Random(), exclude=exclude)
                else:
                    lib_seeds = [t.id for t in self.app.catalog.tracks.values()
                                 if t.origin != "discover" and t.tags][:12]
                    if lib_seeds:
                        query = self.app.engine.query_from_tracks(lib_seeds)
                        recs = self.app.engine.recommend(query, n=24, ctx=ctx, now=now,
                                                         rng=random.Random(), exclude=exclude)
                    else:
                        query = self.app.engine.query_from_pref(pref)
                        recs = self.app.engine.popularity_only(24, ctx=ctx, rng=random.Random(), exclude=exclude)
                scored = [(r, r.score) for r in recs]

            if not scored:
                return None

            # 微调排序：避免连续同艺人连播 & 轻度降权超长群星合唱名（提高 searchPlay 命中率）
            adjusted: List[Tuple[float, Any]] = []
            for rec, val in scored:
                tr = self.app.catalog.get(rec.track_id)
                if tr is None:
                    continue
                adj = float(val)
                if cur_artist_id and tr.artist_id == cur_artist_id:
                    adj *= 0.86
                if tr.origin == "discover" and not tr.playable_entries and len(tr.artist_name) > 40:
                    adj *= 0.82
                adjusted.append((adj, rec))
            if not adjusted:
                return None
            adjusted.sort(key=lambda pair: (-pair[0], pair[1].track_id))
            chosen_rec = adjusted[0][1]
            row = self.app.engine.explain(query, [chosen_rec])[0]
            tr = self.app.catalog.get(chosen_rec.track_id)
            sources = [e["source"] for e in tr.playable_entries] if tr else []
            reasons = list(row.get("reasons") or [])
            if valid_seeds:
                reasons.insert(0, f"围绕已选 {len(valid_seeds)} 首种子续播")
            elif cur_track is not None and not self.app._has_taste(pref):
                reasons.insert(0, f"承接当前播放《{cur_track.title}》")
            return {
                "track_id": row["track_id"],
                "title": row["title"],
                "singer": row["singer"],
                "album": row.get("album") or "",
                "genre": row.get("genre") or "",
                "subgenre": row.get("subgenre") or "",
                "score": row["score"],
                "recommend_source": row["recommend_source"],
                "strategy_id": row["strategy_id"],
                "reasons": reasons,
                "origin": row.get("origin") or (tr.origin if tr else "library"),
                "playable_sources": sources,
                "prequeued": False,
                "prequeued_at": None,
            }
