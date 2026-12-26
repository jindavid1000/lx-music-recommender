"""无感自动续播（Auto-DJ）与统一推荐队列（所见即所播）。

单一真相源设计：
- 看板底部「推荐连播队列」与 Auto-DJ 待播队列共享同一份 `RecQueue`（`self.queue`）；
- 视图参数（`mode` / `scope` / `seed_ids` / `limit`）持久化在本地 SQLite `state["autodj"]`；
- Auto-DJ 严格从 `self.queue` 队首取歌预告与开播即静默预排（尾声窗口仅作兜底），绝不另起炉灶单独算歌；
- 支持「设为下一首」（直接置顶到队首）、「跳过 / 换一首」、「不喜欢」（移出队列并无缝顺延）与尾部平滑补齐；
- 网页关闭时后台仍按持久化配置维护同一队列并自动预排，重开网页看到第 1 首即正在预告/已预排的那首。

洛雪桌面版 v2.12.7 源码核实依据：
- `lxmusic://music/searchPlay?data={name, singer, albumName, interval, playLater: true}`
  经 `musicSdk.findMusic` 跨 5 源并行搜索（超时 15s）后，以 FIFO 方式追加至 `tempPlayList`（稍后播放）末尾，绝不打断当前曲目；
- 当前曲目播完触发 `handleEnded -> playNext(true)` 时，洛雪优先消费 `tempPlayList[0]`，
  即使处于列表循环 / 随机 / 单曲循环模式也会优先无缝续播该曲目；
- 剩余不足 10 秒时洛雪 `usePreloadNextMusic` 会预加载 `tempPlayList[0]` 的音频 URL，
  因此默认在剩余 ≤ 35 秒或进度 ≥ 75% 时预排，为跨源搜索 + 预加载留出充足余量；
- 若出现 `searchPlay` 静默未命中、后台 `document.hidden` 下的坏源瞬时跳过（<3.5s 滑入 `default` 试听列表），
  或 30 秒试听截断来不及预排，Auto-DJ 会识别「自然播完 / 试听截断滑入非预期曲目」并立刻后台 `open -g` 接管播放，
  同时严守用户曲中手动切歌主权（中途切歌绝不抢播）；
- macOS 上 `open -g` 后台派发且洛雪 `open-url` / `useMusicAction.js` 的 `searchPlay` 与 `play`
  分支均不调用 `showWindow()` / `focusWindow()`，不抢占前台焦点。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..catalog import Track, normalize_key, tracks_equivalent
from ..signals.rules import (
    END_ENDED,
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
from ..rec.rerank import artist_display_map, track_artist_keys
from . import pusher
from .recqueue import MAX_LIMIT, VALID_MODES, VALID_SCOPES, RecQueue

STATE_KEY = "autodj"
STATE_SCHEMA = 2
_SINGER_TOKEN_RX = re.compile(r"\s*(?:、|&|;|；|/|，|,|\||×|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*", re.I)


def _singer_tokens(singer: str) -> set:
    tokens = set()
    for part in _SINGER_TOKEN_RX.split(singer or ""):
        norm = normalize_key(part)
        if norm:
            tokens.add(norm)
    full = normalize_key(singer or "")
    if full:
        tokens.add(full)
    return tokens


def _singer_overlaps(singer_a: str, singer_b: str) -> bool:
    ka = normalize_key(singer_a or "")
    kb = normalize_key(singer_b or "")
    if not ka or not kb:
        return True
    if ka == kb or ka in kb or kb in ka:
        return True
    return bool(_singer_tokens(singer_a) & _singer_tokens(singer_b))


def _matches_track(
    cand: Optional[Dict[str, Any]],
    current_tid: Optional[str],
    key: Tuple[str, str],
    singer_raw: str = "",
) -> bool:
    """判断当前正在播放的曲目是否与预期候选（如已预排/刚接管的曲目）一致，兼容繁简与合作艺人展示差异。"""
    if cand is None:
        return False
    ctid = str(cand.get("track_id") or "")
    if current_tid and ctid and ctid == current_tid:
        return True
    cand_title = str(cand.get("title") or "")
    cand_singer = str(cand.get("singer") or "")
    return tracks_equivalent(cand_title, cand_singer, key[0], singer_raw or key[1])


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

        default_prequeue = float(acfg.get("prequeue_seconds", 35.0))
        self.prequeue_seconds: float = default_prequeue
        self._default_prequeue_seconds: float = default_prequeue
        # 开播即预排：新歌稳定播放达到该秒数后立刻把队首推荐曲预排进洛雪稍后列表（不再等尾声窗口）
        self.prequeue_on_start_seconds: float = max(0.0, float(acfg.get("prequeue_on_start_seconds", 3.0)))
        self.prequeue_requeue_cooldown_seconds: float = max(1.0, float(acfg.get("prequeue_requeue_cooldown_seconds", 15.0)))
        self._last_prequeue_push_ts: float = 0.0      # 最近一次预排推送尝试的墙钟时间
        self._last_prequeue_push_now: float = 0.0     # 最近一次预排推送尝试的逻辑时间（测试时钟步进也可驱动冷却）
        self._last_prequeue_play_id: Optional[str] = None
        self._last_prequeue_push_tid: str = ""        # 最近一次预排推送的曲目 id（同曲补排冷却防风暴）
        self.prequeue_ratio: float = float(acfg.get("prequeue_ratio", 0.75))
        self.min_played_seconds: float = float(acfg.get("min_played_seconds", 15.0))
        self.poll_seconds: float = max(0.5, float(acfg.get("poll_seconds", 2.0)))
        self.error_cooldown_seconds: float = float(acfg.get("error_cooldown_minutes", 30.0)) * 60.0
        self.max_consecutive_errors: int = int(acfg.get("max_consecutive_errors", 5))
        self.context_blend_weight: float = float(acfg.get("context_blend_weight", 0.35))
        self.recovery_grace_seconds: float = float(app.cfg.get("lx.error_recovery_grace_seconds", 6.0))
        self.takeover_cooldown_seconds: float = max(0.0, float(acfg.get("takeover_cooldown_seconds", 8.0)))
        self.max_consecutive_takeovers: int = max(1, int(acfg.get("max_consecutive_takeovers", 3)))
        self.relaxed_takeover_timeout_seconds: float = max(2.0, float(acfg.get("relaxed_takeover_timeout_seconds", 8.0)))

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
        self.prequeue_miss_count: int = 0
        self.takeover_count: int = 0
        self.last_action: str = ""
        self.last_action_ts: Optional[float] = None

        self._last_play_id: Optional[str] = None
        self._play_seen_at: float = 0.0
        self._play_start_progress: float = 0.0
        self._track_progress: Optional[Dict[str, Any]] = None
        self._prequeued_for_play_id: Optional[str] = None
        self._active_prequeued_track: Optional[Dict[str, Any]] = None
        # 被用户明确顶替/立即播放跳过、但仍可能滞留在洛雪 tempPlayList 里的旧预排曲（洛雪无公开移除 API）：
        # 记录为 ghost；期间不再往后追加预排，等它被洛雪消费时自动跳过并接管新队首。
        self._stale_prequeued_tracks: List[Dict[str, Any]] = []
        self._supersede_target: Optional[Dict[str, Any]] = None
        self._playing_autodj_track: Optional[Dict[str, Any]] = None
        self._pending_takeover: Optional[Dict[str, Any]] = None
        self._last_takeover_ts: float = 0.0
        self._consecutive_takeovers: int = 0
        self._last_ended_play: Optional[Tuple[str, str, float, float]] = None
        self._prequeued_flash_failed: Optional[Tuple[str, float]] = None
        self._recent_manual_play: Optional[Tuple[str, Tuple[str, str], str, float]] = None
        self._last_recovered: Optional[Tuple[str, float]] = None
        self._recovering_tid: Optional[str] = None
        self._song_tried_sources: Dict[str, set] = {}
        self._last_push_attempt: Dict[str, Dict[str, Any]] = {}
        self._context_track_id: Optional[str] = None
        self._queue_taste_version: int = -1
        self._queue_catalog_version: int = -1
        self._queue_mix_version: int = -1
        # 已交付序列（预排 / 接播 / 立即播放 / 手动点播 / 播放结束），按时间顺序：(track_id, 逻辑时钟, 墙钟)。
        # 最近 20 首用于队列排除；最近 artist_window_tracks 首构成「同歌手滚动窗口」。
        self._recent_history: List[Tuple[str, float, float]] = []
        self._eval_now: Optional[float] = None          # 当前队列计算所用的逻辑时钟（单测 / 回放可步进）
        self._rerolled_ids: set = set()
        self._dismissed_ids: set = set()
        self._failed_ids: Dict[str, float] = {}
        self._consecutive_errors: int = 0
        # 黄金信号：当前曲目在 SSE 中出现 status=error 脉冲的原始时间戳与出错时进度（绕开 10s 慢防抖）
        self._error_pulse: Optional[Dict[str, Any]] = None
        self._error_slip_rescues: int = 0
        self.max_error_slip_rescues: int = max(1, int(acfg.get("max_error_slip_rescues", 4)))
        self.error_slip_cooldown_seconds: float = max(0.0, float(acfg.get("error_slip_cooldown_seconds", 5.0)))
        self._last_error_slip_ts: float = 0.0
        self._last_stage4_ts: float = 0.0
        # 用户手动点「下一首」→ 兑现成推荐队列下一首（manual next takeover）
        self.manual_next_takeover_count: int = 0
        self._last_manual_next_ts: float = 0.0
        self._manual_next_burst: List[float] = []
        self.max_manual_next_burst: int = max(1, int(acfg.get("max_manual_next_burst", 4)))
        # 同歌手滚动窗口（跨刷新生效）：最近 artist_window_tracks 首已播 + 已预排 + 当前队列内，同一歌手不超过配方
        # max_per_artist；刚交付 / 刚播完的歌手进入冷却，接下来 artist_cooldown_slots 首内不再出现在队首。
        # 0 表示关闭对应约束；滚动窗口条目超过 artist_window_ttl_minutes 未再交付 / 播放则视为过期（0 = 不过期）。
        self.artist_window_tracks: int = max(0, int(acfg.get("artist_window_tracks", 10)))
        self.artist_cooldown_slots: int = max(0, int(acfg.get("artist_cooldown_slots", 2)))
        self.artist_window_ttl_seconds: float = max(0.0, float(acfg.get("artist_window_ttl_minutes", 360))) * 60.0

        self._load_state()
        self._restore_delivery_history()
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
            "schema": STATE_SCHEMA,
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
        migrated = False
        if saved.get("prequeue_seconds") is not None:
            value = max(5.0, min(90.0, float(saved["prequeue_seconds"])))
            # 旧版本（schema 缺失）把当时的代码默认值 25.0 原样写进了持久化状态，并非用户显式调整：
            # 平滑迁移到新的 35.0 默认窗口，为跨源搜索 + <10s 预加载留足余量
            legacy_default = 25.0
            if saved.get("schema") is None and abs(value - legacy_default) <= 0.01 and abs(self._default_prequeue_seconds - legacy_default) > 0.01:
                value = self._default_prequeue_seconds
                migrated = True
            self.prequeue_seconds = value
        if saved.get("prequeue_ratio") is not None:
            self.prequeue_ratio = max(0.5, min(0.95, float(saved["prequeue_ratio"])))
        if saved.get("min_played_seconds") is not None:
            self.min_played_seconds = max(3.0, min(60.0, float(saved["min_played_seconds"])))
        if migrated:
            self._save_state()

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
        with self._lock:
            # 同歌手滚动窗口 + 队首冷却：已播 / 已预排的歌手占用先于新队列占位（跨刷新生效）
            window_ids = [tid for tid, _ts, _wall in self._delivery_window_locked()]
            cooldown_ids = [tid for tid, _ts, _wall in self._cooldown_window_locked()]
        with self.app.lock:
            rows, note, scope_excl = self.app.compute_queue(
                view,
                extra_exclude,
                limit=limit_override,
                rng_seed=rng_seed,
                current_track_id=current_tid,
                window_track_ids=window_ids,
                cooldown_track_ids=cooldown_ids,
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
            excl.update(tid for tid, _ts, _wall in self._recent_history[-20:])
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
        self._eval_now = float(now)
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
        self._queue_mix_version = getattr(self.app, "mix_version", 0)
        self._sync_next_up_locked()
        return changed

    def _ghost_head_tid_locked(self) -> str:
        """仍可能滞留洛雪稍后列表的 ghost 若恰好仍是当前队首（如报错抢救期间旧预排一直待播），
        补齐队列时须保留其队首位置，避免被 recent_history 误剔除导致后续重复推送。"""
        if not self._stale_prequeued_tracks:
            return ""
        head = self.queue.head()
        if head is None:
            return ""
        tid = str(head.get("track_id") or "")
        if tid and any(str(g.get("track_id") or "") == tid for g in self._stale_prequeued_tracks):
            return tid
        return ""

    def _protected_head_ids_locked(self) -> set:
        """补齐 / 校验队列时不得被「最近交付历史」误剔除的队首：已预排曲、仍为队首的 ghost、用户置顶曲。"""
        protected: set = set()
        if self._active_prequeued_track:
            protected.add(str(self._active_prequeued_track.get("track_id") or ""))
        protected.add(self._ghost_head_tid_locked())
        if self.queue.pinned:
            protected.add(str(self.queue.pinned))
        protected.discard("")
        return protected

    def _refill_queue_locked(self, now: float, *, current_tid: Optional[str] = None) -> bool:
        """保留现有队列前部顺序（不重排），剔除失效项后在尾部补齐空缺。"""
        if current_tid is None:
            current_tid = self._current_track_id()
        self._eval_now = float(now)
        # 保留已预排项 / 仍为队首的 ghost / 用户置顶项（若其未被排除），不让 _recent_history 把它误剔除
        protected = self._protected_head_ids_locked()
        excl = [t for t in self._queue_exclusions_locked(now, current_tid=current_tid) if t not in protected]
        changed = self.queue.refill(excl)
        if self.queue.head() is None and self._recent_history:
            excl_relax = [t for t in self._queue_exclusions_locked(now, current_tid=current_tid, include_recent=False)
                          if t not in protected]
            changed = self.queue.refill(excl_relax) or changed
        if self.queue.head() is None and self._rerolled_ids:
            self._rerolled_ids.clear()
            excl_relax2 = [t for t in self._queue_exclusions_locked(
                now, current_tid=current_tid, include_recent=False, include_rerolled=False) if t not in protected]
            changed = self.queue.refill(excl_relax2) or changed
        self._queue_taste_version = self.app.taste_version
        self._queue_catalog_version = self.app.catalog_version
        self._queue_mix_version = getattr(self.app, "mix_version", 0)
        self._sync_next_up_locked()
        return changed

    def _ensure_queue_locked(self, now: float, *, current_tid: Optional[str] = None) -> bool:
        """确保统一队列已就绪；若口味、曲库或推荐配方版本发生变化则平滑更新（保留锁定队首），否则保持稳定不抖动。"""
        if current_tid is None:
            current_tid = self._current_track_id()
        if not self.queue.is_initialized():
            return self._rebuild_queue_locked(now, current_tid=current_tid, preserve_prequeued=True, preserve_pinned=True)

        taste_changed = (self._queue_taste_version != self.app.taste_version)
        catalog_changed = (self._queue_catalog_version != self.app.catalog_version)
        mix_changed = (self._queue_mix_version != getattr(self.app, "mix_version", 0))
        if taste_changed or catalog_changed or mix_changed:
            return self._rebuild_queue_locked(
                now, current_tid=current_tid, preserve_prequeued=True, preserve_pinned=True, rotate_explore=False,
            )

        protected = self._protected_head_ids_locked()
        excl = [t for t in self._queue_exclusions_locked(now, current_tid=current_tid) if t not in protected]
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
        """播放器状态变化：实时追踪当前曲目末尾进度、捕获预排曲目瞬时报错，并唤醒 Auto-DJ。"""
        snap = snapshot or {}
        name = str(snap.get("name") or "")
        singer = str(snap.get("singer") or "")
        status = str(snap.get("status") or "")
        duration = float(snap.get("duration") or 0.0)
        progress = float(snap.get("progress") or 0.0)
        now = time.time()

        tr = None
        if name:
            with self.app.lock:
                tr = self.app.catalog.lookup_key(name, singer)

        changed = False
        with self._lock:
            if name:
                key = (normalize_key(name), normalize_key(singer))
                # 0) 黄金信号：当前曲目出现 status=error 脉冲（哪怕只有 0.3 秒）——用户手动切歌前绝不会先报 error，
                #    所以「X 报 error 后紧接着切到别的歌」= 洛雪因音源错误自动跳进了试听列表。
                #    边界保护：对非 Auto-DJ 管控曲目在启动瞬间（duration=0、从未进入播放）的短暂 abort error 不记录脉冲。
                if status == "error":
                    tp_prev = self._track_progress
                    was_playing_same = bool(
                        tp_prev is not None
                        and float(tp_prev.get("duration") or 0.0) > 0.0
                        and tracks_equivalent(str(tp_prev.get("title") or ""), str(tp_prev.get("singer") or ""), name, singer)
                    )
                    is_managed = (
                        _matches_track(self._active_prequeued_track, tr.id if tr else None, key, singer)
                        or _matches_track(self._pending_takeover, tr.id if tr else None, key, singer)
                        or _matches_track(self._playing_autodj_track, tr.id if tr else None, key, singer)
                    )
                    if duration > 0.0 or was_playing_same or is_managed:
                        pulse = self._error_pulse
                        same_pulse = pulse is not None and tracks_equivalent(
                            str(pulse.get("title") or ""), str(pulse.get("singer") or ""), name, singer,
                        )
                        if same_pulse and pulse.get("active"):
                            pulse["last_ts"] = now
                            pulse["count"] = int(pulse.get("count") or 1) + 1
                        else:
                            self._error_pulse = {
                                "title": name,
                                "singer": singer,
                                "key": key,
                                "first_ts": now,
                                "last_ts": now,
                                "count": 1,
                                "active": True,
                                "progress": float(tp_prev.get("last_progress") or 0.0) if was_playing_same else float(snap.get("progress") or 0.0),
                                "duration": float(tp_prev.get("duration") or 0.0) if was_playing_same else duration,
                                "track_id": (tp_prev.get("track_id") if was_playing_same else (tr.id if tr is not None else None)),
                            }
                else:
                    pulse = self._error_pulse
                    if pulse is not None and pulse.get("active"):
                        same_track = tracks_equivalent(str(pulse.get("title") or ""), str(pulse.get("singer") or ""), name, singer)
                        if same_track and status == "playing" and duration > 0.0:
                            # 洛雪自己换源成功、仍留在同一首歌并恢复播放：绝不干预、不扣分
                            pulse["active"] = False
                            pulse["recovered_ts"] = now

                # 1) 捕获预排曲目出队后瞬时报错/时长为0（洛雪后台 document.hidden 时 0.5–1.7s 即跳过滑回试听列表）
                preq = self._active_prequeued_track
                if preq is not None and _matches_track(preq, tr.id if tr else None, key, singer):
                    if status == "error" or duration <= 0.0:
                        self._prequeued_flash_failed = (str(preq.get("track_id") or ""), now)

                # 2) 实时刷新正在追踪曲目的最新进度，确保切歌瞬间拿到亚秒级精确末尾进度
                tp = self._track_progress
                if tp is not None and tp.get("key") == key:
                    if status == "playing" and duration > 0.0:
                        tp["duration"] = duration
                        tp["last_progress"] = progress
                        tp["max_progress"] = max(float(tp.get("max_progress") or 0.0), progress)
                        tp["last_status"] = "playing"
                        tp["was_playing"] = True
                        tp["last_ts"] = now
                    elif status == "paused":
                        tp["last_status"] = "paused"
                        tp["was_playing"] = False
                    elif status == "error":
                        tp["last_status"] = "error"
                        tp["error_ts"] = now

            if name and status == "playing" and self.queue.is_initialized() and tr is not None:
                preq_tid = str(self._active_prequeued_track.get("track_id") or "") if self._active_prequeued_track else ""
                # 若处于关闭状态且正在播的歌恰好在推荐列表里，直接移出并尾部补齐（开启状态由 evaluate_once._on_track_switched 统一结算）
                if not self.enabled and self.queue.has(tr.id) and tr.id != preq_tid:
                    self.queue.consume(tr.id)
                    self._refill_queue_locked(now, current_tid=tr.id)
                    changed = True

        if changed:
            self.app.notify_stream()
        if self.enabled:
            self._wake.set()

    def on_mix_updated(self, target_scope: Optional[str] = None, *, persist: bool = True) -> List[Dict[str, Any]]:
        """推荐配方（MixProfile）更新后立刻联动 scope、重建统一队列并推送 SSE（未预排时 Auto-DJ 立即切换新队首）。"""
        now = time.time()
        with self._lock:
            scope_changed = False
            if target_scope in VALID_SCOPES and target_scope != self.queue.scope:
                scope_changed = self.queue.set_view(scope=target_scope)
            self._rerolled_ids.clear()
            self.queue.unpin()
            old_preq = dict(self._active_prequeued_track) if self._active_prequeued_track else None
            # 改主意即时一致：配方一换，队首按新配方重新挑选——旧预排曲已交付（在最近交付历史里）、不再参与竞选，
            # 也不让它锁定在 #1；若新队首与旧预排不同，锁外立即以新队首顶替（旧曲记 ghost 待跳过）。
            self._active_prequeued_track = None
            self._rebuild_queue_locked(
                now,
                preserve_prequeued=False,
                preserve_pinned=False,
                rotate_explore=True,
                clear_impressions=True,
            )
            if scope_changed and persist:
                self._save_state()
            head = self.queue.head()
            new_head_tid = str(head["track_id"]) if head else None
            supersede_old: Optional[Dict[str, Any]] = None
            if old_preq and new_head_tid and str(old_preq.get("track_id")) != new_head_tid:
                # 队首变了 → 旧曲仍滞留洛雪待播队列，锁外以新队首立即顶替
                supersede_old = old_preq
                self._prequeued_for_play_id = None
            elif old_preq and new_head_tid:
                # 新队首恰好仍是已预排的那首：保留预排标记，避免重复入队
                self._active_prequeued_track = old_preq
                self._sync_next_up_locked()
            preq_id = str(self._active_prequeued_track["track_id"]) if self._active_prequeued_track else None
            preq_at = self._active_prequeued_track.get("prequeued_at") if self._active_prequeued_track else None
            snap = self.queue.snapshot(prequeued_id=preq_id, prequeued_at=preq_at, enabled=self.enabled)
            mix_label = self.app.mix.preset_label if hasattr(self.app, "mix") else "自定义"
            self.last_action = f"已更新推荐配方（{mix_label}），连播队列已同步刷新"
            self.last_action_ts = now
        self.app.notify_stream()
        if supersede_old is not None:
            self._supersede_stale_prequeue(supersede_old, new_head_tid, reason="切换推荐配方", now=now)
            with self._lock:
                preq_id = str(self._active_prequeued_track["track_id"]) if self._active_prequeued_track else None
                preq_at = self._active_prequeued_track.get("prequeued_at") if self._active_prequeued_track else None
                snap = self.queue.snapshot(prequeued_id=preq_id, prequeued_at=preq_at, enabled=self.enabled)
        return snap["items"]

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
        """用户在看板列表点「立即播放」成功后，立刻将该曲目移出待播队列并顺延补齐，同时登记为主动点播防误接管。"""
        tid = str(track_id or "")
        if not tid:
            return
        now = time.time()
        with self.app.lock:
            tr = self.app.catalog.get(tid)
        changed = False
        with self._lock:
            if tr is not None:
                self._recent_manual_play = (
                    tid,
                    (normalize_key(tr.title), normalize_key(tr.artist_name)),
                    tr.artist_name,
                    now,
                )
            self._pending_takeover = None
            old_preq = self._active_prequeued_track
            if old_preq is not None:
                # 看板「立即播放」走 playLater=false（置顶后立刻消费新推的一条），旧预排曲仍留在洛雪稍后列表里
                # → 记作 ghost 并在其下次浮出时自动跳过，避免它与新队首重复。
                self._remember_stale_prequeued_locked(old_preq)
                self._supersede_target = {
                    "track_id": tid,
                    "title": tr.title if tr is not None else "",
                    "singer": tr.artist_name if tr is not None else "",
                }
                self._active_prequeued_track = None
                self._prequeued_for_play_id = None
            # 该曲刚被主动播放 = 一次交付：登记进滚动窗口；不在队列里时重建以满足同歌手上限，否则仅尾部补齐
            self._after_delivery_locked(now, tid)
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
        supersede_old: Optional[Dict[str, Any]] = None
        supersede_new: Optional[str] = None
        supersede_reason = ""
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

            prev_scope = self.queue.scope
            prev_view = self.queue.view()
            view_changed = self.queue.set_view(mode=mode, scope=scope, seed_ids=cleaned_seeds, limit=limit)
            new_view = self.queue.view()
            substantive_view_change = any(prev_view[k] != new_view[k] for k in ("mode", "scope", "seed_ids"))
            if scope is not None and self.queue.scope != prev_scope and hasattr(self.app, "sync_mix_from_scope"):
                self.app.sync_mix_from_scope(self.queue.scope, persist=persist)
            old_preq = dict(self._active_prequeued_track) if self._active_prequeued_track else None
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
                head = self.queue.head()
                new_head_tid = str(head["track_id"]) if head else None
                if old_preq and substantive_view_change and new_head_tid and str(old_preq.get("track_id")) != new_head_tid:
                    supersede_old = old_preq
                    supersede_new = new_head_tid
                    supersede_reason = "切换推荐范围/种子"
                elif old_preq and new_head_tid and str(old_preq.get("track_id")) == new_head_tid:
                    # 新队首恰好仍是已预排的那首：保留预排标记，避免重复入队
                    self._active_prequeued_track = old_preq
                    self._sync_next_up_locked()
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
                head = self.queue.head()
                new_head_tid = str(head["track_id"]) if head else None
                if old_preq and new_head_tid and str(old_preq.get("track_id")) != new_head_tid:
                    supersede_old = old_preq
                    supersede_new = new_head_tid
                    supersede_reason = "刷新队列"
                    self._prequeued_for_play_id = None
                    if self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == str(old_preq.get("track_id")):
                        self._active_prequeued_track = None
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

        if supersede_old is not None:
            self._supersede_stale_prequeue(supersede_old, supersede_new, reason=supersede_reason, now=now)
            with self._lock:
                preq_id = str(self._active_prequeued_track["track_id"]) if self._active_prequeued_track else None
                preq_at = self._active_prequeued_track.get("prequeued_at") if self._active_prequeued_track else None
                snap = self.queue.snapshot(prequeued_id=preq_id, prequeued_at=preq_at, enabled=self.enabled)
                rows = snap["items"]
                note = snap["note"]
                unrecorded = self.queue.take_unimpressioned(rows) if record_impressions else []
                meta.update({
                    "queue_version": snap["revision"],
                    "next_up_track_id": snap["next_up_track_id"],
                    "prequeued_track_id": snap["prequeued_track_id"],
                    "pinned_track_id": snap["pinned_track_id"],
                })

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
        supersede_old: Optional[Dict[str, Any]] = None
        supersede_new: Optional[str] = None
        supersede_reason = ""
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

            prev_scope = self.queue.scope
            prev_view = self.queue.view()
            view_changed = self.queue.set_view(mode=mode, scope=scope, seed_ids=valid_seeds, limit=limit)
            new_view = self.queue.view()
            # 只有范围/模式/种子这类“实质换队列”的操作才需要以新队首顶替旧预排曲；仅改 limit 不算改主意
            substantive_view_change = any(prev_view[k] != new_view[k] for k in ("mode", "scope", "seed_ids"))
            if scope is not None and self.queue.scope != prev_scope and hasattr(self.app, "sync_mix_from_scope"):
                self.app.sync_mix_from_scope(self.queue.scope, persist=persist)
            old_preq = dict(self._active_prequeued_track) if self._active_prequeued_track else None
            if view_changed:
                self._rerolled_ids.clear()
                self._prequeued_for_play_id = None
                self._active_prequeued_track = None
                self._pending_takeover = None
                self._prequeued_flash_failed = None

            if enabled is not None:
                was = self.enabled
                self.enabled = bool(enabled)
                if self.enabled and not was:
                    self._consecutive_errors = 0
                    self._consecutive_takeovers = 0
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                    self._pending_takeover = None
                    self._prequeued_flash_failed = None
                    self.phase = "waiting_playback"
                    self.phase_label = "等待播放中"
                    self.last_action = "已开启无感自动续播（新歌开播即静默预排下一首，按「推荐连播队列」顺序续播）"
                    self.last_action_ts = now
                    need_collector = True
                elif not self.enabled:
                    self.phase = "off"
                    self.phase_label = "已关闭"
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                    self._pending_takeover = None
                    self._prequeued_flash_failed = None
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
                head = self.queue.head()
                new_head_tid = str(head["track_id"]) if head else None
                if old_preq and substantive_view_change and new_head_tid and str(old_preq.get("track_id")) != new_head_tid:
                    supersede_old = old_preq
                    supersede_new = new_head_tid
                    supersede_reason = "切换推荐范围/种子"
                elif old_preq and new_head_tid and str(old_preq.get("track_id")) == new_head_tid:
                    # 新队首恰好仍是已预排的那首：保留预排标记，避免重复入队
                    self._active_prequeued_track = old_preq
                    self._sync_next_up_locked()
            elif refresh:
                self.queue.unpin()
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=True,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
                head = self.queue.head()
                new_head_tid = str(head["track_id"]) if head else None
                if old_preq and new_head_tid and str(old_preq.get("track_id")) != new_head_tid:
                    supersede_old = old_preq
                    supersede_new = new_head_tid
                    supersede_reason = "刷新队列"
                    self._prequeued_for_play_id = None
                    if self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == str(old_preq.get("track_id")):
                        self._active_prequeued_track = None
            else:
                self._ensure_queue_locked(now)

            if persist:
                self._save_state()

        if supersede_old is not None:
            self._supersede_stale_prequeue(supersede_old, supersede_new, reason=supersede_reason, now=now)
        if need_collector and not self.app.demo and self.app.collector is None:
            try:
                self.app.set_collecting(True)
            except Exception:                             # noqa: BLE001
                pass
        if self.enabled:
            if getattr(self.app, "radio", {}).get("on"):
                self.app.radio_stop("已切换至 Auto-DJ 自动续播")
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

    def _source_alert_locked(self, now: Optional[float] = None) -> str:
        """当洛雪默认跨源首位 kw 明显故障时给出可操作提示（searchPlay 在洛雪 v2.12.7 源码中无法指定音源，固定按 kw→kg→tx→wy→mg 匹配）。"""
        ts = time.time() if now is None else float(now)
        health = self.app.source_health_summary(ts)
        kw = health.get("kw") or {}
        if kw.get("status") != "bad":
            return ""
        if self.queue.scope == "library":
            return ""
        healthy_alt = [s for s in ("wy", "tx", "mg") if (health.get(s) or {}).get("status") == "ok"]
        if healthy_alt:
            return (
                f"洛雪 kw 音源近期大量失败（成功率 {int(round(float(kw.get('rate') or 0.0) * 100))}%），"
                f"库外 searchPlay 受阻；建议在洛雪检查自定义音源，或切至「曲库重温」优先走健康源（{'/'.join(healthy_alt)}）"
            )
        return (
            f"洛雪 kw 音源近期大量失败（成功率 {int(round(float(kw.get('rate') or 0.0) * 100))}%），"
            "库外 searchPlay 易命中失效源；建议在洛雪检查或更换自定义音源"
        )

    def _pick_recovery_candidate_locked(self, now: float) -> Optional[Dict[str, Any]]:
        """选下一首救场曲目：mixed 模式下若 kw 已明确挂掉，优先挑队列里带非 kw 健康精确源的曲目，避免继续往坏 kw 撞。"""
        health = self.app.source_health_summary(now)
        if self.queue.scope == "mixed" and (health.get("kw") or {}).get("status") == "bad":
            for row in list(self.queue.items):
                tid = str(row.get("track_id") or "")
                with self.app.lock:
                    tr = self.app.catalog.get(tid)
                if tr is None or not tr.playable_entries:
                    continue
                alt = self._next_untried_entry(tr, tid, now)
                if alt is not None and str(alt.get("source") or "") != "kw":
                    return dict(row)
        return self.queue.head()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            now_s = time.time()
            if not self.queue.is_initialized() and len(self.app.catalog) > 0:
                self._ensure_queue_locked(now_s)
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
                "prequeue_on_start_seconds": self.prequeue_on_start_seconds,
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
                "prequeue_miss_count": self.prequeue_miss_count,
                "takeover_count": self.takeover_count,
                "error_slip_rescues": self._error_slip_rescues,
                "manual_next_takeover_count": self.manual_next_takeover_count,
                "source_alert": self._source_alert_locked(now_s),
                "last_action": self.last_action,
                "last_action_ts": self.last_action_ts,
                "recent_history": [tid for tid, _ts, _wall in self._recent_history[-15:]],
                "recent_artists": self._recent_artists_locked(now_s),
                "artist_window": self._artist_window_status_locked(now_s),
            }

    def artist_window_status(self) -> Dict[str, Any]:
        """看板 / API 用：「最近已播歌手」与同歌手滚动窗口状态（只读，不触发队列重算）。"""
        with self._lock:
            now = time.time()
            return {
                "recent_artists": self._recent_artists_locked(now),
                "artist_window": self._artist_window_status_locked(now),
            }

    # ---------- 用户快捷干预（顶部预告与底部列表共用同一动作） ----------
    def action(self, name: str, track_id: Optional[str] = None) -> Dict[str, Any]:
        now = time.time()
        if name == "clear_seeds":
            return self.configure(mode="personalized", seed_ids=[])

        if name == "refresh":
            supersede_old: Optional[Dict[str, Any]] = None
            supersede_new: Optional[str] = None
            with self._lock:
                old_preq = dict(self._active_prequeued_track) if self._active_prequeued_track else None
                self.queue.unpin()
                self._rebuild_queue_locked(
                    now,
                    preserve_prequeued=True,
                    preserve_pinned=False,
                    rotate_explore=True,
                    clear_impressions=True,
                )
                head = self.queue.head()
                new_head_tid = str(head["track_id"]) if head else None
                if old_preq and new_head_tid and str(old_preq.get("track_id")) != new_head_tid:
                    supersede_old = old_preq
                    supersede_new = new_head_tid
                    self._prequeued_for_play_id = None
                    if self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == str(old_preq.get("track_id")):
                        self._active_prequeued_track = None
                self.last_action = "已刷新推荐连播队列"
                self.last_action_ts = now
            if supersede_old is not None:
                self._supersede_stale_prequeue(supersede_old, supersede_new, reason="刷新队列", now=now)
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
                old_preq = dict(prev_preq) if prev_preq and str(prev_preq.get("track_id")) != tid else None
                was_other_preq = old_preq is not None
                if was_other_preq:
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                self._rerolled_ids.discard(tid)
                self._dismissed_ids.discard(tid)
                self._failed_ids.pop(tid, None)
                row = self.queue.pin(tid, fallback_row=fallback_row)
                self._sync_next_up_locked()
                note = f"已设为下一首：《{row['title']} - {row['singer']}》" if row is not None else ""
            if was_other_preq and row is not None:
                # 旧预排曲已滞留洛雪待播队列且无法移除 → 用户明确想“下一首就是它”，立即顶替生效
                self._supersede_stale_prequeue(old_preq, tid, reason="设为下一首", now=now)
            with self._lock:
                if row is not None and not self.last_action.startswith("设为下一首："):
                    self.last_action = note
                    self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        if name in ("reroll", "skip"):
            old_preq: Optional[Dict[str, Any]] = None
            new_head_tid: Optional[str] = None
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
                if was_prequeued:
                    old_preq = dict(self._active_prequeued_track)
                skipped_row = self.queue.take(target_tid) if target_tid else None
                if target_tid:
                    self._rerolled_ids.add(target_tid)
                    self.queue.consume(target_tid)
                if was_prequeued:
                    self._prequeued_for_play_id = None
                    self._active_prequeued_track = None
                self._refill_queue_locked(now)
                fresh = self.next_up
                new_head_tid = str(fresh["track_id"]) if fresh else None
                if fresh:
                    if is_head:
                        note = f"已跳过，下一首顺延为：《{fresh['title']} - {fresh['singer']}》"
                    else:
                        title = skipped_row["title"] if skipped_row else target_tid
                        note = f"已从队列移除《{title}》并顺延补齐"
                    self.last_action = note
                else:
                    self.last_action = "当前范围下暂无更多候选可换"
                self.last_action_ts = now
            if old_preq is not None:
                # 用户对已预排进洛雪的队首点「换一首」：旧曲无法从待播队列移除 → 立即顶替为新队首
                self._supersede_stale_prequeue(old_preq, new_head_tid, reason="换一首", now=now)
            self.app.notify_stream()
            return self.status()

        if name == "dislike":
            old_preq = None
            new_head_tid = None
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
                disliked_was_prequeued = bool(
                    self._active_prequeued_track and str(self._active_prequeued_track.get("track_id")) == tid
                )
                if disliked_was_prequeued:
                    old_preq = dict(self._active_prequeued_track)
                self._dismissed_ids.add(tid)
                self._rerolled_ids.add(tid)
                self.queue.consume(tid)
                if disliked_was_prequeued:
                    self._active_prequeued_track = None
                    self._prequeued_for_play_id = None
            # 锁外写入 EV_DISLIKE（会触发 on_events 自动平滑顺延并尾部补齐）
            self.app.ingest([explicit_event(EV_DISLIKE, tid, now, getattr(self.app, "user_id", "default"), "manual", "autodj_dislike", None)])
            with self._lock:
                self._refill_queue_locked(now)
                nxt = self.next_up
                new_head_tid = str(nxt["track_id"]) if nxt else None
                self.last_action = (
                    f"已标记《{title}》不想听（硬排除），已顺延下一首《{nxt['title']} - {nxt['singer']}》"
                    if nxt else f"已标记《{title}》不想听（硬排除）"
                )
                self.last_action_ts = now
            if old_preq is not None:
                # 被标记不喜欢的正是已预排进洛雪的那首：它已滞留待播队列且无法移除 → 立即顶替为新队首
                self._supersede_stale_prequeue(old_preq, new_head_tid, reason="不喜欢", now=now)
            self.app.notify_stream()
            return self.status()

        if name == "play_now":
            if getattr(self.app, "radio", {}).get("on"):
                self.app.radio_stop("已切换至 Auto-DJ 立即播放")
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
                old_preq = dict(self._active_prequeued_track) if self._active_prequeued_track else None
                push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_now")
            res_list = self.app.push([push_item], play_later=False)
            opened = bool(res_list and res_list[0].get("opened"))
            with self._lock:
                if opened:
                    if old_preq is not None:
                        # playLater=false 会置顶并立刻消费新推的一条，旧预排曲仍留在洛雪稍后列表里 → 记作 ghost 待跳过
                        self._remember_stale_prequeued_locked(old_preq)
                    if self._stale_prequeued_tracks:
                        self._supersede_target = dict(cand)
                    self._record_attempt(cand["track_id"], attempt_meta)
                    self._playing_autodj_track = cand
                    self._active_prequeued_track = None
                    self._prequeued_for_play_id = None
                    self._pending_takeover = None
                    self._recent_manual_play = (
                        str(cand["track_id"]),
                        (normalize_key(str(cand.get("title") or "")), normalize_key(str(cand.get("singer") or ""))),
                        str(cand.get("singer") or ""),
                        now,
                    )
                    self._after_delivery_locked(now, cand["track_id"])
                    self.last_action = f"已立即播放：《{cand['title']} - {cand['singer']}》"
                else:
                    err = (res_list[0].get("error") if res_list else "") or "无法拉起洛雪"
                    self.last_action = f"立即播放失败：{err}"
                self.last_action_ts = now
            self.app.notify_stream()
            return self.status()

        raise ValueError(f"不支持的 Auto-DJ 操作：{name}")

    def _remember_stale_prequeued_locked(self, track: Dict[str, Any]) -> None:
        """登记一首仍可能滞留在洛雪 tempPlayList 里的旧预排曲（洛雪无公开移除 API）。"""
        tid = str(track.get("track_id") or "")
        if not tid:
            return
        self._stale_prequeued_tracks = [
            dict(g) for g in self._stale_prequeued_tracks if str(g.get("track_id") or "") != tid
        ]
        self._stale_prequeued_tracks.append(dict(track))
        if len(self._stale_prequeued_tracks) > 3:
            self._stale_prequeued_tracks = self._stale_prequeued_tracks[-3:]

    def _supersede_stale_prequeue(
        self,
        old_preq: Optional[Dict[str, Any]],
        new_head_tid: Optional[str],
        *,
        reason: str,
        now: float,
    ) -> bool:
        """「以新队首立即顶替」：用户明确改主意（换一首/设为下一首/不喜欢/切范围/配方/种子/刷新）而旧预排曲 X
        仍滞留在洛雪稍后列表时，洛雪 v2.12.7 没有任何公开/协议方式从 tempPlayList 移除指定曲目
        （removeTempPlayList 仅内部消费队首用，开放 API/SSE 也不暴露稍后列表），所以直接以 playLater=False
        播放新队首（等价于现有「立即播放」语义），让用户意图立刻生效；同时把 X 记作 ghost，待其下次被洛雪
        消费时自动跳过并接管新队首。

        安全边界：仅在 Auto-DJ 开启、新队首有效且不等于旧预排曲时执行；暂停/空闲态不推送打扰（旧曲由 ghost 兜底跳过）。
        返回是否已发出顶替推送。
        """
        if not self.enabled or old_preq is None:
            return False
        old_tid = str(old_preq.get("track_id") or "")
        if not old_tid or new_head_tid is None or old_tid == str(new_head_tid):
            return False
        cand: Optional[Dict[str, Any]] = None
        push_item: Optional[Dict[str, Any]] = None
        attempt_meta: Dict[str, Any] = {}
        with self._lock:
            cur_preq = self._active_prequeued_track
            if cur_preq is not None and str(cur_preq.get("track_id") or "") != old_tid:
                return False                                 # 已被新的预排替换，无需再顶替旧曲
            self._remember_stale_prequeued_locked(old_preq)
            self._prequeued_for_play_id = None
            if self._active_prequeued_track is not None and str(self._active_prequeued_track.get("track_id")) == old_tid:
                self._active_prequeued_track = None
            self._pending_takeover = None
            snap = self._player_snapshot()
            if str(snap.get("status") or "") != "playing":
                self.last_action = (
                    f"{reason}：旧预排曲《{old_preq.get('title') or old_tid}》仍在洛雪稍后列表，"
                    "恢复播放后将自动跳过并续播新队首"
                )
                self.last_action_ts = now
                paused = True
            else:
                paused = False
                cand = self.queue.take(str(new_head_tid))
                if cand is not None:
                    push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_supersede")
        if paused or cand is None or push_item is None:
            self.app.notify_stream()
            return False
        res_list = self.app.push([push_item], play_later=False)
        opened = bool(res_list and res_list[0].get("opened"))
        with self._lock:
            self.last_action_ts = now
            if opened:
                self._record_attempt(cand["track_id"], attempt_meta)
                self._playing_autodj_track = cand
                self._push_history(cand["track_id"], now)
                self._supersede_target = dict(cand)
                self._recent_manual_play = (
                    str(cand["track_id"]),
                    (normalize_key(str(cand.get("title") or "")), normalize_key(str(cand.get("singer") or ""))),
                    str(cand.get("singer") or ""),
                    now,
                )
                self._pending_takeover = {
                    "track_id": str(cand["track_id"]),
                    "title": str(cand.get("title") or ""),
                    "singer": str(cand.get("singer") or ""),
                    "pushed_at": now,
                    "slipped_play_id": self._last_play_id or "",
                    "can_advance": True,
                    "is_same_song_rescue": False,
                    "is_manual_next": False,
                }
                self.queue.consume(cand["track_id"])
                self._refill_queue_locked(now, current_tid=cand["track_id"])
                self._sync_next_up_locked()
                self.phase = "recovering"
                self.phase_label = f"已按你的操作切换：《{cand['title']}》"
                self.last_action = f"{reason}：旧预排曲已滞留洛雪稍后队列，已直接切换到新队首《{cand['title']} - {cand['singer']}》"
            else:
                self.last_action = f"{reason}：旧预排曲已滞留洛雪稍后队列，可点“立即播放”直接切到新队首《{cand['title']}》"
        self.app.notify_stream()
        return opened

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
        """执行一次 Auto-DJ 状态评估；当前曲稳定开播即静默预排 1 首（尾声窗口兜底），预排落空/清空或滑入试听列表时自动后台接管。"""
        now = time.time() if now is None else float(now)
        push_payload: Optional[Tuple[Dict[str, Any], str, Dict[str, Any]]] = None
        takeover_payload: Optional[Dict[str, Any]] = None
        changed = False

        with self._lock:
            old_sig = (
                self.phase,
                self.phase_label,
                self.next_up["track_id"] if self.next_up else None,
                bool(self.next_up and self.next_up.get("prequeued")),
                self.queue.revision,
                self.prequeue_miss_count,
                self.takeover_count,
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
                    paused_key = (normalize_key(name), normalize_key(singer)) if name else None
                    paused_play_id = (
                        str(getattr(self.app.tracker, "current", None)["play_id"])
                        if getattr(self.app.tracker, "current", None) is not None
                        and getattr(self.app.tracker, "current", None).get("key") == paused_key and paused_key
                        else (f"{paused_key[0]}|{paused_key[1]}|{round(duration, 1)}" if name and duration > 0 else None)
                    )
                    if name and paused_play_id is not None and paused_play_id != self._last_play_id:
                        # 暂停态下用户点了下一首（洛雪切到新歌但仍 paused）：只跟随、不抢播，等用户按播放再按队列续播
                        self._on_track_switched(
                            paused_key, name, singer, None, paused_play_id, duration, progress, now, new_status="paused",
                        )
                        if self._track_progress is not None:
                            self._track_progress["last_status"] = "paused"
                            self._track_progress["was_playing"] = False
                    elif self._track_progress is not None and (
                        not name or tracks_equivalent(str(self._track_progress.get("title") or ""), str(self._track_progress.get("singer") or ""), name, singer)
                    ):
                        self._track_progress["last_status"] = "paused"
                        self._track_progress["was_playing"] = False
                    self.phase = "paused"
                    self.phase_label = "已暂停（安静等待）"
                    # 暂停时仅维护统一队列预览，绝不强行开播或入队
                    self._ensure_queue_locked(now)
                elif status == "error":
                    # 轮询路径兜底捕获 status=error 脉冲（与 SSE on_player_state 形成双保险）
                    if name:
                        key = (normalize_key(name), normalize_key(singer))
                        tp = self._track_progress
                        if tp is not None and tracks_equivalent(str(tp.get("title") or ""), str(tp.get("singer") or ""), name, singer):
                            tp["last_status"] = "error"
                            tp["error_ts"] = now
                        pulse = self._error_pulse
                        same_p = pulse is not None and tracks_equivalent(
                            str(pulse.get("title") or ""), str(pulse.get("singer") or ""), name, singer,
                        )
                        if same_p and pulse.get("active"):
                            pulse["last_ts"] = now
                            pulse["count"] = int(pulse.get("count") or 1) + 1
                        else:
                            self._error_pulse = {
                                "title": name,
                                "singer": singer,
                                "key": key,
                                "first_ts": now,
                                "last_ts": now,
                                "count": 1,
                                "active": True,
                                "progress": float(tp.get("last_progress") or 0.0) if tp and tp.get("key") == key else progress,
                                "duration": float(tp.get("duration") or 0.0) if tp and tp.get("key") == key else duration,
                                "track_id": (tp.get("track_id") if tp and tp.get("key") == key else None),
                            }
                    self.phase = "waiting_playback"
                    self.phase_label = f"《{name}》音源出错，等待洛雪恢复…" if name else "等待播放中"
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

                    # 切歌检测（含预排接播、接管落地、手动下一首兑现、中途报错抢救/接管、预排落空/30s 截断接管、以及尊重用户手选）
                    if play_id != self._last_play_id:
                        takeover_payload = self._on_track_switched(
                            key, name, singer, current_tid, play_id, duration, progress, now, new_status=status,
                        )
                    else:
                        # 留在同一首歌恢复播放：若此前有过 error 脉冲，明确置为已自行恢复（零干预），且稳定播放 ≥15s 后清除旧 error_ts
                        pulse = self._error_pulse
                        if pulse is not None and pulse.get("active") and tracks_equivalent(
                            str(pulse.get("title") or ""), str(pulse.get("singer") or ""), name, singer,
                        ):
                            pulse["active"] = False
                            pulse["recovered_ts"] = now
                        tp_prev = self._track_progress
                        prev_prog = (
                            float(tp_prev.get("last_progress") or 0.0)
                            if tp_prev is not None and tp_prev.get("play_id") == play_id else None
                        )
                        replay_restart = bool(
                            prev_prog is not None
                            and progress <= 2.0
                            and prev_prog >= 30.0
                            and duration > 60.0
                            and (prev_prog / duration) < 0.85
                            and self._active_prequeued_track is not None
                            and not _matches_track(self._active_prequeued_track, current_tid, key, singer)
                        )
                        self._update_track_progress_locked(
                            play_id, key, current_tid, name, singer, duration, progress, now,
                        )
                        if replay_restart:
                            # 用户重播当前曲（洛雪 playListById 会 clearTempPlayeList）：旧预排曲已被清空，不作 ghost；
                            # 保持“本播放实例待补排”标记并重置稳定计时，冷却后按队首补排一次。
                            self._active_prequeued_track = None
                            self._prequeued_for_play_id = play_id
                            self._play_seen_at = now
                            self.last_action = f"检测到重播《{name}》（洛雪稍后列表已清空），稳定开播后将补排推荐队列队首"
                            self.last_action_ts = now
                        tp = self._track_progress
                        if tp is not None and tp.get("error_ts") is not None:
                            ets = float(tp["error_ts"])
                            if (now - ets) >= 15.0 and (time.time() - ets) >= 15.0:
                                tp.pop("error_ts", None)
                        # 检查上一次接管/抢救推送是否仍停留在滑入曲目 B 上（已捕获错误脉冲则立刻推进，否则超时后推进）
                        pending = self._pending_takeover
                        if pending is not None and pending.get("slipped_play_id") == play_id:
                            p_err = (
                                self._error_pulse is not None
                                and self._error_pulse.get("active")
                                and tracks_equivalent(
                                    str(self._error_pulse.get("title") or ""),
                                    str(self._error_pulse.get("singer") or ""),
                                    str(pending.get("title") or ""),
                                    str(pending.get("singer") or ""),
                                )
                            )
                            timed_out = (now - float(pending.get("pushed_at") or now)) >= self.relaxed_takeover_timeout_seconds
                            if p_err or timed_out:
                                self._error_pulse = None
                                takeover_payload = self._advance_after_takeover_timeout_locked(pending, name, play_id, now)

                    # 若当前非待接管状态且已稳定播放 ≥ 10s，清零连续报错、连续接管与报错抢救计数
                    waiting_takeover = (
                        takeover_payload is not None
                        or (self._pending_takeover is not None and self._pending_takeover.get("slipped_play_id") == play_id)
                    )
                    if not waiting_takeover:
                        elapsed_play = max(
                            float(cur["listened"]) if cur_matches else 0.0,
                            max(0.0, now - self._play_seen_at),
                        )
                        if elapsed_play >= 10.0:
                            self._consecutive_takeovers = 0
                            self._error_slip_rescues = 0
                            if self._playing_autodj_track is not None:
                                self._consecutive_errors = 0
                                self._song_tried_sources.pop(
                                    str(self._playing_autodj_track.get("track_id") or ""), None,
                                )

                    if takeover_payload is not None:
                        target_title = str(takeover_payload["cand"].get("title") or "")
                        self.phase = "recovering"
                        self.phase_label = f"正在自动接管《{target_title}》…"
                    else:
                        # 确保统一队列与当前播放/口味/曲库保持同步（无抖动）
                        self._ensure_queue_locked(now, current_tid=current_tid)
                        # 清理：已预排曲若已不在统一队列（被移除/消费），标记失效；其滞留副本由 ghost 机制兜底跳过
                        if self._active_prequeued_track is not None and not self.queue.has(
                            str(self._active_prequeued_track.get("track_id") or "")
                        ):
                            self._remember_stale_prequeued_locked(self._active_prequeued_track)
                            self._active_prequeued_track = None
                            if self._prequeued_for_play_id == play_id:
                                self._prequeued_for_play_id = None
                        head = self.queue.head()
                        if self._pending_takeover is not None and self._pending_takeover.get("slipped_play_id") == play_id:
                            target_title = str(self._pending_takeover.get("title") or "")
                            self.phase = "recovering"
                            self.phase_label = f"等待接管曲目《{target_title}》开播…"
                        elif self._stale_prequeued_tracks:
                            # 旧预排曲（被顶替/立即播放跳过）仍滞留在洛雪稍后列表里：此时绝不再往后追加预排，
                            # 等它被洛雪消费的那一刻由 ghost 机制自动跳过（若仍是队首则正常接播），避免重复与滞留。
                            self.phase = "standby"
                            ghost_still_head = bool(
                                head is not None
                                and any(
                                    str(g.get("track_id") or "") == str(head.get("track_id") or "")
                                    for g in self._stale_prequeued_tracks
                                )
                            )
                            self.phase_label = (
                                "待命中（旧预排曲仍待接播）" if ghost_still_head else "待命中（旧预排曲待自动跳过）"
                            )
                        elif self._prequeued_for_play_id == play_id:
                            # 严格幂等：同一播放实例最多预排一次。但若预排曲已消失/被清空（如洛雪清空稍后列表），
                            # 带冷却地按新队首补排一次，保证“永远有一首在待播”。
                            if self._active_prequeued_track is not None:
                                title = self._active_prequeued_track.get("title") or (head.get("title") if head else "")
                                self.phase = "prequeued"
                                self.phase_label = f"已预排《{title}》" if title else "已预排下一首"
                            elif head is not None and self._prequeue_push_allowed(
                                play_id, now, str(head.get("track_id") or "")
                            ):
                                stable_waited = (
                                    self.prequeue_on_start_seconds <= 0.0
                                    or (now - self._play_seen_at) >= self.prequeue_on_start_seconds
                                )
                                if not stable_waited:
                                    self.phase = "standby"
                                    self.phase_label = (
                                        f"待命中（稳定播放 {int(self.prequeue_on_start_seconds)}s 后补排下一首）"
                                    )
                                else:
                                    self._sync_next_up_locked()
                                    push_payload = (self._to_push_item(head, strategy_prefix="autodj_requeue"), play_id, dict(head))
                                    self.phase = "prequeued"
                                    self.phase_label = f"正在补排《{head['title']}》…"
                            else:
                                self.phase = "standby"
                                self.phase_label = "待命中（稍后补排下一首）"
                        elif (
                            self._active_prequeued_track is not None
                            and head is not None
                            and str(head.get("track_id")) == str(self._active_prequeued_track.get("track_id"))
                        ):
                            # 已有预排曲仍在洛雪待播队列（例如用户中途手切到别的歌，旧预排未消费）：不重复推送，
                            # 当前播放实例直接视为已覆盖，播完/点 next 时洛雪自然接到这首。
                            self._prequeued_for_play_id = play_id
                            title = self._active_prequeued_track.get("title") or head.get("title") or ""
                            self.phase = "prequeued"
                            self.phase_label = f"已预排《{title}》" if title else "已预排下一首"
                        else:
                            played_sec = self._estimate_played_seconds(cur if cur_matches else None, progress, now)
                            remaining = max(0.0, duration - progress)
                            ratio = progress / duration if duration > 0 else 0.0

                            # 开播即预排（用户方案）：洛雪 playNext() 永远优先消费 tempPlayList[0]，所以当前曲一稳定开播
                            # 就把队首推荐曲预排进去，后面无论自然播完还是用户手动点下一首都会自然接到推荐曲。
                            # 稳定判定：自观测到本播放实例起已持续 playing >= prequeue_on_start_seconds（默认 3s，
                            # 排除切歌/error/加载抖动），且确实已有播放进度（progress > 0）。
                            elapsed_stable = max(
                                float(cur["listened"]) if cur_matches else 0.0,
                                max(0.0, now - self._play_seen_at),
                            )
                            on_start_ready = (
                                self.prequeue_on_start_seconds > 0.0
                                and elapsed_stable >= self.prequeue_on_start_seconds
                                and progress > 0.0
                            )
                            # 尾声窗口保留为兜底：开播预排落空（searchPlay 静默未命中）或 tempPlayList 中途被清空时再补排
                            min_played = min(self.min_played_seconds, max(3.0, duration * 0.30))
                            in_window = (remaining <= self.prequeue_seconds) or (ratio >= self.prequeue_ratio)
                            window_ready = played_sec >= min_played and in_window

                            if (on_start_ready or window_ready) and self._prequeue_push_allowed(
                                play_id, now, str(head.get("track_id") or "") if head is not None else None
                            ):
                                if head is not None:
                                    self._sync_next_up_locked()
                                    push_payload = (self._to_push_item(head, strategy_prefix="autodj"), play_id, dict(head))
                                else:
                                    self.phase = "standby"
                                    self.phase_label = "待命中（当前范围暂无更多候选）"
                            else:
                                self.phase = "standby"
                                if self.prequeue_on_start_seconds > 0.0 and not on_start_ready and elapsed_stable < self.prequeue_on_start_seconds:
                                    self.phase_label = f"待命中（稳定播放 {int(self.prequeue_on_start_seconds)}s 后开播预排）"
                                elif remaining > self.prequeue_seconds:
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
                self.prequeue_miss_count,
                self.takeover_count,
            )
            changed = changed or (old_sig != new_sig)

        # 在锁外调用 app.push（接管优先于预排），避免与 app.lock / 外部 subprocess 形成锁竞争
        if takeover_payload is not None:
            changed = self._execute_takeover_push(takeover_payload, now) or changed
        elif push_payload is not None:
            push_item, play_id, cand = push_payload
            res_list = self.app.push([push_item], play_later=True)
            opened = bool(res_list and res_list[0].get("opened"))
            with self._lock:
                self._last_prequeue_push_ts = time.time()
                self._last_prequeue_push_now = now
                self._last_prequeue_play_id = play_id
                self._last_prequeue_push_tid = str(cand.get("track_id") or "")
                if opened and self.enabled and self._last_play_id == play_id:
                    self._record_attempt(cand["track_id"], {"mode": "search", "entry": None})
                    cand["prequeued"] = True
                    cand["prequeued_at"] = now
                    self._prequeued_for_play_id = play_id
                    self._active_prequeued_track = dict(cand)
                    self._prequeued_flash_failed = None
                    self._push_history(cand["track_id"], now)      # 已预排 = 已交付：立即登记，刷新后不再成为队首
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

    def _prequeue_push_allowed(self, play_id: Optional[str], now: float, track_id: Optional[str] = None) -> bool:
        """预排推送防风暴：同一播放实例的重复预排/补排/失败重试至少间隔 prequeue_requeue_cooldown_seconds；
        新播放实例的首个预排通常不受冷却限制（保证换歌后能立刻开播预排），但同一首曲目在冷却期内被反复
        “清空重排”（如连续重播当前曲、切歌清空稍后列表）仍受同曲冷却约束，避免重复堆积。"""
        cd = self.prequeue_requeue_cooldown_seconds
        wall_ok = (time.time() - self._last_prequeue_push_ts) >= cd
        now_ok = (now - self._last_prequeue_push_now) >= cd
        if self._last_prequeue_play_id != play_id:
            if track_id and self._last_prequeue_push_tid == track_id and not (wall_ok or now_ok):
                return False
            return True
        return wall_ok or now_ok

    def _update_track_progress_locked(
        self,
        play_id: str,
        key: Tuple[str, str],
        track_id: Optional[str],
        name: str,
        singer: str,
        duration: float,
        progress: float,
        now: float,
    ) -> None:
        tp = self._track_progress
        if tp is None or tp.get("play_id") != play_id:
            self._track_progress = {
                "play_id": play_id,
                "key": key,
                "track_id": track_id,
                "title": name,
                "singer": singer,
                "duration": duration,
                "last_progress": progress,
                "max_progress": progress,
                "last_status": "playing",
                "was_playing": True,
                "last_ts": now,
            }
        else:
            tp["duration"] = duration
            tp["last_progress"] = progress
            tp["max_progress"] = max(float(tp.get("max_progress") or 0.0), progress)
            tp["last_status"] = "playing"
            tp["was_playing"] = True
            tp["last_ts"] = now

    def _is_recent_manual_play_locked(
        self,
        current_tid: Optional[str],
        key: Tuple[str, str],
        singer: str,
        now: float,
    ) -> bool:
        mp = self._recent_manual_play
        if mp is None:
            return False
        m_tid, m_key, m_singer, m_ts = mp
        wall_now = time.time()
        if abs(now - m_ts) > 20.0 and abs(wall_now - m_ts) > 20.0:
            self._recent_manual_play = None
            return False
        if current_tid and m_tid and current_tid == m_tid:
            return True
        return key[0] == m_key[0] and _singer_overlaps(m_singer, singer or key[1])

    def _can_relax_search(self, cand: Dict[str, Any]) -> bool:
        """判断精简版 searchPlay（仅主歌名+第一主艺人，省去 albumName/interval）是否比首次预排真正放宽了条件。"""
        tid = str(cand.get("track_id") or "")
        with self.app.lock:
            tr = self.app.catalog.get(tid)
        title = tr.title if tr is not None else str(cand.get("title") or "")
        singer = tr.artist_name if tr is not None else str(cand.get("singer") or "")
        album = tr.album if tr is not None else str(cand.get("album") or "")
        interval = self.app._search_interval_for_track(tr) if tr is not None else ""
        normal = pusher.clean_search_params(title, singer, album, interval, relaxed=False)
        relaxed = pusher.clean_search_params(title, singer, album, interval, relaxed=True)
        return bool(normal["albumName"] or normal["interval"] or normal["singer"] != relaxed["singer"])

    def _detect_unintended_slip_locked(
        self,
        prev: Optional[Dict[str, Any]],
        prev_play_id: Optional[str],
        key: Tuple[str, str],
        current_tid: Optional[str],
        singer: str,
        now: float,
        expected: Optional[Dict[str, Any]],
        was_prequeued: bool,
    ) -> Optional[str]:
        """判定切到非预期曲目 B 是「中途报错跳走/自然播完/预排落空/30s 试听截断」还是「用户曲中手动切歌」。

        返回 None 表示尊重用户手选（绝不接管）；返回具体原因字符串表示应自动抢救/接管。
        """
        if prev is None or prev_play_id is None:
            return None
        # 同一首歌单曲循环 / 重播：绝不接管
        if key == prev.get("key") or tracks_equivalent(
            str(prev.get("title") or ""), str(prev.get("singer") or ""), key[0], singer or key[1],
        ):
            return None
        # 用户刚在看板点过立即播放该曲目：绝不接管
        if self._is_recent_manual_play_locked(current_tid, key, singer, now):
            return None

        wall_now = time.time()
        # 0) 黄金信号：上一首歌 X（或刚发起抢救/接管的曲目）刚出现未恢复的 status=error 脉冲（哪怕 0.3s）→ 紧接着切到非预期曲目 Y。
        #    注意：洛雪 handleError 会先发 error 再发 pause 才 playNext，所以必须在 paused 检查之前优先判定！
        pulse = self._error_pulse
        if pulse is not None and pulse.get("active"):
            p_ts = float(pulse.get("last_ts") or pulse.get("first_ts") or 0.0)
            fresh_pulse = (abs(now - p_ts) <= 20.0) or (abs(wall_now - p_ts) <= 20.0)
            if fresh_pulse and tracks_equivalent(
                str(pulse.get("title") or ""), str(pulse.get("singer") or ""),
                str(prev.get("title") or ""), str(prev.get("singer") or ""),
            ):
                return "mid_song_error"
            pending = self._pending_takeover
            if fresh_pulse and pending is not None and tracks_equivalent(
                str(pulse.get("title") or ""), str(pulse.get("singer") or ""),
                str(pending.get("title") or ""), str(pending.get("singer") or ""),
            ):
                return "pending_error_fail"

        # 切歌前并非正常播放态（如暂停中手动换歌，且并无 error 脉冲）：绝不接管
        if not prev.get("was_playing") or prev.get("last_status") == "paused":
            return None
        prev_dur = float(prev.get("duration") or 0.0)
        if prev_dur <= 0.0:
            return None

        # 1) SSE 明确捕获到已预排曲目出队后瞬时报错/duration=0（后台 document.hidden 自动跳过滑入试听列表）
        if was_prequeued and expected is not None and self._prequeued_flash_failed is not None:
            ftid, fts = self._prequeued_flash_failed
            if ftid == str(expected.get("track_id") or "") and (abs(wall_now - fts) <= 15.0 or abs(now - fts) <= 15.0):
                return "prequeue_flash_fail"

        # 2) PlayTracker 刚以 END_ENDED 自然结算了上一首歌
        if self._last_ended_play is not None:
            e_tid, e_pid, e_ts, e_wall = self._last_ended_play
            prev_tid = str(prev.get("track_id") or "")
            fresh = abs(now - e_ts) <= 15.0 or abs(wall_now - e_wall) <= 15.0
            if fresh and ((e_pid and e_pid == prev_play_id) or (e_tid and prev_tid and e_tid == prev_tid)):
                return "natural_end"

        # 3) 基于上一首歌最后一次播放进度与经过时间判断是否自然播完
        last_prog = float(prev.get("last_progress") or 0.0)
        last_ts = float(prev.get("last_ts") or now)
        dt_since_prog = max(0.0, now - last_ts)
        projected_prog = min(prev_dur, last_prog + min(dt_since_prog, 30.0))
        rem_at_last = max(0.0, prev_dur - last_prog)
        proj_rem = max(0.0, prev_dur - projected_prog)
        last_ratio = last_prog / prev_dur if prev_dur > 0.0 else 0.0

        if rem_at_last <= 10.0 or (last_ratio >= 0.85 and proj_rem <= 10.0):
            return "natural_end"

        # 4) 疑似 30s 试听截断（总长 > 60s，但在 ~27–33s 正常播放中突然自动跳歌）
        if prev_dur > 60.0 and 24.0 <= last_prog <= 34.0 and 26.0 <= projected_prog <= 34.0 and dt_since_prog <= 8.0:
            return "trial_30s"

        return None

    def _detect_manual_next_locked(
        self,
        prev: Optional[Dict[str, Any]],
        prev_play_id: Optional[str],
        key: Tuple[str, str],
        current_tid: Optional[str],
        singer: str,
        now: float,
        new_status: str,
        slipped_is_list_track: bool = False,
    ) -> bool:
        """判定这次切歌是否为「用户手动点了下一首」：

        洛雪 v2.12.7 源码核实（core/player/action.ts playNext）：UI 按钮 / 快捷键 / 媒体键 / 开放 API /skip-next
        全部调用同一个 playNext()，且**第一优先级就是消费 tempPlayList[0]**，只有在稍后列表为空时才按列表顺序取歌。
        因此「用户点下一首却滑到了试听列表里的下一首」⇔ 当时 tempPlayList 为空（我们尚未预排：开播不足稳定判定秒数或稍后列表刚被清空）。

        判定条件：新歌是用户当前播放列表（default 试听列表）里紧邻的**列表顺序下一首**（点具体歌曲/拖进度条/随机播放
        都不会正好落到顺序下一首），上一首在非尾声、无 error 脉冲、未自然播完，切换瞬间紧邻，
        且新歌不是看板主动点播 / 不是预排曲 / 不是接管曲。
        """
        if not slipped_is_list_track:
            return False
        if prev is None or prev_play_id is None:
            return False
        if not prev.get("was_playing") or prev.get("last_status") not in ("playing", "paused"):
            return False
        if key == prev.get("key") or tracks_equivalent(
            str(prev.get("title") or ""), str(prev.get("singer") or ""), key[0], singer or key[1],
        ):
            return False                                   # 单曲循环 / 重播：不算
        prev_dur = float(prev.get("duration") or 0.0)
        if prev_dur <= 0.0:
            return False
        last_prog = float(prev.get("last_progress") or 0.0)
        last_ts = float(prev.get("last_ts") or now)
        dt = max(0.0, now - last_ts)
        # 尾声自然播完（预排曲未命中）走原有接管路径，不在此重复处理
        projected = min(prev_dur, last_prog + min(dt, 30.0))
        if (prev_dur - last_prog) <= 10.0 or (last_prog / prev_dur >= 0.85 and (prev_dur - projected) <= 10.0):
            return False
        # 30s 试听截断走原接管路径
        if prev_dur > 60.0 and 24.0 <= last_prog <= 34.0 and dt <= 8.0:
            return False
        # 暂停态下点 next：洛雪会切到新歌但保持 paused → 不抢播，等用户按播放再按队列续播
        if str(prev.get("last_status") or "") == "paused" and new_status == "paused":
            return False
        if dt > 12.0:
            return False                                   # 切换与最后一次进度采样相隔太久：不像一次 next 点击
        return True

    def _is_next_in_playing_list_locked(
        self, prev_tid: Optional[str], new_tid: Optional[str], prev_key: Tuple[str, str], new_key: Tuple[str, str],
        step: int = 1,
    ) -> bool:
        """新歌是否正好是上一首在洛雪当前播放列表（default 试听列表）里的顺序相邻曲（step=1 下一首，step=-1 上一首）。

        洛雪 v2.12.7 源码核实（dbService/modules/list/statements.ts）：列表顺序来自 my_list_music_info_order；
        用户点「下一首」且稍后列表为空时 playNext() 按 togglePlayMethod 从当前列表取顺序下一首；
        playPrev() 取顺序上一首且不清空 tempPlayList（只有 playList()/playListById() 会清空）。
        """
        try:
            rows, _src = self.app.load_lx_rows_for_lists()
        except Exception:                                 # noqa: BLE001
            return False
        if not rows:
            return False

        def _row_key(row: Dict[str, Any]) -> Tuple[str, str]:
            # rows 里是归一化后的键（已 normalize_key），tracks_equivalent 内部会再次 normalize_key（幂等）
            return (normalize_key(str(row.get("name") or "")), normalize_key(str(row.get("singer") or "")))

        prev_pos: Dict[str, int] = {}
        new_pos: Dict[str, int] = {}
        # 洛雪真实顺序：同一 listId 内按 my_list_music_info_order."order" 升序（见 dbService list/statements.ts），
        # 而 playNext() 取的是“过滤掉已播放后的下一首”：因此比较的是排序后的相邻关系，而不是 order 数值差 1
        by_list: Dict[str, List[Tuple[int, Tuple[str, str]]]] = {}
        for row in rows:
            lid = str(row.get("list_id") or (row.get("entry") or {}).get("list_ids", [""])[0] or "")
            if not lid or lid == "temp":
                continue
            by_list.setdefault(lid, []).append((int(row.get("order") or 0), _row_key(row)))
        for lid, items in by_list.items():
            items.sort(key=lambda x: x[0])
            for idx, (_pos, rk) in enumerate(items):
                if tracks_equivalent(str(prev_key[0]), str(prev_key[1]), rk[0], rk[1]):
                    prev_pos.setdefault(lid, idx)
                if tracks_equivalent(str(new_key[0]), str(new_key[1]), rk[0], rk[1]):
                    new_pos.setdefault(lid, idx)
        for lid, p_idx in prev_pos.items():
            n_idx = new_pos.get(lid)
            if n_idx is not None and n_idx - p_idx == step:
                return True
        return False

    def _plan_manual_next_locked(
        self,
        *,
        skipped_title: str,
        skipped_play_id: str,
        slipped_name: str,
        slipped_tid: Optional[str],
        now: float,
    ) -> Optional[Dict[str, Any]]:
        """把用户手动「下一首」兑现成推荐队列的下一首（不打断用户已选的具体歌曲，仅针对 next 滑入试听列表的场景）。

    开播即预排上线后此逻辑退化为兜底：正常情况下洛雪 tempPlayList 里已有预排曲，用户 next 会自然消费它；
    只有预排落空/被清空（无活跃预排曲）时才会走到这里。
    """
        del slipped_tid  # 仅用于签名对齐：新滑入的试听列表曲目不需要任何处置
        wall_now = time.time()
        self._manual_next_burst = [t for t in self._manual_next_burst if (wall_now - t) <= 15.0]
        self._manual_next_burst.append(wall_now)
        if len(self._manual_next_burst) > self.max_manual_next_burst:
            self.last_action = (
                f"你连续点了 {len(self._manual_next_burst)} 次下一首，已暂停接管以免循环；"
                "点「立即播放」可直接切到推荐队列队首"
            )
            self.last_action_ts = now
            return None
        if self._consecutive_takeovers >= self.max_consecutive_takeovers:
            self.last_action = (
                f"连续自动接管已达上限（{self.max_consecutive_takeovers} 次），已暂停接管（当前滑入《{slipped_name}》），请检查洛雪音源"
            )
            self.last_action_ts = now
            return None
        if self._last_takeover_ts > 0.0 and (now - self._last_takeover_ts) < 1.0:
            return None                                   # 与上一次接管推送防打架（1s 最小间隔）
        # 兑现/兜底互斥：开播即预排后，用户手动 next 正常会由洛雪直接消费预排曲；仅当预排落空/被清空（无活跃预排曲）
        # 且刚好有一首预排推送正在飞行中时才避让，避免同一时刻对同一首重复推送。
        if self._active_prequeued_track is not None:
            return None
        if self._last_prequeue_push_ts > 0.0 and (time.time() - self._last_prequeue_push_ts) < 3.0:
            return None
        # 用户明确说“这首不要了”：被跳过的曲目不进入 _failed_ids（它没坏），仅由既有跳过语义处理
        cand = self._pick_recovery_candidate_locked(now)
        if cand is None:
            self.last_action = "你点了下一首，但当前推荐队列暂无候选可接管"
            self.last_action_ts = now
            return None
        push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_manual_next")
        return {
            "cand": dict(cand),
            "push_item": push_item,
            "attempt_meta": attempt_meta,
            "force_search": False,
            "relaxed_search": False,
            "is_same_song_rescue": False,
            "is_manual_next": True,
            "skipped_title": skipped_title,
            "slipped_play_id": skipped_play_id,
            "can_advance": True,
            "action_text": f"你点了下一首 → 已接管播放推荐队列队首《{cand['title']} - {cand['singer']}》",
        }

    def _plan_takeover_locked(
        self,
        *,
        slip_reason: str,
        slipped_name: str,
        slipped_play_id: str,
        slipped_tid: Optional[str],
        was_prequeued: bool,
        expected: Optional[Dict[str, Any]],
        prev: Optional[Dict[str, Any]],
        now: float,
    ) -> Optional[Dict[str, Any]]:
        """在持锁状态下规划抢救/接管动作（选歌、更新队列与重试记录），实际推送留给锁外执行。"""
        is_confirmed_error = slip_reason in ("mid_song_error", "prequeue_flash_fail", "pending_error_fail")
        min_gap = 1.0 if (is_confirmed_error or slip_reason == "stale_prequeue") else self.takeover_cooldown_seconds
        if self._last_takeover_ts > 0.0 and (now - self._last_takeover_ts) < min_gap:
            return None
        if self._consecutive_takeovers >= self.max_consecutive_takeovers:
            if was_prequeued and slip_reason not in ("mid_song_error", "pending_error_fail"):
                self.prequeue_miss_count += 1
            self.last_action = (
                f"连续自动接管已达上限（{self.max_consecutive_takeovers} 次），"
                f"已暂停接管（当前滑入《{slipped_name}》），请检查洛雪音源"
            )
            self.last_action_ts = now
            return None

        # 情况 0a：此前被用户顶替/立即播放跳过、滞留在洛雪稍后列表里的旧预排曲 X 终于被洛雪消费并开播
        # → 立刻跳过它，接管播放当前统一队列队首（洛雪无公开移除 API，只能在其出队时自然跳过）
        if slip_reason == "stale_prequeue":
            cand = self.queue.head()
            if cand is None:
                self.last_action = f"已跳过作废的旧预排曲《{slipped_name}》，当前范围暂无更多候选"
                self.last_action_ts = now
                return None
            push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_takeover")
            return {
                "cand": dict(cand),
                "push_item": push_item,
                "attempt_meta": attempt_meta,
                "force_search": False,
                "relaxed_search": False,
                "is_same_song_rescue": False,
                "slipped_play_id": slipped_play_id,
                "can_advance": True,
                "action_text": f"已跳过作废的旧预排曲《{slipped_name}》，自动接管播放队首：《{cand['title']} - {cand['singer']}》",
            }

        # 情况 0b：刚发起抢救/接管的曲目直接报错跳过并滑入试听列表另一首歌 → 立刻把失败曲送冷却并推进下一首
        if slip_reason == "pending_error_fail":
            failed_tid = str((self._error_pulse or {}).get("track_id") or "")
            failed_title = str((self._error_pulse or {}).get("title") or failed_tid)
            if not failed_tid and failed_title:
                with self.app.lock:
                    tr_f = self.app.catalog.lookup_key(failed_title, str((self._error_pulse or {}).get("singer") or ""))
                    if tr_f is not None:
                        failed_tid = tr_f.id
            if failed_tid:
                self._failed_ids[failed_tid] = now
                self.queue.consume(failed_tid)
            self._refill_queue_locked(now, current_tid=slipped_tid)
            nxt = self.queue.head()
            if nxt is None:
                return None
            push_item, attempt_meta = self._prepare_push(nxt, play_later=False, strategy_prefix="autodj_takeover")
            return {
                "cand": dict(nxt),
                "push_item": push_item,
                "attempt_meta": attempt_meta,
                "force_search": False,
                "relaxed_search": False,
                "is_same_song_rescue": False,
                "slipped_play_id": slipped_play_id,
                "can_advance": True,
                "action_text": f"《{failed_title}》抢救后再次报错（滑入《{slipped_name}》），已自动接管下一首推荐：《{nxt['title']} - {nxt['singer']}》",
            }

        # 情况 0（最高优先级）：播放中途爆发 status=error 脉冲并被洛雪跳入试听列表
        # → 第一优先抢救同一首歌（换健康源 / 精简跨源重搜），抢救已耗尽或曲目已播到尾声则立刻推进 RecQueue 下一首！
        if slip_reason == "mid_song_error":
            prev_title = str((prev or {}).get("title") or "")
            prev_singer = str((prev or {}).get("singer") or "")
            prev_dur = float((prev or {}).get("duration") or 0.0)
            prev_prog = float((prev or {}).get("last_progress") or 0.0)
            prev_ratio = (prev_prog / prev_dur) if prev_dur > 0.0 else 0.0
            prev_tid = str((prev or {}).get("track_id") or "")
            with self.app.lock:
                track_x = self.app.catalog.get(prev_tid) if prev_tid else None
                if track_x is None and prev_title:
                    track_x = self.app.catalog.lookup_key(prev_title, prev_singer)
            x_tid = track_x.id if track_x is not None else prev_tid
            x_title = (track_x.title if track_x is not None else prev_title) or x_tid

            # 记录刚出错的精确条目失败（若有），避免再次抽中同一个坏源
            if x_tid:
                last_attempt = self._last_push_attempt.get(x_tid)
                if last_attempt and last_attempt.get("mode") == "exact" and last_attempt.get("entry"):
                    self.app._note_entry_failure(x_tid, last_attempt["entry"])
                    self._record_attempt(x_tid, last_attempt)
                elif track_x is not None and len(track_x.playable_entries) == 1:
                    # 单源曲库歌出错：把该唯一源标为已试过，避免重复推同一坏源
                    only_e = track_x.playable_entries[0]
                    self.app._note_entry_failure(x_tid, only_e)
                    self._record_attempt(x_tid, {"mode": "exact", "entry": only_e})

            # 第一优先：曲目未播到尾声（<85%）且仍有同歌抢救手段 → 立刻把控制权抢回同一首歌！
            if track_x is not None and prev_ratio < 0.85:
                tried = self._song_tried_sources.setdefault(x_tid, set())
                cand_x = {
                    "track_id": x_tid,
                    "title": track_x.title,
                    "singer": track_x.artist_name,
                    "album": track_x.album,
                    "recommend_source": "similar",
                    "strategy_id": "autodj_error_rescue",
                }
                alt_entry = self._next_untried_entry(track_x, x_tid, now) if track_x.playable_entries else None
                if alt_entry is not None:
                    alt_src = str(alt_entry["source"])
                    push_item, attempt_meta = self._prepare_push(
                        cand_x, play_later=False, strategy_prefix="autodj_error_rescue", source=alt_src,
                    )
                    return {
                        "cand": cand_x,
                        "push_item": push_item,
                        "attempt_meta": attempt_meta,
                        "force_search": False,
                        "relaxed_search": False,
                        "is_same_song_rescue": True,
                        "slipped_play_id": slipped_play_id,
                        "can_advance": True,
                        "action_text": f"《{x_title}》中途音源报错滑入《{slipped_name}》，已自动切换 {alt_src} 音源抢救同一首歌",
                    }
                if ("search_relaxed",) not in tried:
                    tried.add(("search_relaxed",))
                    push_item = self._to_push_item(cand_x, strategy_prefix="autodj_error_rescue_relaxed")
                    push_item["relaxed"] = True
                    return {
                        "cand": cand_x,
                        "push_item": push_item,
                        "attempt_meta": {"mode": "search", "entry": None},
                        "force_search": True,
                        "relaxed_search": True,
                        "is_same_song_rescue": True,
                        "slipped_play_id": slipped_play_id,
                        "can_advance": True,
                        "action_text": f"《{x_title}》中途音源报错滑入《{slipped_name}》，已跨源精简搜索抢救同一首歌",
                    }

            # 第二优先：同歌抢救已耗尽（或已近尾声）→ 送入冷却，立刻切回 RecQueue 下一首推荐绝不滞留试听列表！
            if x_tid and prev_ratio < 0.85:
                self._failed_ids[x_tid] = now
                self.queue.consume(x_tid)
            self._refill_queue_locked(now, current_tid=slipped_tid)
            nxt = self.queue.head()
            if nxt is None:
                self.last_action = f"《{x_title}》报错滑入《{slipped_name}》，当前范围暂无更多健康候选可接管"
                self.last_action_ts = now
                return None
            push_item, attempt_meta = self._prepare_push(nxt, play_later=False, strategy_prefix="autodj_takeover")
            return {
                "cand": dict(nxt),
                "push_item": push_item,
                "attempt_meta": attempt_meta,
                "force_search": False,
                "relaxed_search": False,
                "is_same_song_rescue": False,
                "slipped_play_id": slipped_play_id,
                "can_advance": True,
                "action_text": f"《{x_title}》抢救耗尽滑入《{slipped_name}》，已自动接管下一首推荐：《{nxt['title']} - {nxt['singer']}》",
            }

        # 情况 1：尚未预排（如 30s 试听截断、或拖进度条直接播完）→ 立刻直接推队首接管
        if not was_prequeued:
            cand = self.queue.head()
            if cand is None:
                return None
            push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_takeover")
            reason_prefix = (
                f"检测到 30s 试听截断滑入《{slipped_name}》"
                if slip_reason == "trial_30s"
                else f"未及预排滑入《{slipped_name}》"
            )
            return {
                "cand": dict(cand),
                "push_item": push_item,
                "attempt_meta": attempt_meta,
                "force_search": False,
                "relaxed_search": False,
                "is_same_song_rescue": False,
                "slipped_play_id": slipped_play_id,
                "can_advance": True,
                "action_text": f"{reason_prefix}，已自动接管播放队首：《{cand['title']} - {cand['singer']}》",
            }

        # 情况 2：已发过 playLater=True 给 expected（X），却滑入 B → 记预排未命中并避免死循环
        self.prequeue_miss_count += 1
        if expected is None:
            return None
        x_tid = str(expected.get("track_id") or "")
        x_title = str(expected.get("title") or x_tid)
        was_flash_failed = (slip_reason == "prequeue_flash_fail")
        with self.app.lock:
            track_x = self.app.catalog.get(x_tid)
        tried = self._song_tried_sources.setdefault(x_tid, set())

        # 2a) 库内曲目有尚未尝试的健康精确源：优先换健康源直推（searchPlay 默认优先 kw，常在 kw 坏源时失败）
        if track_x is not None and track_x.playable_entries:
            alt_entry = self._next_untried_entry(track_x, x_tid, now)
            # 若明确观察到该首在洛雪瞬时报错、且唯一源正是 searchPlay 首位默认源 kw，直接跳过不浪费重试
            if alt_entry is not None and was_flash_failed and len(track_x.playable_entries) == 1:
                if str(alt_entry.get("source") or "") == "kw":
                    alt_entry = None
            if alt_entry is not None:
                alt_src = str(alt_entry["source"])
                push_item, attempt_meta = self._prepare_push(
                    expected, play_later=False, strategy_prefix="autodj_takeover", source=alt_src,
                )
                return {
                    "cand": dict(expected),
                    "push_item": push_item,
                    "attempt_meta": attempt_meta,
                    "force_search": False,
                    "relaxed_search": False,
                    "slipped_play_id": slipped_play_id,
                    "can_advance": True,
                    "action_text": f"预排《{x_title}》未落地（滑入《{slipped_name}》），已切换健康源 {alt_src} 接管播放",
                }

        # 2b) 库外 searchPlay 静默未命中（非播放报错）：若精简关键词能实质放宽条件且尚未试过，用 name+primary_singer 再试一次
        if (
            not was_flash_failed
            and ("search_relaxed",) not in tried
            and self._can_relax_search(expected)
        ):
            tried.add(("search_relaxed",))
            push_item = self._to_push_item(expected, strategy_prefix="autodj_takeover_relaxed")
            push_item["relaxed"] = True
            return {
                "cand": dict(expected),
                "push_item": push_item,
                "attempt_meta": {"mode": "search", "entry": None},
                "force_search": True,
                "relaxed_search": True,
                "slipped_play_id": slipped_play_id,
                "can_advance": True,
                "action_text": f"预排《{x_title}》静默未命中（滑入《{slipped_name}》），已用精简关键词接管重试",
            }

        # 2c) 预排曲目源失效或已重试耗尽：送入冷却、消费并顺延接管队列下一首
        if x_tid:
            self._failed_ids[x_tid] = now
            self.queue.consume(x_tid)
        self._refill_queue_locked(now, current_tid=slipped_tid)
        nxt = self.queue.head()
        if nxt is None:
            self.last_action = f"预排《{x_title}》落空（滑入《{slipped_name}》），当前范围暂无更多候选可接管"
            self.last_action_ts = now
            return None
        push_item, attempt_meta = self._prepare_push(nxt, play_later=False, strategy_prefix="autodj_takeover")
        miss_tag = "音源瞬时报错跳过" if was_flash_failed else "预排未命中"
        return {
            "cand": dict(nxt),
            "push_item": push_item,
            "attempt_meta": attempt_meta,
            "force_search": False,
            "relaxed_search": False,
            "slipped_play_id": slipped_play_id,
            "can_advance": False,
            "action_text": f"《{x_title}》{miss_tag}（滑入《{slipped_name}》），已顺延接管：《{nxt['title']} - {nxt['singer']}》",
        }

    def _advance_after_takeover_timeout_locked(
        self,
        pending: Dict[str, Any],
        slipped_name: str,
        slipped_play_id: str,
        now: float,
    ) -> Optional[Dict[str, Any]]:
        """上一次接管推送（例如精简搜索重试）超时仍未开播：把该首移入冷却并推进到队列下一首。"""
        failed_tid = str(pending.get("track_id") or "")
        failed_title = str(pending.get("title") or failed_tid)
        self._pending_takeover = None
        if failed_tid:
            self._failed_ids[failed_tid] = now
            self.queue.consume(failed_tid)
        self._refill_queue_locked(now)
        if not pending.get("can_advance") or self._consecutive_takeovers >= self.max_consecutive_takeovers:
            self.last_action = f"接管《{failed_title}》未响应，已暂停继续接管以免循环"
            self.last_action_ts = now
            return None
        nxt = self.queue.head()
        if nxt is None:
            return None
        push_item, attempt_meta = self._prepare_push(nxt, play_later=False, strategy_prefix="autodj_takeover")
        return {
            "cand": dict(nxt),
            "push_item": push_item,
            "attempt_meta": attempt_meta,
            "force_search": False,
            "relaxed_search": False,
            "slipped_play_id": slipped_play_id,
            "can_advance": False,
            "action_text": f"接管《{failed_title}》仍未命中（仍停在《{slipped_name}》），已顺延接管：《{nxt['title']} - {nxt['singer']}》",
        }

    def _execute_takeover_push(self, plan: Dict[str, Any], now: float) -> bool:
        """在锁外执行后台接管播放（play_later=False），并在锁内更新统计与队列状态。"""
        push_kwargs: Dict[str, Any] = {"play_later": False}
        if plan.get("force_search"):
            push_kwargs["force_search"] = True
        if plan.get("relaxed_search"):
            push_kwargs["relaxed_search"] = True
        res_list = self.app.push([plan["push_item"]], **push_kwargs)
        opened = bool(res_list and res_list[0].get("opened"))
        cand = plan["cand"]
        tid = str(cand.get("track_id") or "")
        with self._lock:
            if opened and self.enabled:
                # playLater=false 置顶并立刻消费新推的一条；此前若有已预排曲 X（含刚被清空标记的）仍滞留在稍后列表里，
                # 记作 ghost 并在目标开播后保留追踪，待 X 下次被洛雪消费时自动跳过。
                if self._active_prequeued_track is not None:
                    self._remember_stale_prequeued_locked(self._active_prequeued_track)
                    self._active_prequeued_track = None
                    self._prequeued_for_play_id = None
                if self._stale_prequeued_tracks:
                    self._supersede_target = dict(cand)
                self._record_attempt(tid, plan["attempt_meta"])
                self._playing_autodj_track = dict(cand)
                self._last_recovered = (tid, now)
                self._last_takeover_ts = now
                self._error_pulse = None
                self._consecutive_takeovers += 1
                is_rescue = bool(plan.get("is_same_song_rescue", False))
                is_manual_next = bool(plan.get("is_manual_next", False))
                if is_rescue:
                    self.same_song_rescued_count += 1
                    self._error_slip_rescues += 1
                elif is_manual_next:
                    self.manual_next_takeover_count += 1
                else:
                    self.takeover_count += 1
                self._pending_takeover = {
                    "track_id": tid,
                    "title": cand.get("title") or "",
                    "singer": cand.get("singer") or "",
                    "pushed_at": now,
                    "slipped_play_id": plan["slipped_play_id"],
                    "can_advance": bool(plan.get("can_advance", False)),
                    "is_same_song_rescue": is_rescue,
                    "is_manual_next": is_manual_next,
                }
                if not is_rescue:
                    self._after_delivery_locked(now, tid)
                self.phase = "recovering"
                self.phase_label = f"已抢救重播《{cand['title']}》" if is_rescue else f"已接管播放《{cand['title']}》"
                self.last_action = plan["action_text"]
                self.last_action_ts = now
            else:
                err = (res_list[0].get("error") if res_list else "") or "无法拉起洛雪"
                self._pending_takeover = None
                self.phase = "standby"
                self.phase_label = "待命中"
                self.last_action = f"自动接管失败：{err}"
                self.last_action_ts = now
        return True

    def _on_track_switched(
        self,
        key: Tuple[str, str],
        name: str,
        singer: str,
        current_tid: Optional[str],
        play_id: str,
        duration: float,
        progress: float,
        now: float,
        new_status: str = "playing",
    ) -> Optional[Dict[str, Any]]:
        prev = dict(self._track_progress) if self._track_progress is not None else None
        prev_play_id = self._last_play_id
        preq = self._active_prequeued_track
        pending_tk = self._pending_takeover
        takeover_plan: Optional[Dict[str, Any]] = None

        # 旧预排曲 ghost 追踪：只有在切换到“顶替目标”时保留 ghost（它仍滞留在洛雪稍后列表里），
        # 之后的下一次切歌要么 ghost 浮出（matched_ghost），要么说明洛雪已清空稍后列表 → 清掉追踪。
        # 先判目标：顶替目标可能与 ghost 是同一首（如对已预排曲点「立即播放」产生副本），此时是目标落地而非 ghost 浮出。
        target = self._supersede_target if self._stale_prequeued_tracks else None
        if not self._stale_prequeued_tracks:
            self._supersede_target = None
        is_target = bool(target and _matches_track(target, current_tid, key, singer))
        matched_ghost = (not is_target) and any(
            _matches_track(g, current_tid, key, singer) for g in self._stale_prequeued_tracks
        )
        if matched_ghost:
            self._stale_prequeued_tracks = []
            self._supersede_target = None
        elif self._stale_prequeued_tracks:
            if is_target:
                self._supersede_target = None            # 目标已落地，保留 ghosts 直到下一次切歌
            else:
                self._stale_prequeued_tracks = []
                self._supersede_target = None

        matched_preq = _matches_track(preq, current_tid, key, singer)
        # 旧预排曲浮出且仍是当前统一队列队首（例如抢救/接管期间它一直留在稍后列表里、并未作废）：
        # 视为正常预排接播，绝不误判为作废曲再重复推送同一首。
        ghost_is_head = bool(
            matched_ghost and _matches_track(self.queue.head(), current_tid, key, singer)
        )
        matched_takeover = (
            pending_tk is not None
            and (now - float(pending_tk.get("pushed_at") or now)) <= 25.0
            and _matches_track(pending_tk, current_tid, key, singer)
        )

        if matched_preq or ghost_is_head:
            # 预排的歌曲无缝接播成功：消费队列队首，第 2 首顺位前移为新队首并在尾部补齐
            landing = preq if preq is not None else dict(self.queue.head() or {})
            preq_tid = str(landing.get("track_id") or "")
            self._playing_autodj_track = landing
            self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self._prequeued_flash_failed = None
            self._pending_takeover = None
            self._context_track_id = current_tid
            if preq_tid:
                self.queue.consume(preq_tid)
                self._push_history(preq_tid, now)
            if current_tid and current_tid != preq_tid:
                self.queue.consume(current_tid)
                self._push_history(current_tid, now)
            self._refill_queue_locked(now, current_tid=current_tid)
            self.last_action = f"已无缝接播：《{name} - {singer}》"
            self.last_action_ts = now
        elif matched_takeover:
            # 自动接管 / 用户操作顶替的曲目已顺利开播
            tk_tid = str(pending_tk.get("track_id") or "")
            self._playing_autodj_track = dict(pending_tk)
            self._pending_takeover = None
            self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self._prequeued_flash_failed = None
            self._context_track_id = current_tid or tk_tid
            if tk_tid:
                self.queue.consume(tk_tid)
                self._push_history(tk_tid, now)
            if current_tid and current_tid != tk_tid:
                self.queue.consume(current_tid)
                self._push_history(current_tid, now)
            self._refill_queue_locked(now, current_tid=current_tid)
            self.last_action = f"已自动接管开播：《{name} - {singer}》"
            self.last_action_ts = now
        else:
            was_tracking = prev_play_id is not None
            had_preq = preq is not None
            expected = preq if had_preq else self.queue.head()
            # 若未预排但新歌正好是队首（如用户手动点了队列第 1 首），不算滑入试听列表
            matched_head_unprequeued = (not had_preq) and _matches_track(expected, current_tid, key, singer)
            if matched_ghost:
                slip_reason: Optional[str] = "stale_prequeue"
            elif matched_head_unprequeued:
                slip_reason = None
            else:
                slip_reason = self._detect_unintended_slip_locked(
                    prev, prev_play_id, key, current_tid, singer, now, expected, had_preq,
                )
            # 用户中途手动切歌（slip_reason is None）时按洛雪 v2.12.7 源码区分：
            # - 点上一首（playPrev，切到列表顺序上一首）/ 单曲循环自然重播：不清空 tempPlayList → 保留 active preq，绝不重复推；
            # - 在任意列表/搜索结果点选具体歌曲（playList/playListById 会 clearTempPlayeList）：旧预排曲已被洛雪清空，
            #   不作 ghost 追踪（否则会误以为它仍滞留），清空 active preq 后按新歌稳定开播 + 同曲冷却补排队首一次；
            # - 确认滑入/报错/自然播完：旧预排曲可能仍滞留在稍后列表里 → 记作 ghost 兜底跳过。
            same_as_prev = bool(
                prev is not None
                and tracks_equivalent(
                    str(prev.get("title") or ""), str(prev.get("singer") or ""), name, singer,
                )
            )
            prev_in_list = False
            if had_preq and slip_reason is None and not same_as_prev:
                prev_in_list = self._is_next_in_playing_list_locked(
                    str((prev or {}).get("track_id") or ""), current_tid,
                    (normalize_key(str((prev or {}).get("title") or "")), normalize_key(str((prev or {}).get("singer") or ""))),
                    key, step=-1,
                )
            user_cleared_temp = bool(
                had_preq and slip_reason is None and not same_as_prev and not prev_in_list
            )
            keep_preq = bool(slip_reason is None and had_preq and not user_cleared_temp)
            if not keep_preq:
                if had_preq and preq is not None and not user_cleared_temp:
                    self._remember_stale_prequeued_locked(preq)
                self._active_prequeued_track = None
            self._prequeued_for_play_id = None
            self._prequeued_flash_failed = None
            self._pending_takeover = None
            self._playing_autodj_track = None

            if slip_reason is not None:
                takeover_plan = self._plan_takeover_locked(
                    slip_reason=slip_reason,
                    slipped_name=name,
                    slipped_play_id=play_id,
                    slipped_tid=current_tid,
                    was_prequeued=had_preq,
                    expected=expected,
                    prev=prev,
                    now=now,
                )
            # 若已有未消费的旧脉冲不再指向当前新歌，清理掉避免污染下一次切歌
            if self._error_pulse is not None and not tracks_equivalent(
                str(self._error_pulse.get("title") or ""), str(self._error_pulse.get("singer") or ""), name, singer,
            ):
                self._error_pulse = None

            if takeover_plan is None and slip_reason is None and not had_preq and not matched_head_unprequeued:
                # 用户手动点「下一首」且洛雪稍后列表为空（开播预排尚未完成/稍后列表刚被清空）→ 滑进了试听列表：
                # 把这次 next 兑现成推荐队列的下一首（Auto-DJ 关闭时 evaluate_once 根本不会走到这里）
                skipped_title = str((prev or {}).get("title") or "")
                prev_key = (str((prev or {}).get("title") or ""), str((prev or {}).get("singer") or ""))
                slipped_is_list_next = self._is_next_in_playing_list_locked(
                    str((prev or {}).get("track_id") or ""), current_tid,
                    (normalize_key(prev_key[0]), normalize_key(prev_key[1])), key,
                )
                if self._detect_manual_next_locked(
                    prev, prev_play_id, key, current_tid, singer, now, new_status, slipped_is_list_track=slipped_is_list_next,
                ):
                    takeover_plan = self._plan_manual_next_locked(
                        skipped_title=skipped_title,
                        skipped_play_id=prev_play_id or "",
                        slipped_name=name,
                        slipped_tid=current_tid,
                        now=now,
                    )
                    if takeover_plan is not None:
                        self._active_prequeued_track = None
                        self._prequeued_for_play_id = None
                        self._pending_takeover = None
                        self._playing_autodj_track = None
                        self._context_track_id = current_tid

            if takeover_plan is None:
                # 尊重用户手动切歌（或无可接管候选）：保持开启不退出，跟随新歌并在尾声续播
                self._context_track_id = current_tid
                if current_tid and self.queue.is_initialized():
                    # 新开播的曲目计入滚动窗口：本就在队列里 → 并集不变仅尾部补齐；列表外手选 → 重建以重新满足同歌手上限
                    self._after_delivery_locked(now, current_tid)
                elif current_tid:
                    # 队列尚未初始化（重启后的首个播放实例）：先登记交付，再初始化队列，窗口里才不会漏掉正在播的这位歌手
                    self._push_history(current_tid, now)
                if had_preq:
                    self.queue.bump_revision()
                if not self.queue.is_initialized():
                    self._ensure_queue_locked(now, current_tid=current_tid)
                self._sync_next_up_locked()
                if was_tracking and slip_reason is None:
                    self.last_action = f"跟随你刚点的《{name}》，新歌稳定开播后将按队列续播"
                    if user_cleared_temp:
                        self.last_action = (
                            f"跟随你刚点的《{name}》（切歌已清空洛雪稍后列表），"
                            "新歌稳定开播后将自动补排推荐队列队首"
                        )
                    self.last_action_ts = now

        self._last_play_id = play_id
        self._play_seen_at = now
        self._play_start_progress = progress
        self._update_track_progress_locked(play_id, key, current_tid, name, singer, duration, progress, now)
        return takeover_plan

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
        supersede_old: Optional[Dict[str, Any]] = None
        supersede_new: Optional[str] = None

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
                        supersede_old = dict(self._active_prequeued_track)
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
                    if ev.get("end_reason") == END_ENDED:
                        self._last_ended_play = (
                            tid,
                            str(ev.get("play_id") or ""),
                            float(ev.get("ts") or now),
                            now,
                        )
                    if tid:
                        # 已播 = 已交付：无论是否 Auto-DJ 推的，都进入滚动窗口（同歌手上限 / 队首冷却跨刷新生效）
                        self._push_history(tid, float(ev.get("ts") or now), heard=True)
                        if self.queue.consume(tid):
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
                if supersede_old is not None:
                    head = self.queue.head()
                    supersede_new = str(head["track_id"]) if head else None

        if supersede_old is not None:
            # 用户经 /api/feedback 等渠道点「不喜欢」的正是已预排进洛雪的那首 → 以新队首立即顶替
            self._supersede_stale_prequeue(supersede_old, supersede_new, reason="不喜欢", now=now)
        if recover_failed is not None:
            self._handle_source_error(recover_failed[0], recover_failed[1], now)
        elif should_wake and self.enabled:
            self._wake.set()
        if queue_changed:
            self.app.notify_stream()

    def _is_autodj_track(self, tid: str, now: float) -> bool:
        with self.app.lock:
            tr = self.app.catalog.get(tid)
        title = tr.title if tr is not None else ""
        singer = tr.artist_name if tr is not None else ""
        key = (normalize_key(title), normalize_key(singer))
        if _matches_track(self._active_prequeued_track, tid, key, singer):
            return True
        if _matches_track(self._playing_autodj_track, tid, key, singer):
            return True
        if self._pending_takeover is not None and _matches_track(self._pending_takeover, tid, key, singer):
            return True
        if self._last_recovered and now - self._last_recovered[1] <= 90.0:
            if self._last_recovered[0] == tid:
                return True
            with self.app.lock:
                rtr = self.app.catalog.get(self._last_recovered[0])
            if rtr is not None and title and tracks_equivalent(rtr.title, rtr.artist_name, title, singer):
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
                    res_list = self.app.push([same_search_item], play_later=False, force_search=True, relaxed_search=True)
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
                if grace > 0.0:
                    gap = time.time() - self._last_stage4_ts
                    if gap < 3.0:
                        time.sleep(max(0.0, 3.0 - gap))
                now2 = time.time()
                with self._lock:
                    self._failed_ids[failed_tid] = now2
                    self.queue.consume(failed_tid)
                    if self._active_prequeued_track and self._active_prequeued_track.get("track_id") == failed_tid:
                        self._active_prequeued_track = None
                        self._prequeued_for_play_id = None
                    if self._playing_autodj_track and self._playing_autodj_track.get("track_id") == failed_tid:
                        self._playing_autodj_track = None
                    self._consecutive_errors += 1
                    alert = self._source_alert_locked(now2)
                    if self._consecutive_errors > self.max_consecutive_errors:
                        self._sync_next_up_locked()
                        self.phase = "standby"
                        self.phase_label = "连续音源失败，已暂停补推"
                        self.last_action = alert or f"连续 {self.max_consecutive_errors} 首音源失败，暂停自动补推，请检查洛雪音源"
                        self.last_action_ts = now2
                        self.app.notify_stream()
                        return
                    self._refill_queue_locked(now2, current_tid=failed_tid)
                    cand = self._pick_recovery_candidate_locked(now2)
                    if cand is None:
                        self.phase = "standby"
                        self.phase_label = "待命中（暂无更多健康候选）"
                        self.last_action = alert or f"《{failed_title}》全部音源失败，且当前无更多健康候选"
                        self.last_action_ts = now2
                        self.app.notify_stream()
                        return
                    push_item, attempt_meta = self._prepare_push(cand, play_later=False, strategy_prefix="autodj_recover")
                    self._record_attempt(cand["track_id"], attempt_meta)
                    self._last_recovered = (cand["track_id"], now2)
                    self._last_stage4_ts = now2
                    self._playing_autodj_track = cand
                    self._after_delivery_locked(now2, cand["track_id"])

                res_list = self.app.push([push_item], play_later=False)
                opened = bool(res_list and res_list[0].get("opened"))
                with self._lock:
                    if opened:
                        self.recovered_count += 1
                        # 同步登记 _pending_takeover：若补推曲目也静默未命中导致停在试听列表，超时自动推进下一首
                        cur_snap = self._player_snapshot()
                        c_name = str(cur_snap.get("name") or "")
                        c_singer = str(cur_snap.get("singer") or "")
                        c_dur = float(cur_snap.get("duration") or 0.0)
                        c_key = (normalize_key(c_name), normalize_key(c_singer))
                        cur_tr = getattr(self.app.tracker, "current", None)
                        slipped_pid = (
                            str(cur_tr["play_id"])
                            if cur_tr is not None and cur_tr.get("key") == c_key
                            else (f"{c_key[0]}|{c_key[1]}|{round(c_dur, 1)}" if c_name and c_dur > 0 else self._last_play_id)
                        )
                        self._pending_takeover = {
                            "track_id": str(cand["track_id"]),
                            "title": cand.get("title") or "",
                            "singer": cand.get("singer") or "",
                            "pushed_at": time.time(),
                            "slipped_play_id": slipped_pid,
                            "can_advance": True,
                            "is_same_song_rescue": False,
                        }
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

    # ---------- 已交付序列 / 同歌手滚动窗口 ----------
    def _push_history(self, track_id: str, now: Optional[float] = None, *, heard: bool = False) -> None:
        """登记一次交付或播放（预排 / 接播 / 立即播放 / 手动点播 / 播放结束）。

        条目位置 = 该曲目首次交付 / 开播的先后：再次交付（如预排曲接播、重播）移到末尾，而播放结束（heard=True）
        只刷新时间戳、不改变位置——否则上一首的 play_end 事件会排到刚预排的队首之后，
        「刚预排 / 刚播完的歌手冷却」与滚动窗口的顺序就会被打乱。"""
        tid = str(track_id or "")
        if not tid:
            return
        wall = time.time()
        ts = float(now) if now is not None else wall
        for idx, h in enumerate(self._recent_history):
            if h[0] == tid:
                if heard:
                    self._recent_history[idx] = (tid, ts, wall)
                else:
                    del self._recent_history[idx]
                    self._recent_history.append((tid, ts, wall))
                break
        else:
            self._recent_history.append((tid, ts, wall))
        if len(self._recent_history) > 30:
            self._recent_history = self._recent_history[-30:]

    def _entry_expired(self, entry: Tuple[str, float, float], now: Optional[float]) -> bool:
        """滚动窗口条目是否过期：逻辑时钟与墙钟都超过 TTL 才算过期（单测 / 回放可步进逻辑时钟而不受墙钟干扰）。"""
        ttl = float(self.artist_window_ttl_seconds)
        if ttl <= 0:
            return False
        _tid, ts, wall_ts = entry
        wall_now = time.time()
        logic_now = float(now) if now is not None else (float(self._eval_now) if self._eval_now is not None else wall_now)
        return (wall_now - wall_ts > ttl) and (logic_now - ts > ttl)

    def _fresh_history_locked(self, now: Optional[float] = None) -> List[Tuple[str, float, float]]:
        return [h for h in self._recent_history if not self._entry_expired(h, now)]

    def _delivery_window_locked(self, now: Optional[float] = None) -> List[Tuple[str, float, float]]:
        """滚动窗口：最近 artist_window_tracks 首未过期的已交付曲目（旧 → 新）。"""
        n = int(self.artist_window_tracks)
        if n <= 0:
            return []
        return self._fresh_history_locked(now)[-n:]

    def _cooldown_window_locked(self, now: Optional[float] = None) -> List[Tuple[str, float, float]]:
        """队首冷却：最近 artist_cooldown_slots 首已交付曲目的歌手不得领衔下一批（旧 → 新）。"""
        k = int(self.artist_cooldown_slots)
        if k <= 0:
            return []
        return self._fresh_history_locked(now)[-k:]

    def _after_delivery_locked(self, now: float, tid: str) -> bool:
        """一次交付后的队列同步：该曲目本就在队列里 → 队列与滚动窗口的并集不变，仅尾部补齐（顺序不抖动）；
        不在队列里（用户手选 / 列表外点播）且滚动窗口生效时 → 窗口新增了歌手占用，平滑重建以重新满足同歌手上限
        （窗口与冷却都关闭时保持旧行为：仅尾部补齐）。"""
        self._push_history(tid, now)
        changed = self.queue.consume(tid)
        window_active = (self.artist_window_tracks > 0 or self.artist_cooldown_slots > 0)
        if changed or not window_active:
            self._refill_queue_locked(now, current_tid=tid)
        else:
            self._rebuild_queue_locked(now, current_tid=tid, preserve_prequeued=True, preserve_pinned=True)
        return changed

    def _restore_delivery_history(self) -> None:
        """重启后从事件库恢复「已播 + 已预排」滚动窗口（运行期状态不落盘，事件库才是单一真相源）：
        取 TTL 内的 Auto-DJ 推送记录与播放结束事件，按时间合并。否则重启后窗口清空，队首会立刻回到最近霸屏的歌手。"""
        store = getattr(self.app, "store", None)
        if store is None or not hasattr(store, "load_pushes"):
            return
        ttl = float(self.artist_window_ttl_seconds)
        now = time.time()
        try:
            pushes = store.load_pushes(since=(now - ttl) if ttl > 0 else None)
            events = store.load_events(since=(now - ttl) if ttl > 0 else None)
        except Exception:                                 # noqa: BLE001 - 恢复失败不影响启动
            return
        entries: List[Tuple[str, float]] = []
        for row in pushes:
            if not str(row.get("strategy_id") or "").startswith("autodj"):
                continue
            tid = str(row.get("track_id") or "")
            if tid:
                entries.append((tid, float(row.get("ts") or 0)))
        for ev in events:
            if ev.get("type") != EV_PLAY_END:
                continue
            if float(ev.get("listened") or 0) <= 0 and float(ev.get("wall") or 0) < 3.0:
                continue                                # 瞬间报错 / 极短闪过：并没真正听到
            tid = str(ev.get("track_id") or "")
            if tid:
                entries.append((tid, float(ev.get("ts") or 0)))
        first_ts: Dict[str, float] = {}
        last_ts: Dict[str, float] = {}
        for tid, ts in sorted(entries, key=lambda e: (e[1], e[0])):
            first_ts.setdefault(tid, ts)
            last_ts[tid] = ts
        with self.app.lock:
            known = {tid for tid in first_ts if self.app.catalog.get(tid) is not None}
        # 位置按首次交付 / 开播时间，时间戳取最近一次（供 TTL 判断），与运行期 _push_history 的顺序语义一致
        hist = [(tid, last_ts[tid], last_ts[tid]) for tid, ts in sorted(first_ts.items(), key=lambda kv: kv[1]) if tid in known]
        self._recent_history = hist[-30:]

    def _recent_artists_locked(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """看板「最近已播歌手」：滚动窗口内按最近交付去重的歌手（新 → 旧）及窗口内出现次数。"""
        out: List[Dict[str, Any]] = []
        seen: Dict[str, int] = {}
        with self.app.lock:
            for tid, _ts, wall_ts in reversed(self._delivery_window_locked(now)):
                tr = self.app.catalog.get(tid)
                if tr is None:
                    continue
                label = tr.artist_name or tid
                if label in seen:
                    out[seen[label]]["count"] += 1
                    continue
                seen[label] = len(out)
                names = artist_display_map(tr)
                out.append({
                    "artist": label,
                    "artists": [names.get(k, label) for k in track_artist_keys(tr)] or [label],   # 合作曲逐个歌手（展示名）
                    "count": 1, "track_id": tid, "title": tr.title, "ts": wall_ts,
                })
        return out

    def _artist_window_status_locked(self, now: Optional[float] = None) -> Dict[str, Any]:
        """看板 / API 用：滚动窗口配置、窗口内与当前队列的歌手占用、冷却中与已达上限的歌手。"""
        n = int(self.artist_window_tracks)
        cap = int(getattr(getattr(self.app, "mix", None), "max_per_artist", 0) or 0)
        window = self._delivery_window_locked(now)
        window_counts: Dict[str, int] = {}
        display: Dict[str, str] = {}
        with self.app.lock:
            for tid, _ts, _wall in window:
                tr = self.app.catalog.get(tid)
                if tr is None:
                    continue
                names = artist_display_map(tr)
                for key in track_artist_keys(tr):
                    window_counts[key] = window_counts.get(key, 0) + 1
                    display.setdefault(key, names.get(key, tr.artist_name or key))
            queue_counts: Dict[str, int] = {}
            for row in self.queue.items:
                tr = self.app.catalog.get(str(row.get("track_id") or ""))
                if tr is None:
                    continue
                names = artist_display_map(tr)
                for key in track_artist_keys(tr):
                    queue_counts[key] = queue_counts.get(key, 0) + 1
                    display.setdefault(key, names.get(key, tr.artist_name or key))
        cooldown_keys: set = set()
        with self.app.lock:
            for tid, _ts, _wall in self._cooldown_window_locked(now):
                tr = self.app.catalog.get(tid)
                if tr is not None:
                    cooldown_keys.update(track_artist_keys(tr))
        name_of = lambda k: display.get(k, k)  # noqa: E731
        return {
            "enabled": n > 0 and cap > 0,
            "window_tracks": n,
            "cooldown_slots": int(self.artist_cooldown_slots),
            "ttl_minutes": round(float(self.artist_window_ttl_seconds) / 60.0, 1),
            "max_per_artist": cap,
            "window_counts": {name_of(k): v for k, v in window_counts.items()},
            "queue_counts": {name_of(k): v for k, v in queue_counts.items()},
            "cooldown": [name_of(k) for k in sorted(cooldown_keys)],
            "capped": [name_of(k) for k, v in window_counts.items() if cap > 0 and v >= cap],
        }

    def _to_push_item(self, cand: Dict[str, Any], strategy_prefix: str = "autodj") -> Dict[str, Any]:
        return {
            "track_id": cand["track_id"],
            "recommend_source": cand.get("recommend_source") or "similar",
            "strategy_id": f"{strategy_prefix}+{cand.get('strategy_id') or 'fusion'}",
            "rank_position": 1,
        }
