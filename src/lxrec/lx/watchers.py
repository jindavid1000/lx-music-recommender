"""后台轻量自愈监听器：
1. IdleWatcher：macOS 键鼠空闲检测（读取 ioreg HIDIdleTime），自动以租约形式上报 unfocused 噪音，
   不再需要额外维护独立的 `tools/idle_watch.sh` 进程；
2. LibrarySyncWatcher：定期检查洛雪 `lx.data.db` (+ `-wal`/`-shm`) 文件指纹，
   用户在洛雪里加歌或收藏后自动 WAL 安全增量同步并热更新索引。
"""
from __future__ import annotations

import platform
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from .library import lx_db_fingerprint

_HID_RX = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')


def read_macos_idle_seconds() -> Optional[float]:
    """读取 macOS 系统键鼠空闲秒数；非 macOS 或读取失败返回 None。"""
    if platform.system() != "Darwin":
        return None
    try:
        proc = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    m = _HID_RX.search(proc.stdout)
    return int(m.group(1)) / 1_000_000_000.0 if m else None


class IdleWatcher:
    """内置 macOS 空闲监听线程（纯标准库，带租约，关闭时自动清除标记）。"""

    def __init__(
        self,
        on_idle_change: Callable[[bool, float], None],
        threshold_seconds: float = 600.0,
        interval_seconds: float = 30.0,
        reader: Callable[[], Optional[float]] = read_macos_idle_seconds,
    ):
        self.on_idle_change = on_idle_change
        self.threshold_seconds = max(10.0, float(threshold_seconds))
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.reader = reader
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.active = False
        self.last_idle: Optional[float] = None

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        if self.reader is read_macos_idle_seconds and platform.system() != "Darwin":
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="lxrec-idle")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self.active:
            try:
                self.on_idle_change(False, 0.0)
            except Exception:                             # noqa: BLE001
                pass
            self.active = False

    def step(self) -> Optional[float]:
        idle = self.reader()
        self.last_idle = idle
        if idle is None:
            return None
        want = idle >= self.threshold_seconds
        ttl = self.interval_seconds * 3.0
        if want != self.active or want:
            self.on_idle_change(want, ttl)
            self.active = want
        return idle

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:                             # noqa: BLE001
                pass
            self._stop.wait(self.interval_seconds)


class LibrarySyncWatcher:
    """监听洛雪 `lx.data.db` (-wal/-shm) 变更，自动增量同步曲库并热更新索引。"""

    def __init__(
        self,
        on_sync: Callable[[], Any],
        interval_seconds: float = 15.0,
        db_path: Optional[Path] = None,
        fingerprint_fn: Callable[[Optional[Path]], Any] = lx_db_fingerprint,
    ):
        self.on_sync = on_sync
        self.interval_seconds = max(2.0, float(interval_seconds))
        self.db_path = db_path
        self.fingerprint_fn = fingerprint_fn
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_fp = None
        self.sync_count = 0
        self.last_sync_at: Optional[float] = None
        self.last_error: Optional[str] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._last_fp = self.fingerprint_fn(self.db_path)
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="lxrec-sync")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def check_once(self) -> bool:
        fp = self.fingerprint_fn(self.db_path)
        if fp is None or fp == self._last_fp:
            return False
        self._last_fp = fp
        try:
            self.on_sync()
            import time
            self.sync_count += 1
            self.last_sync_at = time.time()
            self.last_error = None
            return True
        except Exception as exc:                          # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.interval_seconds)
            if self._stop.is_set():
                return
            self.check_once()
