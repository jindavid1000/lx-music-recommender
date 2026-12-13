"""歌曲目录模型：推荐引擎只认这里的 Track / Catalog。

运行时真实目录来源：洛雪播放记录 + 推荐推送记录 + （可选）MusicBrainz 元数据补全。
评测时由 data/generator.py 生成受控目录填充同一接口。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .linalg import Vector


def normalize_key(text: str) -> str:
    """用于把“歌名+歌手”匹配到洛雪播放器状态的归一化键。"""
    text = re.sub(r"\s*[-—–(（\[【].*$", "", text)  # 去掉“ - 歌手”“(Live)”等后缀
    return re.sub(r"[\s\-—–_·,，。!！?？'\"’‘`]", "", text).lower()


@dataclass
class Track:
    id: str
    title: str
    artist_id: str
    artist_name: str
    album: str = ""
    mbid: Optional[str] = None
    artist_mbid: Optional[str] = None      # MusicBrainz 艺人 ID（lxrec enrich-tags 写入）
    bpm: Optional[float] = None            # 节奏（lxrec embed-audio 从音频估）
    energy_db: Optional[float] = None      # 整段能量 dBFS（同上）
    auto_tags: List[str] = field(default_factory=list)   # 由 enrich-tags 管理的标签，重算时整体替换
    genre: str = ""
    subgenre: str = ""
    mood: str = ""
    tags: List[str] = field(default_factory=list)
    popularity: float = 0.0
    duration: int = 240
    # 洛雪曲库里的可播放条目（音源 + ID + 专辑 + 时长 + 音质），由 `lxrec import-lx` 写入；
    # 有它的歌可以用 music/play 按 ID 精确播放，不必经过跨音源搜索。同一首歌可能有多个音源的条目。
    lx_entries: List[Dict[str, Any]] = field(default_factory=list)
    # 曲目来源："library"（用户洛雪曲库或已播放过） / "discover"（公开元数据扩展的库外发现候选）
    origin: str = "library"

    @property
    def key(self) -> str:
        return normalize_key(self.title) + "|" + normalize_key(self.artist_name)

    @property
    def playable_entries(self) -> List[Dict[str, Any]]:
        """能用来精确播放的条目（字段齐全），保持导入时的顺序。"""
        return [e for e in self.lx_entries if e.get("playable")]

    @property
    def label(self) -> str:
        return f"{self.title} - {self.artist_name}"


class Catalog:
    def __init__(self, tracks: Dict[str, Track], audio: Optional[Dict[str, Vector]] = None,
                 meta: Optional[Dict[str, Any]] = None):
        self.tracks: Dict[str, Track] = tracks
        # 音频 embedding 层的输入：track_id -> 向量。缺失的歌走降级路径。
        self.audio: Dict[str, Vector] = dict(audio or {})
        self.meta: Dict[str, Any] = dict(meta or {})
        self._keys: Dict[str, str] = {t.key: t.id for t in tracks.values()}
        self._by_tag: Dict[str, List[str]] = {}
        for t in tracks.values():
            for tag in dict.fromkeys(t.tags):
                self._by_tag.setdefault(tag, []).append(t.id)
        self.artists: Dict[str, str] = {t.artist_id: t.artist_name for t in tracks.values()}

    # ---------- 查询 ----------
    def get(self, track_id: str) -> Optional[Track]:
        return self.tracks.get(track_id)

    def lookup_key(self, title: str, singer: str) -> Optional[Track]:
        return self.tracks.get(self._keys.get(normalize_key(title) + "|" + normalize_key(singer), ""))

    def embedding(self, track_id: str) -> Optional[Vector]:
        return self.audio.get(track_id)

    def tracks_with_tag(self, tag: str) -> List[str]:
        return self._by_tag.get(tag, [])

    def rebuild_tag_index(self) -> None:
        """歌曲标签 / 艺人 / 列表发生变更后刷新内存倒排与归一化键索引。"""
        self._keys = {t.key: t.id for t in self.tracks.values()}
        self._by_tag = {}
        self.artists = {}
        for t in self.tracks.values():
            self.artists[t.artist_id] = t.artist_name
            for tag in dict.fromkeys(t.tags):
                self._by_tag.setdefault(tag, []).append(t.id)

    def add(self, track: Track, embedding: Optional[Vector] = None) -> str:
        """登记一首歌（已存在则返回原 id）。运行时洛雪播放了目录里没有的歌时用。"""
        if embedding is not None:
            self.audio[track.id] = embedding
        if track.id in self.tracks:
            return track.id
        self.tracks[track.id] = track
        self._keys[track.key] = track.id
        self.artists[track.artist_id] = track.artist_name
        for tag in dict.fromkeys(track.tags):
            self._by_tag.setdefault(tag, []).append(track.id)
        return track.id

    def get_or_create(self, title: str, singer: str) -> Track:
        """按“歌名+歌手”找歌；找不到就登记一首元数据未知的歌（标签、流派为空）。"""
        found = self.lookup_key(title, singer)
        if found is not None:
            return found
        key = normalize_key(title) + "|" + normalize_key(singer)
        return self.tracks[self.add(Track(id=f"x:{key}", title=title, artist_id=f"artist:{normalize_key(singer)}",
                                          artist_name=singer, duration=0))]     # 时长 / 专辑未知：真实模式下由播放事件补全

    def ids(self) -> List[str]:
        return list(self.tracks.keys())

    def tagsets(self) -> Dict[str, List[str]]:
        return {tid: t.tags for tid, t in self.tracks.items()}

    def __len__(self) -> int:
        return len(self.tracks)

    # ---------- 持久化 ----------
    def to_dict(self) -> Dict[str, Any]:
        return {"meta": self.meta, "tracks": [asdict(t) for t in self.tracks.values()]}

    def save(self, path: Path) -> None:
        import json

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False), "utf-8")

    def save_embeddings(self, path: Path) -> None:
        import json

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.audio), "utf-8")

    @classmethod
    def load(cls, path: Path, embeddings: Optional[Path] = None) -> "Catalog":
        import json
        from dataclasses import fields

        raw = json.loads(Path(path).read_text("utf-8"))
        valid = {f.name for f in fields(Track)}
        tracks = {t["id"]: Track(**{k: v for k, v in t.items() if k in valid}) for t in raw["tracks"]}
        audio: Dict[str, Vector] = {}
        if embeddings and Path(embeddings).exists():
            audio = json.loads(Path(embeddings).read_text("utf-8"))
        return cls(tracks, audio, raw.get("meta", {}))

    @classmethod
    def from_rows(cls, rows: Iterable[Dict[str, Any]]) -> "Catalog":
        """给 Last.fm 等真实数据适配器用的构造：直接吃字典行。"""
        tracks: Dict[str, Track] = {}
        for row in rows:
            tid = str(row["id"])
            tracks[tid] = Track(
                id=tid,
                title=str(row.get("title", tid)),
                artist_id=str(row.get("artist_id", row.get("artist_name", tid))),
                artist_name=str(row.get("artist_name", row.get("artist", ""))),
                album=str(row.get("album", "")),
                mbid=row.get("mbid"),
                genre=str(row.get("genre", "")),
                subgenre=str(row.get("subgenre", row.get("sub", ""))),
                mood=str(row.get("mood", "")),
                tags=list(row.get("tags", [])),
                popularity=float(row.get("popularity", 0.0)),
                duration=int(row.get("duration", 240)),
            )
        return cls(tracks)


def popularity_map(catalog: Catalog) -> Dict[str, float]:
    mx = max((t.popularity for t in catalog.tracks.values()), default=0.0)
    if mx <= 0:
        return {}
    return {tid: t.popularity / mx for tid, t in catalog.tracks.items()}
