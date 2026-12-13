"""离线评测主流程：可复现（固定种子，所有随机性来自显式 Random(seed)），输出结果字典。

实验清单（与需求文档的 6 个质量维度一一对应）：
E1 相关性/多样性/惊喜度：200 首种子歌，各单层 vs 融合
E2 个性化（有历史）：以留出的真实播放为真值；含“仅显式反馈 vs 全部信号”
E3 个性化收敛：30 步交互的闭环仿真，显式 vs 全部隐式 vs 关闭噪音过滤
E4 稳定性：同一输入重复请求的 Jaccard
E5 权重方案对相关性/多样性的影响
E6 探索因子对相关性/覆盖/稳定性的影响
E7 冷启动 vs 暖启动（同一标签、同一批用户）
"""
from __future__ import annotations

import math
import random
import time
import zlib
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..catalog import Catalog
from ..config import Config
from ..data import generator as G
from ..linalg import cosine, norm, zeros
from ..rec.engine import Engine
from ..rec.fusion import fuse
from ..rec.rerank import RecContext
from ..signals.pipeline import SignalProcessor
from . import metrics as M
from .simulator import SimulatedUser, impression_events

# (名称, 启用的层)；"random"/"pop" 是对照基线
LAYER_CONFIGS: List[Tuple[str, Any]] = [
    ("random", "random"), ("popularity", "pop"), ("tag", ["tag"]), ("audio", ["audio"]), ("cf", ["cf"]),
    ("tag+audio", ["tag", "audio"]), ("tag+cf", ["tag", "cf"]), ("audio+cf", ["audio", "cf"]),
    ("fusion", ["audio", "tag", "cf"]),
]
SINGLE_LAYERS = ("tag", "audio", "cf")
SIGNAL_ARMS = ("explicit_strict", "explicit_manual", "all_signals")
CONV_METRICS = ("cos_pref_taste", "cos_list_pref", "cos_served_list_pref", "recall@10", "cum_recall",
                "artist_div@10", "subgenres@10", "top1_subgenre_share")


def _seed(*parts: Any) -> int:
    """稳定哈希（内置 hash() 对字符串每个进程不同，不能用于复现）。"""
    return zlib.crc32("|".join(str(p) for p in parts).encode("utf-8")) & 0xFFFFFFFF


def arm_config(cfg: Config, arm: str) -> Config:
    """信号消融的对照臂：仅改 signals.weights，其余完全相同。"""
    weights = dict(cfg.get("signals.weights", {}))
    if arm == "explicit_strict":
        for name in cfg.get("signals.implicit_signals", []):
            weights[name] = 0.0
        weights["manual_play"] = 0.0
    elif arm == "explicit_manual":
        for name in cfg.get("signals.implicit_signals", []):
            weights[name] = 0.0
    elif arm == "all_signals":
        pass
    else:
        raise ValueError(f"未知的信号对照臂: {arm}")
    return cfg.override("signals.weights", weights)


class Labels:
    """由隐藏真值生成的评测标签（模型看不到）。"""

    def __init__(self, catalog: Catalog, truth: Dict[str, Any]):
        self.catalog = catalog
        self.planted_assoc: Dict[str, List[str]] = truth.get("assoc", {})
        has: Counter = Counter()
        both: Counter = Counter()
        mixes = [set(v["subgenres"]) for v in truth["users"].values()]
        for mix in mixes:
            for a in mix:
                has[a] += 1
                for b in mix:
                    if a != b:
                        both[(a, b)] += 1
        n = max(len(mixes), 1)
        # 听众关联真值：P(sub' 在口味里 | s 在口味里) / P(sub' 在口味里)
        self.lift = {(a, b): (both[(a, b)] / has[a]) / (has[b] / n) for (a, b) in both}

    def relevant(self, seed_id: str, cand_id: str) -> bool:
        """规则标注：同子流派，或同流派且同情绪。"""
        x, y = self.catalog.get(seed_id), self.catalog.get(cand_id)
        if not x or not y:
            return False
        return x.subgenre == y.subgenre or (x.genre == y.genre and x.mood == y.mood)

    def same_genre(self, seed_id: str, cand_id: str) -> bool:
        x, y = self.catalog.get(seed_id), self.catalog.get(cand_id)
        return bool(x and y and x.genre == y.genre)

    def cross_associated(self, seed_id: str, cand_id: str) -> bool:
        """跨流派、非同艺人、且两批听众确实重合（真值提升度 ≥ 2）。"""
        x, y = self.catalog.get(seed_id), self.catalog.get(cand_id)
        if not x or not y or x.genre == y.genre or x.artist_id == y.artist_id:
            return False
        return self.lift.get((x.subgenre, y.subgenre), 0.0) >= 2.0

    def cross_same_mood(self, seed_id: str, cand_id: str) -> bool:
        x, y = self.catalog.get(seed_id), self.catalog.get(cand_id)
        return bool(x and y and x.genre != y.genre and x.artist_id != y.artist_id and x.mood == y.mood)

    def planted(self, seed_id: str, cand_id: str) -> bool:
        x, y = self.catalog.get(seed_id), self.catalog.get(cand_id)
        return bool(x and y and y.subgenre in self.planted_assoc.get(x.subgenre, [])
                    and x.artist_id != y.artist_id)


class Bench:
    def __init__(self, cfg: Config, force: bool = False):
        self.setup(cfg, G.ensure_bundle(cfg, force))

    @classmethod
    def from_bundle(cls, cfg: Config, bundle: Dict[str, Any]) -> "Bench":
        """用内存里的数据集构造（单元测试用，不读写 data/ 目录）。"""
        bench = cls.__new__(cls)
        bench.setup(cfg, bundle)
        return bench

    def setup(self, cfg: Config, bundle: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.bundle = bundle
        self.catalog: Catalog = self.bundle["catalog"]
        self.truth = self.bundle["truth"]
        self.train, self.test, self.counts = G.split_interactions(
            self.bundle["interactions"], float(cfg.get("dataset.test_ratio", 0.2)))
        self.by_user: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in self.train:
            self.by_user[row["user"]].append(row)
        for rows in self.by_user.values():
            rows.sort(key=lambda r: r["ts"])
        self.engine = Engine.build(self.catalog, cfg, self.train)
        self.labels = Labels(self.catalog, self.truth)

    # ---------- 工具 ----------
    def sample(self, n: int, pool: Sequence[str], tag: str, exclude: Sequence[str] = ()) -> List[str]:
        banned = set(exclude)
        pool = [x for x in pool if x not in banned]
        return random.Random(_seed("sample", tag, self.cfg.get("dataset.seed"))).sample(pool, min(n, len(pool)))

    def _rec(self, name: str, layers: Any, seed: str, n: int, rng: random.Random,
             weights: Optional[Dict[str, float]] = None):
        eng, exclude = self.engine, [seed]
        if name == "random":
            return eng.random(n, rng=rng, exclude=exclude)
        if name == "popularity":
            return eng.popularity_only(n, rng=rng, exclude=exclude)
        return eng.recommend(eng.query_from_track(seed), n=n, layers=layers, rng=rng, exclude=exclude,
                             weights=weights)

    def _finish_fused(self, seed: str, layer_scores, weights: Dict[str, float]) -> List[str]:
        """给定各层分数做融合 + 重排（权重搜索时用，避免重复计算层分数）。"""
        eng, cfg = self.engine, self.cfg
        query = eng.query_from_track(seed)
        fused, parts = fuse(layer_scores, weights, eng.popularity, float(cfg.get("rec.popularity_weight", 0.05)))
        recs = eng._finish(fused, parts, 10, None, random.Random(1), [seed], 0.0,
                           float(cfg.get("rec.exploration.epsilon", 0.1)), layer_scores,
                           priority=eng._priority(query, layer_scores, fused, [seed]))
        return [r.track_id for r in recs]

    # ---------- 协同层超参选择（验证种子）----------
    def select_cf(self, val_seeds: Sequence[str]) -> Dict[str, Any]:
        """weighting / shrink / top_k 三个超参在验证种子上按“协同层单层 P@10”选；测试种子不参与。"""
        grid = self.cfg.get("eval.cf_grid", {})
        cf, labels = self.engine.cf, self.labels
        rows: List[Dict[str, Any]] = []
        best: Tuple[float, Dict[str, Any]] = (-1.0, {})
        for weighting in grid.get("weighting", ["binary"]):
            for shrink in grid.get("shrink", [0]):
                for top_k in grid.get("top_k", [0]):
                    cf.configure(shrink, top_k, weighting)
                    hits = 0
                    for s in val_seeds:
                        hits += sum(labels.relevant(s, r.track_id) for r in
                                    self._rec("cf", ["cf"], s, 10, random.Random(1)))
                    row = {"weighting": weighting, "shrink": shrink, "top_k": top_k,
                           "p@10": round(hits / (10 * len(val_seeds)), 4)}
                    rows.append(row)
                    if row["p@10"] > best[0]:
                        best = (row["p@10"], {"weighting": weighting, "shrink": shrink, "top_k": top_k})
        cf.configure(best[1]["shrink"], best[1]["top_k"], best[1]["weighting"])
        self.engine._subgenre_graph = None          # 图依赖协同层，重新计算
        return {"selected": best[1], "objective": f"协同层单层 P@10 = {best[0]}（{len(val_seeds)} 首验证种子）",
                "grid_results": rows}

    # ---------- 融合权重选择（在独立的验证种子上，不碰测试种子）----------
    def select_weights(self, val_seeds: Sequence[str]) -> Dict[str, Any]:
        cfg, labels = self.cfg, self.labels
        grid = cfg.get("eval.weight_grid", [])
        sw = float(cfg.get("eval.val_serendipity_weight", 0.5))
        cache = [(s, self.engine.layer_scores(self.engine.query_from_track(s))) for s in val_seeds]
        default = dict(cfg.get("rec.layer_weights", {}))
        candidates = [{"audio": float(wa), "tag": float(wt), "cf": float(wc)}
                      for wa in grid for wt in grid for wc in grid]
        if not any(all(abs(c[k] - default.get(k, 0)) < 1e-9 for k in c) for c in candidates):
            candidates.append(default)                    # 默认权重也作为候选参加评估
        best: Tuple[float, Dict[str, float]] = (-1.0, default)
        default_score = None
        for weights in candidates:
            rel = cross = 0
            for s, ls in cache:
                for t in self._finish_fused(s, ls, weights):
                    rel += labels.relevant(s, t)
                    cross += labels.cross_associated(s, t)
            score = (rel + sw * cross) / (10 * len(cache))
            if all(abs(weights[k] - default.get(k, 0)) < 1e-9 for k in weights):
                default_score = score
            if score > best[0]:
                best = (score, weights)
        return {"weights": best[1], "objective": round(best[0], 4), "grid": grid, "n_val_seeds": len(cache),
                "n_candidates": len(candidates),
                "default_weights": default, "default_objective": round(default_score, 4),
                "objective_def": f"P@10 + {sw} × 跨流派关联命中率（验证种子）"}

    # ---------- E1 冷启动：相关性 / 多样性 / 惊喜度 ----------
    def exp_cold_start(self, seeds: Sequence[str], weights: Dict[str, float]) -> Dict[str, Any]:
        cat, labels, pop = self.catalog, self.labels, self.engine.popularity
        out: Dict[str, Any] = {}
        shown: Dict[str, List[str]] = {}
        per_seed: Dict[str, Dict[str, List[float]]] = {}
        fusion_all = ["audio", "tag", "cf"]
        configs = list(LAYER_CONFIGS) + [("fusion_no_serendipity", fusion_all)]
        for name, layers in configs:
            acc: Dict[str, float] = defaultdict(float)
            shown[name] = []
            per_seed[name] = {"p@10": [], "planted_assoc@10": []}
            no_serendipity = name == "fusion_no_serendipity"
            for s in seeds:
                if no_serendipity:     # 同样的三层融合，但探索位是纯随机、不取协同子流派图的候选
                    self.engine.cfg = self.cfg.override("rec.serendipity.ratio", 0.0)
                r10 = [r.track_id for r in self._rec(name, layers, s, 10, random.Random(_seed("e1", name, s)), weights)]
                r20 = [r.track_id for r in self._rec(name, layers, s, 20, random.Random(_seed("e1b", name, s)), weights)]
                if no_serendipity:
                    self.engine.cfg = self.cfg
                p10 = M.precision([labels.relevant(s, t) for t in r10])
                planted = M.precision([labels.planted(s, t) for t in r10])
                acc["p@10"] += p10
                acc["planted_assoc@10"] += planted
                per_seed[name]["p@10"].append(p10)
                per_seed[name]["planted_assoc@10"].append(planted)
                acc["genre_p@10"] += M.precision([labels.same_genre(s, t) for t in r10])
                acc["cross_assoc@10"] += M.precision([labels.cross_associated(s, t) for t in r10])
                acc["cross_same_mood@10"] += M.precision([labels.cross_same_mood(s, t) for t in r10])
                acc["p@20"] += M.precision([labels.relevant(s, t) for t in r20])
                acc["artist_div@20"] += M.artist_diversity(r20, cat)
                acc["subgenres@20"] += M.subgenre_count(r20, cat)
                acc["max_per_artist@20"] += M.max_per_artist(r20, cat)
                acc["novelty@10"] += M.novelty(r10, pop)
                shown[name].append(r20)
            k = len(seeds)
            row = {m: round(v / k, 4) for m, v in acc.items()}
            row["coverage@20"] = round(M.coverage(shown[name], len(cat)), 4)
            row["p@10_ci"] = M.bootstrap_ci(per_seed[name]["p@10"])
            row["planted_assoc@10_ci"] = M.bootstrap_ci(per_seed[name]["planted_assoc@10"])
            out[name] = row
        out["per_seed"] = per_seed
        out["label_stats"] = {
            "relevant_pool_mean": round(M.mean(
                [sum(1 for t in cat.ids() if labels.relevant(s, t)) for s in seeds]), 1),
            "random_p10_expected": round(M.mean(
                [sum(1 for t in cat.ids() if labels.relevant(s, t) and t != s) / (len(cat) - 1) for s in seeds]), 4),
        }
        return out

    # ---------- E2 个性化（有历史）----------
    def exp_personalized(self, users: Sequence[str], now: float, arms: Sequence[str] = SIGNAL_ARMS) -> Dict[str, Any]:
        cat, eng, cfg = self.catalog, self.engine, self.cfg
        out: Dict[str, Dict[str, Any]] = {}
        for arm in arms:
            signal_cfg = arm_config(cfg, arm)
            prefs: Dict[str, Any] = {}
            for uid in users:
                sim = SimulatedUser(uid, cat, self.truth, cfg, random.Random(_seed("hist", uid)))
                proc = SignalProcessor(cat, signal_cfg, eng.audio.vectors, None, uid)
                proc.ingest([e for row in self.by_user[uid]
                             for e in sim.play(row["track"], row["ts"], "queue")], now)
                prefs[uid] = proc.pref
            for name, layers in LAYER_CONFIGS:
                acc: Dict[str, float] = defaultdict(float)
                for uid in users:
                    truth_set = set(self.test.get(uid, []))
                    if not truth_set:
                        continue
                    if name == "random":
                        recs10 = [r.track_id for r in eng.random(10, random.Random(_seed("e2", arm, name, uid)))]
                        recs20 = [r.track_id for r in eng.random(20, random.Random(_seed("e2b", arm, name, uid)))]
                    else:
                        if name == "popularity":
                            layers = []
                        pref = prefs[uid]
                        ctx = RecContext.from_pref(pref, cfg, now)
                        recs10 = [r.track_id for r in eng.recommend(eng.query_from_pref(pref), n=10, ctx=ctx, layers=layers,
                                                                     rng=random.Random(_seed("e2", arm, name, uid)), now=now)]
                        recs20 = [r.track_id for r in eng.recommend(eng.query_from_pref(pref), n=20, ctx=ctx, layers=layers,
                                                                     rng=random.Random(_seed("e2b", arm, name, uid)), now=now)]
                    hit10 = len(set(recs10) & truth_set)
                    acc["hit_rate@10"] += hit10 > 0
                    acc["p@10"] += hit10 / 10
                    acc["recall@20"] += len(set(recs20) & truth_set) / len(truth_set)
                    acc["artist_div@20"] += M.artist_diversity(recs20, cat)
                    acc["subgenres@20"] += M.subgenre_count(recs20, cat)
                k = len(users)
                out[f"{name}|{arm}"] = {m: round(v / k, 4) for m, v in acc.items()}
        return out

    # ---------- E3 闭环仿真：30 步交互 ----------
    def run_convergence(self, users: Sequence[str], steps: int, epsilon: float, signal_cfg: Config,
                       naive_noise: bool = False, step_seconds: float = 300.0,
                       drift: bool = False, sim_cfg: Optional[Config] = None) -> Dict[str, Any]:
        """推荐 → 模拟用户反应 → 真实信号管线计分 → 更新偏好 → 下一轮。

        step_seconds：每步的时间间隔（短间隔模拟一次连续收听；12 小时模拟“每天听几次”）。
        drift=True：进行到一半时让用户口味漂移，用来检验时间衰减与探索因子的作用。
        naive_noise=True：模拟“没做噪音过滤的采集器”（消融用）。
        """
        cat, eng, cfg = self.catalog, self.engine, self.cfg
        sim_cfg = sim_cfg or cfg                 # 场景配置（音源失败率、点击行为等）可与信号配置不同
        initial = int(sim_cfg.get("eval.initial_history", 10))
        ignore_p = float(sim_cfg.get("eval.sim.ignore_list_prob", 0.3))
        dim = len(next(iter(eng.audio.vectors.values()))) if eng.audio.vectors else 32
        curves: Dict[str, List[List[float]]] = {m: [] for m in CONV_METRICS}
        shown: List[List[str]] = []
        signal_counts: Counter = Counter()
        drift_step = steps // 2 + 1
        hard_count = (int(cfg.get("session.exclusion.hard_skip_count", 0))
                      or int(cfg.get("session.exclusion.soft_skip_count", 3)))
        false_skips = 0                 # 关闭噪音过滤时：音源失败被误记成“快速跳过”的次数
        false_hard = 0                  # 因此被错误硬排除的歌数
        for uid in users:
            sim = SimulatedUser(uid, cat, self.truth, sim_cfg, random.Random(_seed("beh", uid)))
            sim.naive_noise = naive_noise
            proc = SignalProcessor(cat, signal_cfg, eng.audio.vectors, None, uid)
            history = self.by_user[uid][:initial]
            now = history[-1]["ts"] + 120
            proc.ingest([e for row in history for e in sim.play(row["track"], row["ts"], "queue")], now)
            truth_set = set(self.test.get(uid, []))
            track = {m: [] for m in CONV_METRICS}
            surfaced: set = set()
            false_skip_count: Dict[str, int] = defaultdict(int)
            for step in range(1, steps + 1):
                if step == 16 and step_seconds < 1800:
                    now += 2 * 3600                      # 短间隔场景：中途换一个会话
                if drift and step == drift_step:
                    sim.drift()                           # 口味漂移：换一组全新的偏好子流派
                recs = eng.personalized(proc.pref, n=10, now=now,
                                        rng=random.Random(_seed("explore", uid, step)), epsilon=epsilon)
                ids = [r.track_id for r in recs]
                # “纯个性化排序”：不带重复惩罚/探索，用来度量推荐列表与偏好向量的对齐程度。
                # 实际下发的列表为了避免重复播放会压低最近听过的歌，直接量它会被这一机制污染。
                rank_ids = [r.track_id for r in eng.recommend(eng.query_from_pref(proc.pref), n=10, now=now, epsilon=0.0)]
                shown.append(ids)
                beh = random.Random(_seed("beh", uid, step))
                events = impression_events(step, ids, now, uid, recs[0].strategy_id if recs else "")
                if beh.random() < ignore_p or not recs:     # 用户无视推荐，自己找歌听
                    events += sim.play(sim.pick_own_track(beh), now + 5, "manual", "none", None)
                else:                                      # 按口味从推荐列表里点一首
                    affs = [sim.affinity(t) for t in ids]
                    top = max(affs)
                    click_temp = float(sim_cfg.get("eval.sim.click_temperature", 0.12))
                    weights = [math.exp((a - top) / click_temp) for a in affs]
                    roll, idx = beh.random() * sum(weights), 0
                    while idx < len(weights) - 1 and roll > weights[idx]:
                        roll -= weights[idx]
                        idx += 1
                    picked = recs[idx]
                    events += sim.play(picked.track_id, now + 5, picked.recommend_source,
                                       picked.strategy_id, picked.rank)
                now += step_seconds
                proc.ingest(events, now)
                for ev in events:                          # 统计“音源失败被当成跳过”的污染
                    if ev.get("sim_origin") == "source_error":
                        false_skips += 1
                        false_skip_count[str(ev.get("track_id"))] += 1
                vec = proc.pref.vector
                track["cos_pref_taste"].append(cosine(vec, sim.taste))
                track["cos_list_pref"].append(M.mean([cosine(eng.audio.vectors.get(t, zeros(dim)), vec) for t in rank_ids]))
                track["cos_served_list_pref"].append(M.mean([cosine(eng.audio.vectors.get(t, zeros(dim)), vec) for t in ids]))
                track["recall@10"].append(len(set(ids) & truth_set) / len(ids))
                surfaced |= set(ids) & truth_set        # 累计召回：每首留出的歌只算被“首次”推荐到
                track["cum_recall"].append(len(surfaced) / len(truth_set) if truth_set else 0.0)
                track["artist_div@10"].append(M.artist_diversity(ids, cat))
                track["subgenres@10"].append(M.subgenre_count(ids, cat))
                track["top1_subgenre_share"].append(M.top_subgenre_share(ids, cat))
            for m in CONV_METRICS:
                curves[m].append(track[m])
            signal_counts.update(proc.pref.signal_counts)
            false_hard += sum(1 for c in false_skip_count.values() if c >= hard_count)
        # curves[m] = [每个用户一条长度为 steps 的曲线]，这里按“步”对用户取均值
        per_step = {m: [round(M.mean(user_curve[s] for user_curve in curves[m]), 4) for s in range(steps)]
                    for m in CONV_METRICS}
        return {"per_step": per_step,
                "summary": summarize_curves(per_step, steps, drift_step if drift else None),
                "n_users": len(users), "steps": steps, "epsilon": epsilon,
                "step_seconds": step_seconds, "drift": drift, "drift_step": drift_step if drift else None,
                "subgenre_coverage": M.subgenre_coverage(shown, cat),
                "signal_counts": dict(signal_counts),
                "pollution": {"false_quick_skips": false_skips, "tracks_falsely_hard_excluded": false_hard}}

    # ---------- E4 稳定性 ----------
    def exp_stability(self, seeds: Sequence[str], runs: int) -> Dict[str, Any]:
        eng, labels = self.engine, self.labels
        out = {}
        for label, eps in (("exploration_off", 0.0), ("exploration_default", float(self.cfg.get("rec.exploration.epsilon", 0.1)))):
            jac, unions, sizes, rel = [], [], [], []
            for s in seeds:
                lists = [[r.track_id for r in eng.similar(s, n=10, rng=random.Random(_seed("stab", s, i)), epsilon=eps)]
                         for i in range(runs)]
                jac.append(M.mean_pairwise_jaccard(lists))
                unions.append(len(set().union(*map(set, lists))))
                rel.append(M.mean([M.precision([labels.relevant(s, t) for t in lst]) for lst in lists]))
            out[label] = {"mean_jaccard": round(M.mean(jac), 4), "min_jaccard": round(min(jac), 4),
                          "max_jaccard": round(max(jac), 4), "distinct_items_over_runs": round(M.mean(unions), 2),
                          "list_size": 10, "p@10": round(M.mean(rel), 4)}
        off, on = out["exploration_off"], out["exploration_default"]
        on["relevance_drop_vs_off"] = round((off["p@10"] - on["p@10"]) / off["p@10"], 4) if off["p@10"] else 0.0
        return out

    # ---------- E7 冷启动 vs 暖启动（同一标签：是否落在用户真实偏好的子流派里）----------
    def exp_cold_vs_warm(self, users: Sequence[str], now: float) -> Dict[str, Any]:
        cat, eng, cfg = self.catalog, self.engine, self.cfg
        acc: Dict[str, List[float]] = {"cold_seed": [], "warm": [], "popularity": [], "random": [],
                                      "cold_seed_in_favorites": [], "cold_seed_outside": [], "n_in_favorites": []}
        for uid in users:
            favorites = set(self.truth["users"][uid]["subgenres"])
            rows = self.by_user[uid]
            if not rows:
                continue

            def user_relevant(tid: str) -> bool:
                t = cat.get(tid)
                return bool(t and t.subgenre in favorites)
            seed = rows[0]["track"]                        # 无历史时手里只有这一首
            cold = M.precision([user_relevant(r.track_id) for r in eng.similar(seed, n=10, rng=random.Random(_seed("cw", uid)))])
            acc["cold_seed"].append(cold)
            in_favorites = cat.get(seed).subgenre in favorites
            acc["cold_seed_in_favorites" if in_favorites else "cold_seed_outside"].append(cold)
            acc["n_in_favorites"].append(float(in_favorites))
            sim = SimulatedUser(uid, cat, self.truth, cfg, random.Random(_seed("hist", uid)))
            proc = SignalProcessor(cat, cfg, eng.audio.vectors, None, uid)
            proc.ingest([e for row in rows for e in sim.play(row["track"], row["ts"], "queue")], now)
            acc["warm"].append(M.precision([user_relevant(r.track_id) for r in eng.personalized(proc.pref, n=10, now=now, rng=random.Random(_seed("cw", uid)))]))
            acc["popularity"].append(M.precision([user_relevant(r.track_id) for r in eng.popularity_only(10, rng=random.Random(_seed("cw", uid)))]))
            acc["random"].append(M.precision([user_relevant(r.track_id) for r in eng.random(10, rng=random.Random(_seed("cw", uid)))]))
        res = {k: round(M.mean(v), 4) for k, v in acc.items() if v}
        res["cold_over_warm"] = round(res["cold_seed"] / res["warm"], 4) if res["warm"] else 0.0
        res["n_users"] = len(acc["warm"])
        res["share_seed_in_favorites"] = round(M.mean(acc["n_in_favorites"]), 4)
        res["label"] = "推荐是否落在该用户真实的偏好子流派里（冷、暖用同一个标签、同一批用户）"
        return res


def summarize_curves(per_step: Dict[str, List[float]], steps: int,
                     drift_step: Optional[int] = None) -> Dict[str, Any]:
    """取首 3 步、末 3 步均值与曲线下面积，避免单步抖动；口味漂移场景另给“漂移之后”的均值。"""
    take = 3 if steps >= 6 else 1
    out = {
        "first": {m: round(M.mean(v[:take]), 4) for m, v in per_step.items()},
        "last": {m: round(M.mean(v[-take:]), 4) for m, v in per_step.items()},
        "auc": {m: round(M.auc(v), 4) for m, v in per_step.items()},
    }
    if drift_step:
        out["post_drift"] = {m: round(M.mean(v[drift_step:]), 4) for m, v in per_step.items()}
    return out


def run_profile_grid(bench: Bench, users: Sequence[str], steps: int, variants: Sequence[Tuple[str, Config, float]],
                     naive_by_name: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for name, variant_cfg, eps in variants:
        out[name] = bench.run_convergence(users, steps, eps, variant_cfg,
                                          naive_noise=bool((naive_by_name or {}).get(name)))
    return out


def verdict(cfg: Config, r: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按预先写死的达标线逐条判定；返回 [{id, 指标, 实测, 达标线, 通过, 说明}]。"""
    c = cfg.get("eval.criteria", {})
    rows: List[Dict[str, Any]] = []

    def add(cid: str, metric: str, value: Any, line: str, ok: bool, note: str = "") -> None:
        rows.append({"id": cid, "metric": metric, "value": value, "line": line, "pass": bool(ok), "note": note})

    e1 = r["e1_cold_start"]
    fusion = e1["fusion"]
    per = e1.get("per_seed", {})
    best_single_name = max(SINGLE_LAYERS, key=lambda k: e1[k]["p@10"])
    best_single = e1[best_single_name]["p@10"]
    d1, ci1 = M.paired_diff_ci(per.get("fusion", {}).get("p@10", []),
                               per.get(best_single_name, {}).get("p@10", []))
    add("C1", "相关性：融合 P@10 ≥ 任一单层，且 > 热度榜 / 随机",
        f"{fusion['p@10']}（95% 区间 {fusion.get('p@10_ci')}）",
        f"≥ 最好单层({best_single_name})={best_single}，> 热度 {e1['popularity']['p@10']}，> 随机 {e1['random']['p@10']}",
        fusion["p@10"] >= best_single and fusion["p@10"] > e1["popularity"]["p@10"] > 0
        and fusion["p@10"] > e1["random"]["p@10"],
        f"融合 − 最好单层 = {d1:+.4f}，配对 bootstrap 95% 区间 {ci1}"
        + ("（区间不含 0，差异显著）" if ci1[0] > 0 else "（区间含 0，差异不显著）"))

    add("C2a", "多样性：Top20 不同艺人占比", fusion["artist_div@20"], f"≥ {c['min_artist_diversity_top20']}",
        fusion["artist_div@20"] >= c["min_artist_diversity_top20"])
    add("C2b", "多样性：Top20 不同子流派数", fusion["subgenres@20"], f"≥ {c['min_subgenres_top20']}",
        fusion["subgenres@20"] >= c["min_subgenres_top20"])
    add("C2c", "多样性：Top20 单个艺人最多几首", fusion["max_per_artist@20"], f"≤ {c['max_per_artist_top20']}",
        fusion["max_per_artist@20"] <= c["max_per_artist_top20"])

    content_name = max(("audio", "tag"), key=lambda k: e1[k]["planted_assoc@10"])
    content_best = e1[content_name]["planted_assoc@10"]
    gain = (fusion["planted_assoc@10"] - content_best) / content_best if content_best else float("inf")
    d3, ci3 = M.paired_diff_ci(per.get("fusion", {}).get("planted_assoc@10", []),
                               per.get(content_name, {}).get("planted_assoc@10", []))
    slot_gain = ((fusion["planted_assoc@10"] - e1["fusion_no_serendipity"]["planted_assoc@10"])
                 / e1["fusion_no_serendipity"]["planted_assoc@10"]) if e1["fusion_no_serendipity"]["planted_assoc@10"] else float("inf")
    add("C3", "惊喜度：跨流派关联命中率（预埋关联），相对最好内容层", f"{fusion['planted_assoc@10']} (+{gain:.0%})",
        f"≥ 1 + {c['serendipity_gain_vs_best_content']}，且相关性不下降",
        gain >= c["serendipity_gain_vs_best_content"] and fusion["p@10"] >= best_single,
        f"内容层最好({content_name}) {content_best}；随机 {e1['random']['planted_assoc@10']}；"
        f"关闭惊喜位后 {e1['fusion_no_serendipity']['planted_assoc@10']}（惊喜位贡献 +{slot_gain:.0%}）；"
        f"融合 − 内容层 = {d3:+.4f}，配对 95% 区间 {ci3}"
        + ("（区间含 0：差异不显著，样本量不足以支持结论）" if ci3[0] <= 0 <= ci3[1] else "（区间不含 0）"))

    e3 = r["e3_convergence"]
    allo, strict = e3["all_signals"], e3["explicit_strict"]
    rise = allo["summary"]["last"]["cos_pref_taste"] - allo["summary"]["first"]["cos_pref_taste"]
    add("C4a", "收敛：全部信号下 cos(偏好, 真实口味) 末 3 步 − 首 3 步", round(rise, 4), "> 0（可观测上升）", rise > 0)
    add("C4b", "收敛：末值 全部信号 > 仅显式", f"{allo['summary']['last']['cos_pref_taste']} vs {strict['summary']['last']['cos_pref_taste']}",
        "全部信号 > 仅显式", allo["summary"]["last"]["cos_pref_taste"] > strict["summary"]["last"]["cos_pref_taste"])
    add("C4c", "收敛：推荐列表与偏好向量的相关度（末 3 步 − 首 3 步）",
        round(allo["summary"]["last"]["cos_list_pref"] - allo["summary"]["first"]["cos_list_pref"], 4), "> 0（可观测上升）",
        allo["summary"]["last"]["cos_list_pref"] > allo["summary"]["first"]["cos_list_pref"])
    add("C4d", "收敛：偏好向量质量曲线下面积 全部信号 > 仅显式",
        f"{allo['summary']['auc']['cos_pref_taste']} vs {strict['summary']['auc']['cos_pref_taste']}",
        "全部信号 > 仅显式", allo["summary"]["auc"]["cos_pref_taste"] > strict["summary"]["auc"]["cos_pref_taste"])
    add("C4e", "收敛：累计召回（留出播放）末值 全部信号 > 仅显式",
        f"{allo['summary']['last']['cum_recall']} vs {strict['summary']['last']['cum_recall']}",
        "全部信号 > 仅显式", allo["summary"]["last"]["cum_recall"] > strict["summary"]["last"]["cum_recall"])

    cw = r["e7_cold_vs_warm"]
    add("C5", "冷启动：仅单首种子 P@10 / 暖启动 P@10", f"{cw['cold_over_warm']}（{cw['cold_seed']} / {cw['warm']}）",
        f"≥ {c['cold_start_warm_ratio']}，且 > 热度榜 {cw['popularity']}",
        cw["cold_over_warm"] >= c["cold_start_warm_ratio"] and cw["cold_seed"] > cw["popularity"],
        f"种子歌本身落在用户偏好子流派的比例 {cw['share_seed_in_favorites']}：这些用户的冷启动 P@10 = "
        f"{cw['cold_seed_in_favorites']}，其余 = {cw['cold_seed_outside']}。同一批种子歌的“与种子相关”P@10 = "
        f"{fusion['p@10']}（E1），随机 {e1['random']['p@10']}；{cw['label']}")

    st = r["e4_stability"]
    off, on = st["exploration_off"], st["exploration_default"]
    add("C6a", "稳定性：关闭探索时重复请求完全一致", off["mean_jaccard"], "= 1.0", abs(off["mean_jaccard"] - 1.0) < 1e-6)
    add("C6b", "稳定性：默认探索下多次请求的平均 Jaccard", on["mean_jaccard"],
        f"∈ [{c['min_stability_jaccard']}, {c['max_stability_jaccard']}]（不剧烈跳变，也不完全一样）",
        c["min_stability_jaccard"] <= on["mean_jaccard"] <= c["max_stability_jaccard"])
    add("C6c", "稳定性：开探索后的相关性下降", f"{on['relevance_drop_vs_off']:.1%}", f"≤ {c['max_stability_relevance_drop']:.0%}",
        on["relevance_drop_vs_off"] <= c["max_stability_relevance_drop"])
    return rows


def run_all(cfg: Config, quick: bool = False, force: bool = False) -> Dict[str, Any]:
    """跑完整评测。quick=True 时缩小样本，用于冒烟测试（结果不能用于验收）。"""
    if quick:
        for key, value in (("n_seeds", 40), ("n_val_seeds", 24), ("n_users", 30), ("n_conv_users", 12),
                           ("n_weight_users", 8), ("n_stability_seeds", 6), ("conv_steps", 10)):
            cfg = cfg.override(f"eval.{key}", value)
        cfg = cfg.override("eval.weight_grid", [0.1, 0.35, 0.7])
        cfg = cfg.override("eval.cf_grid", {"weighting": ["binary", "count"], "shrink": [0, 4], "top_k": [20, 0]})
        cfg = cfg.override("eval.exploration_grid", [0.0, 0.1, 0.2])
    t_start = time.time()
    timing: Dict[str, float] = {}
    bench = Bench(cfg, force)
    eng = bench.engine
    val_seeds = bench.sample(int(cfg.get("eval.n_val_seeds")), eng.catalog.ids(), "val")
    seeds = bench.sample(int(cfg.get("eval.n_seeds")), eng.catalog.ids(), "test", exclude=val_seeds)
    users_all = sorted(bench.test.keys())
    users = bench.sample(int(cfg.get("eval.n_users")), users_all, "users")
    now = max(float(e["ts"]) for e in bench.train)

    def timed(key: str, fn):
        t = time.time()
        value = fn()
        timing[key] = round(time.time() - t, 1)
        return value

    cf_selection = timed("cf_selection", lambda: bench.select_cf(val_seeds))
    # 协同层超参与融合权重都由验证种子决定；测试种子不参与任何选择
    selection = timed("weight_selection", lambda: bench.select_weights(val_seeds))
    # 融合权重由验证种子决定；测试种子不参与选择
    cfg = cfg.override("rec.layer_weights", selection["weights"])
    bench.cfg = eng.cfg = cfg
    weights = selection["weights"]
    steps = int(cfg.get("eval.conv_steps", 30))
    conv_users = bench.sample(int(cfg.get("eval.n_conv_users")), users_all, "conv")
    weight_users = bench.sample(int(cfg.get("eval.n_weight_users")), users_all, "weights")

    eps, all_cfg = weights_epsilon(cfg), arm_config(cfg, "all_signals")
    hi_cfg = cfg.override("eval.sim.p_source_error", 0.30)      # 高音源失败率场景：30% 的播放加载失败
    e3 = timed("e3_convergence", lambda: {
        "explicit_strict": bench.run_convergence(conv_users, steps, eps, arm_config(cfg, "explicit_strict")),
        "explicit_manual": bench.run_convergence(conv_users, steps, eps, arm_config(cfg, "explicit_manual")),
        "all_signals": bench.run_convergence(conv_users, steps, eps, all_cfg),
        "all_signals_no_noise_filter": bench.run_convergence(conv_users, steps, eps, all_cfg, naive_noise=True),
        "hi_fail_all_signals": bench.run_convergence(conv_users, steps, eps, arm_config(hi_cfg, "all_signals"), sim_cfg=hi_cfg),
        "hi_fail_no_noise_filter": bench.run_convergence(conv_users, steps, eps, arm_config(hi_cfg, "all_signals"),
                                                        naive_noise=True, sim_cfg=hi_cfg),
    })
    # 口味漂移场景：每步间隔 12 小时、中途换口味——用来检验时间衰减与探索因子的作用
    no_decay_cfg = cfg.override("session.half_life_days", 1e9)
    # (名称, 信号配置, 探索系数, 每步间隔)
    drift_variants = [
        ("default", all_cfg, eps, 12 * 3600.0),                 # 常听用户：每 12 小时一次，共约 15 天
        ("no_decay", no_decay_cfg, eps, 12 * 3600.0),
        ("exploration_off", all_cfg, 0.0, 12 * 3600.0),
        ("exploration_high", all_cfg, 0.2, 12 * 3600.0),
        ("lowfreq_default", all_cfg, eps, 3 * 86400.0),         # 低频用户：每 3 天一次，共约 90 天
        ("lowfreq_no_decay", no_decay_cfg, eps, 3 * 86400.0),
    ]
    e5b = timed("e5b_taste_drift", lambda: {
        name: bench.run_convergence(weight_users, steps, e, c, step_seconds=gap, drift=True)
        for name, c, e, gap in drift_variants})
    profiles = cfg.get("eval.weight_profiles", {})
    variants: List[Tuple[str, Config, float]] = [(name, cfg.override("signals.weights", {**cfg.get("signals.weights", {}), **prof}), weights_epsilon(cfg))
                                               for name, prof in profiles.items()]
    variants.append(("no_saturation", cfg.override("session.saturation", {"track": 1e9, "artist": 1e9, "genre": 1e9}), weights_epsilon(cfg)))
    variants.append(("no_decay", cfg.override("session.half_life_days", 1e9), weights_epsilon(cfg)))
    e5 = timed("e5_weight_profiles", lambda: run_profile_grid(bench, weight_users, steps, variants))

    eps_grid = cfg.get("eval.exploration_grid", [])
    e6 = timed("e6_exploration", lambda: run_profile_grid(bench, weight_users, steps, [(f"eps={e:g}", arm_config(cfg, "all_signals"), float(e)) for e in eps_grid]))

    results: Dict[str, Any] = {
        "meta": {
            "quick": quick, "dataset": {k: cfg.get(f"dataset.{k}") for k in ("seed", "dim", "n_artists", "n_tracks", "n_users", "temperature")},
            "catalog": {"n_tracks": len(eng.catalog), "n_genres": eng.catalog.meta.get("n_genres"),
                        "n_subgenres": eng.catalog.meta.get("n_subgenres"), "audio_coverage": len(eng.catalog.audio),
                        "tagged": sum(1 for t in eng.catalog.tracks.values() if t.tags),
                        "train_interactions": len(bench.train)},
            "layers": eng.describe(), "timing_seconds": timing,
            "n_test_seeds": len(seeds), "n_val_seeds": len(val_seeds), "n_users": len(users),
            "n_conv_users": len(conv_users), "n_weight_users": len(weight_users), "steps": steps,
        },
        "cf_selection": cf_selection,
        "weight_selection": selection,
        "e8_hetrec": timed("e8_hetrec", lambda: _hetrec(cfg, quick)),
        "e3_convergence": e3, "e5_weight_profiles": e5, "e5b_taste_drift": e5b, "e6_exploration": e6,
        "e1_cold_start": timed("e1_cold_start", lambda: bench.exp_cold_start(seeds, weights)),
        "e2_personalized": timed("e2_personalized", lambda: bench.exp_personalized(users, now)),
        "e4_stability": timed("e4_stability", lambda: bench.exp_stability(
            bench.sample(int(cfg.get("eval.n_stability_seeds")), seeds, "stab"), int(cfg.get("eval.stability_runs", 10)))),
        "e7_cold_vs_warm": timed("e7_cold_vs_warm", lambda: bench.exp_cold_vs_warm(users, now)),
    }
    results["meta"]["total_seconds"] = round(time.time() - t_start, 1)
    results["verdict"] = verdict(cfg, results)
    results["all_pass"] = all(row["pass"] for row in results["verdict"])
    return results


def _hetrec(cfg: Config, quick: bool) -> Dict[str, Any]:
    """真实公开数据对照：已下载才跑，未下载如实记录“不可用”，不让评测因缺网失败。"""
    from . import hetrec

    if not (cfg.path("paths.data_dir") / "hetrec2011-lastfm-2k" / "artists.dat").exists():
        return {"available": False, "reason": "未下载 HetRec 数据集（运行 lxrec fetch-hetrec）"}
    sizes = {"n_val_users": 30, "n_test_users": 60} if quick else {}
    return hetrec.try_evaluate(cfg, cfg.path("paths.data_dir"), **sizes)


def weights_epsilon(cfg: Config) -> float:
    return float(cfg.get("rec.exploration.epsilon", 0.1))
