"""播放器适配层：把 lxrec 对洛雪开放 API 的依赖收拢到可切换的 adapter。

- LxAdapter：现有洛雪桌面模式（开放 API 控制 + Scheme URL 推送 + SSE 采集），行为保持不变；
- WebAdapter：server 模式（无头音源解析 + lxrec 后端网页播放器状态 + 音频代理），
  用户只需要浏览器打开看板，不再需要洛雪桌面进程。
配置开关：server.mode = "lx"（默认，兼容旧行为）| "server"（一体化网页音乐服务）。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .catalog import to_simplified
from .lx import openapi, source_host
from .webplayer import WebCollector, WebPlayer


class LxAdapter:
    name = "lx"

    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg
        self.collector = None
        self.player = None

    def ensure_source(self) -> Tuple[bool, str]:
        return openapi.probe(self.app.host, self.app.port)

    def probe(self) -> Tuple[bool, str]:
        return openapi.probe(self.app.host, self.app.port, timeout=2.0)

    def player_state(self) -> Dict[str, Any]:
        ok, message = openapi.probe(self.app.host, self.app.port, timeout=2.0)
        state = None
        if ok:
            try:
                state = openapi.control_status(self.app.host, self.app.port, timeout=2.0)
            except openapi.LXError as exc:
                ok, message, state = False, str(exc), None
        return {"running": bool(ok), "message": message, "state": state, "mode": "lx",
                "lx_open_api": {"reachable": bool(ok), "message": message}}

    def command(self, action: str, value: Any = None) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        if act == "toggle":
            st = self.player_state().get("state") or {}
            act = "pause" if st.get("status") == "playing" else "play"
        params: Dict[str, Any] = {}
        if act == "seek":
            params["offset"] = value
        elif act == "volume":
            params["volume"] = value
        elif act == "mute":
            params["mute"] = value
        try:
            res = openapi.command(self.app.host, self.app.port, act, **params)
        except openapi.LXUnavailableError as exc:
            note = self.app.maybe_launch_lx()
            raise openapi.LXUnavailableError(f"{exc}{note}") from exc
        return {"ok": True, "action": act, "result": res, "player": self.player_state()}

    def push_rows(self, rows: List[Dict[str, Any]], *, play_later: bool, dry_run: bool = False,
                  force_search: bool = False, relaxed_search: bool = False) -> List[Dict[str, Any]]:
        from .lx import pusher

        return pusher.push(rows, limit=int(self.cfg.get("lx.push_limit", 10)), dry_run=dry_run,
                           play_later=play_later)

    def create_collector(self, cfg, tracker, on_events, host, port, on_state_change=None):
        from .signals.collector import Collector

        return Collector(cfg, tracker, on_events, host, port, on_state_change=on_state_change)

    def attach_collector(self, col) -> None:
        self.collector = col


def _duration_from_interval(text: str) -> float:
    raw = str(text or "").strip()
    if not raw:
        return 0.0
    parts = raw.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return 0.0


class WebAdapter:
    name = "server"

    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg
        self.player = WebPlayer(self.cfg)
        self.collector: Optional[WebCollector] = None

    # ---- 解析服务 ----
    def ensure_source(self) -> Tuple[bool, str]:
        try:
            h = source_host.ensure_running(self.cfg)
        except source_host.SourceHostError as exc:
            return False, str(exc)
        return True, f"音源解析服务已连（脚本 {h.get('script') or '?'}）；可用音源 {', '.join(sorted((h.get('sources') or {}).keys()))}"

    def probe(self) -> Tuple[bool, str]:
        h = source_host.health(self.cfg)
        if h is not None:
            return True, f"网页播放器已就绪；{self.ensure_source()[1]}"
        return False, (f"网页播放器已就绪，但音源解析服务未连接（{self.cfg.get('source.host', '127.0.0.1')}:"
                       f"{self.cfg.get('source.port', 23350)}）；请用 `./lxrec serve --mode server` 启动以自动拉起")

    def player_state(self) -> Dict[str, Any]:
        h = source_host.health(self.cfg)
        msg = "网页播放器已就绪" + (f"；解析服务已连（{h.get('script') or '?'}）" if h else "；音源解析服务未连接，无法解析新歌")
        return {
            "running": True,
            "message": msg,
            "mode": "server",
            "state": self.player.public_state(),
            "source_host": {"reachable": h is not None,
                            "message": msg if h is not None else "音源解析服务未连接"},
            "lx_open_api": {"reachable": h is not None, "message": msg},
        }

    # ---- 采集器 ----
    def create_collector(self, cfg, tracker, on_events, host, port, on_state_change=None):
        return WebCollector(cfg, tracker, on_events, on_state_change=on_state_change, user_id=self.app.user_id)

    def attach_collector(self, col) -> None:
        self.collector = col

    def _sync(self, event: Optional[str] = None) -> None:
        sn = self.player.snapshot()
        if self.collector is not None:
            self.collector.update(sn, event=event)
        self.app.notify_stream()

    # ---- 解析 + 播放/入队 ----
    def _resolve_row(self, row: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
        source = str(row.get("entry_source") or "") or None
        song_id = str(row.get("entry_songmid") or "") or None
        name = str(row.get("title") or row.get("name") or "")
        singer = str(row.get("singer") or "")
        album = str(row.get("album") or row.get("albumName") or "")
        quality = str(self.cfg.get("source.quality", "320k") or "320k")
        errors: List[str] = []
        attempts = []
        if source:
            attempts.append({"source": source, "song_id": song_id})
        attempts.append({"source": None, "song_id": None})
        search_name, search_singer, search_album = to_simplified(name), to_simplified(singer), to_simplified(album)
        for att in attempts:
            try:
                res = source_host.resolve(self.cfg, source=att["source"], song_id=att["song_id"],
                                          name=search_name, singer=search_singer, album=search_album, quality=quality)
                url = str(res.get("url") or "")
                if not url:
                    raise source_host.SourceHostError("解析结果没有 URL")
                item = res.get("item") or {}
                dur = float(row.get("duration") or 0.0)
                if dur <= 0.0:
                    dur = _duration_from_interval(row.get("interval") or item.get("interval") or "")
                return ({
                    "track_id": str(row.get("track_id") or ""),
                    "name": name, "singer": singer, "album": album,
                    "duration": dur, "url": url,
                    "source": str(res.get("source") or att["source"] or item.get("source") or ""),
                    "recommend_source": row.get("recommend_source") or "",
                    "strategy_id": row.get("strategy_id") or "",
                    "rank_position": row.get("rank_position"),
                }, "")
            except source_host.SourceHostError as exc:
                errors.append(f"{att['source'] or 'auto'}: {exc}")
        return None, "；".join(errors) or "解析失败"

    def _resolve_track_dict(self, track: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
        """解析队列里延迟解析的曲目（来自 playLater 入队）。"""
        if track.get("url"):
            return track, ""
        row = {
            "track_id": track.get("track_id"), "title": track.get("name"), "singer": track.get("singer"),
            "album": track.get("album"), "duration": track.get("duration"),
            "interval": track.get("interval"), "entry_source": track.get("entry_source"),
            "entry_songmid": track.get("entry_songmid"),
        }
        resolved, err = self._resolve_row(row)
        if resolved is None:
            return None, err
        merged = dict(track)
        merged.update(resolved)
        return merged, ""

    def push_rows(self, rows: List[Dict[str, Any]], *, play_later: bool, dry_run: bool = False,
                  force_search: bool = False, relaxed_search: bool = False) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for row in rows:
            if dry_run:
                results.append({"opened": False, "dry_run": True, "url": row.get("url"),
                                "mode": "server", "error": "dry-run 未解析/未播放"})
                continue
            if play_later:
                # 预排：先入后端待播队列，真正轮到它时再解析 URL（避免一次推多首时把解析服务打爆）
                track = {
                    "track_id": str(row.get("track_id") or ""),
                    "name": str(row.get("title") or row.get("name") or ""),
                    "singer": str(row.get("singer") or ""),
                    "album": str(row.get("album") or ""),
                    "duration": float(row.get("duration") or _duration_from_interval(row.get("interval") or "")),
                    "interval": str(row.get("interval") or ""),
                    "entry_source": row.get("entry_source") or None,
                    "entry_songmid": row.get("entry_songmid") or None,
                    "url": "",
                    "source": str(row.get("entry_source") or ""),
                    "recommend_source": row.get("recommend_source") or "",
                    "strategy_id": row.get("strategy_id") or "",
                    "rank_position": row.get("rank_position"),
                }
                self.player.enqueue(track)
                results.append({"opened": True, "queued": True, "mode": "server", "track_id": track["track_id"],
                                "message": f"已加入待播队列：《{track['name']}》"})
                continue
            track, err = self._resolve_row(row)
            if track is None:
                results.append({"opened": False, "mode": "server", "track_id": row.get("track_id"),
                                "error": f"音源解析失败：{err}"})
                continue
            self.player.play_track(track)
            self._sync(event="play_start")
            results.append({"opened": True, "mode": "server", "url": track["url"], "source": track["source"],
                            "track_id": track["track_id"], "message": f"已开始播放：《{track['name']}》"})
        self.app.notify_stream()
        return results

    def _play_next(self) -> Optional[Dict[str, Any]]:
        """从后端待播队列取下一首并解析播放；跳过解析失败的曲目。"""
        tried = 0
        while self.player.queue and tried < 5:
            tried += 1
            nxt = self.player.pop_next()
            if nxt is None:
                break
            resolved, err = self._resolve_track_dict(nxt)
            if resolved is not None:
                self.player.play_track(resolved)
                self._sync(event="play_start")
                return resolved
            self.app.last_error = f"待播曲目解析失败《{nxt.get('name')}》：{err}"
        return None

    def command(self, action: str, value: Any = None) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        if act in ("next", "skip-next"):
            if self.player.queue:
                got = self._play_next()
                if got is not None:
                    return {"ok": True, "action": "next", "player": self.player_state()}
            # 无预排队列：手动 next 兜底到推荐队列队首（复用 AutoDJ 的立即播放逻辑）
            try:
                if not self.app.autodj.queue.is_initialized():
                    self.app.autodj.ensure_queue()
                if self.app.autodj.queue.head() is not None:
                    st = self.app.autodj.action("play_now")
                    snap = self.player.snapshot()
                    if snap.get("status") == "playing" and snap.get("play_id"):
                        return {"ok": True, "action": "next", "player": self.player_state(), "autodj": st}
            except Exception as exc:                   # noqa: BLE001
                raise RuntimeError(f"手动下一首兜底失败：{type(exc).__name__}: {exc}") from exc
            # 没有任何可播曲目
            return {"ok": True, "action": "next", "player": self.player_state(), "message": "待播队列为空，也没有推荐队首可播"}
        if act in ("prev", "skip-prev"):
            snap = self.player.command("prev", value)
            self._sync(event="play_start" if snap.get("track_id") else "state")
            return {"ok": True, "action": "prev", "player": self.player_state()}
        snap = self.player.command(act, value)
        ev = "pause" if act == "pause" else ("play_start" if act == "play" else ("seek" if act == "seek" else "state"))
        self._sync(event=ev)
        return {"ok": True, "action": act, "player": self.player_state()}

    # ---- 前端状态上报 ----
    def report_client_state(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        event = str(payload.get("event") or "state").strip().lower()
        # 先合并进度/时长/音量（ended 时前端会带 progress=duration）
        snap = self.player.update_from_client(payload)
        if event == "ended":
            # 以 END_ENDED 结算当前播放
            self.player.progress = float(snap.get("duration") or self.player.progress or 0.0)
            self.player.status = "playing" if snap.get("status") == "playing" else snap.get("status") or "playing"
            # 保证 collector 里的 prev 进度跳到末尾，再按 ended 结算
            snap = self.player.snapshot()
            snap["status"] = "playing"
            if self.collector is not None:
                self.collector.update(snap, event="none")
                self.collector.update(snap, event="ended")
            # 自动接播待播队列（Auto-DJ 预排的下一首）
            nxt = self._play_next()
            if nxt is None:
                self.player.status = "stoped"
                self.player._now()
                if self.collector is not None:
                    self.collector.update(self.player.snapshot(), event="state")
            self.app.notify_stream()
            return self.player_state()
        if event == "error":
            self.player.status = "error"
            if self.collector is not None:
                self.collector.update(self.player.snapshot(), event="error")
            self.app.notify_stream()
            return self.player_state()
        if self.collector is not None:
            self.collector.update(self.player.snapshot(), event=event if event != "state" else "state")
        self.app.notify_stream()
        return self.player_state()

    # ---- 独立播放（外部搜歌结果）----
    def play_external(self, item: Dict[str, Any], play_later: bool = False) -> Dict[str, Any]:
        source = str(item.get("source") or "").strip() or None
        song_id = str(item.get("id") or item.get("songmid") or "").strip() or None
        name = str(item.get("name") or "").strip()
        singer = str(item.get("singer") or "").strip()
        album = str(item.get("albumName") or item.get("album") or "").strip()
        if not name and not song_id:
            raise ValueError("缺少歌曲名或 ID")
        res = source_host.resolve(self.cfg, source=source, song_id=song_id, name=to_simplified(name),
                                  singer=to_simplified(singer), album=to_simplified(album),
                                  meta=item.get("meta") if isinstance(item.get("meta"), dict) else None,
                                  item=item, quality=str(self.cfg.get("source.quality", "320k") or "320k"))
        used_source = str(res.get("source") or source or "")
        resolved_item = res.get("item") or {}
        # 跨源降级时以实际解析到的歌曲元数据为准（避免页面显示 qs 的《晴天（杰伦）》但播的是 kw 的《晴天》）
        fallback = bool(source and used_source and used_source != source)
        if fallback or not name:
            name = str(resolved_item.get("name") or name)
            singer = str(resolved_item.get("singer") or singer)
            album = str(resolved_item.get("albumName") or album)
        resolved_id = resolved_item.get("id") or song_id or name
        track = {
            "track_id": f"srch:{used_source}:{resolved_id}",
            "name": name, "singer": singer,
            "album": album, "duration": _duration_from_interval(resolved_item.get("interval") or item.get("interval") or ""),
            "url": str(res.get("url") or ""), "source": used_source or "",
            "recommend_source": "manual_search", "strategy_id": "web_search", "rank_position": None,
        }
        if play_later:
            self.player.enqueue(track)
            self.app.notify_stream()
            return self.player_state()
        self.player.play_track(track)
        self._sync(event="play_start")
        return self.player_state()
