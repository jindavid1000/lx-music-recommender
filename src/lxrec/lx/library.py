"""导入洛雪曲库：读取洛雪列表里的条目（音源、ID、专辑、时长、音质），用于按 ID 精确播放。

为什么需要：`music/searchPlay` 走洛雪的跨音源搜索，选中的条目不一定能播——真机上推送的歌 9 次里 8 次解析失败，
洛雪随即“出错自动跳过”到用户列表里的下一首。而用户自己列表里的条目带明确的音源与 ID，
用 `music/play` 精确播放就不会搜错，也不会落到不能播的音源上。

数据来源（二选一）：
- 洛雪的数据库 `LxDatas/lx.data.db`：**只读**打开（immutable 模式，洛雪运行中也能读），不写、不改；
- 洛雪“设置 → 备份”导出的 JSON（新旧两种格式都认）。

同一首歌可能有多个音源的条目（例如《关键词》同时有酷狗、酷我两条）→ 合并成一个目录条目、多个可播放条目，
一条失败可以换另一条重试。字段与校验规则对照洛雪源码 useDeeplink/useMusicAction.js、common/utils/tools.ts。
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..catalog import Catalog, normalize_key
from .pusher import entry_problem

LIST_NAMES = {"default": "试听列表", "love": "收藏"}
# 新格式 musicInfo.meta 里的字段 → 本系统条目字段
_META_KEYS = {"songId": "songmid", "hash": "hash", "albumId": "album_id", "albumName": "album_name", "picUrl": "img",
              "strMediaMid": "strMediaMid", "albumMid": "albumMid", "copyrightId": "copyrightId",
              "lrcUrl": "lrcUrl", "trcUrl": "trcUrl", "mrcUrl": "mrcUrl"}


def lx_data_dir() -> Path:
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "lx-music-desktop" / "LxDatas"
    if system == "Windows":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "lx-music-desktop" / "LxDatas"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "lx-music-desktop" / "LxDatas"


def find_lx_db() -> Optional[Path]:
    p = lx_data_dir() / "lx.data.db"
    return p if p.exists() else None


def interval_seconds(interval: Any) -> int:
    """洛雪的时长是 "mm:ss" 文本。"""
    if not interval:
        return 0
    try:
        parts = [int(p) for p in str(interval).split(":")]
    except ValueError:
        return 0
    total = 0
    for p in parts:
        total = total * 60 + p
    return total


def make_entry(source: str, music_id: str, interval: Any, fields: Dict[str, Any], types: List[Any], list_id: str,
               list_name: str) -> Dict[str, Any]:
    """fields: 各音源的标识字段（songmid / hash / strMediaMid / copyrightId …）与专辑信息。"""
    entry: Dict[str, Any] = {
        "source": source, "lx_id": music_id, "interval": interval or "", "duration": interval_seconds(interval),
        "types": list(types or []), "list_ids": [list_id], "list_names": [list_name],
    }
    entry.update({k: v for k, v in fields.items() if v not in (None, "")})
    problem = entry_problem(entry)
    entry["playable"] = not problem
    entry["problem"] = problem
    return entry


def _entry_from_new(mi: Dict[str, Any], list_id: str, list_name: str) -> Dict[str, Any]:
    meta = mi.get("meta") or {}
    fields = {_META_KEYS[k]: v for k, v in meta.items() if k in _META_KEYS}
    fields["songmid"] = meta.get("songId")
    return make_entry(str(mi.get("source") or ""), str(mi.get("id") or ""), mi.get("interval"), fields,
                      meta.get("qualitys") or [], list_id, list_name)


def _entry_from_old(mi: Dict[str, Any], list_id: str, list_name: str) -> Dict[str, Any]:
    fields = {"songmid": mi.get("songmid"), "hash": mi.get("hash"), "album_id": mi.get("albumId"),
              "album_name": mi.get("albumName"), "img": mi.get("img"), "strMediaMid": mi.get("strMediaMid"),
              "albumMid": mi.get("albumMid"), "copyrightId": mi.get("copyrightId"), "lrcUrl": mi.get("lrcUrl"),
              "trcUrl": mi.get("trcUrl"), "mrcUrl": mi.get("mrcUrl")}
    return make_entry(str(mi.get("source") or ""), str(mi.get("id") or f"{mi.get('source')}_{mi.get('songmid')}"),
                      mi.get("interval"), fields, mi.get("types") or [], list_id, list_name)


def lx_db_fingerprint(db_path: Optional[Path] = None) -> Optional[Tuple[Tuple[str, int, int], ...]]:
    """返回洛雪数据库及其 WAL/SHM 伴生文件的 (文件名, mtime_ns, size) 指纹，供后台增量监听。"""
    p = Path(db_path) if db_path else find_lx_db()
    if p is None or not p.exists():
        return None
    sig: List[Tuple[str, int, int]] = []
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(p) + suffix)
        try:
            st = target.stat()
            sig.append((suffix, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            pass
    return tuple(sig)


def read_db(db_path: Path, include_temp: bool = False) -> List[Dict[str, Any]]:
    """只读读取洛雪数据库里的全部列表条目（WAL 安全快照：不锁洛雪，也不丢 -wal 中的最新记录）。

    默认跳过临时播放队列 `temp`，避免历史推送残留污染用户正式曲库。
    """
    src = Path(db_path)
    if not src.exists():
        raise FileNotFoundError(f"找不到洛雪数据库：{src}")
    rows: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="lxrec-db-snap-") as td:
        snap = Path(td) / src.name
        shutil.copyfile(src, snap)
        for suffix in ("-wal", "-shm"):
            companion = Path(str(src) + suffix)
            if companion.exists():
                try:
                    shutil.copyfile(companion, Path(str(snap) + suffix))
                except OSError:
                    pass
        con = sqlite3.connect(str(snap))
        try:
            con.execute("PRAGMA query_only = ON")
            names = dict(con.execute('SELECT "id", "name" FROM my_list').fetchall())
            # 洛雪的真实列表顺序存于 my_list_music_info_order（见 dbService/modules/list/statements.ts 的 ORDER BY O."order"），
            # 用于判定「用户点下一首」时新歌是否正好是列表顺序的下一首
            order_of: Dict[Tuple[str, str], int] = {}
            try:
                for list_id, music_id, order in con.execute(
                        'SELECT "listId", "musicInfoId", "order" FROM my_list_music_info_order'):
                    order_of[(str(list_id), str(music_id))] = int(order)
            except sqlite3.Error:
                pass
            for list_id, music_id, name, singer, source, interval, meta in con.execute(
                    'SELECT m."listId", m."id", m."name", m."singer", m."source", m."interval", m."meta" FROM my_list_music_info m'):
                if not include_temp and list_id == "temp":
                    continue
                try:
                    meta_obj = json.loads(meta) if meta else {}
                except ValueError:
                    meta_obj = {}
                list_name = LIST_NAMES.get(list_id) or names.get(list_id) or list_id
                rows.append({"name": name, "singer": singer, "list_id": list_id,
                             "order": order_of.get((str(list_id), str(music_id)), len(rows)),
                             "entry": _entry_from_new({"id": music_id, "source": source, "interval": interval, "meta": meta_obj},
                                                      list_id, list_name)})
        finally:
            con.close()
    return rows


def read_backup(path: Path, include_temp: bool = False) -> List[Dict[str, Any]]:
    """读取洛雪备份 JSON（allData / allData_v2 / 新版导出都认）。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    lists: Iterable[Dict[str, Any]] = data.get("playList") or []
    if data.get("defaultList"):                 # 旧版 allData：默认列表与收藏单独放
        lists = [data["defaultList"]] + [l for l in lists if l.get("id") != data["defaultList"].get("id")]
    rows: List[Dict[str, Any]] = []
    for lst in lists:
        list_id = str(lst.get("id") or "")
        if not include_temp and list_id == "temp":
            continue
        list_name = LIST_NAMES.get(list_id, lst.get("name") or list_id)
        for mi in lst.get("list") or []:
            entry = _entry_from_new(mi, list_id, list_name) if mi.get("meta") is not None else _entry_from_old(mi, list_id, list_name)
            rows.append({"name": mi.get("name") or "", "singer": mi.get("singer") or "", "entry": entry})
    return rows


def load_rows(db: Optional[Path] = None, backup: Optional[Path] = None, include_temp: bool = False) -> Tuple[List[Dict[str, Any]], str]:
    """返回 (条目行, 来源说明)。默认找洛雪数据库；找不到再要求备份文件。"""
    if backup is not None:
        return read_backup(Path(backup), include_temp=include_temp), f"备份文件 {backup}"
    db_path = Path(db) if db else find_lx_db()
    if db_path is None:
        raise FileNotFoundError("找不到洛雪数据库（LxDatas/lx.data.db）。请用 --db 指定路径，或用 --backup 指定洛雪导出的备份 JSON。")
    return read_db(db_path, include_temp=include_temp), f"洛雪数据库 {db_path}（WAL 安全只读快照）"


def import_library(catalog: Catalog, rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """把条目并进目录：按“歌名 + 歌手”合并，同一音源的同一条目只留一份。返回统计。"""
    stats: Dict[str, Any] = {"tracks": 0, "entries": 0, "playable": 0, "sources": Counter(), "unplayable": Counter(),
                             "multi_source": 0, "new_tracks": 0}
    touched = set()
    for row in rows:
        if not row.get("name"):
            continue
        title, singer = str(row["name"]), str(row.get("singer") or "")
        existed = catalog.lookup_key(title, singer) is not None
        track = catalog.get_or_create(title, singer)
        if not existed:
            stats["new_tracks"] += 1
        track.origin = "library"                     # 曾经是发现候选的歌，加入洛雪列表后升级为曲库歌曲
        entry = row["entry"]
        existing = next((e for e in track.lx_entries
                         if e["source"] == entry["source"] and str(e.get("songmid")) == str(entry.get("songmid"))), None)
        if existing is not None:
            for lid, lname in zip(entry["list_ids"], entry["list_names"]):
                if lid not in existing["list_ids"]:
                    existing["list_ids"].append(lid)
                    existing["list_names"].append(lname)
            touched.add(track.id)
            continue
        track.lx_entries.append(entry)
        if not track.album and entry.get("album_name"):
            track.album = str(entry["album_name"])
        if (not track.duration or track.duration == 240) and entry.get("duration"):
            track.duration = int(entry["duration"])
        touched.add(track.id)
    for tid in touched:
        track = catalog.get(tid)
        stats["tracks"] += 1
        stats["entries"] += len(track.lx_entries)
        stats["playable"] += len(track.playable_entries)
        stats["multi_source"] += len({e["source"] for e in track.playable_entries}) >= 2
        for e in track.lx_entries:
            stats["sources"][e["source"]] += 1
            if not e["playable"]:
                stats["unplayable"][e["problem"]] += 1
    stats["sources"], stats["unplayable"] = dict(stats["sources"]), dict(stats["unplayable"])
    return stats


def enrich_tags_from_hetrec(catalog: Catalog, hetrec_dir: Path, top: int = 8) -> Dict[str, Any]:
    """用 Last.fm HetRec 2011 的艺人标签给没有标签的歌补标签（按艺人名匹配）。

    真实模式下洛雪条目没有任何流派 / 情绪标签，标签层与内容特征都是空的；
    这份公开数据是现成的、真实的标签来源。中文艺人在 HetRec 里覆盖率有限，匹配不上的歌保持无标签。
    """
    from ..data.lastfm_adapter import read_rows

    artists = {r[0]: normalize_key(r[1]) for r in read_rows(hetrec_dir / "artists.dat") if len(r) >= 2}
    tag_names = {r[0]: r[1].strip() for r in read_rows(hetrec_dir / "tags.dat") if len(r) >= 2}
    counts: Dict[str, Counter] = defaultdict(Counter)
    for r in read_rows(hetrec_dir / "user_taggedartists.dat"):
        if len(r) >= 3:
            counts[r[1]][r[2]] += 1
    by_name = {name: aid for aid, name in artists.items()}
    matched = tagged = 0
    for track in catalog.tracks.values():
        if track.tags or not track.artist_name:
            continue
        aid = by_name.get(normalize_key(track.artist_name))
        if aid is None or not counts.get(aid):
            continue
        matched += 1
        tags = [tag_names[t] for t, _ in counts[aid].most_common(top) if t in tag_names]
        if tags:
            track.tags = sorted(set(tags))
            tagged += 1
    return {"artists_in_index": len(by_name), "tracks_matched": matched, "tracks_tagged": tagged}

