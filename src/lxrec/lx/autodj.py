"""无感自动续播（Auto-DJ）与统一推荐队列（所见即所播）。

单一真相源设计：
- 看板底部「推荐连播队列」与 Auto-DJ 待播队列共享同一份 `RecQueue`（`self.queue`）；
- 视图参数（`mode` / `scope` / `seed_ids` / `limit`）持久化在本地 SQLite `state["autodj"]`；
- Auto-DJ 严格从 `self.queue` 队首取歌预告与尾声静默预排，绝不另起炉灶单独算歌；
- 支持「设为下一首」（直接置顶到队首）、「跳过 / 换一首」、「不喜欢」（移出队列并无缝顺延）与尾部平滑补齐；
- 网页关闭时后台仍按持久化配置维护同一队列并自动预排，重开网页看到第 1 首即正在预告/已预排的那首。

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

import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..catalog import Track, normalize_key
from ..signals.rules import (
    END_ERROR,
    EV_DISLIKE,
    EV_IMPRESSION,
    EV_LIKE,
    EV_PLAY_END,
    EV_PLAYLIST_ADD,
    EV_REVOKE_EXCLUSION,
    EV_SOURCE_ERROR,
    EV_UNLIKE,
    explicit_event,
)
from .recqueue import MAX_LIMIT, VALID_MODES, VALID_SCOPES, RecQueue

STATE_KEY = "autodj"


class AutoDJController:
    """无感自动续播控制器与统一推荐队列管理器。"""

    def __init__(self, app: Any):
        self.app = app
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        acfg = app.cfg.get("autodj", {}) or {}
        self.enabled: bool = bool(acfg.get("enabled", False))
        init_scope = str(acfg.get("scope", "mixed"))
        if init_scope not in VALID_SCOPES:
            init_scope = "mixed"
        init_mode = str(acfg.get("mode", "personalized"))
        if init_mode not in VALID_MODES:
            init_mode = "personalized"
        init_limit = max(1, min(int(acfg.get("queue_size", 12)), MAX_LIMIT))

        self.prequeue_seconds: float = float(acfg.get("prequeue_seconds", 25.0))
        self.prequeue_ratio: float = float(acfg.get("prequeue_ratio", 0.75))
        self.min_played_seconds: float = float(acfg.get("min_played_seconds", 15.0))
        self.poll_seconds: float = max(0.5, float(acfg.get("poll_seconds", 2.0)))
        self.error_cooldown_seconds: float = float(acfg.get("error_cooldown_minutes", 30.0)) * 60.0
        self.max_consecutive_errors: int = int(acfg.get("max_consecutive_errors", 5))
        self.context_blend_weight: float = float(acfg.get("context_blend_weight", 0.35))
        self.recovery_grace_seconds: float = float(app.cfg.get("lx.error_recovery_grace_seconds", 6.0))

        # 统一推荐队列：看板底部列表与 Auto-DJ 待播队列的单一真相源
        self.queue = RecQueue(
            self._compute_for_queue,
            limit=init_limit,
            mode=init_mode,
            scope=init_scope,
        )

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
        self._queue_taste_version: int = -1
        self._queue_catalog_version: int = -1
        self._recent_history: List[str] = []
        self._rerolled_ids: set = set()
        self._dismissed_ids: set = set()
        self._failed_ids: Dict[str, float] = {}
        self._consecutive_errors: int = 0

        self._load_state()
        if self.enabled:
            self.phase = "waiting_playback"
            self.phase_label = "等待播放中"

    # ---------- 视图只读属性（统一代理自 self.queue） ----------
    @property
    def scope(self) -> str:
        return self.queue.scope

    @property
    def mode(self) -> str:
        return self.queue.mode

    @property
    def seed_ids(self) -> List[str]:
        return list(self.queue.seed_ids)

    @property
    def limit(self) -> int:
        return self.queue.limit

    @property
    def queue_version(self) -> int:
        return self.queue.revision

    # ---------- 持久化 ----------
    def _persisted_dict(self) -> Dict[str, Any]:
        qstate = self.queue.state_dict()
        return {
            "enabled": bool(self.enabled),
            "mode": qstate["mode"],
            "scope": qstate["scope"],
            "seed_ids": qstate["seed_ids"],
            "limit": qstate["limit"],
            "prequeue_seconds": round(float(self.prequeue_seconds), 2),
            "prequeue_ratio": round(float(self.prequeue_ratio), 3),
            "min_played_seconds": round(float(self.min_played_seconds), 2),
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
        self.queue.load_state(saved)
        if saved.get("prequeue_seconds") is not None:
            self.prequeue_seconds = max(5.0, min(90.0, float(saved["prequeue_seconds"])))
        if saved.get("prequeue_ratio") is not None:
            self.prequeue_ratio = max(0.5, min(0.95, float(saved["prequeue_ratio"])))
        if saved.get("min_played_seconds") is not None:
            self.min_played_seconds = max(3.0, min(60.0, float(saved["min_played_seconds"])))

    def _save_state(self) -> None:
        store = getattr(self.app, "store", None)
        if store is None:
            return
        try:
            store.save_state(STATE_KEY, self._persisted_dict())
        except Exception as exc:                          # noqa: BLE001
            self.app.last_error = f"保存 Auto-DJ 状态失败：{exc}"

    # ---------- 统一推荐计算回调（由 RecQueue 在锁外调用） ----------
    def _compute_for_queue(
        self,
        view: Dict[str, Any],
        extra_exclude: List[str],
        limit_override: Optional[int],
        rng_seed: int,
    ) -> Tuple[List[Dict[str, Any]], str, List[str]]:
        current_tid = self._current_track_id()
        with self.app.lock:
            rows, note, scope_excl = self.app.compute_queue(
                view,
                extra_exclude,
                limit=limit_override,
                rng_seed=rng_seed,
                current_track_id=current_tid,
            )
            self.app._decorate_rows(rows)
        return rows, note, scope_excl

    # ---------- 队列同步辅助（调用方须持有 self._lock） ----------
    def _queue_exclusions_locked(
        self,
        now: float,
        *,
        current_tid: Optional[str] = None,
        extra_exclude: Sequence[str] = (),
        include_recent: bool = True,
        include_rerolled: bool = True,
    ) -> List[str]:
        failed = self._prune_failed(now)
        excl = set(failed) | set(self._dismissed_ids) | {str(x) for x in extra_exclude if x}
        if include_recent:
            excl.update(self._recent_history[-20:])
        if include_rerolled:
            excl.update(self._rerolled_ids)
        if current_tid:
            excl.add(current_tid)
        return list(excl)

    def _locked_head_info_locked(
        self,
        now: float,
        current_tid: Optional[str],
        *,
        preserve_prequeued: bool = True,
        preserve_pinned: bool = True,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """返回刷新队列时应当锁定在队首的曲目（已预排或用户置顶），前提是它仍有效且未被排除。"""
        banned = set(self._dismissed_ids) | set(self._prune_failed(now))
        if current_tid:
            banned.add(current_tid)
        pref = self.app.processor.pref

        if preserve_prequeued and self._active_prequeued_track:
            ptid = str(self._active_prequeued_track.get("track_id") or "")
            if ptid and ptid not in banned and not pref.is_excluded(ptid, now):
                with self.app.lock:
                    exists = self.app.catalog.get(ptid) is not None
                if exists:
                    return ptid, dict(self._active_prequeued_track)

        if preserve_pinned and self.queue.pinned:
            pid = str(self.queue.pinned)
            if pid not in banned and not pref.is_excluded(pid, now):
                row = self.queue.take(pid)
                if row is not None:
                    return pid, row
        return None, None

    def _sync_next_up_locked(self) -> Optional[Dict[str, Any]]:
        """保证 self.next_up 恒等于统一队列队首（带最新 prequeued / pinned 状态）。"""
        head = self.queue.head()
        if head is None:
            self.next_up = None
            return None
        preq_tid = str(self._active_prequeued_track.get("track_id") or "") if self._active_prequeued_track else ""
        preq_at = self._active_prequeued_track.get("prequeued_at") if self._active_prequeued_track else None
        is_preq = bool(preq_tid and str(head.get("track_id")) == preq_tid)
        head["rank"] = 1
        head["is_next_up"] = True
        head["prequeued"] = is_preq
        head["prequeued_at"] = preq_at if is_preq else None
        head["pinned"] = bool(self.queue.pinned and str(head.get("track_id")) == self.queue.pinned)
        head["queue_state"] = "prequeued" if is_preq else "next_up"
        self.next_up = head
        return head

    def _rebuild_queue_locked(
        self,
        now: float,
        *,
        current_tid: Optional[str] = None,
        preserve_prequeued: bool = True,
        preserve_pinned: bool = True,
        rotate_explore: bool = False,
        clear_impressions: bool = False,
    ) -> bool:
        if current_tid is None:
            current_tid = self._current_track_id()
        keep_id, keep_row = self._locked_head_info_locked(
            now, current_tid, preserve_prequeued=preserve_prequeued, preserve_pinned=preserve_pinned,
        )
        excl = self._queue_exclusions_locked(now, current_tid=current_tid)
        changed = self.queue.rebuild(
            excl,
            keep_head=keep_id,
            keep_row=keep_row,
            rotate_explore=rotate_explore,
            clear_impressions=clear_impressions,
        )
        # 极小曲库兜底：若历史/跳过排除耗尽全部候选，依次放宽 recent_history 与 rerolled_ids
        if self.queue.head() is None and self._recent_history:
            excl_relax = self._queue_exclusions_locked(now, current_tid=current_tid, include_recent=False)
            changed = self.queue.rebuild(
                excl_relax, keep_head=keep_id, keep_row=keep_row,
                rotate_explore=rotate_explore, clear_impressions=clear_impressions,
            ) or changed
        if self.queue.head() is None and self._rerolled_ids:
            self._rerolled_ids.clear()
            excl_relax2 = self._queue_exclusions_locked(
                now, current_tid=current_tid, include_recent=False, include_rerolled=False,
            )
            changed = self.queue.rebuild(
                excl_relax2, keep_head=keep_id, keep_row=keep_row,
                rotate_explore=rotate_explore, clear_impressions=clear_impressions,
            ) or changed

        self._queue_taste_version = self.app.taste_version
        self._queue_catalog_version = self.app.catalog_version
        self._sync_next_up_locked()
        return changed

    def _refill_queue_locked(self, now: float, *, current_tid: Optional[str] = None) -> bool:
        """保留现有队列前部顺序（不重排），剔除失效项后在尾部补齐空缺。"""
        if current_tid is None:
            current_tid = self._current_track_id()
        # 保留已预排项（若其未被排除），不让 _recent_history 把它误剔除
        preq_tid = str(self._active_prequeued_track.get("track_id") or "") if self._active_prequeued_track else ""
        excl = [t for t in self._queue_exclusions_locked(now, current_tid=current_tid) if t != preq_tid]
        changed = self.queue.refill(excl)
        if self.queue.head() is None and self._recent_history:
            excl_relax = [t for t in self._queue_exclusions_locked(now, current_tid=current_tid, include_recent=False)
                          if t != preq_tid]
            changed = self.queue.refill(excl_relax) or changed
        if self.queue.head() is None and self._rerolled_ids:
            self._rerolled_ids.clear()
            excl_relax2 = [t for t in self._queue_exclusions_locked(
                now, current_tid=current_tid, include_recent=False, include_rerolled=False) if t != preq_tid]
            changed = self.queue.refill(excl_relax2) or changed
        self._queue_taste_version = self.app.taste_version
        self._queue_catalog_version = self.app.catalog_version
        self._sync_next_up_locked()
        return changed

    def _ensure_queue_locked(self, now: float, *, current_tid: Optional[str] = None) -> bool:
        """确保统一队列已就绪；若口味或曲库版本发生变化则平滑更新（保留锁定队首），否则保持稳定不抖动。"""
        if current_tid is None:
            current_tid = self._current_track_id()
        if not self.queue.is_initialized():
            return self._rebuild_queue_locked(now, current_tid=current_tid, preserve_prequeued=True, preserve_pinned=True)

        taste_changed = (self._queue_taste_version != self.app.taste_version)
        catalog_changed = (self._queue_catalog_version != self.app.catalog_version)
        if taste_changed or catalog_changed:
            return self._rebuild_queue_locked(
                now, current_tid=current_tid, preserve_prequeued=True, preserve_pinned=True, rotate_explore=False,
            )

        preq_tid = str(self._active_prequeued_track.get("track_id") or "") if self._active_prequeued_track else ""
        excl = [t for t in self._queue_exclusions_locked(now, current_tid=current_tid) if t != preq_tid]
        # 若队列中出现了刚失效/当前播放的歌或短于 limit，仅做无抖动尾部补齐
        pref = self.app.processor.pref
        hard_in_queue = [tid for tid in self.queue.track_ids() if pref.is_excluded(tid, now)]
        excl_all = list(dict.fromkeys(excl + hard_in_queue))
        keep_id, keep_row = self._locked_head_info_locked(now, current_tid, preserve_prequeued=True, preserve_pinned=True)
        changed = self.queue.ensure(excl_all, keep_head=keep_id, keep_row=keep_row)
        if self.queue.head() is None and (self._recent_history or self._rerolled_ids):
            changed = self._rebuild_queue_locked(now, current_tid=current_tid, preserve_prequeued=True, preserve_pinned=True) or changed
        self._sync_next_up_locked()
        return changed

    def ensure_queue(self, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            changed = self._ensure_queue_locked(ts)
        if changed:
            self.app.notify_stream()
        return self.status()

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

    def on_player_state(self, snapshot: Dict[str, Any]) -> None:
        """播放器状态变化：若当前开始播放的曲目正好在队列里，立刻从待播队列消费并顺延；若开启 Auto-DJ 则唤醒评估。"""
        name = str((snapshot or {}).get("name") or "")
        singer = str((snapshot or {}).get("singer") or "")
        status = str((snapshot or {}).get("status") or "")
        if name and status == "playing" and self.queue.is_initialized():
            with self.app.lock:
                tr = self.app.catalog.lookup_key(name, singer)
            if tr is not None:
                changed = False
                with self._lock:
                    preq_tid = str(self._active_prequeued_track.get("track_id") or "") if self._active_prequeued_track else ""
                    # 若处于关闭状态且正在播的歌恰好在推荐列表里，直接移出并尾部补齐（开启状态由 evaluate_once._on_track_switched 统一结算）
                    if not self.enabled and self.queue.has(tr.id) and tr.id != preq_tid:
                        self.queue.consume(tr.id)
                        self._refill_queue_locked(time.time(), current_tid=tr.id)
                        changed = True
                if changed:
                    self.app.notify_stream()
        if self.enabled:
            self._wake.set()

    def on_catalog_updated(self) -> None:
        """曲库同步 / 发现池扩展 / 标签补全后自动刷新统一队列并经 SSE 通知前端。"""
        changed = False
        with self._lock:
            if self.queue.is_initialized():
                changed = self._rebuild_queue_locked(
                    time.time(), preserve_prequeued=True, preserve_pinned=True, rotate_explore=False,
                )
        if changed:
            self.app.notify_stream()

    def on_track_played_now(self, track_id: str) -> None:
        """用户在看板列表点「立即播放」成功后，立刻将该曲目移出待播队列并顺延补齐。"""
        tid = str(track_id or "")
        if not tid:
            return
        changed = False
        with self._lock:
            if self.queue.has(tid):
                self.queue.consume(tid)
                self._push_history(tid)
                if self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == tid:
                    self._active_prequeued_track = None
                    self._prequeued_for_play_id = None
                self._refill_queue_locked(time.time(), current_tid=tid)
                changed = True
        if changed:
            self.app.notify_stream()

    def consume_track(self, track_id: str, now: Optional[float] = None) -> None:
        """供 radio 等复用方消费队列中的一首并尾部补齐。"""
        tid = str(track_id or "")
        if not tid:
            return
        ts = time.time() if now is None else float(now)
        changed = False
        with self._lock:
            if self.queue.consume(tid):
                self._refill_queue_locked(ts, current_tid=tid)
                changed = True
        if changed:
            self.app.notify_stream()

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.enabled:
                try:
                    self.evaluate_once()
                except Exception as exc:                  # noqa: BLE001
                    self.app.last_error = f"Auto-DJ 异常：{type(exc).__name__}: {exc}"
            self._wake.wait(self.poll_seconds)
            self._wake.clear()

    # ---------- 统一推荐视图 / 队列读取接口 ----------
    def get_queue_view(
        self,
        *,
        mode: Optional[str] = None,
        scope: Optional[str] = None,
        seed_ids: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
        refresh: bool = False,
        record_impressions: bool = True,
        persist: bool = True,
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        """获取（或按新条件更新）统一推荐队列。看板 `/api/recommendations` 与 Auto-DJ 共享此唯一队列。"""
        now = time.time()
        changed = False
        with self._lock:
            # 校验参数
            if mode is not None and mode not in VALID_MODES:
                raise ValueError(f"mode 只能是 {VALID_MODES}")
            if scope is not None and scope not in VALID_SCOPES:
                raise ValueError(f"scope 只能是 {VALID_SCOPES}")

            cleaned_seeds: Optional[List[str]] = None
            if seed_ids is not None:
                raw_seeds = list(dict.fromkeys(str(s) for s in seed_ids if s))
                with self.app.lock:
                    cleaned_seeds = [s for s in raw_seeds if self.app.catalog.get(s) is not None]
                if mode == "similar" and not cleaned_seeds:
                    raise ValueError(f"目录里没有这首歌：{raw_seeds}（先在上方搜索并选择种子歌）")
            elif mode == "similar":
                with self.app.lock:
                    existing_valid = [s for s in self.queue.seed_ids if self.app.catalog.get(s) is not None]
                if not existing_valid:
                    raise ValueError("种子相似模式需要先选择至少 1 首种子歌")

            view_changed = self.queue.set_view(mode=mode, scope=scope, seed_ids=cleaned_seeds, limit=limit)
            if view_changed:
                self._rerolled_ids.clear()
                self._active_prequeued_track = None
                self._prequeued_for_play_id = None
                if persist:
                    self._save_state()
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=False,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
                changed = True
            elif refresh:
                # 手动刷新：清除手工置顶并换一批，但若队首已静默塞进洛雪待播队列则保持诚实锁定在 #1
                self.queue.unpin()
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=True,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
                changed = True
            else:
                changed = self._ensure_queue_locked(now)

            preq_id = str(self._active_prequeued_track["track_id"]) if self._active_prequeued_track else None
            preq_at = self._active_prequeued_track.get("prequeued_at") if self._active_prequeued_track else None
            snap = self.queue.snapshot(prequeued_id=preq_id, prequeued_at=preq_at, enabled=self.enabled)
            rows = snap["items"]
            note = snap["note"]
            unrecorded = self.queue.take_unimpressioned(rows) if record_impressions else []
            seed_labels = self._seed_labels_locked()
            meta = {
                "mode": snap["mode"],
                "scope": snap["scope"],
                "seed_ids": snap["seed_ids"],
                "seed_labels": seed_labels,
                "limit": snap["limit"],
                "queue_version": snap["revision"],
                "next_up_track_id": snap["next_up_track_id"],
                "prequeued_track_id": snap["prequeued_track_id"],
                "pinned_track_id": snap["pinned_track_id"],
            }

        # 锁外记录曝光，绝不形成锁竞争（且 EV_IMPRESSION 不触发 taste_version 变更，不会导致队列抖动）
        if record_impressions and unrecorded and self.app.cfg.get("rec.record_impressions", True):
            self.app._record_impressions(unrecorded)
        if changed:
            self.app.notify_stream()
        return rows, note, meta

    def set_view(
        self,
        *,
        mode: Optional[str] = None,
        scope: Optional[str] = None,
        seed_ids: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
        persist: bool = True,
    ) -> Dict[str, Any]:
        """更新统一视图（供电台或外部联动调用），立即同步重建队列。"""
        return self.configure(mode=mode, scope=scope, seed_ids=seed_ids, limit=limit, persist=persist)

    # ---------- 配置与对外接口 ----------
    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        mode: Optional[str] = None,
        scope: Optional[str] = None,
        prequeue_seconds: Optional[float] = None,
        prequeue_ratio: Optional[float] = None,
        min_played_seconds: Optional[float] = None,
        seed_ids: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
        refresh: bool = False,
        persist: bool = True,
    ) -> Dict[str, Any]:
        need_collector = False
        now = time.time()
        with self._lock:
            if mode is not None and mode not in VALID_MODES:
                raise ValueError(f"mode 只能是 {VALID_MODES}")
            if scope is not None and scope not in VALID_SCOPES:
                raise ValueError(f"scope 只能是 {VALID_SCOPES}")

            valid_seeds: Optional[List[str]] = None
            if seed_ids is not None:
                cleaned = list(dict.fromkeys(str(s) for s in seed_ids if s))
                with self.app.lock:
                    valid_seeds = [s for s in cleaned if self.app.catalog.get(s) is not None]

            if prequeue_seconds is not None:
                self.prequeue_seconds = max(5.0, min(90.0, float(prequeue_seconds)))
            if prequeue_ratio is not None:
                self.prequeue_ratio = max(0.5, min(0.95, float(prequeue_ratio)))
            if min_played_seconds is not None:
                self.min_played_seconds = max(3.0, min(60.0, float(min_played_seconds)))

            view_changed = self.queue.set_view(mode=mode, scope=scope, seed_ids=valid_seeds, limit=limit)
            if view_changed:
                self._rerolled_ids.clear()
                self._prequeued_for_play_id = None
                self._active_prequeued_track = None

            if enabled is not None:
                was = self.enabled
                self.enabled = bool(enabled)
                if self.enabled and not was:
                    self._consecutive_errors = 0
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                    self.phase = "waiting_playback"
                    self.phase_label = "等待播放中"
                    self.last_action = "已开启无感自动续播（将按「推荐连播队列」顺序在尾声静默预排）"
                    self.last_action_ts = now
                    need_collector = True
                elif not self.enabled:
                    self.phase = "off"
                    self.phase_label = "已关闭"
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                    self.last_action = "已关闭自动续播"
                    self.last_action_ts = now

            if view_changed:
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=False,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
            elif refresh:
                self.queue.unpin()
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=True,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
            else:
                self._ensure_queue_locked(now)

            if persist:
                self._save_state()

        if need_collector and not self.app.demo and self.app.collector is None:
            try:
                self.app.set_collecting(True)
            except Exception:                             # noqa: BLE001
                pass
        if self.enabled:
            self.start()
            self._wake.set()
        self.app.notify_stream()
        return self.status()

    def _seed_labels_locked(self) -> List[Dict[str, str]]:
        seed_labels: List[Dict[str, str]] = []
        with self.app.lock:
            for sid in self.queue.seed_ids:
                t = self.app.catalog.get(sid)
                if t is not None:
                    seed_labels.append({"id": t.id, "title": t.title, "singer": t.artist_name})
        return seed_labels

    def status(self) -> Dict[str, Any]:
        with self._lock:
            if not self.queue.is_initialized() and len(self.app.catalog) > 0:
                self._ensure_queue_locked(time.time())
            else:
                self._sync_next_up_locked()
            seed_labels = self._seed_labels_locked()
            preq_id = self._active_prequeued_track["track_id"] if self._active_prequeued_track else None
            return {
                "enabled": self.enabled,
                "mode": self.queue.mode,
                "scope": self.queue.scope,
                "limit": self.queue.limit,
                "prequeue_seconds": self.prequeue_seconds,
                "prequeue_ratio": self.prequeue_ratio,
                "min_played_seconds": self.min_played_seconds,
                "seed_ids": list(self.queue.seed_ids),
                "seed_labels": seed_labels,
                "phase": self.phase,
                "phase_label": self.phase_label,
                "next_up": dict(self.next_up) if self.next_up else None,
                "queue_version": self.queue.revision,
                "queue_size": len(self.queue.items),
                "queue_track_ids": self.queue.track_ids(),
                "pinned_track_id": self.queue.pinned,
                "queue_note": self.queue.note,
                "prequeued_for_play_id": self._prequeued_for_play_id,
                "prequeued_track_id": preq_id,
                "queued_count": self.queued_count,
                "recovered_count": self.recovered_count,
                "same_song_rescued_count": self.same_song_rescued_count,
                "last_action": self.last_action,
                "last_action_ts": self.last_action_ts,
                "recent_history": list(self._recent_history[-15:]),
            }

    # ---------- 用户快捷干预（顶部预告与底部列表共用同一动作） ----------
    def action(self, name: str, track_id: Optional[str] = None) -> Dict[str, Any]:
        now = time.time()
        if name == "clear_seeds":
            return self.configure(mode="personalized", seed_ids=[])

        if name == "refresh":
            with self._lock:
                self.queue.unpin()
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=True,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
                self.last_action = "已刷新推荐连播队列"
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name in ("pin_next", "set_next", "pin"):
            tid = str(track_id or "")
            if not tid:
                raise ValueError("缺少 track_id")
            with self.app.lock:
                track = self.app.catalog.get(tid)
                if track is None:
                    raise ValueError(f"目录中找不到曲目：{tid}")
                fallback_row = self.app.build_track_row(tid, reasons=["手动置顶为下一首"])
            with self._lock:
                if not self.queue.is_initialized():
                    self._ensure_queue_locked(now)
                prev_preq = self._active_prequeued_track
                was_other_preq = bool(prev_preq and str(prev_preq.get("track_id")) != tid)
                if was_other_preq:
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                self._rerolled_ids.discard(tid)
                self._dismissed_ids.discard(tid)
                self._failed_ids.pop(tid, None)
                row = self.queue.pin(tid, fallback_row=fallback_row)
                self._sync_next_up_locked()
                if row is not None:
                    note = f"已设为下一首：《{row['title']} - {row['singer']}》"
                    if was_other_preq:
                        note += "（上一首已送入洛雪稍后队列，可点“立即播放”直接切到新队首）"
                    self.last_action = note
                    self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name in ("reroll", "skip"):
            with self._lock:
                if not self.queue.is_initialized():
                    self._ensure_queue_locked(now)
                head = self.queue.head()
                target_tid = str(track_id or (head["track_id"] if head else ""))
                is_head = bool(head and str(head.get("track_id")) == target_tid)
                was_prequeued = bool(
                    is_head and self._active_prequeued_track
                    and str(self._active_prequeued_track.get("track_id")) == target_tid
                )
                skipped_row = self.queue.take(target_tid) if target_tid else None
                if target_tid:
                    self._rerolled_ids.add(target_tid)
                    self.queue.consume(target_tid)
                if was_prequeued:
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                self._refill_queue_locked(now)
                fresh = self.next_up
                if fresh:
                    if is_head:
                        note = f"已跳过，下一首顺延为：《{fresh['title']} - {fresh['singer']}》"
                        if was_prequeued:
                            note += "（上一首已送入稍后队列，可点“立即播放”直接切到新预告）"
                    else:
                        title = skipped_row["title"] if skipped_row else target_tid
                        note = f"已从队列移除《{title}》并顺延补齐"
                    self.last_action = note
                else:
                    self.last_action = "当前范围下暂无更多候选可换"
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name == "dislike":
            with self._lock:
                if not self.queue.is_initialized():
                    self._ensure_queue_locked(now)
                head = self.queue.head()
                tid = str(track_id or (head["track_id"] if head else ""))
                if not tid:
                    raise ValueError("当前没有可标记的下一首预告")
                row = self.queue.take(tid)
                title = str(row.get("title") or "") if row else ""
                if not title:
                    with self.app.lock:
                        tr = self.app.catalog.get(tid)
                        title = tr.title if tr else tid
                self._dismissed_ids.add(tid)
                self._rerolled_ids.add(tid)
                self.queue.consume(tid)
                if self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == tid:
                    self._active_prequeued_track = None
                    self._prequeued_for_play_id = None
            # 锁外写入 EV_DISLIKE（会触发 on_events 自动平滑顺延并尾部补齐）
            self.app.ingest([explicit_event(EV_DISLIKE, tid, now, "default", "manual", "autodj_dislike", None)])
            with self._lock:
                self._refill_queue_locked(now)
                nxt = self.next_up
                self.last_action = (
                    f"已标记《{title}》不想听（硬排除），已顺延下一首《{nxt['title']} - {nxt['singer']}》"
                    if nxt else f"已标记《{title}》不想听（硬排除）"
                )
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name == "play_now":
            with self._lock:
                if not self.queue.is_initialized():
                    self._ensure_queue_locked(now)
                cand: Optional[Dict[str, Any]] = None
                if track_id:
                    cand = self.queue.take(str(track_id))
                    if cand is None:
                        with self.app.lock:
                            if self.app.catalog.get(str(track_id)) is not None:
                                cand = self.app.build_track_row(str(track_id), reasons=["主动立即播放"])
                else:
                    cand = self.queue.head()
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
                    self.queue.consume(cand["track_id"])
                    self._refill_queue_locked(now, current_tid=cand["track_id"])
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
        """只计算/同步统一队列与队首预告，绝不向洛雪发送任何推送指令。"""
        with self._lock:
            self._ensure_queue_locked(now)

    def evaluate_once(self, now: Optional[float] = None) -> Dict[str, Any]:
        """执行一次 Auto-DJ 状态评估；满足尾声条件时严格从统一队列队首静默预排 1 首，绝不重复推送。"""
        now = time.time() if now is None else float(now)
        push_payload: Optional[Tuple[Dict[str, Any], str, Dict[str, Any]]] = None
        changed = False

        with self._lock:
            old_sig = (
                self.phase,
                self.phase_label,
                self.next_up["track_id"] if self.next_up else None,
                bool(self.next_up and self.next_up.get("prequeued")),
                self.queue.revision,
            )

            if not self.enabled:
                self.phase, self.phase_label = "off", "已关闭"
                return self.status()

            if self.app.radio.get("on"):
                self.phase = "standby"
                self.phase_label = "连续播放运行中（自动续播让位）"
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
                    # 暂停时仅维护统一队列预览，绝不强行开播或入队
                    self._ensure_queue_locked(now)
                elif status != "playing" or not name or duration <= 0.0:
                    self.phase = "waiting_playback"
                    self.phase_label = "等待播放中"
                    self._ensure_queue_locked(now)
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

                    # 确保统一队列与当前播放/口味/曲库保持同步（无抖动）
                    self._ensure_queue_locked(now, current_tid=current_tid)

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
                            cand = self.queue.head()
                            if cand is not None:
                                self._sync_next_up_locked()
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

            new_sig = (
                self.phase,
                self.phase_label,
                self.next_up["track_id"] if self.next_up else None,
                bool(self.next_up and self.next_up.get("prequeued")),
                self.queue.revision,
            )
            changed = changed or (old_sig != new_sig)

        # 在锁外调用 app.push，避免与 app.lock / 外部 subprocess 形成锁竞争
        if push_payload is not None:
            push_item, play_id, cand = push_payload
            res_list = self.app.push([push_item], play_later=True)
            opened = bool(res_list and res_list[0].get("opened"))
            with self._lock:
                if opened and self.enabled and self._last_play_id == play_id:
                    self._record_attempt(cand["track_id"], {"mode": "search", "entry": None})
                    cand["prequeued"] = True
                    cand["prequeued_at"] = now
                    self._prequeued_for_play_id = play_id
                    self._active_prequeued_track = dict(cand)
                    self._push_history(cand["track_id"])
                    self.queued_count += 1
                    self.queue.bump_revision()
                    self._sync_next_up_locked()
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
            # 预排的歌曲无缝接播成功：消费队列队首，第 2 首顺位前移为新队首并在尾部补齐
            preq_tid = str(preq.get("track_id") or "")
            self._playing_autodj_track = preq
            self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self._context_track_id = current_tid
            if preq_tid:
                self.queue.consume(preq_tid)
                self._push_history(preq_tid)
            if current_tid and current_tid != preq_tid:
                self.queue.consume(current_tid)
                self._push_history(current_tid)
            self._refill_queue_locked(now, current_tid=current_tid)
            self.last_action = f"已无缝接播：《{name} - {singer}》"
            self.last_action_ts = now
        else:
            # 用户手动切到其他歌或洛雪自身切歌：保持开启不退出，清空旧预排；若新歌在队列里则移出并尾部补齐
            was_tracking = self._last_play_id is not None
            had_preq = self._active_prequeued_track is not None
            self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self._playing_autodj_track = None
            self._context_track_id = current_tid
            if current_tid and self.queue.consume(current_tid):
                self._refill_queue_locked(now, current_tid=current_tid)
            elif had_preq:
                self.queue.bump_revision()
                self._sync_next_up_locked()
            elif not self.queue.is_initialized():
                self._ensure_queue_locked(now, current_tid=current_tid)
            if was_tracking:
                self.last_action = f"跟随你刚点的《{name}》，播至尾声将按队列续播"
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

    # ---------- 监听行为事件（队列联动 + 先等洛雪自救 → 优先同歌换源 → 最后切下一首） ----------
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
        if not events:
            return
        # 纯曝光事件绝不触发队列重算或抖动
        if all(ev.get("type") == EV_IMPRESSION for ev in events):
            return
        now = time.time()
        recover_failed: Optional[Tuple[str, str]] = None
        should_wake = False
        queue_changed = False
        had_dislike_only = False
        had_taste_shift = False

        with self._lock:
            for ev in events:
                etype = ev.get("type")
                tid = str(ev.get("track_id") or "")
                if etype == EV_DISLIKE and tid:
                    self._dismissed_ids.add(tid)
                    self._rerolled_ids.add(tid)
                    if self.queue.consume(tid):
                        queue_changed = True
                    if self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == tid:
                        self._active_prequeued_track = None
                        self._prequeued_for_play_id = None
                    had_dislike_only = True
                    should_wake = True
                elif etype in (EV_LIKE, EV_REVOKE_EXCLUSION):
                    if tid:
                        self._dismissed_ids.discard(tid)
                        self._rerolled_ids.discard(tid)
                        self._failed_ids.pop(tid, None)
                    had_taste_shift = True
                    should_wake = True
                elif etype in (EV_PLAYLIST_ADD, EV_UNLIKE):
                    had_taste_shift = True
                    should_wake = True
                elif etype == EV_PLAY_END:
                    if tid and self.queue.consume(tid):
                        queue_changed = True
                    had_taste_shift = True
                    should_wake = True

                is_err = (etype == EV_SOURCE_ERROR) or (etype == EV_PLAY_END and ev.get("end_reason") == END_ERROR)
                if not is_err or not tid or not self.enabled:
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

            # 队列已初始化时，按行为平滑同步（不录虚假曝光）：
            # - 纯点不喜欢：保留其余曲目顺序顺延并在尾部补齐；
            # - 收藏/歌单/完播/撤销排除：平滑重算未锁定位置（保持已预排或用户置顶队首不动、探索种子不抖动）
            if self.queue.is_initialized():
                if had_taste_shift:
                    queue_changed = self._rebuild_queue_locked(
                        now, preserve_prequeued=True, preserve_pinned=True, rotate_explore=False,
                    ) or queue_changed
                elif had_dislike_only:
                    queue_changed = self._refill_queue_locked(now) or queue_changed

        if recover_failed is not None:
            self._handle_source_error(recover_failed[0], recover_failed[1], now)
        elif should_wake and self.enabled:
            self._wake.set()
        if queue_changed:
            self.app.notify_stream()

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

                # 阶段 4：该歌所有可用音源与跨源检索均确认耗尽，严格从统一队列队首取下一首健康曲目救场
                with self._lock:
                    self._failed_ids[failed_tid] = now2
                    self.queue.consume(failed_tid)
                    if self._active_prequeued_track and self._active_prequeued_track.get("track_id") == failed_tid:
                        self._active_prequeued_track = None
                        self._prequeued_for_play_id = None
                    if self._playing_autodj_track and self._playing_autodj_track.get("track_id") == failed_tid:
                        self._playing_autodj_track = None
                    self._consecutive_errors += 1
                    if self._consecutive_errors > self.max_consecutive_errors:
                        self._sync_next_up_locked()
                        self.phase = "standby"
                        self.phase_label = "连续音源失败，已暂停补推"
                        self.last_action = f"连续 {self.max_consecutive_errors} 首音源失败，暂停自动补推，请检查洛雪音源"
                        self.last_action_ts = now2
                        self.app.notify_stream()
                        return
                    self._refill_queue_locked(now2, current_tid=failed_tid)
                    cand = self.queue.head()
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
                    self.queue.consume(cand["track_id"])
                    self._refill_queue_locked(now2, current_tid=cand["track_id"])

                res_list = self.app.push([push_item], play_later=False)
                opened = bool(res_list and res_list[0].get("opened"))
                with self._lock:
                    if opened:
                        self.recovered_count += 1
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

    # ---------- 辅助 ----------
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
