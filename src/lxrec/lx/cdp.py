"""最小 WebSocket / Chrome DevTools Protocol 客户端（纯标准库）。

用途：洛雪带 `--remote-debugging-port` 启动后，在它的主窗口页面里执行表达式，
读出 `performance.getEntriesByType('resource')` 里的媒体请求 URL——也就是洛雪正在播放的那首歌的音频流地址。
洛雪的主窗口在非默认 browser context 里，/json 列不出来，只能从浏览器级端点 Target.attachToTarget。
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from urllib.request import urlopen


class CDPError(Exception):
    pass


def encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """客户端 → 服务端的帧必须掩码。"""
    header = bytes([0x80 | opcode])
    n = len(payload)
    if n <= 125:
        header += bytes([0x80 | n])
    elif n <= 0xFFFF:
        header += bytes([0x80 | 126]) + struct.pack("!H", n)
    else:
        header += bytes([0x80 | 127]) + struct.pack("!Q", n)
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return header + mask + masked


def decode_frames(data: bytes):
    """从字节流里解出完整帧：yield (opcode, payload, consumed, fin)。不完整的帧留着等更多数据。"""
    pos = 0
    while pos + 2 <= len(data):
        b1, b2 = data[pos], data[pos + 1]
        fin, opcode = b1 & 0x80, b1 & 0x0F
        masked, n = b2 & 0x80, b2 & 0x7F
        head = pos + 2
        if n == 126:
            if head + 2 > len(data):
                return
            n = struct.unpack("!H", data[head:head + 2])[0]
            head += 2
        elif n == 127:
            if head + 8 > len(data):
                return
            n = struct.unpack("!Q", data[head:head + 8])[0]
            head += 8
        mask = b""
        if masked:
            if head + 4 > len(data):
                return
            mask = data[head:head + 4]
            head += 4
        if head + n > len(data):
            return
        payload = data[head:head + n]
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        yield opcode, payload, head + n - pos, bool(fin)
        pos = head + n


class WebSocket:
    """只能做 CDP 需要的事：发文本帧、收文本帧（处理分片 / ping / close）。"""

    def __init__(self, url: str, timeout: float = 30.0):
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (f"?{u.query}" if u.query else "")
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        self._buffer = b""
        # 握手响应之后服务端可能立刻推事件，所以把多读到的字节留在缓冲里（不能用 makefile().read(n)：它会等到 n 字节）
        while b"\r\n\r\n" not in self._buffer:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise CDPError("WebSocket 握手时连接被关闭")
            self._buffer += chunk
        head, _, rest = self._buffer.partition(b"\r\n\r\n")
        self._buffer = rest
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status_line:
            raise CDPError(f"WebSocket 握手失败：{status_line}")

    def send_text(self, text: str) -> None:
        self.sock.sendall(encode_frame(text.encode("utf-8")))

    def recv_text(self) -> str:
        message, opcode_out, fin = [], None, False
        while True:
            opcode, payload, fin = self._read_frame()
            if opcode == 0x8:
                raise ConnectionError("WebSocket 已关闭")
            if opcode == 0x9:                          # ping → pong
                self.sock.sendall(encode_frame(payload, 0xA))
                continue
            if opcode == 0xA:
                continue
            opcode_out = opcode if opcode != 0x0 else opcode_out
            message.append(payload)
            if fin:
                return b"".join(message).decode("utf-8")

    def _read_frame(self):
        while True:
            for opcode, payload, consumed, fin in decode_frames(self._buffer):
                self._buffer = self._buffer[consumed:]
                return opcode, payload, fin
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WebSocket 读到 EOF")
            self._buffer += chunk

    def close(self) -> None:
        try:
            self.sock.sendall(encode_frame(b"", 0x8))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class CDP:
    """连到洛雪的远程调试端口，附到主窗口页面，执行表达式。"""

    def __init__(self, port: int, timeout: float = 30.0):
        self.port = int(port)
        try:
            with urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=5) as resp:
                version = json.loads(resp.read().decode("utf-8"))
        except OSError as exc:
            raise CDPError(f"连不上 127.0.0.1:{self.port} 的远程调试端口（{exc}）。"
                           "洛雪需要带 --remote-debugging-port 启动（lxrec embed-audio --relaunch 会代劳）。") from exc
        self.ws = WebSocket(version["webSocketDebuggerUrl"], timeout=timeout)
        self._next_id = 0
        self.events: List[Dict[str, Any]] = []
        self.frame_id: Optional[str] = None
        self.session_id = self._attach_main_page()

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, session: bool = True, timeout: float = 30.0) -> Dict[str, Any]:
        self._next_id += 1
        msg: Dict[str, Any] = {"id": self._next_id, "method": method, "params": params or {}}
        if session and self.session_id:
            msg["sessionId"] = self.session_id
        self.ws.send_text(json.dumps(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            reply = self._recv(deadline)
            if reply is None:
                break
            if reply.get("id") == self._next_id:
                if "error" in reply:
                    raise CDPError(f"{method}: {reply['error']}")
                return reply.get("result", {})
        raise CDPError(f"{method}: 超时")

    def _recv(self, deadline: float) -> Optional[Dict[str, Any]]:
        """读一条消息；到截止时间还没有就返回 None。读超时不是错误。"""
        remaining = deadline - time.time()
        if remaining <= 0:
            return None
        self.ws.sock.settimeout(min(remaining, 1.0))
        try:
            msg = json.loads(self.ws.recv_text())
        except socket.timeout:
            return None
        finally:
            self.ws.sock.settimeout(30.0)
        if "method" in msg:                              # 事件（带 sessionId 的是别的目标的事件也先留着）
            self._remember(msg)
            return {"event": True}
        return msg

    def _remember(self, msg: Dict[str, Any]) -> None:
        if "method" in msg:
            self.events.append(msg)
            if len(self.events) > 5000:
                del self.events[:1000]

    # ---------- 网络：抓洛雪自己的音频请求，并让洛雪的浏览器替我们读回音频 ----------
    def enable_network(self) -> None:
        """Network 事件比 performance 条目可靠：命中磁盘缓存的媒体请求 performance 里不一定有，Network 事件一定有。"""
        self.call("Network.enable", {"maxTotalBufferSize": 1, "maxResourceBufferSize": 1, "maxPostDataSize": 1})
        self.call("Page.enable")
        self.frame_id = self.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
        self.drain(0.3)

    def drain(self, seconds: float = 0.5) -> List[Dict[str, Any]]:
        """把线上已有的事件收进来（最多等 seconds 秒），返回收到的事件。"""
        before = len(self.events)
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self._recv(deadline) is not None:
                pass
            else:
                break
        return self.events[before:]

    def wait_media_url(self, wall_since: float, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
        """等 wall_since（Unix 秒）之后洛雪发出的媒体请求；返回 {url, status}。"""
        deadline = time.time() + timeout
        found: Dict[str, Dict[str, Any]] = {}
        while time.time() < deadline:
            for ev in self.drain(0.4):
                params = ev.get("params") or {}
                if ev.get("method") == "Network.requestWillBeSent" and params.get("type") == "Media":
                    req = params.get("request") or {}
                    if float(params.get("wallTime") or 0) >= wall_since - 0.5 and req.get("url"):
                        found[req["url"]] = {**found.get(req["url"], {}), "url": req["url"], "wall": params.get("wallTime")}
                elif ev.get("method") == "Network.responseReceived" and params.get("type") == "Media":
                    resp = params.get("response") or {}
                    if resp.get("url") in found:
                        found[resp["url"]].update(status=resp.get("status"), from_cache=bool(resp.get("fromDiskCache") or resp.get("fromPrefetchCache")))
            if found:
                return list(found.values())[-1]
            time.sleep(0.2)
        return None

    def load_resource(self, url: str, max_bytes: int, chunk: int = 1024 * 1024) -> bytes:
        """让洛雪的浏览器内核去取这个 URL（带它的缓存、Cookie、请求头），把响应读成字节。只在内存里。"""
        if self.frame_id is None:
            self.enable_network()
        result = self.call("Network.loadNetworkResource",
                          {"frameId": self.frame_id, "url": url, "options": {"disableCache": False, "includeCredentials": True}})
        resource = result.get("resource") or {}
        handle = resource.get("stream")
        if not resource.get("success") or not handle:
            raise CDPError(f"洛雪的浏览器没能取回音频（HTTP {resource.get('httpStatusCode')}，{resource.get('netErrorCode')}）")
        parts: List[bytes] = []
        total = 0
        try:
            while total < max_bytes:
                piece = self.call("IO.read", {"handle": handle, "size": chunk})
                data = base64.b64decode(piece["data"]) if piece.get("base64Encoded") else piece["data"].encode("latin-1")
                if not data:
                    break
                parts.append(data)
                total += len(data)
                if piece.get("eof"):
                    break
        finally:
            self.call("IO.close", {"handle": handle})
        return b"".join(parts)

    def _attach_main_page(self) -> Optional[str]:
        targets = self.call("Target.getTargets", session=False)["targetInfos"]
        # 洛雪有两个页面：主窗口（file://…/index.html…）和音源脚本的沙箱页（标题 “User api”，data: URL）。要的是前者。
        pages = [t for t in targets if t.get("type") == "page"
                 and (t.get("title") or "") != "User api" and not (t.get("url") or "").startswith("data:")]
        main = pages[0] if pages else None
        if main is None:
            raise CDPError("洛雪的主窗口页面不存在（还没启动完？）")
        return self.call("Target.attachToTarget", {"targetId": main["targetId"], "flatten": True}, session=False)["sessionId"]

    def evaluate(self, expression: str, timeout: float = 30.0) -> Any:
        result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, timeout=timeout)
        if "exceptionDetails" in result:
            raise CDPError(f"页面内执行出错：{result['exceptionDetails'].get('text')}")
        return result.get("result", {}).get("value")

    def close(self) -> None:
        self.ws.close()


MEDIA_URL_RX = re.compile(r"\.(mp3|m4a|aac|flac|ogg|wav|opus)(\?|$)", re.I)


def is_media_url(url: str) -> bool:
    return bool(MEDIA_URL_RX.search(url or ""))


def audio_resource_urls(cdp: CDP) -> List[Dict[str, Any]]:
    """洛雪主窗口的性能条目里出现过的音频请求（URL + 出现时刻 ms）。注意：命中磁盘缓存的媒体请求不一定在这里，
    抓正在播放的歌请用 CDP.enable_network + CDP.wait_media_url。"""
    value = cdp.evaluate("""JSON.stringify(performance.getEntriesByType('resource')
      .filter(e => e.initiatorType === 'audio').map(e => ({ name: e.name, start: Math.round(e.startTime) })))""")
    return json.loads(value) if isinstance(value, str) else (value or [])


def page_time_origin(cdp: CDP) -> Tuple[float, float]:
    """(performance.now(), 墙钟时间)：用来把资源条目的 startTime 换算到“推送之后”。"""
    value = cdp.evaluate("JSON.stringify({ now: performance.now(), wall: Date.now() })")
    data = json.loads(value)
    return float(data["now"]), float(data["wall"]) / 1000.0

