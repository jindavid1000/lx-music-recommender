"""统一推荐队列（所见即所播）：看板底部「推荐连播队列」与 Auto-DJ 待播队列共享同一份有序数据。

核心不变量（Single Source of Truth）：
1. `view`：持久化视图参数 `mode`（personalized / similar）、`scope`（discover / mixed / library）、`seed_ids`、`limit`。
   切换模式/范围/种子或点击「刷新队列」，更新的是同一份 view 与同一份队列。
2. 队列稳定性：在没有新听歌行为、未修改 view、未点「刷新队列」前，`items` 保持固定顺序与固定探索种子，
   反复读取或 SSE 同步绝不会因为探索位抖动导致列表“变脸”。
3. 队首唯一一致：`head()` 永远等于 `items[0]`（若队列非空）。用户点「设为下一首」会把该曲目直接置顶到 `items[0]`，
   确保 `autodj.next_up.track_id == recommendations.items[0].track_id` 恒成立。
   已预排进洛雪稍后列表的队首（或用户置顶的队首）在任何重建 / 补齐中都锁定在 `items[0]`：它已作为「已交付」进入最近交付历史，
   所以同时出现在排除集里属正常情况 —— 重建时只把它从**新候选**里排除，绝不能因此把它挤下队首，
   否则看板第 1 首会与洛雪实际接播的曲目不一致（锁定项的有效性由调用方校验）。
4. 平滑顺延与尾部补齐：队首被消费（接播/立即播放）、跳过、或任意曲目被标记不喜欢时，立即移出队列并让后续曲目
   顺位前移，仅在尾部补齐空缺位，不打乱已看好的待播顺序。

线程模型：`self._lock` 仅保护内存状态读写，调用 `_compute` 回调期间绝不持有 `self._lock`，避免与 `App.lock` 形成锁反转。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

VALID_MODES = ("personalized", "similar")
VALID_SCOPES = ("discover", "mixed", "library")
MAX_LIMIT = 50

# compute(view, extra_exclude, limit_override, rng_seed) -> (rows, note, scope_excl)
ComputeFn = Callable[[Dict[str, Any], List[str], Optional[int], int], Tuple[List[Dict[str, Any]], str, List[str]]]


class RecQueue:
    """统一推荐视图与有序待播队列。"""

    def __init__(
        self,
        compute: ComputeFn,
        *,
        limit: int = 12,
        mode: str = "personalized",
        scope: str = "mixed",
        seed_ids: Optional[Sequence[str]] = None,
    ):
        self._compute = compute
        self._lock = threading.RLock()
        self.limit: int = max(1, min(int(limit), MAX_LIMIT))
        self.mode: str = mode if mode in VALID_MODES else "personalized"
        self.scope: str = scope if scope in VALID_SCOPES else "mixed"
        self.seed_ids: List[str] = list(dict.fromkeys(str(s) for s in (seed_ids or []) if s))
        if self.mode == "similar" and not self.seed_ids:
            self.mode = "personalized"

        self.items: List[Dict[str, Any]] = []
        self.pinned: Optional[str] = None
        self.note: str = ""
        self.revision: int = 0
        self.built_at: float = 0.0
        self._view_sig: str = ""
        self._scope_excl: List[str] = []
        self._explore_seed: int = int(time.time() * 1000) & 0x7FFFFFFF
        self._impressioned_ids: set = set()
        self._initialized: bool = False
        self._exhausted: bool = False

    # ---------- 视图参数 ----------
    def view(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                "scope": self.scope,
                "seed_ids": list(self.seed_ids),
                "limit": self.limit,
            }

    def set_view(
        self,
        *,
        mode: Optional[str] = None,
        scope: Optional[str] = None,
        seed_ids: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
    ) -> bool:
        """更新视图参数；仅在实际发生变化时返回 True。"""
        with self._lock:
            changed = False
            if mode is not None:
                if mode not in VALID_MODES:
                    raise ValueError(f"mode 只能是 {VALID_MODES}")
                if mode != self.mode:
                    self.mode = mode
                    self.pinned = None
                    changed = True
            if scope is not None:
                if scope not in VALID_SCOPES:
                    raise ValueError(f"scope 只能是 {VALID_SCOPES}")
                if scope != self.scope:
                    self.scope = scope
                    self.pinned = None
                    changed = True
            if seed_ids is not None:
                cleaned = list(dict.fromkeys(str(s) for s in seed_ids if s))
                if cleaned != self.seed_ids:
                    self.seed_ids = cleaned
                    self.pinned = None
                    changed = True
                # 若未显式传 mode：给非空种子时自动切到 similar，清空种子时退回 personalized
                if mode is None:
                    target_mode = "similar" if self.seed_ids else "personalized"
                    if target_mode != self.mode:
                        self.mode = target_mode
                        self.pinned = None
                        changed = True
                elif self.mode == "similar" and not self.seed_ids:
                    self.mode = "personalized"
                    changed = True
            if limit is not None:
                new_lim = max(1, min(int(limit), MAX_LIMIT))
                if new_lim != self.limit:
                    self.limit = new_lim
                    changed = True
            if self.mode == "similar" and not self.seed_ids:
                self.mode = "personalized"
                changed = True
            if changed:
                self._exhausted = False
            return changed

    def signature(self) -> str:
        with self._lock:
            return f"{self.mode}|{self.scope}|{','.join(self.seed_ids)}|{self.limit}"

    def is_initialized(self) -> bool:
        with self._lock:
            return self._initialized

    # ---------- 内部规范化 ----------
    def _renumber_locked(self) -> None:
        seen = set()
        deduped: List[Dict[str, Any]] = []
        for row in self.items:
            tid = str(row.get("track_id") or "")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            deduped.append(row)
        if len(deduped) > self.limit:
            deduped = deduped[: self.limit]
        for idx, row in enumerate(deduped, start=1):
            row["rank"] = idx
        self.items = deduped
        if self.pinned and (not self.items or str(self.items[0].get("track_id")) != self.pinned):
            self.pinned = None

    def _rotate_seed_locked(self) -> int:
        self._explore_seed = (self._explore_seed * 1103515245 + 12345) & 0x7FFFFFFF
        return self._explore_seed

    # ---------- 重建 / 补齐 / 校验 ----------
    def rebuild(
        self,
        extra_exclude: Iterable[str] = (),
        *,
        keep_head: Optional[str] = None,
        keep_row: Optional[Dict[str, Any]] = None,
        rotate_explore: bool = False,
        clear_impressions: bool = False,
    ) -> bool:
        """按当前 view 重新计算整份队列；算推荐期间不持有 self._lock。"""
        excl_list = [str(x) for x in extra_exclude if x]
        with self._lock:
            view = self.view()
            if rotate_explore:
                seed = self._rotate_seed_locked()
            else:
                seed = self._explore_seed
            locked = dict(keep_row) if keep_row is not None else (self.take(keep_head) if keep_head else None)
            if locked is not None and not str(locked.get("track_id") or ""):
                locked = None
            # 锁定队首（已预排 / 已置顶）即便同时出现在排除集（已交付历史）里也保留在 items[0]：
            # 排除集只约束新候选；它的有效性（未被不喜欢 / 未失效 / 不是当前播放曲）已由调用方校验。
            need = max(0, view["limit"] - (1 if locked is not None else 0))
            if locked is not None:
                excl_list = list(dict.fromkeys(excl_list + [str(locked["track_id"])]))
                view["existing_ids"] = [str(locked["track_id"])]
            else:
                view["existing_ids"] = []

        if need > 0:
            rows, note, scope_excl = self._compute(view, excl_list, need, seed)
        else:
            rows, note, scope_excl = [], "", []

        with self._lock:
            old_sig = [str(r.get("track_id")) for r in self.items]
            combined: List[Dict[str, Any]] = []
            if locked is not None:
                combined.append(dict(locked))
            for r in rows:
                combined.append(dict(r))
            self.items = combined
            self._renumber_locked()
            self.note = note or (self.note if locked is not None and not rows else "")
            self._scope_excl = list(scope_excl)
            self.built_at = time.time()
            self._view_sig = self.signature()
            self._initialized = True
            self._exhausted = len(self.items) < self.limit
            if clear_impressions:
                self._impressioned_ids.clear()
            new_sig = [str(r.get("track_id")) for r in self.items]
            changed = (new_sig != old_sig) or clear_impressions or (self.revision == 0)
            if changed:
                self.revision += 1
            return changed

    def refill(self, extra_exclude: Iterable[str] = ()) -> bool:
        """保留现有队列顺序（仅剔除 extra_exclude 中的曲目），并在尾部补齐至 limit。"""
        excl_set = {str(x) for x in extra_exclude if x}
        with self._lock:
            before_ids = [str(r.get("track_id")) for r in self.items]
            if excl_set:
                self.items = [r for r in self.items if str(r.get("track_id")) not in excl_set]
                self._renumber_locked()
            missing = max(0, self.limit - len(self.items))
            if missing == 0:
                changed = [str(r.get("track_id")) for r in self.items] != before_ids
                if changed:
                    self._view_sig = self.signature()
                    self.revision += 1
                return changed
            view = self.view()
            existing_ids = [str(r.get("track_id")) for r in self.items]
            view["existing_ids"] = list(existing_ids)
            excl_all = list(dict.fromkeys(list(excl_set) + existing_ids))
            seed = (self._explore_seed ^ ((self.revision + 1) * 2654435761)) & 0x7FFFFFFF

        rows, note, scope_excl = self._compute(view, excl_all, missing, seed)

        with self._lock:
            existing_now = {str(r.get("track_id")) for r in self.items}
            added = 0
            for r in rows:
                tid = str(r.get("track_id") or "")
                if not tid or tid in existing_now or tid in excl_set:
                    continue
                self.items.append(dict(r))
                existing_now.add(tid)
                added += 1
                if len(self.items) >= self.limit:
                    break
            self._renumber_locked()
            if note and not self.note:
                self.note = note
            if scope_excl:
                self._scope_excl = list(scope_excl)
            self.built_at = time.time()
            self._view_sig = self.signature()
            self._initialized = True
            self._exhausted = len(self.items) < self.limit
            after_ids = [str(r.get("track_id")) for r in self.items]
            changed = (after_ids != before_ids) or added > 0
            if changed:
                self.revision += 1
            return changed

    def ensure(
        self,
        extra_exclude: Iterable[str] = (),
        *,
        keep_head: Optional[str] = None,
        keep_row: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """若尚未初始化或 view 变化则重建；若已有条目在排除集中或短于 limit 则只做尾部补齐（防抖动）。"""
        excl_set = {str(x) for x in extra_exclude if x}
        with self._lock:
            sig_changed = (not self._initialized) or (self.signature() != self._view_sig)
            empty = len(self.items) == 0
            has_excluded = any(str(r.get("track_id")) in excl_set for r in self.items)
            missing_keep = keep_head is not None and not any(str(r.get("track_id")) == keep_head for r in self.items)
            too_short = (len(self.items) < self.limit) and (not self._exhausted)

        if sig_changed or empty or missing_keep:
            return self.rebuild(excl_set, keep_head=keep_head, keep_row=keep_row, rotate_explore=sig_changed)
        if has_excluded or too_short:
            return self.refill(excl_set)
        return False

    # ---------- 查询与轻量队列动作 ----------
    def has(self, track_id: str) -> bool:
        with self._lock:
            return any(str(r.get("track_id")) == track_id for r in self.items)

    def head(self) -> Optional[Dict[str, Any]]:
        """队首：永远是 items[0]（置顶时会直接把目标挪到 items[0]）。"""
        with self._lock:
            return dict(self.items[0]) if self.items else None

    def take(self, track_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for r in self.items:
                if str(r.get("track_id")) == track_id:
                    return dict(r)
            return None

    def pin(self, track_id: str, fallback_row: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """将任意歌曲直接置顶为队首（items[0]），后续曲目顺延。"""
        tid = str(track_id)
        with self._lock:
            target = None
            rest: List[Dict[str, Any]] = []
            for r in self.items:
                if str(r.get("track_id")) == tid and target is None:
                    target = dict(r)
                else:
                    rest.append(r)
            if target is None:
                if fallback_row is None:
                    return None
                target = dict(fallback_row)
            self.items = [target] + rest
            self.pinned = tid
            self._renumber_locked()
            self._initialized = True
            self._view_sig = self.signature()
            self.revision += 1
            return dict(self.items[0])

    def unpin(self) -> None:
        with self._lock:
            if self.pinned is not None:
                self.pinned = None
                self.revision += 1

    def consume(self, track_id: str) -> bool:
        """移除一首（已接播 / 立即播放 / 跳过 / 不喜欢），其余曲目顺位前移。"""
        tid = str(track_id)
        with self._lock:
            before = len(self.items)
            self.items = [r for r in self.items if str(r.get("track_id")) != tid]
            if self.pinned == tid:
                self.pinned = None
            self._renumber_locked()
            if len(self.items) != before:
                self._exhausted = False
                self.revision += 1
                return True
            return False

    def take_unimpressioned(self, rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """筛出本次展示尚未记过曝光的曲目，并登记到本轮已曝光集合，防止重复读取刷爆曝光事件。"""
        with self._lock:
            fresh: List[Dict[str, Any]] = []
            for r in rows:
                tid = str(r.get("track_id") or "")
                if tid and tid not in self._impressioned_ids:
                    self._impressioned_ids.add(tid)
                    fresh.append(dict(r))
            return fresh

    def clear_impressions(self) -> None:
        with self._lock:
            self._impressioned_ids.clear()

    def track_ids(self) -> List[str]:
        with self._lock:
            return [str(r.get("track_id")) for r in self.items]

    def bump_revision(self) -> int:
        with self._lock:
            self.revision += 1
            return self.revision

    # ---------- 快照与持久化 ----------
    def snapshot(
        self,
        *,
        prequeued_id: Optional[str] = None,
        prequeued_at: Optional[float] = None,
        enabled: bool = False,
    ) -> Dict[str, Any]:
        """返回给看板 / API 的统一队列快照（items[0] 即队首 next_up）。"""
        with self._lock:
            items: List[Dict[str, Any]] = []
            head_id = str(self.items[0]["track_id"]) if self.items else None
            for idx, r in enumerate(self.items):
                row = dict(r)
                tid = str(row.get("track_id") or "")
                is_head = (idx == 0)
                is_preq = bool(is_head and prequeued_id and tid == prequeued_id)
                row["rank"] = idx + 1
                row["is_next_up"] = is_head
                row["prequeued"] = is_preq
                row["prequeued_at"] = prequeued_at if is_preq else None
                row["pinned"] = bool(self.pinned and tid == self.pinned)
                if is_preq:
                    row["queue_state"] = "prequeued"
                elif is_head:
                    row["queue_state"] = "next_up"
                else:
                    row["queue_state"] = "queued"
                items.append(row)
            return {
                "mode": self.mode,
                "scope": self.scope,
                "seed_ids": list(self.seed_ids),
                "limit": self.limit,
                "note": self.note,
                "revision": self.revision,
                "built_at": self.built_at,
                "pinned_track_id": self.pinned,
                "head_id": head_id,
                "next_up_track_id": head_id,
                "prequeued_track_id": prequeued_id if (head_id and prequeued_id == head_id) else None,
                "enabled": enabled,
                "items": items,
            }

    def state_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                "scope": self.scope,
                "seed_ids": list(self.seed_ids),
                "limit": self.limit,
            }

    def load_state(self, saved: Dict[str, Any]) -> None:
        with self._lock:
            if isinstance(saved.get("seed_ids"), list):
                self.seed_ids = list(dict.fromkeys(str(s) for s in saved["seed_ids"] if s))
            raw_mode = str(saved.get("mode") or "")
            if raw_mode in VALID_MODES:
                self.mode = raw_mode
            elif self.seed_ids:
                self.mode = "similar"
            else:
                self.mode = "personalized"
            raw_scope = str(saved.get("scope") or "")
            if raw_scope in VALID_SCOPES:
                self.scope = raw_scope
            if saved.get("limit") is not None:
                self.limit = max(1, min(int(saved["limit"]), MAX_LIMIT))
            if self.mode == "similar" and not self.seed_ids:
                self.mode = "personalized"
