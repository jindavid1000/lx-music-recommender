"""洛雪桌面版“开放 API”客户端（官方文档：https://lxmusic.toside.cn/desktop/open-api ，v2.7.0 起）。

事实（来自官方文档）：
- 设置 → 开放 API 里开启，默认端口 23330，默认只绑定本机回环地址；
- GET /status?filter=a,b 一次性返回播放器状态；实时状态请用 SSE /subscribe-player-status；
- SSE 连接后先推一次全量状态，之后只推**变更字段**；
- 可用字段：status(playing/paused/error/stoped)、name、singer、albumName、duration、progress、
  playbackRate、collect、volume、mute、lyricLineText 等；
- 没有“按 ID 加入播放队列”“读取播放历史”“当前播放模式”这些接口。
"""
from __future__ import annotations

import http.client
import json
import socket
import time
from typing import Any, Dict, Iterator, Optional, Tuple

FILTER = "status,name,singer,albumName,duration,progress,playbackRate,collect,volume,mute"


def _connection(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPConnection(host, port, timeout=timeout)


def get_status(host: str, port: int, timeout: float = 5.0) -> Dict[str, Any]:
    conn = _connection(host, port, timeout)
    try:
        conn.request("GET", "/status?filter=" + FILTER)
        return json.loads(conn.getresponse().read().decode("utf-8"))
    finally:
        conn.close()


def probe(host: str, port: int, timeout: float = 3.0) -> Tuple[bool, str]:
    """排错用：检查开放 API 是否可达，并给出下一步建议。"""
    try:
        status = get_status(host, port, timeout)
    except ConnectionRefusedError:
        return False, (f"连接 {host}:{port} 被拒绝。请确认：① 洛雪桌面版已启动；"
                       "② 设置 → 开放 API 已开启且端口一致；③ 版本 ≥ 2.7.0。")
    except (TimeoutError, OSError) as exc:
        return False, f"连接 {host}:{port} 超时或网络错误：{exc}"
    except ValueError:
        return False, f"{host}:{port} 有响应但不是洛雪开放 API（返回的不是 JSON，可能是端口被其它程序占用）。"
    name = status.get("name")
    if not name:
        return True, "已连接到洛雪开放 API（当前没有正在播放的歌曲）。"
    return True, f"已连接到洛雪开放 API，当前播放：{name} - {status.get('singer', '')}"


class SSEClient:
    """最小 SSE 客户端：http.client 长连接，解析 event/data 行。"""

    def __init__(self, host: str, port: int, path: str = "/subscribe-player-status",
                 query: str = FILTER, timeout: Optional[float] = None):
        """timeout：读超时（秒）。长连接默认不设——洛雪在暂停等状态下不推任何事件，设了超时就会
        每隔几秒“断开重连”，把正在暂停的歌误当成断线异常。需要“看一小段时间有多少事件”时再传一个短的。"""
        self.host, self.port = host, port
        self.url = path + (f"?filter={query}" if query else "")
        self.timeout = timeout
        self._conn: Optional[http.client.HTTPConnection] = None
        self._resp = None

    def connect(self) -> None:
        self.close()
        self._conn = _connection(self.host, self.port, self.timeout)
        self._conn.request("GET", self.url)
        self._resp = self._conn.getresponse()

    def iter_events(self) -> Iterator[Tuple[str, Any]]:
        """生成 (事件名, 数据)；连接断开时抛异常，由调用方负责重连。"""
        event, data = "message", []
        while True:
            raw = self._resp.readline()
            if not raw:
                raise ConnectionError("SSE 连接已关闭")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if data:
                    payload = "\n".join(data)
                    try:
                        value = json.loads(payload)
                    except ValueError:
                        value = payload
                    yield event, value
                event, data = "message", []
                continue
            if line.startswith(":"):           # 注释行 / 心跳
                continue
            field, _, rest = line.partition(":")
            if rest.startswith(" "):
                rest = rest[1:]
            if field == "event":
                event = rest
            elif field == "data":
                data.append(rest)

    def abort(self) -> None:
        """从另一个线程结束读取：先 shutdown 唤醒阻塞在 readline 上的线程，再关。

        直接 close 会等那个线程的读调用返回——而没有读超时的 SSE 连接在洛雪暂停时永远不返回，
        停止采集就会卡死（真机联调时卡了 6 分钟）。
        """
        sock = self._socket()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass                           # 对端已经关了
        self.close()

    def _socket(self) -> Optional[socket.socket]:
        """连接背后的套接字。响应是“读完即关”时 http.client 会把 conn.sock 置空、由响应对象持有套接字，两边都要找。"""
        if self._conn is not None and self._conn.sock is not None:
            return self._conn.sock
        fp = getattr(self._resp, "fp", None)
        return getattr(getattr(fp, "raw", None), "_sock", None)

    def close(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        finally:
            self._conn = None
            self._resp = None


def wait_until_ready(host: str, port: int, attempts: int = 10, interval: float = 1.0) -> Tuple[bool, str]:
    """等洛雪启动；返回最后一次探测结果。"""
    result = (False, "")
    for _ in range(attempts):
        result = probe(host, port)
        if result[0]:
            return result
        time.sleep(interval)
    return result
