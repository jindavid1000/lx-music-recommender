"""把推荐结果推送到洛雪：Scheme URL `lxmusic://music/searchPlay` 与 `lxmusic://music/play`。

官方文档：https://lxmusic.toside.cn/desktop/scheme-url （Scheme URL 自 v1.17.0 起支持，官方只保证 Windows / macOS；
其中 music/searchPlay 自 v2.8.0（2024-06）起提供，见上游 CHANGELOG）。
基于洛雪桌面版 v2.12.7 源码核实（`useMusicAction.js` / `useDeeplink/utils.js` / `musicSdk/index.js` / `versionChars.ts`）：
- `music/searchPlay?data=<URL 编码的 JSON>`：字段 `name`（必填）/ `singer` / `albumName` / `interval` / `playLater`；
  - `playLater=true`：FIFO 追加到 `tempPlayList`（稍后播放）末尾，绝不打断当前播放；
  - `playLater=false`：置顶到 `tempPlayList[0]` 并立刻切过去（有歌在播时）；
  - 播放器空闲时，不论 `playLater` 取何值，`addTempPlayList` 都会立即开播；
  - 跨源匹配 `musicSdk.findMusic` 对繁简体严格按字面比较、对 `interval` 有 `<= 5s` 硬过滤、对 Pass 3 的 `albumName`
    有严格相等（`==`）过滤，且未命中时仅 `console.log('msuic not found')` 静默丢弃而不报错——因此推送前必须做繁简统一、
    去除 ` - Single`/` - EP`/`(feat. ...)`/`(剧集《...》主题曲)` 等冗余后缀与超长多艺人裁剪；
- `music/play?data=<URL 编码的 musicInfo>`：按音源与 `songmid` 精确播放，不支持 `playLater`（固定置顶并立即切歌），
  且会严格执行 `dataVerify` 长度限制与 `qualityFilter`（仅认 `128k`/`320k`/`flac`/`flac24bit`，`size` 须为字符串或 null）；
- “稍后播放”是临时列表：用户在任何列表里手动点歌都会调用 `clearTempPlayeList()` 清空它；
- 没有“把某首歌加到指定歌单/收藏”的 Scheme 接口，开放 API 也没有按 ID 入队的能力。

版权边界：这里只传**歌曲元数据**（歌名、艺人）。洛雪收到后用它自己的音源脚本体系去搜索并解析播放地址，
本系统不抓取、不缓存、不分发任何音频。
"""
from __future__ import annotations

import json
import platform
import re
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote

from ..catalog import to_simplified

# 对应 lx-music-desktop/src/renderer/utils/musicSdk/versionChars.ts 中的版本关键词：
# 仅保留这些真正影响版本匹配的括号标记（如 (Live)/(Acoustic)/(Remix)），其余冗余副标题一律清洗。
_VERSION_KEYWORDS = (
    "instrumental", "inst", "karaoke", "backing track", "minus one", "minus vocal",
    "no vocal", "off vocal", "vocal removed", "伴奏", "伴唱", "卡拉ok", "纯音乐", "无人声", "去人声", "消音",
    "live", "concert", "tour", "festival", "stage", "session", "现场", "演唱会", "巡演", "音乐会",
    "cover", "tribute", "rendition", "remake", "翻唱", "致敬", "改编",
    "remix", "mix", "club", "dance", "extended", "house", "edm", "dj", "dub", "trap", "混音", "重混", "电音",
    "acoustic", "unplugged", "stripped", "原声", "不插电",
    "demo", "小样", "试听",
    "slowed", "sped up", "speed up", "nightcore", "慢速", "加速", "变速",
    "piano", "guitar", "orchestra", "symphony", "violin", "钢琴", "吉他", "管弦乐", "小提琴",
)
_BRACKET_GROUP_RX = re.compile(r"\s*(?:\(([^()]*)\)|（([^（）]*)）|\[([^\[\]]*)\]|【([^【】]*)】)")
_TRAILING_FEAT_RX = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+.+$", re.I)
_SINGER_SPLIT_RX = re.compile(r"\s*(?:、|&|;|；|/|，|,|\||×|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*", re.I)
_ALBUM_SINGLE_EP_RX = re.compile(
    r"(?:\s*[-—–]\s*(?:single|ep)\s*$|[\(\[（【]\s*(?:single|ep)\s*[\)\]）】]\s*$)",
    re.I,
)
_ALBUM_NOISE_GROUP_RX = re.compile(
    r"\s*[\(\[（【][^)\]）】]*(?:edition|deluxe|remaster|bonus|standard|expanded|anniversary|"
    r"feat\.?|ft\.?|with\s|主题曲|片尾曲|插曲|片头曲|推广曲|宣传曲|原声|ost|电影|剧集|电视剧|网剧|综艺|动画|《)[^)\]）】]*[\)\]）】]",
    re.I,
)
_ALBUM_PLACEHOLDER_RX = re.compile(r"^(?:single|ep|unknown|未知专辑|单曲)$", re.I)
_INTERVAL_RX = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _has_version_keyword(inner: str) -> bool:
    low = (inner or "").strip().lower()
    if not low:
        return False
    for kw in _VERSION_KEYWORDS:
        if kw.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", low):
                return True
        elif kw in low:
            return True
    return False


def _clean_title(raw: str) -> str:
    base = _collapse_ws(to_simplified(raw))
    if not base:
        return ""

    def _keep_or_drop(match: re.Match) -> str:
        inner = next((g for g in match.groups() if g is not None), "")
        return match.group(0) if _has_version_keyword(inner) else ""

    cleaned = _BRACKET_GROUP_RX.sub(_keep_or_drop, base)
    cleaned = _TRAILING_FEAT_RX.sub("", cleaned)
    cleaned = _collapse_ws(cleaned)
    return (cleaned or base)[:200]


def _clean_singer(raw: str, *, relaxed: bool = False) -> str:
    base = _collapse_ws(to_simplified(raw))
    if not base:
        return ""
    parts = [p.strip() for p in _SINGER_SPLIT_RX.split(base) if p and p.strip()]
    if not parts:
        return base[:200]
    if relaxed:
        return parts[0][:200]
    if len(parts) <= 2 and len(base) <= 40:
        return base[:200]
    joined = "、".join(parts[:2])
    if len(joined) > 40:
        joined = parts[0]
    return joined[:200]


def _clean_album(raw: str, *, relaxed: bool = False) -> str:
    if relaxed:
        return ""
    base = _collapse_ws(to_simplified(raw))
    if not base or _ALBUM_PLACEHOLDER_RX.match(base):
        return ""
    # iTunes 单曲/EP 标后缀（如 "Spotlight - Single"、"倖存者 - EP"）与国内平台专辑名差异极大，
    # 而洛雪 findMusic Pass 3 用 fAlbumName == item.fAlbumName 严格相等校验，保留反而会导致漏搜。
    if _ALBUM_SINGLE_EP_RX.search(base):
        return ""
    cleaned = _ALBUM_NOISE_GROUP_RX.sub("", base)
    cleaned = _collapse_ws(cleaned).strip("-—– ")
    if not cleaned or _ALBUM_PLACEHOLDER_RX.match(cleaned) or len(cleaned) > 48:
        return ""
    return cleaned[:200]


def _clean_interval(raw: str, *, relaxed: bool = False) -> str:
    if relaxed:
        return ""
    val = (raw or "").strip()
    if not val or len(val) > 64 or not _INTERVAL_RX.match(val):
        return ""
    return val


def clean_search_params(
    name: str,
    singer: str = "",
    album: str = "",
    interval: str = "",
    *,
    relaxed: bool = False,
) -> Dict[str, str]:
    """按洛雪 v2.12.7 `musicSdk.findMusic` 真实匹配规则清洗 searchPlay 参数。

    - 繁简统一 + NFKC 规整（如 演員→演员、偉大的渺小→伟大的渺小、凉城→凉城）；
    - 清洗歌名中的 `(feat. ...)` / `[with ...]` / `(剧集《...》主题曲)` / `(Lover)` 等非版本冗余后缀，
      同时保留 `(Live)` / `(Acoustic)` / `(Remix)` 等洛雪 `versionChars` 真实版本标记；
    - 裁剪超长多艺人拼接串（>2 位艺人或 >40 字符）；
    - 清洗/丢弃 iTunes 风格的 ` - Single` / ` - EP` / `(Special Edition)` 专辑噪声；
    - `relaxed=True`（兜底重试模式）：进一步精简为 `主歌名 + 第一主艺人` 且省去 `albumName` / `interval`，
      让 `findMusic` 跳过 `<=5s` 时长硬剔除与 Pass 3 专辑严格相等门槛，最大化命中率。
    """
    return {
        "name": _clean_title(name),
        "singer": _clean_singer(singer, relaxed=relaxed),
        "albumName": _clean_album(album, relaxed=relaxed),
        "interval": _clean_interval(interval, relaxed=relaxed),
    }


def format_interval(seconds: float) -> str:
    """洛雪的 interval 是 "mm:ss" 文本；searchPlay 带上它能明显减少“选中另一个版本”。"""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    return f"{total // 60:02d}:{total % 60:02d}" if total > 0 else ""


def search_play_url(
    name: str,
    singer: str = "",
    album: str = "",
    interval: str = "",
    play_later: bool = True,
    relaxed: bool = False,
) -> str:
    cleaned = clean_search_params(name, singer, album, interval, relaxed=relaxed)
    payload: Dict[str, Any] = {"name": cleaned["name"] or (name or "").strip()[:200]}
    if cleaned["singer"]:
        payload["singer"] = cleaned["singer"]
    if cleaned["albumName"]:
        payload["albumName"] = cleaned["albumName"]
    if cleaned["interval"]:
        payload["interval"] = cleaned["interval"]
    payload["playLater"] = bool(play_later)
    return "lxmusic://music/searchPlay?data=" + quote(json.dumps(payload, ensure_ascii=False), safe="")


# music/play 的校验规则（洛雪 useDeeplink/useMusicAction.js + utils.js）：各音源必须带的字段与音质白名单
SUPPORTED_SOURCES = ("kw", "kg", "tx", "wy", "mg")
SUPPORTED_QUALITIES = ("128k", "320k", "flac", "flac24bit")
_COMMON = ("name", "singer", "source", "songmid", "img", "albumId", "interval", "albumName", "types")
PLAY_FIELDS = {"kw": _COMMON, "kg": _COMMON + ("_interval", "hash"), "tx": _COMMON + ("strMediaMid", "albumMid"),
               "wy": _COMMON, "mg": _COMMON + ("copyrightId", "lrcUrl", "trcUrl", "mrcUrl")}
_MAX_LEN = {
    "name": 200, "singer": 200, "albumName": 200,
    "songmid": 64, "albumId": 64, "interval": 64, "hash": 64, "strMediaMid": 64, "albumMid": 64, "copyrightId": 64,
    "img": 1024, "lrcUrl": 1024, "trcUrl": 1024, "mrcUrl": 1024,
}


def _sanitize_types(source: str, types: Any) -> List[Dict[str, Any]]:
    """对照洛雪 `qualityFilter` 规范化 `types`，过滤不支持的音质并保证 `size`/`hash` 类型合法。"""
    if not isinstance(types, list):
        return []
    cleaned: List[Dict[str, Any]] = []
    for item in types:
        if not isinstance(item, dict):
            continue
        qtype = str(item.get("type") or "")
        if qtype not in SUPPORTED_QUALITIES:
            continue
        raw_size = item.get("size")
        size = None if raw_size is None else str(raw_size)
        if source == "kg":
            h = item.get("hash")
            if not isinstance(h, str) or not h:
                continue
            cleaned.append({"type": qtype, "size": size, "hash": h})
        else:
            out: Dict[str, Any] = {"type": qtype, "size": size}
            if isinstance(item.get("hash"), str) and item.get("hash"):
                out["hash"] = item["hash"]
            cleaned.append(out)
    return cleaned


def entry_problem(entry: Dict[str, Any]) -> str:
    """条目能不能用来精确播放；不能就返回原因（空字符串 = 可以）。"""
    source = str(entry.get("source") or "")
    if source not in SUPPORTED_SOURCES:
        return f"不支持的音源：{source!r}"
    if entry.get("songmid") in (None, ""):
        return "缺少 songmid"
    if len(str(entry.get("songmid"))) > 64:
        return "songmid 超过 64 字符上限"
    types = entry.get("types") or []
    if not isinstance(types, list) or not types:
        return "没有音质信息（types 为空）"
    if source == "kg" and not all(isinstance(t.get("hash"), str) and t.get("hash") for t in types if isinstance(t, dict) and t.get("type") in SUPPORTED_QUALITIES):
        return "酷狗条目缺少各音质的 hash"
    if not _sanitize_types(source, types):
        return f"缺少洛雪支持的音质（{', '.join(SUPPORTED_QUALITIES)}）"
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
    所以用户自己列表里能播的歌，推过去就能播。洛雪 v2.12.7 的 `music/play` 不支持 `playLater`：
    固定置顶到 `tempPlayList[0]` 并立即 `playNext()` 切过去。
    """
    problem = entry_problem(entry)
    if problem:
        raise ValueError(f"这个条目不能精确播放：{problem}")
    source = str(entry["source"])
    clean_types = _sanitize_types(source, entry.get("types"))
    merged = {
        **entry,
        "name": (title or "").strip()[:200],
        "singer": (singer or "").strip()[:200],
        "albumId": entry.get("album_id") if entry.get("album_id") not in (None, "") else entry.get("albumId"),
        "albumName": (entry.get("album_name") or entry.get("albumName") or "")[:200],
        "img": entry.get("img"),
        "types": clean_types,
    }
    payload: Dict[str, Any] = {}
    for key in PLAY_FIELDS[source]:
        val = merged.get(key)
        if val in (None, ""):
            continue
        if key == "_interval" and not isinstance(val, (int, float)):
            continue
        max_len = _MAX_LEN.get(key)
        if max_len is not None and len(str(val)) > max_len:
            if key in ("name", "singer", "albumName"):
                val = str(val)[:max_len]
            else:
                continue
        payload[key] = val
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
        url = rec.get("url") or search_play_url(
            rec["title"],
            rec.get("singer", ""),
            rec.get("album", ""),
            interval=rec.get("interval", ""),
            play_later=play_later,
            relaxed=bool(rec.get("relaxed", False)),
        )
        results.append(open_url(url, dry_run))
        if not dry_run and i < limit - 1:
            time.sleep(interval)
    return results
