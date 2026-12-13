"""把推荐结果推送到洛雪：Scheme URL `lxmusic://music/searchPlay` + `playLater: true`。

官方文档：https://lxmusic.toside.cn/desktop/scheme-url （Scheme URL 自 v1.17.0 起支持，官方只保证 Windows / macOS；
其中 music/searchPlay 自 v2.8.0（2024-06）起提供，见上游 CHANGELOG）。
- data 方式传参：lxmusic://music/searchPlay?data=<URL 编码的 JSON>，字段 name / singer（必填 name）、
  albumName、interval、playLater；
- playLater=true：追加到“稍后播放”队列末尾（用点别的列表切歌会清空它）；
- playLater=false：置顶到“稍后播放”并立刻切过去（有歌在播时）；
- 播放器空闲（没有加载任何歌曲）时，不论 playLater 取什么值，送入的歌都会立刻开始播放（addTempPlayList 的行为）；
- “稍后播放”是临时列表：用户在任何列表里手动点歌都会清空它（playList / playListById 会 clearTempPlayeList）；
- 洛雪收到后用 **name + singer + albumName** 在自己的音源里搜索，取第一个结果——所以本系统只传元数据；
- 没有“把某首歌加到指定歌单/收藏”的 Scheme 接口，开放 API 也没有按 ID 入队的能力。
（以上行为对照洛雪桌面版 v2.12.7 源码 src/renderer/core/useApp/useDeeplink/useMusicAction.js 核实。）

版权边界：这里只传**歌曲元数据**（歌名、艺人）。洛雪收到后用它自己的音源脚本体系去搜索并解析播放地址，
本系统不抓取、不缓存、不分发任何音频。
"""
from __future__ import annotations

import json
import platform
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote


def format_interval(seconds: float) -> str:
    """洛雪的 interval 是 "mm:ss" 文本；searchPlay 带上它能明显减少“选中另一个版本”。"""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    return f"{total // 60:02d}:{total % 60:02d}" if total > 0 else ""


def search_play_url(name: str, singer: str = "", album: str = "", interval: str = "",
                     play_later: bool = True) -> str:
    payload: Dict[str, Any] = {"name": name}
    if singer:
        payload["singer"] = singer
    if album:
        payload["albumName"] = album
    if interval:
        payload["interval"] = interval
    payload["playLater"] = bool(play_later)
    return "lxmusic://music/searchPlay?data=" + quote(json.dumps(payload, ensure_ascii=False), safe="")


# music/play 的校验规则（洛雪 useDeeplink/useMusicAction.js）：各音源必须带的字段
SUPPORTED_SOURCES = ("kw", "kg", "tx", "wy", "mg")
_COMMON = ("name", "singer", "source", "songmid", "img", "albumId", "interval", "albumName", "types")
PLAY_FIELDS = {"kw": _COMMON, "kg": _COMMON + ("hash",), "tx": _COMMON + ("strMediaMid", "albumMid"),
               "wy": _COMMON, "mg": _COMMON + ("copyrightId", "lrcUrl", "trcUrl", "mrcUrl")}


def entry_problem(entry: Dict[str, Any]) -> str:
    """条目能不能用来精确播放；不能就返回原因（空字符串 = 可以）。"""
    source = str(entry.get("source") or "")
    if source not in SUPPORTED_SOURCES:
        return f"不支持的音源：{source!r}"
    if entry.get("songmid") in (None, ""):
        return "缺少 songmid"
    types = entry.get("types") or []
    if not isinstance(types, list) or not types:
        return "没有音质信息（types 为空）"
    if source == "kg" and not all(isinstance(t.get("hash"), str) for t in types):
        return "酷狗条目缺少各音质的 hash"
    if source == "kg" and not entry.get("hash"):
        return "酷狗条目缺少 hash"
    if source == "tx" and not entry.get("strMediaMid"):
        return "QQ 音乐条目缺少 strMediaMid"
    if source == "mg" and not entry.get("copyrightId"):
        return "咪咕条目缺少 copyrightId"
    return ""


def play_url(title: str, singer: str, entry: Dict[str, Any]) -> str:
    """按 ID 精确播放：lxmusic://music/play?data=<URL 编码的 musicInfo>。

    和 searchPlay 的区别：不经跨音源搜索，播的就是这个条目本身（音源、ID 都是确定的），
    所以用户自己列表里能播的歌，推过去就能播。没有“稍后播放”版本：立刻置顶并切过去。
    """
    problem = entry_problem(entry)
    if problem:
        raise ValueError(f"这个条目不能精确播放：{problem}")
    merged = {**entry, "name": title, "singer": singer, "albumId": entry.get("album_id"), "albumName": entry.get("album_name"),
              "img": entry.get("img")}
    payload = {key: merged[key] for key in PLAY_FIELDS[str(entry["source"])] if merged.get(key) not in (None, "")}
    return "lxmusic://music/play?data=" + quote(json.dumps(payload, ensure_ascii=False), safe="")


def _opener() -> List[str]:
    system = platform.system()
    if system == "Darwin":
        # -g：不把洛雪拉到前台。推送 / 立刻播放是“让它在后台放”，不该打断用户手头的事
        return ["open", "-g"]
    if system == "Windows":
        return ["cmd", "/c", "start", ""]
    return ["xdg-open"]


def open_url(url: str, dry_run: bool = False) -> Dict[str, Any]:
    """调用系统打开 lxmusic:// 链接。dry_run=True 只打印不执行。"""
    if dry_run:
        return {"url": url, "opened": False}
    try:
        proc = subprocess.run(_opener() + [url], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"url": url, "opened": False, "error": str(exc)}
    ok = proc.returncode == 0
    return {"url": url, "opened": ok, "error": "" if ok else (proc.stderr or f"返回码 {proc.returncode}").strip()}


def push(recs: Iterable[Dict[str, Any]], limit: int = 10, dry_run: bool = False, interval: float = 0.35,
         play_later: bool = True) -> List[Dict[str, Any]]:
    """逐首推送推荐结果到“稍后播放”队列（play_later=False 则立刻切到这首歌）。recs 的每项需要 title / singer。

    每首之间留一点间隔：连续快速拉起 scheme 容易被系统或洛雪丢掉后几条。
    """
    results: List[Dict[str, Any]] = []
    for i, rec in enumerate(recs):
        if i >= limit:
            break
        url = rec.get("url") or search_play_url(rec["title"], rec.get("singer", ""), rec.get("album", ""),
                                             interval=rec.get("interval", ""), play_later=play_later)
        results.append(open_url(url, dry_run))
        if not dry_run and i < limit - 1:
            time.sleep(interval)
    return results
