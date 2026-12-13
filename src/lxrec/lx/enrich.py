"""给曲库补全真实的流派 / 风格标签（只读公开元数据，不需要密钥）。

为什么需要：洛雪列表里的条目只有歌名、歌手、专辑、时长，没有任何流派 / 情绪标签；真实模式下标签层是空的，
“内容相似”只能拿“同艺人”兜底。这里用两个开放来源给艺人补标签：

- **MusicBrainz**（musicbrainz.org/ws/2）：按名字搜艺人 → MBID（写进目录的 artist_mbid）、tags、genres，
  以及专辑列表——专辑 / 单曲 / EP / 现场 / 翻唱 / 混音、首发行年份 → 年代。专辑信息是**逐张专辑**的，
  比艺人级的流派更能区分同一艺人的不同歌；
- **Wikidata**（P136 流派、P1308 乐器、P106 职业）：按 MBID 或名字找实体，取中文标签。

如实说明：公开数据对中文艺人的覆盖有限——Last.fm HetRec 的艺人标签对中文艺人一个都匹配不上（试过了），
ListenBrainz 的相似艺人也没有中文艺人（试过了）。MusicBrainz + Wikidata 能给出“mandopop / 华语流行 / 抒情曲”
这一类，真实但区分度不高；逐首歌的区分主要靠专辑信息与真实音频向量（lxrec embed-audio，CLAP 零样本标签）。

所有响应缓存在 data/artist_meta_cache.json：重复执行不重复请求；断网时用 --offline 只吃缓存。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..catalog import Catalog

USER_AGENT = "lxrec/0.2 (local music metadata lookup; https://github.com/jindavid1000/lx-music-recommender)"
MB_ROOT = "https://musicbrainz.org/ws/2"
WD_API = "https://www.wikidata.org/w/api.php"
MB_RATE_SECONDS = 1.1          # MusicBrainz 要求匿名访问不超过每秒 1 次

ALBUM_TYPE_TAGS = {"Album": "专辑", "Single": "单曲", "EP": "EP", "Live": "现场", "Compilation": "合集",
                   "Remix": "混音", "Mixtape/Street": "混音带", "Demo": "小样", "Audio drama": "广播剧",
                   "Audiobook": "有声书", "Other": "其它"}
OCCUPATION_KEEP = ("歌手", "唱作人", "音乐制作人", "作曲家", "作词人", "音乐家", "词曲作者", " DJ", "DJ", " rapper", "饶舌歌手",
                   "singer", "songwriter", "musician", "record producer", "composer", "lyricist", "rapper")
DECADES_ZH = {1960: "60年代", 1970: "70年代", 1980: "80年代", 1990: "90年代", 2000: "00年代", 2010: "10年代",
              2020: "20年代"}


class Offline(Exception):
    """需要联网但当前是离线模式 / 网络不可用。"""


def http_get_json(url: str, timeout: float = 20.0, retries: int = 3) -> Any:
    """带重试的 GET。MusicBrainz 的搜索接口负载高，经常隔一次就 503；限流（429）与服务端错误都退避重试。"""
    last: Optional[Exception] = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (429, 500, 502, 503, 504):
                raise
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            time.sleep(float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else 2.0 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            time.sleep(2.0 * (attempt + 1))
    raise Offline(f"重试 {retries} 次仍失败：{url.split('?')[0]}（{last}）")


def norm_album(name: str) -> str:
    """专辑名归一：去掉空白与标点、小写（LX 的专辑名常带“Deluxe”“(Explicit)”这类后缀）。"""
    return re.sub(r"[\W_]+", "", name or "", flags=re.UNICODE).lower()


def decade_tag(year: int) -> Optional[str]:
    base = (year // 10) * 10
    return "年代:" + DECADES_ZH[base] if base in DECADES_ZH else None


class MetaCache:
    """磁盘缓存：key → 响应。离线模式只读它。"""

    def __init__(self, path, offline: bool = False):
        self.path = path
        self.offline = offline
        self.data: Dict[str, Any] = {}
        if path is not None and path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                self.data = {}
        self.hits = self.misses = 0

    def get(self, key: str, fetch) -> Any:
        if key in self.data:
            self.hits += 1
            return self.data[key]
        if self.offline:
            raise Offline(key)
        self.misses += 1
        value = fetch()
        self.data[key] = value
        self.save()
        return value

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- MusicBrainz
class MusicBrainz:
    def __init__(self, cache: MetaCache):
        self.cache = cache
        self._last = 0.0

    def _throttle(self) -> None:
        wait = MB_RATE_SECONDS - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def _get(self, path: str, **params: str) -> Any:
        key = "mb:" + path + "?" + urllib.parse.urlencode(params)

        def fetch():
            self._throttle()
            return http_get_json(f"{MB_ROOT}/{path}?" + urllib.parse.urlencode({**params, "fmt": "json"}))

        return self.cache.get(key, fetch)

    def search_artist(self, name: str) -> Optional[Dict[str, Any]]:
        data = self._get("artist", query=f'artist:"{name}"', limit="5")
        artists = [a for a in data.get("artists", []) if a.get("score", 0) >= 80] if isinstance(data, dict) else []
        if not artists:
            return None
        artists.sort(key=lambda a: (-a.get("score", 0), -(a.get("rating") or {}).get("count", 0)))
        top = artists[0]
        return {"mbid": top.get("id"), "name": top.get("name"), "country": (top.get("country") or (top.get("area") or {}).get("name") or ""),
                "type": top.get("type") or ""}

    def artist(self, mbid: str) -> Dict[str, Any]:
        data = self._get(f"artist/{mbid}", inc="tags+genres")
        tags = {t["name"]: t.get("count", 1) for t in data.get("tags", [])}
        for g in data.get("genres", []):
            tags[g["name"]] = max(tags.get(g["name"], 0), g.get("count", 1)) + 1     # 官方流派优先
        life = data.get("life-span") or {}
        return {"tags": tags, "genres": [g["name"] for g in data.get("genres", [])],
                "begin": (life.get("begin") or "")[:4], "end": (life.get("end") or "")[:4], "gender": data.get("gender") or ""}

    def release_groups(self, mbid: str) -> List[Dict[str, Any]]:
        data = self._get("release-group", artist=mbid, limit="100")
        out = []
        for rg in data.get("release-groups", []):
            out.append({"title": rg.get("title") or "", "norm": norm_album(rg.get("title") or ""),
                        "primary": rg.get("primary-type") or "", "secondary": rg.get("secondary-types") or [],
                        "year": int((rg.get("first-release-date") or "0")[:4] or 0)})
        return out


# ---------------------------------------------------------------- Wikidata
class Wikidata:
    LANGS = "zh-hans|zh|zh-cn|en"

    def __init__(self, cache: MetaCache):
        self.cache = cache

    def _api(self, **params: str) -> Any:
        key = "wd:" + urllib.parse.urlencode(sorted(params.items()))
        return self.cache.get(key, lambda: http_get_json(WD_API + "?" + urllib.parse.urlencode(
            {**params, "format": "json", "origin": "*"})))

    def find_qid(self, name: str, mbid: Optional[str]) -> Optional[str]:
        if mbid:
            hits = self._api(action="wbsearchentities", search=mbid, language="en", type="item", limit="5").get("search", [])
            if hits:
                return hits[0]["id"]
        hits = self._api(action="wbsearchentities", search=name, language="zh", uselang="zh", type="item", limit="5").get("search", [])
        if not hits:
            return None
        for h in hits:
            desc = h.get("description") or ""
            if any(k in desc.lower() for k in ("歌手", "音乐", "乐队", "组合", "singer", "musician", "band", "rapper", "dj", "词曲", "唱作")):
                return h["id"]
        return hits[0]["id"] if hits else None

    def labels(self, qids: Iterable[str]) -> Dict[str, str]:
        qids = sorted(set(q for q in qids if q))
        if not qids:
            return {}
        out: Dict[str, str] = {}
        for i in range(0, len(qids), 50):
            data = self._api(action="wbgetentities", ids="|".join(qids[i:i + 50]), props="labels", languages=self.LANGS)
            for qid, ent in data.get("entities", {}).items():
                lab = ent.get("labels", {})
                for lang in ("zh-hans", "zh", "zh-cn", "en"):
                    if lang in lab:
                        out[qid] = lab[lang]["value"]
                        break
        return out

    def music_facts(self, qid: str) -> Dict[str, List[str]]:
        data = self._api(action="wbgetentities", ids=qid, props="claims")
        claims = data.get("entities", {}).get(qid, {}).get("claims", {})

        def ids_of(prop: str) -> List[str]:
            return [c["mainsnak"].get("datavalue", {}).get("value", {}).get("id")
                    for c in claims.get(prop, []) if c.get("mainsnak", {}).get("datavalue")]

        labels = self.labels(ids_of("P136") + ids_of("P1308") + ids_of("P106"))
        genres = [labels[q] for q in ids_of("P136") if q in labels]
        instruments = [labels[q] for q in ids_of("P1308") if q in labels]
        occupations = [labels[q] for q in ids_of("P106") if q in labels and any(k in labels[q].lower() for k in OCCUPATION_KEEP)]
        return {"genres": genres, "instruments": instruments, "occupations": occupations}


# ---------------------------------------------------------------- 组装
def album_tags(album: str, release_groups: List[Dict[str, Any]]) -> List[str]:
    """按专辑名在艺人的专辑列表里找：专辑类型 + 首发行年代。"""
    key = norm_album(album)
    if not key:
        return []
    match = next((rg for rg in release_groups if rg["norm"] == key), None)
    if match is None:                                                  # 后缀不同：取互为前缀的那个
        match = next((rg for rg in release_groups if rg["norm"] and (rg["norm"].startswith(key) or key.startswith(rg["norm"]))), None)
    if match is None:
        return []
    types = [match["primary"]] + list(match["secondary"])
    tags = [ALBUM_TYPE_TAGS.get(t, t) for t in types if t]
    if match["year"]:
        decade = decade_tag(match["year"])
        if decade:
            tags.append(decade)
    return tags


COLLAB_SPLIT = re.compile(r"\s*[、,，/&;；]\s*|\s+ft\.?\s+|\s+[xX×]\s+")


def enrich_artist(mb: MusicBrainz, wd: Wikidata, name: str) -> Dict[str, Any]:
    """一个艺人的全部可得信息。找不到就返回空结果（不抛异常）。

    洛雪里合唱/合作曲的歌手是一个字段（“林俊杰、蔡卓妍”）：整体搜不到时拆开，逐个找，用第一个找到的艺人。
    """
    result: Dict[str, Any] = {"artist": name, "mbid": None, "canonical": None, "country": "", "tags": {}, "release_groups": []}
    found = None
    try:
        found = mb.search_artist(name)
        if not found:
            for part in COLLAB_SPLIT.split(name):
                if part and part != name:
                    found = mb.search_artist(part)
                    if found:
                        break
    except Offline:
        raise
    except Exception:                                                 # noqa: BLE001 - 网络 / 解析错误：记为找不到
        return result
    if not found or not found.get("mbid"):
        return result
    result.update(mbid=found["mbid"], canonical=found.get("name"), country=found.get("country") or "")
    info = mb.artist(found["mbid"])
    result["tags"].update(info["tags"])
    result["gender"] = info.get("gender") or ""                 # 男声 / 女声 / 对唱由此而来（enrich_catalog 第二遍）
    result["release_groups"] = mb.release_groups(found["mbid"])
    mb_genres = set(info.get("genres") or [])
    try:
        qid = wd.find_qid(found.get("name") or name, found["mbid"])
        if qid:
            facts = wd.music_facts(qid)
            # Wikidata 的“流派”只有一两条，且会出错（它给林俊杰标了“中国摇滚乐”）：
            # 只在 MusicBrainz 完全没有流派时才拿它兜底；乐器 / 职业则直接用
            for g in facts["genres"] if not mb_genres else []:
                result["tags"][g] = result["tags"].get(g, 0) + 2
            result["wd_genres"] = facts["genres"]                      # 全部记下：早期运行写进去的 WD 流派标签要能被清掉
            result["instruments"] = facts["instruments"]
            result["occupations"] = facts["occupations"]
    except Offline:
        raise
    except Exception:                                                 # noqa: BLE001
        pass
    return result


def enrich_catalog(catalog: Catalog, cache: MetaCache, min_weight: int = 1) -> Dict[str, Any]:
    """给目录里每个艺人补标签（原地修改 Track.tags / artist_mbid）。返回统计。"""
    mb, wd = MusicBrainz(cache), Wikidata(cache)
    stats: Dict[str, Any] = {"artists": 0, "found": 0, "tracks_tagged": 0, "tags_added": 0, "unfound": [], "errors": []}
    artists = sorted({t.artist_name for t in catalog.tracks.values() if t.artist_name})
    genders: Dict[str, str] = {}
    for artist in artists:
        stats["artists"] += 1
        try:
            info = enrich_artist(mb, wd, artist)
        except Offline as exc:                              # 离线模式没有缓存，或网络重试后仍失败
            stats["errors"].append(f"{artist}: {exc if '离线' not in str(exc) else '离线且没有缓存'}")
            continue
        if not info.get("mbid"):
            stats["unfound"].append(artist)
            continue
        stats["found"] += 1
        if info.get("gender"):
            genders[artist] = info["gender"]
        artist_tags = [t for t, w in info["tags"].items() if w >= min_weight]
        artist_tags += [f"乐器:{x}" for x in info.get("instruments") or []]
        for track in catalog.tracks.values():
            if track.artist_name != artist:
                continue
            track.artist_mbid = info["mbid"]
            wanted = list(dict.fromkeys(artist_tags + album_tags(track.album, info["release_groups"])))
            # 受管标签整体替换：上一次运行写进 auto_tags 的先拿掉，再放这次的——错标签能被下一次运行清掉。
            # auto_tags 机制之前的旧运行没留登记，把 Wikidata 流派名也当作受管词表一并清掉
            managed = set(track.auto_tags) | set(info.get("wd_genres") or [])
            track.tags = [t for t in track.tags if t not in managed] + [t for t in wanted if t not in track.tags]
            if track.auto_tags != wanted:
                stats["tracks_tagged"] += 1
                stats["tags_added"] += len(wanted)
            track.auto_tags = wanted
    for track in catalog.tracks.values():                   # 第二遍：人声标签按各艺人的 MusicBrainz 性别给
        for part in COLLAB_SPLIT.split(track.artist_name):  # 只在对唱里出现的艺人，第一遍没查过：补查一次（走缓存）
            if part and part not in genders:
                try:
                    genders[part] = enrich_artist(mb, wd, part).get("gender") or ""
                except Offline:
                    genders[part] = ""                        # 离线且没缓存：不猜
        vocal = catalog_vocals(track.artist_name, genders)
        if "人声:纯音乐" in track.tags:                      # 音频判定的纯音乐优先于艺人性别
            vocal = None
        track.auto_tags = [t for t in track.auto_tags if not t.startswith("人声:")] + ([vocal] if vocal else [])
        track.tags = [t for t in track.tags if not t.startswith("人声:")] + ([vocal] if vocal else [])
    return stats


GENDER_TAGS = {"male": "人声:男声", "female": "人声:女声"}


def catalog_vocals(artist_name: str, genders: Dict[str, str]) -> Optional[str]:
    """男声 / 女声 / 对唱（纯函数）。合唱按 COLLAB_SPLIT 拆开逐个看性别；有一个人性别未知就不下结论。"""
    parts = [p for p in COLLAB_SPLIT.split(artist_name) if p] if artist_name else []
    found = set()
    for part in parts:
        g = genders.get(part)
        if not g:
            return None
        found.add(GENDER_TAGS.get(g.lower()))
        if None in found:
            return None
    if not found:
        return None
    return "人声:对唱" if len(found) > 1 else next(iter(found))
