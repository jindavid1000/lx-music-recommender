"""一体化网页播放器（server 模式）：后端会话状态 + 采集器替代。

- WebPlayer：每个用户一份待播队列 / 当前曲目 / 历史 / 音量播放状态；URL 由无头音源解析服务提供，
  音频由 lxrec 后端 `/api/player/audio` 代理转发给浏览器 HTML5 <audio>。
- WebCollector：与洛雪 SSE Collector 相同的外部接口（latest / lock / stats / describe 等），
  前端上报的状态快照交给它后，复用现有 PlayTracker 生成 play_end / like / source_error 等事件，
  并驱动 Auto-DJ（app._on_collector_state -> autodj.on_player_state）。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from .catalog import normalize_key
from .config import Config


class WebCollector:
    def __init__(self, cfg: Config, tracker, on_events: Callable[[List[Dict[str, Any]]], None],
                 on_state_change: Optional[Callable[[Dict[str, Any]], None]] = None,
                 user_id: str = "default"):
        self.cfg = cfg
        self.tracker = tracker
        self.on_events = on_events
        self.on_state_change = on_state_change
        self.user_id = user_id
        self.lock = threading.RLock()
        self.latest: Dict[str, Any] = {}
        self.last_read = 0.0
        self.last_error: Optional[str] = None
        self.running = True
        self.stats = {"samples": 0, "plays": 0, "reconnects": 0}
        self._sample_seconds = float(cfg.get("lx.sample_seconds", 3))

    def _emit(self, events: List[Dict[str, Any]]) -> None:
        if events and self.on_events is not None:
            self.on_events(events)

    def update(self, snapshot: Dict[str, Any], event: Optional[str] = None) -> List[Dict[str, Any]]:
        """吸收前端上报的播放器状态；返回本次产生的事件（已转发给 on_events）。"""
        now = time.time()
        clean = {k: v for k, v in (snapshot or {}).items() if k not in ("event",)}
        with self.lock:
            prev = dict(self.latest)
            new_name = str(clean.get("name") or "")
            new_singer = str(clean.get("singer") or "")
            prev_name = str(prev.get("name") or "")
            track_changed = bool(new_name) and (
                normalize_key(new_name) != normalize_key(prev_name)
                or normalize_key(new_singer) != normalize_key(str(prev.get("singer") or ""))
            )
            merged = dict(prev)
            merged.update({k: v for k, v in clean.items() if v is not None})
            if track_changed:
                merged["progress"] = float(clean.get("progress") or 0.0)
            self.latest = merged
            self.last_read = now
            snap = dict(merged)
        events: List[Dict[str, Any]] = []
        muted = bool(prev.get("mute")) or (prev.get("volume") is not None and float(prev.get("volume") or 1.0) <= 0.0)
        try:
            if prev_name and (track_changed or event == "ended"):
                if event == "ended":
                    dur = float(prev.get("duration") or 0.0)
                    old = {**prev, "progress": dur or float(prev.get("progress") or 0.0)}
                    if str(old.get("status") or "") != "paused":
                        old["status"] = "playing"
                        events += self.tracker.on_sample(old, now)
                    events += self.tracker.settle(now, None)
                else:
                    self.tracker.catch_up_before_switch(
                        prev_name, str(prev.get("singer") or ""), float(prev.get("progress") or 0.0),
                        str(prev.get("status") or "playing"), muted, now)
                    events += self.tracker.on_sample(prev, now)
            if event == "error":
                events += self.tracker.on_sample({**snap, "status": "error"}, now)
            elif not (event == "ended" and not track_changed and not new_name):
                if track_changed or event in ("play_start", "resume", "pause", "seek", "replay", "state", "ended", None):
                    if new_name or not track_changed:
                        events += self.tracker.on_sample(snap, now)
        except Exception as exc:                      # noqa: BLE001
            self.last_error = f"WebCollector: {type(exc).__name__}: {exc}"
        self.stats["samples"] += 1
        self._emit(events)
        if self.on_state_change is not None:
            try:
                self.on_state_change(snap)
            except Exception:                          # noqa: BLE001
                pass
        return events

    def stop(self) -> None:
        self.running = False

    def describe(self) -> Dict[str, Any]:
        with self.lock:
            snap = dict(self.latest)
        return {
            "connected": True,
            "transport": "web-player",
            "stats": dict(self.stats),
            "last_error": self.last_error,
            "sse_last_event_age": round(time.time() - self.last_read, 1) if self.last_read else None,
            "last_status": snap.get("status"),
        }


class WebPlayer:
    """单用户网页播放器后端状态（浏览器 <audio> 执行实际解码与播放）。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.current: Optional[Dict[str, Any]] = None
        self.queue: List[Dict[str, Any]] = []
        self.history: List[Dict[str, Any]] = []
        self.status = "stoped"
        self.progress = 0.0
        self.duration = 0.0
        self.volume = float(cfg.get("web.default_volume", 65)) / 100.0
        self.mute = False
        self.playback_rate = 1.0
        self.play_id = ""
        self.updated_at = time.time()
        self.source_error = ""

    def _now(self) -> None:
        self.updated_at = time.time()

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            cur = self.current or {}
            vol = self.volume
            return {
                "status": self.status,
                "name": str(cur.get("name") or ""),
                "singer": str(cur.get("singer") or ""),
                "albumName": str(cur.get("album") or ""),
                "duration": float(self.duration or cur.get("duration") or 0.0),
                "progress": float(self.progress or 0.0),
                "volume": float(vol if not self.mute else 0.0),
                "mute": bool(self.mute),
                "playbackRate": float(self.playback_rate or 1.0),
                "collect": None,
                "track_id": str(cur.get("track_id") or ""),
                "play_id": self.play_id,
                "url": str(cur.get("url") or ""),
                "source": str(cur.get("source") or ""),
                "queue": [
                    {"track_id": q.get("track_id"), "title": q.get("name"), "singer": q.get("singer")}
                    for q in list(self.queue)
                ],
                "server_mode": True,
            }

    def play_track(self, track: Dict[str, Any], *, record_history: bool = True) -> Dict[str, Any]:
        with self.lock:
            old = self.current
            if record_history and old is not None and str(old.get("track_id") or "") != str(track.get("track_id") or ""):
                self.history = (self.history + [dict(old)])[-20:]
            self.current = dict(track)
            self.status = "playing"
            self.progress = 0.0
            self.duration = float(track.get("duration") or 0.0)
            self.play_id = uuid.uuid4().hex
            self.source_error = ""
            self._now()
            return self.snapshot()

    def enqueue(self, track: Dict[str, Any]) -> None:
        with self.lock:
            self.queue.append(dict(track))
            self._now()

    def pop_next(self) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self.queue.pop(0) if self.queue else None

    def attach_url(self, track_id: str, url: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            if self.current and str(self.current.get("track_id") or "") == str(track_id):
                self.current["url"] = url
                return self.snapshot()
            for q in self.queue:
                if str(q.get("track_id") or "") == str(track_id):
                    q["url"] = url
                    return self.snapshot()
        return None

    def update_from_client(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            if self.current is None and payload.get("name"):
                # 客户端主动播放（例如直接播解析结果）时同步当前曲
                self.current = {
                    "track_id": payload.get("track_id") or f"client:{payload.get('name')}|{payload.get('singer') or ''}",
                    "name": payload.get("name") or "", "singer": payload.get("singer") or "",
                    "album": payload.get("albumName") or "", "duration": float(payload.get("duration") or 0.0),
                }
            if "progress" in payload:
                try:
                    self.progress = max(0.0, float(payload.get("progress") or 0.0))
                except (TypeError, ValueError):
                    pass
            if "duration" in payload and float(payload.get("duration") or 0.0) > 0:
                self.duration = float(payload.get("duration") or 0.0)
                if self.current is not None:
                    self.current["duration"] = self.duration
            if "volume" in payload and payload.get("volume") is not None:
                try:
                    v = float(payload.get("volume"))
                    self.volume = max(0.0, min(1.0, v / 100.0 if v > 1.0 else v))
                except (TypeError, ValueError):
                    pass
            if "mute" in payload:
                self.mute = bool(payload.get("mute"))
            if "playbackRate" in payload and payload.get("playbackRate"):
                self.playback_rate = float(payload.get("playbackRate") or 1.0)
            st = str(payload.get("status") or "")
            if st in ("playing", "paused", "error", "stoped"):
                self.status = st
            ev = str(payload.get("event") or "")
            if ev == "error":
                self.status = "error"
            self._now()
            return self.snapshot()

    def command(self, action: str, value: Any = None) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        with self.lock:
            if act == "play":
                self.status = "playing"
            elif act == "pause":
                self.status = "paused"
            elif act == "toggle":
                self.status = "paused" if self.status == "playing" else "playing"
            elif act == "seek":
                try:
                    off = float(value)
                except (TypeError, ValueError):
                    raise ValueError("seek 需要数值 offset（秒）")
                if off < 0:
                    raise ValueError("seek 的 offset 不能为负数")
                dur = float(self.duration or (self.current or {}).get("duration") or 0.0)
                self.progress = min(off, dur) if dur > 0 else off
            elif act == "volume":
                try:
                    vol = int(float(value))
                except (TypeError, ValueError):
                    raise ValueError("volume 需要 0–100 的整数")
                if vol < 0 or vol > 100:
                    raise ValueError("volume 必须在 0–100 之间")
                self.volume = vol / 100.0
            elif act == "mute":
                v = value
                if isinstance(v, str):
                    v = v.strip().lower() in ("1", "true", "yes", "on")
                self.mute = bool(v)
            elif act == "next":
                nxt = self.queue.pop(0) if self.queue else None
                if nxt is not None:
                    return self._play_track_locked(nxt)
            elif act == "prev":
                if self.history:
                    prev = self.history.pop()
                    prev.pop("url_headers", None)
                    return self._play_track_locked(prev, record_history=False)
            else:
                raise ValueError(f"未知播放器命令：{action!r}")
            self._now()
            return self.snapshot()

    def _play_track_locked(self, track: Dict[str, Any], record_history: bool = True) -> Dict[str, Any]:
        old = self.current
        if record_history and old is not None and str(old.get("track_id") or "") != str(track.get("track_id") or ""):
            self.history = (self.history + [dict(old)])[-20:]
        self.current = dict(track)
        self.status = "playing"
        self.progress = 0.0
        self.duration = float(track.get("duration") or 0.0)
        self.play_id = uuid.uuid4().hex
        self.source_error = ""
        self._now()
        return self.snapshot()

    def public_state(self) -> Dict[str, Any]:
        snap = self.snapshot()
        cur = self.current or {}
        return {
            "status": snap["status"],
            "name": snap["name"],
            "singer": snap["singer"],
            "albumName": snap["albumName"],
            "duration": snap["duration"],
            "progress": snap["progress"],
            "volume": snap["volume"],
            "mute": snap["mute"],
            "playbackRate": snap["playbackRate"],
            "track_id": snap["track_id"],
            "play_id": snap["play_id"],
            "source": snap["source"],
            "has_url": bool(cur.get("url")),
            "queue": snap["queue"],
            "history_count": len(self.history),
        }
