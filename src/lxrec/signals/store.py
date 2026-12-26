"""本地事件存储（SQLite）：事件幂等写入、导出、推荐推送归因表、状态快照。

全部数据只落在本机，不上传；导出功能供离线评测复用。
HTTP 服务是多线程的、采集器又跑在自己的线程里，所以连接允许跨线程使用，并用一把锁串行化所有访问。

多用户（server 模式原型）：
- events / settled_plays / pushes 均带 user_id（默认 'default'）；旧库启动时自动 ALTER 迁移并先留一份
  `<db>.pre-multiuser.bak` 备份，历史数据归属 default；
- 状态快照写入 user_state(user_id, k, v)；default 同时镜像到旧的 state(k,v) 表，旧代码仍可按原方式读取；
- 每个用户对应一个 ScopedStore(EventStore, user_id) 视图：现有业务代码调用签名不变，自动按用户隔离。
"""
from __future__ import annotations

import functools
import json
import shutil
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
    payload TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT 'default'
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS settled_plays (
    play_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT 'default'
);
CREATE TABLE IF NOT EXISTS pushes (
    key TEXT NOT NULL,
    track_id TEXT,
    payload TEXT NOT NULL,
    ts REAL NOT NULL,
    user_id TEXT NOT NULL DEFAULT 'default'
);
CREATE INDEX IF NOT EXISTS idx_pushes_key ON pushes(key);
CREATE TABLE IF NOT EXISTS state (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_state (
    user_id TEXT NOT NULL,
    k TEXT NOT NULL,
    v TEXT NOT NULL,
    PRIMARY KEY (user_id, k)
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")]


class EventStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        exists = bool(self.path is not None and self.path.exists() and self.path.stat().st_size > 0)
        self.conn = sqlite3.connect(str(self.path) if self.path else ":memory:", check_same_thread=False, timeout=30.0)
        with self._lock:
            self.conn.execute("PRAGMA busy_timeout = 30000")
            try:
                self.conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
            if exists:
                old = any(
                    self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
                    and "user_id" not in _columns(self.conn, t)
                    for t in ("events", "settled_plays", "pushes")
                )
                if old and self.path is not None:
                    backup = self.path.with_name(self.path.name + ".pre-multiuser.bak")
                    if not backup.exists():
                        try:
                            shutil.copy2(self.path, backup)
                        except OSError:
                            pass
            self.conn.executescript(_SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        """旧库加 user_id 列并把历史数据归属 default；新库执行同样逻辑是幂等的。"""
        for table in ("events", "settled_plays", "pushes"):
            cols = _columns(self.conn, table)
            if cols and "user_id" not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id TEXT NOT NULL DEFAULT 'default'")
            self.conn.execute(f"UPDATE {table} SET user_id = 'default' WHERE user_id IS NULL OR user_id = ''")
        # 旧 state -> user_state(default)，保留 state 表作为 default 的兼容镜像
        for k, v in self.conn.execute("SELECT k, v FROM state"):
            self.conn.execute("INSERT OR IGNORE INTO user_state(user_id, k, v) VALUES ('default', ?, ?)", (k, v))
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_user_ts ON events(user_id, ts)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_pushes_user_key ON pushes(user_id, key, ts)")

    # ---------- 事件 ----------
    def insert_events(self, events: Iterable[Dict[str, Any]], user_id: Optional[str] = None) -> Tuple[int, int]:
        """幂等写入：event_id 重复、或同一 play_id 的 play_end 已结算，都会被拒绝。返回 (写入数, 重复数)。"""
        inserted = skipped = 0
        with self._lock:
            cur = self.conn.cursor()
            for ev in events:
                event_id = str(ev.get("event_id"))
                uid = str(user_id or ev.get("user_id") or "default")
                payload = {k: v for k, v in ev.items()
                           if k not in ("event_id", "ts", "type", "track_id", "play_id", "user_id")}
                try:
                    cur.execute(
                        "INSERT OR IGNORE INTO events(event_id, ts, type, track_id, play_id, payload, user_id) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (event_id, float(ev.get("ts") or time.time()), str(ev.get("type")),
                         ev.get("track_id"), ev.get("play_id"), json.dumps(payload, ensure_ascii=False), uid))
                except sqlite3.Error:
                    skipped += 1
                    continue
                if cur.rowcount == 0:
                    skipped += 1
                    continue
                play_id = ev.get("play_id")
                if play_id and ev.get("type") == "play_end":
                    cur.execute("INSERT OR IGNORE INTO settled_plays(play_id, event_id, user_id) VALUES (?,?,?)",
                                (play_id, event_id, uid))
                    if cur.rowcount == 0:            # 同一 play_id 已结算：回滚这条事件
                        cur.execute("DELETE FROM events WHERE event_id = ?", (event_id,))
                        skipped += 1
                        continue
                inserted += 1
            self.conn.commit()
        return inserted, skipped

    def is_settled(self, play_id: str, user_id: Optional[str] = None) -> bool:
        with self._lock:
            if user_id is None:
                cur = self.conn.execute("SELECT 1 FROM settled_plays WHERE play_id = ?", (play_id,))
            else:
                cur = self.conn.execute("SELECT 1 FROM settled_plays WHERE play_id = ? AND user_id = ?", (play_id, user_id))
            return cur.fetchone() is not None

    def has_event(self, event_id: str, user_id: Optional[str] = None) -> bool:
        with self._lock:
            if user_id is None:
                cur = self.conn.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,))
            else:
                cur = self.conn.execute("SELECT 1 FROM events WHERE event_id = ? AND user_id = ?", (event_id, user_id))
            return cur.fetchone() is not None

    def load_events(self, since: Optional[float] = None, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT event_id, ts, type, track_id, play_id, payload, user_id FROM events"
        conds: List[str] = []
        args: List[Any] = []
        if since is not None:
            conds.append("ts >= ?")
            args.append(since)
        if user_id is not None:
            conds.append("user_id = ?")
            args.append(user_id)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        out = []
        with self._lock:
            for event_id, ts, etype, tid, pid, payload, uid in self.conn.execute(q + " ORDER BY ts", tuple(args)):
                row = json.loads(payload)
                row.update({"event_id": event_id, "ts": ts, "type": etype, "track_id": tid,
                            "play_id": pid, "user_id": uid})
                out.append(row)
        return out

    def export_jsonl(self, path: Path, since: Optional[float] = None, user_id: Optional[str] = None) -> int:
        rows = self.load_events(since, user_id=user_id)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with Path(path).open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        return len(rows)

    def clear_events(self, user_id: Optional[str] = None) -> None:
        with self._lock:
            if user_id is None:
                self.conn.execute("DELETE FROM events")
                self.conn.execute("DELETE FROM settled_plays")
            else:
                self.conn.execute("DELETE FROM events WHERE user_id = ?", (user_id,))
                self.conn.execute("DELETE FROM settled_plays WHERE user_id = ?", (user_id,))
            self.conn.commit()

    # ---------- 推荐推送归因 ----------
    def record_push(self, items: Iterable[Dict[str, Any]], user_id: Optional[str] = None) -> None:
        with self._lock:
            ts = time.time()
            for item in items:
                uid = str(user_id or item.get("user_id") or "default")
                self.conn.execute("INSERT INTO pushes(key, track_id, payload, ts, user_id) VALUES (?,?,?,?,?)",
                                  (item["key"], item.get("track_id"), json.dumps(item, ensure_ascii=False), ts, uid))
            self.conn.commit()

    def load_pushes(self, since: Optional[float] = None, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """按时间升序读取推送归因记录（key / track_id / ts + payload 各字段），供离线回放与重启恢复使用。"""
        q = "SELECT key, track_id, ts, payload, user_id FROM pushes"
        conds: List[str] = []
        args: List[Any] = []
        if since is not None:
            conds.append("ts >= ?")
            args.append(since)
        if user_id is not None:
            conds.append("user_id = ?")
            args.append(user_id)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        out = []
        with self._lock:
            for key, track_id, ts, payload, uid in self.conn.execute(q + " ORDER BY ts", tuple(args)):
                row = json.loads(payload)
                row.update({"key": key, "track_id": track_id, "ts": ts, "user_id": uid})
                out.append(row)
        return out

    def find_push(self, key: str, ttl_days: float, now: Optional[float] = None,
                  user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """取最近一次推送的归因信息；超过留存期视为过期（不归因，按普通播放处理）。"""
        now = time.time() if now is None else now
        with self._lock:
            if user_id is None:
                cur = self.conn.execute("SELECT payload, ts FROM pushes WHERE key = ? ORDER BY ts DESC", (key,))
            else:
                cur = self.conn.execute("SELECT payload, ts FROM pushes WHERE key = ? AND user_id = ? ORDER BY ts DESC",
                                        (key, user_id))
            row = cur.fetchone()
        if row is None:
            return None
        payload, ts = row
        data = json.loads(payload)
        return data if now - ts <= float(data.get("ttl_days", ttl_days)) * 86400 else None

    # ---------- 状态快照 ----------
    def save_state(self, key: str, value: Dict[str, Any], user_id: str = "default") -> None:
        uid = str(user_id or "default")
        raw = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO user_state(user_id, k, v) VALUES (?,?,?)", (uid, key, raw))
            if uid == "default":                     # 兼容旧代码/旧版本回读
                self.conn.execute("INSERT OR REPLACE INTO state(k, v) VALUES (?,?)", (key, raw))
            self.conn.commit()

    def load_state(self, key: str, user_id: str = "default") -> Optional[Dict[str, Any]]:
        uid = str(user_id or "default")
        with self._lock:
            cur = self.conn.execute("SELECT v FROM user_state WHERE user_id = ? AND k = ?", (uid, key))
            row = cur.fetchone()
            if row is None and uid == "default":     # 旧库尚未复制到 user_state 时回退
                cur = self.conn.execute("SELECT v FROM state WHERE k = ?", (key,))
                row = cur.fetchone()
        return json.loads(row[0]) if row else None

    def close(self) -> None:
        with self._lock:
            self.conn.close()


_SCOPED_METHODS = {
    "insert_events", "is_settled", "has_event", "load_events", "export_jsonl", "clear_events",
    "record_push", "load_pushes", "find_push", "save_state", "load_state",
}


class ScopedStore:
    """按用户隔离的 EventStore 视图：现有业务代码调用 store.load_state('autodj') 等自动带上 user_id。"""

    def __init__(self, inner: EventStore, user_id: str = "default"):
        self._inner = inner
        self.user_id = str(user_id or "default")

    def __getattr__(self, name: str) -> Any:
        fn = getattr(self._inner, name)
        if name in _SCOPED_METHODS:
            return functools.partial(fn, user_id=self.user_id)
        return fn
