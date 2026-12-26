"""最小多用户账号与令牌存储（server 模式原型）。

- users: 用户（user_id 主键，可由管理员创建/禁用；没有开放注册）；
- tokens: 一个用户可有多个令牌（设备），可单独吊销；令牌持久化在 SQLite，非回环访问强制校验；
- 默认用户 `default` 在首次初始化时自动创建，并承接历史数据与旧的 remote_token 文件。
"""
from __future__ import annotations

import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
DEFAULT_USER = "default"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'user',
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id);
"""


class AccountStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path) if self.path else ":memory:", check_same_thread=False, timeout=30.0)
        with self._lock:
            self.conn.execute("PRAGMA busy_timeout = 30000")
            try:
                self.conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
            self.conn.executescript(_SCHEMA)
            self.conn.commit()
            self.ensure_default()

    def ensure_default(self) -> None:
        with self._lock:
            cur = self.conn.execute("SELECT 1 FROM users WHERE user_id = ?", (DEFAULT_USER,))
            if cur.fetchone() is None:
                now = time.time()
                self.conn.execute(
                    "INSERT INTO users(user_id, display_name, role, disabled, created_at) VALUES (?,?,?,?,?)",
                    (DEFAULT_USER, "默认用户", "admin", 0, now))
                self.conn.commit()

    @staticmethod
    def validate_user_id(user_id: str) -> str:
        uid = str(user_id or "").strip()
        if not _USER_RE.match(uid):
            raise ValueError("user_id 只能包含字母、数字、_ . -，长度 1–32，且以字母或数字开头")
        return uid

    def create_user(self, user_id: str, display_name: str = "", role: str = "user") -> Dict[str, Any]:
        uid = self.validate_user_id(user_id)
        with self._lock:
            if self.conn.execute("SELECT 1 FROM users WHERE user_id = ?", (uid,)).fetchone():
                raise ValueError(f"用户已存在：{uid}")
            now = time.time()
            self.conn.execute(
                "INSERT INTO users(user_id, display_name, role, disabled, created_at) VALUES (?,?,?,?,?)",
                (uid, str(display_name or uid), role, 0, now))
            self.conn.commit()
        return self.get_user(uid) or {}

    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT user_id, display_name, role, disabled, created_at FROM users WHERE user_id = ?",
                (str(user_id),)).fetchone()
        if not row:
            return None
        return {"user_id": row[0], "display_name": row[1], "role": row[2], "disabled": bool(row[3]),
                "created_at": row[4]}

    def list_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT user_id, display_name, role, disabled, created_at FROM users ORDER BY created_at, user_id"
            ).fetchall()
            counts = dict(self.conn.execute(
                "SELECT user_id, COUNT(*) FROM tokens WHERE revoked = 0 GROUP BY user_id").fetchall())
        return [{"user_id": r[0], "display_name": r[1], "role": r[2], "disabled": bool(r[3]),
                 "created_at": r[4], "active_tokens": int(counts.get(r[0], 0))} for r in rows]

    def set_disabled(self, user_id: str, disabled: bool = True) -> Dict[str, Any]:
        uid = str(user_id or "")
        if uid == DEFAULT_USER and disabled:
            raise ValueError("不能禁用默认用户 default")
        with self._lock:
            cur = self.conn.execute("UPDATE users SET disabled = ? WHERE user_id = ?", (1 if disabled else 0, uid))
            self.conn.commit()
            if cur.rowcount == 0:
                raise ValueError(f"用户不存在：{uid}")
        return self.get_user(uid) or {}

    def issue_token(self, user_id: str, label: str = "", token: Optional[str] = None) -> str:
        uid = str(user_id or "")
        user = self.get_user(uid)
        if user is None:
            raise ValueError(f"用户不存在：{uid}")
        if user["disabled"]:
            raise ValueError(f"用户已禁用：{uid}")
        tok = token or secrets.token_urlsafe(24)
        with self._lock:
            self.conn.execute(
                "INSERT INTO tokens(token, user_id, label, created_at, revoked) VALUES (?,?,?,?,0)",
                (tok, uid, str(label or ""), time.time()))
            self.conn.commit()
        return tok

    def revoke_token(self, token: str) -> bool:
        with self._lock:
            cur = self.conn.execute("UPDATE tokens SET revoked = 1 WHERE token = ? AND revoked = 0", (str(token or ""),))
            self.conn.commit()
            return cur.rowcount > 0

    def list_tokens(self, user_id: Optional[str] = None, include_revoked: bool = False) -> List[Dict[str, Any]]:
        q = "SELECT token, user_id, label, created_at, revoked, last_used_at FROM tokens"
        conds: List[str] = []
        args: List[Any] = []
        if user_id is not None:
            conds.append("user_id = ?")
            args.append(str(user_id))
        if not include_revoked:
            conds.append("revoked = 0")
        if conds:
            q += " WHERE " + " AND ".join(conds)
        with self._lock:
            rows = self.conn.execute(q + " ORDER BY created_at DESC", tuple(args)).fetchall()
        return [{"token": r[0], "user_id": r[1], "label": r[2], "created_at": r[3],
                 "revoked": bool(r[4]), "last_used_at": r[5]} for r in rows]

    def resolve_token(self, token: str) -> Optional[Dict[str, Any]]:
        """令牌 -> 用户（已吊销令牌或已禁用用户返回 None）。"""
        if not token:
            return None
        with self._lock:
            row = self.conn.execute(
                "SELECT t.user_id, u.display_name, u.role, u.disabled FROM tokens t JOIN users u ON u.user_id = t.user_id "
                "WHERE t.token = ? AND t.revoked = 0", (str(token),)).fetchone()
            if not row or bool(row[3]):
                return None
            self.conn.execute("UPDATE tokens SET last_used_at = ? WHERE token = ?", (time.time(), str(token)))
            self.conn.commit()
        return {"user_id": row[0], "display_name": row[1], "role": row[2], "disabled": False}

    def ensure_token_for(self, user_id: str, token: str, label: str = "remote_token") -> str:
        """幂等绑定一个已知令牌（用于旧版 remote_token 文件迁移到 default 用户）。"""
        uid = str(user_id or DEFAULT_USER)
        if not token:
            return self.issue_token(uid, label=label)
        with self._lock:
            row = self.conn.execute("SELECT user_id, revoked FROM tokens WHERE token = ?", (token,)).fetchone()
            if row is not None:
                return token
        return self.issue_token(uid, label=label, token=token)

    def close(self) -> None:
        with self._lock:
            self.conn.close()


def account_store_for_cfg(cfg) -> AccountStore:
    return AccountStore(cfg.path("paths.db_file"))
