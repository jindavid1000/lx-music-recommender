"""联调的“恢复现场”守护进程。

联调一开始会把洛雪静音；如果联调进程被强杀（连 finally 都来不及跑），洛雪就会被留在静音 + 播放的状态。
所以另起一个独立的小进程：等联调进程退出（或超时）后检查洛雪，静音状态与联调前不一致就还原，
联调前没在播放就暂停。由 `lxrec livecheck` 自动拉起，正常结束时由主进程收掉，不需要手动运行。

    python -m lxrec.lx.restore_guard <host> <port> <original_mute 0|1> <was_playing 0|1> <parent_pid> <ttl_seconds>
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import time
from typing import Any, Dict


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def get(host: str, port: int, path: str, timeout: float = 3.0) -> Any:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        if resp.status != 200:
            raise RuntimeError(f"{path} → HTTP {resp.status}")
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    finally:
        conn.close()


def watch(host: str, port: int, original_mute: bool, was_playing: bool, parent_pid: int, ttl: float,
          poll: float = 2.0, clock=time.time, sleep=time.sleep) -> str:
    """等主进程退出或超时，然后把洛雪还原。返回一句说明。"""
    end = clock() + ttl
    while clock() < end and alive(parent_pid):
        sleep(poll)
    reason = "联调进程已退出" if not alive(parent_pid) else "超过最长等待时间"
    try:
        status = get(host, port, "/status?filter=status,mute")
    except Exception as exc:                  # noqa: BLE001 - 洛雪已经关了，没什么可还原
        return f"{reason}；洛雪开放 API 不可达（{type(exc).__name__}），无需还原"
    if status.get("mute") is not original_mute:
        get(host, port, f"/mute?mute={'true' if original_mute else 'false'}")
    if not was_playing and status.get("status") == "playing":
        get(host, port, "/pause")
    return f"{reason}；已把洛雪还原为静音={original_mute}" + ("" if was_playing else "、暂停")


def main(argv: list) -> int:
    if len(argv) != 7:
        print(__doc__, file=sys.stderr)
        return 2
    host, port = argv[1], int(argv[2])
    original_mute, was_playing = argv[3] == "1", argv[4] == "1"
    print(watch(host, port, original_mute, was_playing, int(argv[5]), float(argv[6])), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
