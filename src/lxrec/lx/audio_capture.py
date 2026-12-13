"""流式取音频并解码成 PCM（纯标准库 + ffmpeg），音频只在内存里过一遍，不落盘。

- 取的是洛雪正在播放的那首歌的音频流 URL（见 cdp.py）；只读前几 MB（够 30 秒），m4a 这类把索引放在文件末尾的格式
  读不够时再整段读（上限 max_total_bytes）；
- 解码交给 ffmpeg（管道输入、管道输出，48 kHz 单声道 float32）——洛雪给的可能是 mp3 / m4a / flac / ogg 任何一种。
"""
from __future__ import annotations

import shutil
import subprocess
import urllib.request
from typing import Optional, Tuple

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")


class AudioFetchError(Exception):
    pass


def stream_audio(url: str, max_bytes: int, timeout: float = 30.0, headers: Optional[dict] = None) -> Tuple[bytes, Optional[int]]:
    """读音频流的前 max_bytes 字节（不写盘）。返回 (数据, Content-Length 或 None)。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": f"bytes=0-{max_bytes - 1}",
                                               "Icy-MetaData": "1", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        length = resp.headers.get("Content-Range", "").split("/")[-1] if resp.headers.get("Content-Range") else resp.headers.get("Content-Length")
        total = int(length) if length and length.isdigit() else None
        data = resp.read(max_bytes)
    if not data:
        raise AudioFetchError("音频流为空")
    return data, total


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def decode_pcm(audio: bytes, seconds: float = 30.0, sample_rate: int = 48000, start: float = 15.0) -> bytes:
    """把任意容器格式的音频字节解码成 float32 little-endian 单声道 PCM（ffmpeg 管道，不落盘）。

    start：从第几秒开始取。歌的前奏多半是纯器乐，从头取会让“人声”类标签失真；30 秒试听也至少能取到 15 秒。
    """
    if not ffmpeg_available():
        raise AudioFetchError("没有 ffmpeg：brew install ffmpeg（或任何能被 PATH 找到的 ffmpeg）")
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-ss", f"{start:g}", "-t", f"{seconds:g}",
         "-f", "f32le", "-ac", "1", "-ar", str(sample_rate), "pipe:1"],
        input=audio, capture_output=True, timeout=120)
    if proc.returncode != 0 or not proc.stdout:
        raise AudioFetchError("ffmpeg 解码失败：" + proc.stderr.decode("utf-8", "replace").strip()[:200])
    return proc.stdout
