"""音频代理转发：浏览器 <audio> 只请求 lxrec 同源 `/api/player/audio`，由后端携带正确的
Referer/UA 转发上游（支持 Range 断点拖动），避免跨域/防盗链与暴露上游直链。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Optional

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
SOURCE_REFERERS = {
    "kw": "https://www.kuwo.cn/",
    "wy": "https://music.163.com/",
    "tx": "https://y.qq.com/",
    "kg": "https://www.kugou.com/",
    "mg": "https://music.migu.cn/",
    "qs": "https://music.douyin.com/",
}
_COPY_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag")


def _send_json_error(handler: Any, code: int, message: str) -> None:
    raw = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    try:
        handler.wfile.write(raw)
    except OSError:
        pass


def proxy_audio(handler: Any, url: str, range_header: Optional[str] = None, source: str = "") -> None:
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return _send_json_error(handler, 404, "当前没有可播放的音频地址")
    headers = {"User-Agent": UA, "Accept": "*/*"}
    ref = SOURCE_REFERERS.get(str(source or "").lower())
    if ref:
        headers["Referer"] = ref
    if range_header:
        headers["Range"] = range_header
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as exc:
        if exc.code == 416:
            handler.send_response(416)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        return _send_json_error(handler, 502, f"上游音频拒绝请求（HTTP {exc.code}）")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return _send_json_error(handler, 502, f"上游音频获取失败：{type(exc).__name__}: {exc}")
    try:
        handler.send_response(resp.status)
        for name in _COPY_HEADERS:
            val = resp.headers.get(name)
            if val:
                handler.send_header(name, val)
        if not resp.headers.get("Accept-Ranges"):
            handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            try:
                handler.wfile.write(chunk)
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
    finally:
        try:
            resp.close()
        except Exception:                             # noqa: BLE001
            pass
