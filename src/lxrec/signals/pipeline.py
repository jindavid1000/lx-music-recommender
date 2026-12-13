"""信号处理管线：事件幂等入库 → 偏好模型更新 → 导出。"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ..catalog import Catalog
from ..config import Config
from ..linalg import Vector
from .rules import EV_PLAY_END, LoopState, score_event
from .session import PreferenceModel, split_sessions
from .store import EventStore


def with_event_id(event: Dict[str, Any]) -> Dict[str, Any]:
    """给没有 event_id 的事件补一个确定性 id（返回副本）。

    - play_end 且带 play_id：用 "<play_id>:play_end"，与采集器、PlayRecord.to_event 的约定一致，
      这样同一次播放无论从哪条路径重复提交都会被判重；
    - 其余事件：按内容哈希。原样重发 = 重复（幂等）；内容不同 = 不同事件。
    """
    if event.get("event_id"):
        return event
    pid = event.get("play_id")
    if pid and event.get("type") == EV_PLAY_END:
        derived = f"{pid}:{EV_PLAY_END}"
    else:
        body = json.dumps(event, sort_keys=True, ensure_ascii=False, default=str)
        derived = "sha1:" + hashlib.sha1(body.encode("utf-8")).hexdigest()
    return {**event, "event_id": derived}


class SignalProcessor:
    """把原始行为事件变成用户偏好。入库与偏好更新解耦于采集方式（SSE 采集 / 手动上报 / 评测回放）。"""

    def __init__(self, catalog: Catalog, cfg: Config, features: Optional[Dict[str, Vector]] = None,
                 store: Optional[EventStore] = None, user_id: str = "default"):
        self.cfg = cfg
        self.catalog = catalog
        self.store = store
        self.pref = PreferenceModel(catalog, cfg, features, user_id)
        self._known_ids = set()
        if store is not None:                 # 服务重启后恢复历史事件
            history = store.load_events()
            self.pref.apply(history)
            self._known_ids = {str(e.get("event_id")) for e in history}

    def ingest(self, events: Iterable[Dict[str, Any]], now: Optional[float] = None) -> Dict[str, int]:
        """吸收事件。两级幂等：event_id 去重；同一 play_id 的 play_end 只结算一次。"""
        batch = [e for e in events if e]
        if not batch:
            return {"accepted": 0, "duplicate": 0}
        accepted = duplicate = 0
        fresh: List[Dict[str, Any]] = []
        batch_ids = set()
        for raw in batch:
            ev = with_event_id(raw)                 # 缺 event_id 的事件不能都叫 "None"，否则只有第一条能入库
            eid = str(ev["event_id"])
            pid = ev.get("play_id")
            settled = pid and ev.get("type") == "play_end" and (
                self.store.is_settled(pid) if self.store is not None else any(
                    e.get("play_id") == pid and e.get("type") == "play_end" for e in self.pref.events))
            if eid in batch_ids or eid in self._known_ids or settled:
                duplicate += 1
                continue
            batch_ids.add(eid)
            fresh.append(ev)
        if self.store is not None:
            inserted, skipped = self.store.insert_events(fresh)
            accepted, duplicate = accepted + inserted, duplicate + skipped
            fresh = [e for e in fresh if self.store.has_event(str(e.get("event_id")))]
        else:
            accepted = len(fresh)
        if fresh:
            self.pref.apply(fresh, now or time.time())
            self._known_ids.update(str(e.get("event_id")) for e in fresh)
        return {"accepted": accepted, "duplicate": duplicate}

    def explain(self, events: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """核验用：返回一批事件会产生哪些信号（不写入状态）。"""
        out = []
        for ev in events:
            for sig in score_event(ev, self.cfg, LoopState()):
                out.append({**sig.to_dict(), "event_id": ev.get("event_id")})
        return out

    def export(self, path: Optional[Path] = None, since: Optional[float] = None) -> int:
        path = Path(path or self.cfg.path("paths.events_export_file"))
        if self.store is not None:
            return self.store.export_jsonl(path, since)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for ev in self.pref.events:
                fh.write(json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n")
        return len(self.pref.events)

    def sessions(self) -> int:
        gap = float(self.cfg.get("session.gap_minutes", 30)) * 60.0
        return len(split_sessions(self.pref.events, gap))
