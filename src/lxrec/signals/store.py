"""本地事件存储（SQLite）：事件幂等写入、导出、推荐推送归因表、状态快照。

全部数据只落在本机，不上传；导出功能供离线评测复用。
HTTP 服务是多线程的、采集器又跑在自己的线程里，所以连接允许跨线程使用，并用一把锁串行化所有访问。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    track_id TEXT,
    play_id TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS settled_plays (
    play_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pushes (
    key TEXT NOT NULL,
    track_id TEXT,
    payload TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pushes_key ON pushes(key);
CREATE TABLE IF NOT EXISTS state (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


class EventStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path) if self.path else ":memory:", check_same_thread=False)
        with self._lock:
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    # ---------- 事件 ----------
    def insert_events(self, events: Iterable[Dict[str, Any]]) -> Tuple[int, int]:
        """幂等写入：event_id 重复、或同一 play_id 的 play_end 已结算，都会被拒绝。返回 (写入数, 重复数)。"""
        inserted = skipped = 0
        with self._lock:
            cur = self.conn.cursor()
            for ev in events:
                event_id = str(ev.get("event_id"))
                payload = {k: v for k, v in ev.items() if k not in ("event_id", "ts", "type", "track_id", "play_id")}
                try:
                    cur.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?)",
                                (event_id, float(ev.get("ts") or time.time()), str(ev.get("type")),
                                 ev.get("track_id"), ev.get("play_id"), json.dumps(payload, ensure_ascii=False)))
                except sqlite3.Error:
                    skipped += 1
                    continue
                if cur.rowcount == 0:
                    skipped += 1
                    continue
                play_id = ev.get("play_id")
                if play_id and ev.get("type") == "play_end":
                    cur.execute("INSERT OR IGNORE INTO settled_plays VALUES (?,?)", (play_id, event_id))
                    if cur.rowcount == 0:            # 同一 play_id 已结算：回滚这条事件
                        cur.execute("DELETE FROM events WHERE event_id = ?", (event_id,))
                        skipped += 1
                        continue
                inserted += 1
            self.conn.commit()
        return inserted, skipped

    def is_settled(self, play_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("SELECT 1 FROM settled_plays WHERE play_id = ?", (play_id,))
            return cur.fetchone() is not None

    def has_event(self, event_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,))
            return cur.fetchone() is not None

    def load_events(self, since: Optional[float] = None) -> List[Dict[str, Any]]:
        q = "SELECT event_id, ts, type, track_id, play_id, payload FROM events"
        args: Tuple = ()
        if since is not None:
            q += " WHERE ts >= ?"
            args = (since,)
        out = []
        with self._lock:
            for event_id, ts, etype, tid, pid, payload in self.conn.execute(q + " ORDER BY ts", args):
                row = json.loads(payload)
                row.update({"event_id": event_id, "ts": ts, "type": etype, "track_id": tid, "play_id": pid})
                out.append(row)
        return out

    def export_jsonl(self, path: Path, since: Optional[float] = None) -> int:
        rows = self.load_events(since)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with Path(path).open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        return len(rows)

    def clear_events(self) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM events")
            self.conn.execute("DELETE FROM settled_plays")
            self.conn.commit()

    # ---------- 推荐推送归因 ----------
    def record_push(self, items: Iterable[Dict[str, Any]]) -> None:
        with self._lock:
            ts = time.time()
            for item in items:
                self.conn.execute("INSERT INTO pushes VALUES (?,?,?,?)",
                                  (item["key"], item.get("track_id"), json.dumps(item, ensure_ascii=False), ts))
            self.conn.commit()

    def load_pushes(self, since: Optional[float] = None) -> List[Dict[str, Any]]:
        """按时间升序读取推送归因记录（key / track_id / ts + payload 各字段），供离线回放与重启恢复使用。"""
        q = "SELECT key, track_id, ts, payload FROM pushes"
        args: Tuple = ()
        if since is not None:
            q += " WHERE ts >= ?"
            args = (since,)
        out = []
        with self._lock:
            for key, track_id, ts, payload in self.conn.execute(q + " ORDER BY ts", args):
                row = json.loads(payload)
                row.update({"key": key, "track_id": track_id, "ts": ts})
                out.append(row)
        return out

    def find_push(self, key: str, ttl_days: float, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """取最近一次推送的归因信息；超过留存期视为过期（不归因，按普通播放处理）。

        每条归因可以自带 ttl_days（“立刻播放”的归因只保留几分钟），没有则用调用方给的默认值。
        """
        now = time.time() if now is None else now
        with self._lock:
            cur = self.conn.execute("SELECT payload, ts FROM pushes WHERE key = ? ORDER BY ts DESC", (key,))
            row = cur.fetchone()
        if row is None:
            return None
        payload, ts = row
        data = json.loads(payload)
        return data if now - ts <= float(data.get("ttl_days", ttl_days)) * 86400 else None

    # ---------- 状态快照 ----------
    def save_state(self, key: str, value: Dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))
            self.conn.commit()

    def load_state(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self.conn.execute("SELECT v FROM state WHERE k = ?", (key,))
            row = cur.fetchone()
        return json.loads(row[0]) if row else None

    def close(self) -> None:
        with self._lock:
            self.conn.close()
