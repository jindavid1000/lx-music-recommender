"""推荐引擎统一入口：similar（单首种子相似推荐）/ personalized（个性化）/ explore（探索）/ 冷启动。

职责边界：引擎只产出歌曲元数据（歌名、艺人、MBID 等）与归因字段；
音源解析与播放交给洛雪原有音源脚本体系，本引擎不碰音频。
"""
from __future__ import annotations

import random
import time
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..catalog import Catalog, Track, normalize_key, popularity_map
from ..config import Config
from ..linalg import Vector, mean_vector, norm
from .audio_layer import AudioLayer, feature_map
from .cf_layer import CFLayer, sparse_cosine
from .fusion import fuse
from .rerank import ArtistWindow, MixProfile, Recommendation, RecContext, rerank
from .tag_layer import TagLayer


class Query:
    """一次推荐请求：三个层各自需要的输入，缺哪个就跳过哪层。"""

    def __init__(self, name: str = "", audio_vec: Optional[Vector] = None,
                 tags: Sequence[str] = (), cf_items: Sequence[Tuple[str, float]] = ()):
        self.name = name
        self.audio_vec = audio_vec
        self.tags = list(tags)
        self.cf_items = list(cf_items)

    def describe(self) -> Dict[str, Any]:
        return {"name": self.name, "has_audio": bool(self.audio_vec and norm(self.audio_vec) > 1e-9),
                "n_tags": len(self.tags), "n_cf_items": len(self.cf_items)}


class Engine:
    def __init__(self, catalog: Catalog, cfg: Config, audio: AudioLayer, tag: TagLayer,
                 cf: Optional[CFLayer] = None, popularity: Optional[Dict[str, float]] = None):
        self.catalog = catalog
        self.cfg = cfg
        self.audio = audio
        self.tag = tag
        self.cf = cf
        self.popularity = popularity_map(catalog) if popularity is None else popularity
        self.diversity = feature_map(catalog, audio)
        self._subgenre_graph: Optional[Dict[str, List[Tuple[str, float]]]] = None
        # 子流派 -> 歌曲列表的索引（惊喜位取候选时避免全目录扫描）
        self._by_subgenre: Dict[str, List[str]] = defaultdict(list)
        for tid, track in catalog.tracks.items():
            self._by_subgenre[track.subgenre or track.genre or "__none__"].append(tid)

    # ---------- 构造 ----------
    @classmethod
    def build(cls, catalog: Catalog, cfg: Config,
              interactions: Optional[Iterable[Dict[str, Any]]] = None,
              cf: Optional[CFLayer] = None, cf_alias: Optional[Dict[str, str]] = None) -> "Engine":
        """interactions: [{user, track, weight?}]，来自公开协同数据集或本地共听记录。"""
        # 公开协同表的粒度：HetRec 这类公开数据集是“艺人粒度”，歌曲通过别名映射到艺人；
        # 若有自己的歌曲级共听数据，把 rec.cf.granularity 设为 track。
        granularity = str(cfg.get("rec.cf.granularity", "artist"))
        alias = dict(cf_alias or {})
        if not alias and granularity == "artist":
            alias = {tid: t.artist_id for tid, t in catalog.tracks.items()}
        if cf is None and interactions:
            cf = CFLayer.build(interactions, cfg, alias)
        elif cf is not None and alias:
            cf.alias = dict(alias)
        tagsets = cls._tagsets(catalog, cfg)
        return cls(catalog, cfg, AudioLayer.from_catalog(catalog, cfg), TagLayer(tagsets, cfg), cf)

    @staticmethod
    def _tagsets(catalog: Catalog, cfg: Config) -> Dict[str, List[str]]:
        tagsets = catalog.tagsets()
        if cfg.get("rec.tag_artist_fallback"):      # 真实模式：补上“艺人:xxx”兜底，避免无标签曲目完全无法召回
            for tid, track in catalog.tracks.items():
                if track.artist_name:
                    tagsets[tid] = list(tagsets[tid]) + [f"艺人:{track.artist_name}"]
        return tagsets

    def rebuild_tag_and_meta(self) -> None:
        """曲库、标签或元数据变更后热更新标签层、热度、子流派索引与协同别名（不中断服务）。"""
        self.catalog.rebuild_tag_index()
        self.tag = TagLayer(self._tagsets(self.catalog, self.cfg), self.cfg)
        self.popularity = popularity_map(self.catalog)
        self.diversity = feature_map(self.catalog, self.audio)
        self._by_subgenre = defaultdict(list)
        for tid, track in self.catalog.tracks.items():
            self._by_subgenre[track.subgenre or track.genre or "__none__"].append(tid)
        self._subgenre_graph = None
        if self.cf is not None:
            granularity = str(self.cfg.get("rec.cf.granularity", "artist"))
            if granularity == "artist":
                self.cf.alias = {tid: normalize_key(t.artist_name) if t.artist_name else t.artist_id
                                 for tid, t in self.catalog.tracks.items()}
                self.cf.tracks_of = defaultdict(list)
                for tid, key in self.cf.alias.items():
                    self.cf.tracks_of[key].append(tid)

    def describe(self) -> Dict[str, Any]:
        return {"n_tracks": len(self.catalog), "audio": self.audio.describe(),
                "tag": self.tag.describe(), "cf": self.cf.describe() if self.cf else None}

    # ---------- 查询构造 ----------
    def _track_query_tags(self, track: Track) -> List[str]:
        tags = list(track.tags)
        if self.cfg.get("rec.tag_artist_fallback") and track.artist_name:
            artist_tag = f"艺人:{track.artist_name}"
            if artist_tag not in tags:
                tags.append(artist_tag)
        return tags

    def query_from_track(self, track_id: str) -> Query:
        track = self.catalog.get(track_id)
        if track is None:
            return Query(f"track:{track_id}")
        vec = self.audio.vector(track_id)
        audio_vec = vec if (vec is not None and norm(vec) > 1e-9) else None
        return Query(f"track:{track_id}", audio_vec, self._track_query_tags(track), [(track_id, 1.0)])

    def query_from_tracks(self, track_ids: Sequence[str]) -> Query:
        """多种子融合查询：平均有效音频向量、合并去重标签与协同条目，缓解单首种子冷启动偏差。"""
        ids = [tid for tid in dict.fromkeys(track_ids) if self.catalog.get(tid) is not None]
        if len(ids) == 1:
            return self.query_from_track(ids[0])
        if not ids:
            return Query("tracks:empty")
        vecs: List[Vector] = []
        tags: List[str] = []
        cf_items: List[Tuple[str, float]] = []
        for tid in ids:
            track = self.catalog.get(tid)
            vec = self.audio.vector(tid)
            if vec is not None and norm(vec) > 1e-9:
                vecs.append(vec)
            tags.extend(self._track_query_tags(track))
            cf_items.append((tid, 1.0 / len(ids)))
        audio_vec = mean_vector(vecs) if vecs else None
        if audio_vec is not None and norm(audio_vec) <= 1e-9:
            audio_vec = None
        return Query(f"tracks:{len(ids)}", audio_vec, list(dict.fromkeys(tags)), cf_items)

    def similar(self, seed_id: str, n: int = 10, **kwargs) -> List[Recommendation]:
        """单首种子歌的相似推荐（冷启动入口）；种子自身永不出现在结果里。"""
        extra_exclude = list(kwargs.pop("exclude", ()))
        return self.recommend(self.query_from_track(seed_id), n=n, exclude=[seed_id] + extra_exclude, **kwargs)

    def similar_multi(self, seed_ids: Sequence[str], n: int = 10, **kwargs) -> List[Recommendation]:
        """多种子相似推荐；全部种子自身均不出现在结果里。"""
        ids = [tid for tid in dict.fromkeys(seed_ids) if self.catalog.get(tid) is not None]
        if len(ids) == 1:
            return self.similar(ids[0], n=n, **kwargs)
        extra_exclude = list(kwargs.pop("exclude", ()))
        return self.recommend(self.query_from_tracks(ids), n=n, exclude=ids + extra_exclude, **kwargs)

    def personalized(self, pref, n: int = 10, now: Optional[float] = None, **kwargs) -> List[Recommendation]:
        """基于用户偏好的个性化推荐；自动带入软/硬排除、最近听过、曝光未播等上下文。"""
        now = time.time() if now is None else now
        ctx = RecContext.from_pref(pref, self.cfg, now)
        return self.recommend(self.query_from_pref(pref), n=n, ctx=ctx, now=now, **kwargs)

    def query_from_pref(self, pref) -> Query:
        """把用户偏好变成查询：偏好向量（音频层）+ 偏好标签（标签层）+ 喜欢的歌（协同层）。

        取多少个标签、多少首歌由配置决定（rec.query_top_tags / rec.query_top_items）。
        """
        top_tags = int(self.cfg.get("rec.query_top_tags", 12))
        top_items = int(self.cfg.get("rec.query_top_items", 30))
        vec = pref.contextual_vector()
        tags = [t for t, w in sorted(pref.bias.get("tag", {}).items(), key=lambda kv: -kv[1])
                if w > 0][:top_tags]
        if self.cfg.get("rec.tag_artist_fallback"):
            for artist, w in sorted(pref.bias.get("artist", {}).items(), key=lambda kv: -kv[1])[:5]:
                if w > 0 and artist:
                    atag = f"艺人:{artist}"
                    if atag not in tags:
                        tags.append(atag)
        items = [(tid, sc["pos"]) for tid, sc in pref.track_scores.items() if sc["pos"] > 0]
        items.sort(key=lambda x: -x[1])
        return Query("user", vec if norm(vec) > 1e-9 else None, tags, items[:top_items])

    # ---------- 打分 ----------
    def layer_scores(self, query: Query, layers: Optional[Sequence[str]] = None) -> Dict[str, Dict[str, float]]:
        wanted = list(layers) if layers is not None else ["audio", "tag", "cf"]
        out: Dict[str, Dict[str, float]] = {}
        if "audio" in wanted and query.audio_vec is not None:
            out["audio"] = self.audio.scores(query.audio_vec)
        if "tag" in wanted and query.tags:
            out["tag"] = self.tag.scores(query.tags)
        if "cf" in wanted and query.cf_items and self.cf is not None:
            out["cf"] = self.cf.scores(query.cf_items)
        return out

    def recommend(self, query: Optional[Query] = None, n: int = 10, ctx: Optional[RecContext] = None,
                  rng: Optional[random.Random] = None, layers: Optional[Sequence[str]] = None,
                  weights: Optional[Dict[str, float]] = None, exclude: Iterable[str] = (),
                  now: Optional[float] = None, epsilon: Optional[float] = None,
                  mix: Optional[MixProfile] = None, familiar_artists: Optional[Set[str]] = None,
                  scope: str = "mixed", existing_ids: Sequence[str] = (),
                  artist_window: Optional[ArtistWindow] = None) -> List[Recommendation]:
        """layers=[] 时退化为“仅热度”基线（用于对照）。"""
        now = time.time() if now is None else now
        ls = self.layer_scores(query, layers)
        weights = dict(weights or self.cfg.get("rec.layer_weights", {}))
        fused, parts = fuse(ls, weights, self.popularity,
                            float(self.cfg.get("rec.popularity_weight", 0.05)))
        if not fused and not self.popularity:        # 真实模式：三层都没话可说、又没有热度数据 → 按目录顺序给候选
            fused = {tid: 1.0 for tid in self.catalog.ids()}
        return self._finish(fused, parts, n, ctx, rng, exclude, now, epsilon, ls,
                            priority=self._priority(query, ls, fused, exclude),
                            mix=mix, familiar_artists=familiar_artists, scope=scope, existing_ids=existing_ids,
                            artist_window=artist_window)

    def popularity_only(self, n: int = 10, ctx: Optional[RecContext] = None,
                        exclude: Iterable[str] = (), rng: Optional[random.Random] = None,
                        now: Optional[float] = None,
                        mix: Optional[MixProfile] = None, familiar_artists: Optional[Set[str]] = None,
                        scope: str = "mixed", existing_ids: Sequence[str] = (),
                        artist_window: Optional[ArtistWindow] = None) -> List[Recommendation]:
        """热度榜基线：同样的重排约束，便于公平对照。

        没有任何热度数据时（真实模式刚导入的洛雪曲库全是 0），按目录顺序给候选，
        否则“没有播放历史”的用户什么推荐都拿不到。
        """
        scores = dict(self.popularity) or {tid: 1.0 for tid in self.catalog.ids()}
        return self._finish(scores, {tid: {"popularity": v} for tid, v in scores.items()},
                            n, ctx, rng, exclude, now, 0.0, {}, priority=[],
                            mix=mix, familiar_artists=familiar_artists, scope=scope, existing_ids=existing_ids,
                            artist_window=artist_window)

    def random(self, n: int = 10, rng: Optional[random.Random] = None, ctx: Optional[RecContext] = None,
               exclude: Iterable[str] = (), now: Optional[float] = None) -> List[Recommendation]:
        """随机基线。"""
        rng = rng or random.Random()
        ids = [t for t in self.catalog.ids() if t not in set(exclude)]
        picked = rng.sample(ids, min(n, len(ids)))
        scores = {tid: 1.0 for tid in picked}
        return self._finish(scores, {}, n, ctx, rng, exclude, now, 0.0, {},
                            strategy="random", priority=[])

    def _finish(self, fused: Dict[str, float], parts: Dict[str, Dict[str, float]], n: int,
                ctx: Optional[RecContext], rng: Optional[random.Random], exclude: Iterable[str],
                now: float, epsilon: Optional[float], ls: Dict[str, Dict[str, float]],
                strategy: Optional[str] = None, priority: Optional[Sequence[Tuple[str, str]]] = None,
                mix: Optional[MixProfile] = None, familiar_artists: Optional[Set[str]] = None,
                scope: str = "mixed", existing_ids: Sequence[str] = (),
                artist_window: Optional[ArtistWindow] = None
                ) -> List[Recommendation]:
        active = [name for name in ls if ls[name]] if strategy is None else [strategy]
        if not strategy:
            strategy = "fusion[" + "+".join(active) + "]" if active else "popularity"
        recs = rerank(self.catalog, fused, n, self.cfg, ctx, self.diversity, rng, exclude, now,
                      strategy, epsilon, priority, mix=mix, familiar_artists=familiar_artists,
                      scope=scope, existing_ids=existing_ids, artist_window=artist_window)
        for rec in recs:
            rec.parts = {k: v for k, v in (parts.get(rec.track_id) or {}).items()}
        return recs

    def focus_subgenre(self, query: Optional[Query], seed_id: Optional[str] = None,
                       pref=None) -> Optional[str]:
        """确定“以哪个子流派为中心”去找关联：种子歌取自身；个性化取用户偏置最高的子流派。"""
        if seed_id and self.catalog.get(seed_id):
            track = self.catalog.get(seed_id)
            return track.subgenre or track.genre
        if query is not None and len(query.cf_items) == 1:
            track = self.catalog.get(query.cf_items[0][0])
            if track:
                return track.subgenre or track.genre
        return None

    def _priority(self, query: Optional[Query], ls: Dict[str, Dict[str, float]], fused: Dict[str, float],
                  exclude: Iterable[str]) -> List[Tuple[str, str]]:
        if not ls.get("cf") or query is None:
            return []
        seed_id = query.cf_items[0][0] if len(query.cf_items) == 1 else None
        sub = self.focus_subgenre(query, seed_id)
        if not sub:
            return []
        artist = self.catalog.get(seed_id).artist_id if seed_id else None
        banned = set(exclude) | ({seed_id} if seed_id else set())
        return [(tid, note) for tid, note in self.serendipity_priority(sub, fused, artist)
                if tid not in banned]

    # ---------- 协同子流派图（惊喜度的来源）----------
    def subgenre_graph(self) -> Dict[str, List[Tuple[str, float]]]:
        """用共听向量给每个子流派算“听众质心”，找出跨流派的关联子流派（z 标准化）。

        只用协同层数据，不用任何标签：能发现“听 synth pop 的人也在听 synthwave”这类
        内容上不相近、但听众重合的关系。冷启动时这就是跨曲风惊喜的依据。
        """
        if self._subgenre_graph is not None:
            return self._subgenre_graph
        graph: Dict[str, List[Tuple[str, float]]] = {}
        if self.cf is None:
            self._subgenre_graph = graph
            return graph
        genre_of = {name: self.catalog.get(tids[0]).genre for name, tids in self._by_subgenre.items()}
        keys_by_sub = {name: [k for k in (self.cf.key_of(t) for t in tids) if k is not None]
                       for name, tids in self._by_subgenre.items()}
        cents = {sub: self.cf.centroid(keys) for sub, keys in keys_by_sub.items() if keys}
        cents = {sub: vec for sub, vec in cents.items() if vec}
        for sub, center in cents.items():
            sims = [(other, sparse_cosine(center, vec)) for other, vec in cents.items()
                    if other != sub and genre_of.get(other) != genre_of.get(sub)]
            if len(sims) < 2:
                graph[sub] = []
                continue
            values = [v for _, v in sims]
            mu = sum(values) / len(values)
            sd = (sum((v - mu) ** 2 for v in values) / len(values)) ** 0.5 or 1e-9
            graph[sub] = sorted([(o, (v - mu) / sd) for o, v in sims], key=lambda x: -x[1])
        self._subgenre_graph = graph
        return graph

    def serendipity_priority(self, subgenre: str, scores: Dict[str, float],
                            artist_id: Optional[str] = None) -> List[Tuple[str, str]]:
        """给探索位用的跨流派候选：来自与 focus 子流派听众重合度最高的其它流派子流派。"""
        min_z = float(self.cfg.get("rec.serendipity.min_z", 1.0))
        per_sub = int(self.cfg.get("rec.serendipity.per_subgenre", 3))
        out: List[Tuple[str, str]] = []
        for other, z in self.subgenre_graph().get(subgenre, [])[:int(self.cfg.get("rec.serendipity.top_related", 3))]:
            if z < min_z:
                break
            tids = sorted(self._by_subgenre.get(other, []), key=lambda t: -scores.get(t, 0.0))
            for tid in tids[:per_sub]:
                if artist_id is None or self.catalog.get(tid).artist_id != artist_id:
                    out.append((tid, f"{subgenre}→{other}"))
        return out

    # ---------- 解释 ----------
    def explain(self, query: Query, recs: List[Recommendation]) -> List[Dict[str, Any]]:
        """给看板/日志用的可解释输出：每条推荐由哪层贡献、重合了哪些标签。"""
        out = []
        for rec in recs:
            track = self.catalog.get(rec.track_id)
            reasons: List[str] = []
            if not track:
                continue
            for layer in ("audio", "tag", "cf"):
                if layer in rec.parts and rec.parts[layer] > 0.02:
                    title = {"audio": "音频相似", "tag": "标签相似", "cf": "共听协同"}[layer]
                    reasons.append(f"{title} {rec.parts[layer]:.2f}")
            if query is not None and query.tags:
                track_tags = self._track_query_tags(track)
                shared = self.tag.shared_tags(query.tags, track_tags)
                if shared:
                    pretty = [t.replace("艺人:", "同艺人:") for t in shared[:4]]
                    reasons.append("标签重合: " + ", ".join(pretty))
            if rec.recommend_source == "explore":
                if rec.strategy_id.startswith("explore_cross["):
                    sub = rec.strategy_id[len("explore_cross["):-1]
                    reasons.append(f"跨风格探索（{sub}）")
                elif rec.strategy_id.startswith("serendipity["):
                    reasons.append(f"跨流派惊喜（{rec.strategy_id[len('serendipity['):-1]}）")
                else:
                    reasons.append("探索位（随机取自排序靠后的候选）")
            row = rec.to_dict(self.catalog)
            row["reasons"] = reasons
            out.append(row)
        return out
