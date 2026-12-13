"""推荐引擎：融合、过滤重排、协同层、标签层、稳定性与探索位。全部用内存里的小数据集，不读写 data/。"""
import itertools
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.data import generator as G  # noqa: E402
from lxrec.linalg import dot  # noqa: E402
from lxrec.rec.cf_layer import CFLayer  # noqa: E402
from lxrec.rec.engine import Engine  # noqa: E402
from lxrec.rec.fusion import fuse  # noqa: E402
from lxrec.rec.rerank import RecContext, mmr_select, rerank  # noqa: E402
from lxrec.rec.tag_layer import TagLayer  # noqa: E402

SMALL = {"n_tracks": 400, "n_artists": 90, "n_users": 120, "plays_min": 40, "plays_max": 80}


def cf_cfg(**over):
    """协同层测试用配置：默认不做收缩、不截断。"""
    cfg = Config.load().override("rec.cf.shrink", 0).override("rec.cf.top_k", 0)
    for key, value in over.items():
        cfg = cfg.override(key, value)
    return cfg


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config.load()
        bundle = G.generate(cls.cfg, SMALL)
        cls.cat = bundle["catalog"]
        cls.train, _test, _ = G.split_interactions(bundle["interactions"], 0.2)
        cls.eng = Engine.build(cls.cat, cls.cfg, cls.train)
        cls.seed = next(t.id for t in cls.cat.tracks.values() if t.tags and t.id in cls.cat.audio)


# ---------------------------------------------------------------- 融合
class Fusion(unittest.TestCase):
    def test_weights_renormalize_when_layer_missing(self):
        scores = {"audio": {"a": 1.0, "b": 0.0}, "cf": {"a": 0.0, "b": 1.0}}
        fused, parts = fuse(scores, {"audio": 0.2, "tag": 0.8, "cf": 0.2})      # 标签层没有分数
        self.assertAlmostEqual(fused["a"], 0.5)                              # 剩下两层各占一半
        self.assertAlmostEqual(fused["b"], 0.5)
        self.assertEqual(set(parts["a"]), {"audio", "cf"})                   # 缺失的层不出现在贡献里

    def test_popularity_budget(self):
        pop = {"a": 1.0, "b": 0.0}
        fused, parts = fuse({"audio": {"a": 0.0, "b": 1.0}}, {"audio": 1.0}, pop, pop_weight=0.1)
        self.assertAlmostEqual(fused["a"], 0.1)
        self.assertAlmostEqual(fused["b"], 0.9)
        self.assertAlmostEqual(parts["a"]["popularity"], 0.1)

    def test_no_layers_falls_back_to_popularity(self):
        fused, parts = fuse({"audio": {}}, {"audio": 1.0}, {"a": 0.7, "b": 0.3})
        self.assertEqual(fused, {"a": 0.7, "b": 0.3})
        self.assertEqual(parts, {})

    def test_contributions_sum_to_score(self):
        scores = {"audio": {"a": 0.8, "b": 0.2}, "tag": {"a": 0.3, "b": 0.9}}
        fused, parts = fuse(scores, {"audio": 0.5, "tag": 0.5})
        for tid in ("a", "b"):
            self.assertAlmostEqual(sum(parts[tid].values()), fused[tid])


# ---------------------------------------------------------------- 引擎行为
class EngineBehaviour(Base):
    def test_similar_excludes_seed_and_respects_artist_cap(self):
        recs = self.eng.similar(self.seed, n=10, epsilon=0.0)
        self.assertEqual(len(recs), 10)
        self.assertNotIn(self.seed, [r.track_id for r in recs])
        per_artist = {}
        for r in recs:
            aid = self.cat.get(r.track_id).artist_id
            per_artist[aid] = per_artist.get(aid, 0) + 1
        self.assertLessEqual(max(per_artist.values()), self.cfg.get("rec.same_artist_max"))
        self.assertEqual([r.rank for r in recs], list(range(1, 11)))            # rank_position 连续

    def test_layers_can_be_switched(self):
        recs = self.eng.similar(self.seed, n=8, layers=["tag"], epsilon=0.0)
        self.assertTrue(recs)
        self.assertTrue(all(r.strategy_id == "fusion[tag]" for r in recs))
        self.assertTrue(all(set(r.parts) == {"tag", "popularity"} for r in recs))

    def test_popularity_baseline_ranks_most_popular_first(self):
        top = max(self.cat.tracks.values(), key=lambda t: t.popularity).id
        recs = self.eng.popularity_only(5)
        self.assertEqual(recs[0].track_id, top)
        self.assertEqual(recs[0].strategy_id, "popularity")

    def test_random_baseline_never_returns_seed(self):
        for _ in range(5):
            ids = [r.track_id for r in self.eng.random(10, rng=random.Random(1), exclude=[self.seed])]
            self.assertNotIn(self.seed, ids)
            self.assertEqual(len(set(ids)), len(ids))                        # 不重复

    def test_degraded_audio_layer_is_flagged(self):
        empty = Catalog({tid: t for tid, t in list(self.cat.tracks.items())[:50]})   # 没有任何音频 embedding
        eng = Engine.build(empty, self.cfg, None)
        self.assertTrue(eng.audio.degraded)
        self.assertIn("退化", eng.audio.reason)
        self.assertEqual(eng.audio.provider, "tag-hash")
        self.assertTrue(eng.similar(next(iter(empty.tracks)), n=5))              # 降级后仍然可用

    def test_explain_gives_layer_contributions(self):
        q = self.eng.query_from_track(self.seed)
        rows = self.eng.explain(q, self.eng.similar(self.seed, n=5, epsilon=0.0))
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertTrue(row["title"] and row["singer"])
            self.assertIn(row["recommend_source"], ("similar", "explore"))
            self.assertTrue(row["strategy_id"])
            self.assertIsInstance(row["reasons"], list)
            self.assertTrue(row["reasons"], "每条推荐都应有可读的理由")


# ---------------------------------------------------------------- 稳定性与探索
class StabilityAndExploration(Base):
    """需求：同一输入多次请求不应剧烈跳变，也不能每次都完全一样（可控探索）。"""

    def test_exploration_off_is_exactly_reproducible(self):
        lists = [[r.track_id for r in self.eng.similar(self.seed, n=10, rng=random.Random(i), epsilon=0.0)]
                 for i in range(8)]
        self.assertTrue(all(lst == lists[0] for lst in lists))

    def test_exploration_on_varies_but_not_wildly(self):
        seeds = [t.id for t in list(self.cat.tracks.values())[:12] if t.id in self.cat.audio]
        jaccards = []
        for s in seeds:
            lists = [[r.track_id for r in self.eng.similar(s, n=10, rng=random.Random(i))] for i in range(8)]
            for a, b in itertools.combinations(lists, 2):
                jaccards.append(len(set(a) & set(b)) / len(set(a) | set(b)))
        mean = sum(jaccards) / len(jaccards)
        self.assertLess(mean, 1.0, "开启探索后不应每次都完全一样")
        self.assertGreater(mean, 0.5, "开启探索后不应剧烈跳变")

    def test_serendipity_slot_can_be_disabled(self):
        """回归：ratio=0 时惊喜位配额必须是 0（曾因 max(…, 1) 强制留了一个名额，导致消融对照无效）。"""
        seeds = [t.id for t in list(self.cat.tracks.values())[:40]]
        self.eng.cfg = self.cfg
        seen_on = any(r.strategy_id.startswith("serendipity")
                      for s in seeds for r in self.eng.similar(s, n=10, rng=random.Random(1)))
        self.eng.cfg = self.cfg.override("rec.serendipity.ratio", 0.0)
        seen_off = any(r.strategy_id.startswith("serendipity")
                       for s in seeds for r in self.eng.similar(s, n=10, rng=random.Random(1)))
        self.eng.cfg = self.cfg
        self.assertTrue(seen_on, "默认配置下应出现惊喜位")
        self.assertFalse(seen_off, "关闭后不应再出现惊喜位")

    def test_exploration_sources_are_labelled(self):
        recs = self.eng.similar(self.seed, n=20, rng=random.Random(3))
        explore = [r for r in recs if r.recommend_source == "explore"]
        self.assertTrue(explore)
        for r in explore:
            self.assertTrue(r.strategy_id.startswith(("serendipity", "explore")))
        for r in recs:
            if r.recommend_source == "similar":
                self.assertTrue(r.strategy_id.startswith("fusion"))


# ---------------------------------------------------------------- 过滤
class ContextFiltering(Base):
    """负反馈降权 / 硬排除 / 最近听过降权 / 曝光微调。

    比较分数时把整个候选池都要回来（n = rec.candidate_pool）：被降权的歌往往直接跌出 Top-10，
    只看 Top-10 会以为“没生效”。分数不受重排影响，重排只决定顺序。
    """

    def setUp(self):
        self.q = self.eng.query_from_track(self.seed)
        self.pool = int(self.cfg.get("rec.candidate_pool"))
        self.base = self.scores_with(RecContext())
        self.victim = max(self.base, key=self.base.get)                 # 最靠前的那首：降权后最该掉下去
        ranked = sorted(self.base, key=self.base.get, reverse=True)
        self.bystander = ranked[len(ranked) // 2]                        # 池子中段、没被标记的歌：分数不应变化

    def scores_with(self, ctx, n=None):
        n = self.pool if n is None else n
        return {r.track_id: r.score for r in self.eng.recommend(self.q, n=n, ctx=ctx, rng=random.Random(1), epsilon=0.0)}

    def assert_bystander_untouched(self, got):
        self.assertEqual(got[self.bystander], self.base[self.bystander])

    def test_full_pool_contains_everyone(self):
        self.assertGreater(len(self.base), 10)                          # 前提：池子远大于 10，降权后仍在池内

    def test_hard_excluded_is_removed(self):
        got = self.scores_with(RecContext(hard_excluded={self.victim}))
        self.assertNotIn(self.victim, got)
        self.assertEqual(len(got), len(self.base))                    # 下一名候选补上，列表仍然是满的
        self.assert_bystander_untouched(got)

    def test_soft_penalty_lowers_score(self):
        got = self.scores_with(RecContext(soft_penalty={self.victim: 0.5}))
        self.assertAlmostEqual(got[self.victim], self.base[self.victim] * 0.5)     # 软排除 0.5 = 分数减半
        self.assert_bystander_untouched(got)

    def test_skip_cooldown_temporarily_lowers_score_without_excluding(self):
        got = self.scores_with(RecContext(skip_cooldown={self.victim: 0.6}))
        self.assertAlmostEqual(got[self.victim], self.base[self.victim] * 0.4)     # 短期冷却 0.6 = 保留 40%，不硬剔除
        self.assert_bystander_untouched(got)

    def test_recent_play_is_down_weighted(self):
        factor = float(self.cfg.get("rec.recent_play_penalty"))
        got = self.scores_with(RecContext(recent_plays={self.victim: 1.0}))
        self.assertLess(factor, 1.0)
        self.assertAlmostEqual(got[self.victim], self.base[self.victim] * factor)
        self.assert_bystander_untouched(got)

    def test_impression_only_tweaks_ranking(self):
        """曝光未播只做“档内”让位：分数确实往下调，但不会掉出分数相近的那一档，更不会埋掉。"""
        from lxrec.rec.rerank import press_toward_tier_floor as press

        floor = float(self.cfg.get("rec.impression_floor"))
        tol = float(self.cfg.get("rec.impression_tolerance"))
        self.assertLess(floor, 1.0 - 1e-9)                                # 只要是“微调”，就必须小于 1
        shown = dict.fromkeys(sorted(self.base, key=self.base.get, reverse=True)[:10], 2)   # 列表前 10（实际展示的）曝光过没播
        twice = self.scores_with(RecContext(impressions=shown))
        ten = self.scores_with(RecContext(impressions={tid: 10 for tid in shown}))
        for tid, before in self.base.items():
            if tid not in shown:
                continue
            self.assertIn(tid, twice)                                   # 只是微调：都还在列表里
            self.assertLess(twice[tid], before)                          # 往下调了
            self.assertAlmostEqual(twice[tid], press(before, floor, tol), places=6)
            self.assertGreaterEqual(twice[tid], before * (1 - tol) - 1e-9)   # 但仍留在原来的分数档里
            self.assertAlmostEqual(ten[tid], twice[tid])                 # 曝光几次不影响：只看有没有曝光过
        for tid, value in twice.items():                                # 没曝光过的不受影响
            if tid in self.base and tid not in shown:
                self.assertEqual(value, self.base[tid])

    def test_press_toward_tier_floor_stays_inside_the_tier(self):
        from lxrec.rec.rerank import press_toward_tier_floor as press

        tol = 0.10                                              # 档位是 0.9 的幂：… [0.729, 0.81) [0.81, 0.90) [0.90, 1.0)
        self.assertAlmostEqual(press(0.85, 1.0, tol), 0.85)               # factor=1：原样不动
        pressed = press(0.85, 0.0, tol)                                    # 完全让位：压到档底
        self.assertAlmostEqual(pressed, 0.9 ** 2, places=9)
        half = press(0.85, 0.5, tol)
        self.assertAlmostEqual(half, 0.9 ** 2 + 0.5 * (0.85 - 0.9 ** 2), places=9)
        self.assertTrue(pressed <= half <= 0.85)                           # 压多少都不会掉出档位
        self.assertAlmostEqual(press(0.89, 0.0, tol), press(0.82, 0.0, tol))   # 同档内都让位到档底：并列，先后由 track_id 定（见 rerank）
        self.assertEqual(press(0.0, 0.0, tol), 0.0)
        self.assertAlmostEqual(press(1.2, 0.0, tol), 0.9 ** -1, places=9)   # 超过 1 的分数（叠加热度）同样压到所在档的档底

    def test_artist_cap(self):
        counts = {}
        for tid in self.scores_with(RecContext(), n=10):
            aid = self.cat.get(tid).artist_id
            counts[aid] = counts.get(aid, 0) + 1
        self.assertLessEqual(max(counts.values()), self.cfg.get("rec.same_artist_max"))


# ---------------------------------------------------------------- 惰性 MMR 与精确贪心等价
def eager_mmr(order, scores, vectors, catalog, lam, artist_max, max_consecutive, n):
    """每一步对所有剩余候选全量重算的 MMR（慢，但定义最直接）。"""
    unit = {t: [x / (sum(y * y for y in vectors[t]) ** 0.5) for x in vectors[t]] for t in order}
    counts, max_sim, selected, remaining = {}, {t: 0.0 for t in order}, [], list(order)
    while remaining and len(selected) < n:
        last = catalog.get(selected[-1]).artist_id if selected else None
        pick, best = None, None
        for tid in remaining:
            artist = catalog.get(tid).artist_id
            if counts.get(artist, 0) >= artist_max:
                continue
            if artist == last and max_consecutive < 2 and len(remaining) > 1:
                continue
            util = lam * scores[tid] - (1 - lam) * max_sim[tid]
            if pick is None or util > best:
                pick, best = tid, util
        if pick is None:
            pick = remaining[0]
        selected.append(pick)
        remaining.remove(pick)
        artist = catalog.get(pick).artist_id
        counts[artist] = counts.get(artist, 0) + 1
        pv = unit.get(pick)
        if pv:
            for tid in remaining:
                v = unit.get(tid)
                if v:
                    max_sim[tid] = max(max_sim[tid], dot(pv, v))
    return selected


class LazyMMR(unittest.TestCase):
    def test_lazy_mmr_equals_exact_greedy(self):
        rng = random.Random(7)
        cat = Catalog({f"t{i}": Track(id=f"t{i}", title=str(i), artist_id=f"a{i % 4}", artist_name="x")
                       for i in range(40)})
        scores = {tid: rng.random() for tid in cat.tracks}
        vectors = {tid: [rng.random() for _ in range(6)] for tid in cat.tracks}
        for n in (5, 10, 20):
            order = sorted(scores, key=lambda t: -scores[t])
            self.assertEqual(mmr_select(order, scores, vectors, cat, 0.7, 2, 1, n),
                             eager_mmr(order, scores, vectors, cat, 0.7, 2, 1, n), msg=f"n={n}")


# ---------------------------------------------------------------- 协同层
class CFLayerTests(unittest.TestCase):
    @staticmethod
    def toy():
        # u1: a,b   u2: a,b,c   u3: c,d
        rows = [{"user": "u1", "track": "a"}, {"user": "u1", "track": "b"},
                {"user": "u2", "track": "a"}, {"user": "u2", "track": "b"}, {"user": "u2", "track": "c"},
                {"user": "u3", "track": "c"}, {"user": "u3", "track": "d"}]
        return CFLayer.build(rows, cf_cfg())

    def test_listener_cosine(self):
        cf = self.toy()
        self.assertAlmostEqual(cf.neighbors["a"]["b"], 1.0)                      # 听众完全重合
        self.assertAlmostEqual(cf.neighbors["a"]["c"], 0.5)                     # a、c 各 2 个听众、共用 u2 → 1/√(2·2)

    def test_significance_shrink(self):
        cf = self.toy().configure(1.0, 0)
        self.assertAlmostEqual(cf.neighbors["a"]["c"], 0.5 * 0.5)              # 只共现 1 个听众 → ×1/(1+1)
        self.assertAlmostEqual(cf.neighbors["a"]["b"], 1.0 * 2 / 3)              # 共现 2 个 → ×2/(2+1)

    def test_top_k_truncation(self):
        rows = [{"user": "u", "track": t} for t in "abcdef"]
        cf = CFLayer.build(rows, None)                                           # cfg=None → 默认 top_k=100
        self.assertEqual(len(cf.neighbors["a"]), 5)                              # 只有 5 个邻居，全部保留
        self.assertEqual(len(cf.configure(0, 3).neighbors["a"]), 3)             # 截断到 3

    def test_alias_shares_score_across_songs_of_same_artist(self):
        rows = [{"user": "u1", "track": "A"}, {"user": "u1", "track": "B"},
                {"user": "u2", "track": "B"}, {"user": "u2", "track": "C"}]
        alias = {"song1": "A", "song3": "B", "song4": "B"}
        cf = CFLayer.build(rows, cf_cfg(), alias)
        got = cf.scores([("song1", 1.0)])
        # A 的听众 {u1} ⊂ B 的听众 {u1,u2}：共听相似度 = 1/√(1·2)，B 的两首歌平分同一个分数
        expected = 1.0 / (2 ** 0.5)
        self.assertAlmostEqual(cf.neighbors["A"]["B"], expected)
        self.assertEqual(set(got), {"song3", "song4"})                       # 同一艺人的歌共享该艺人的分
        for value in got.values():
            self.assertAlmostEqual(value, expected)
        self.assertNotIn("song1", got)                                           # 种子自身不在结果里

    def test_count_weighting_uses_play_counts(self):
        rows = [{"user": "u1", "track": "a", "weight": 10}, {"user": "u1", "track": "b", "weight": 1},
                {"user": "u2", "track": "a", "weight": 1}, {"user": "u2", "track": "c", "weight": 10}]
        binary = CFLayer.build(rows, cf_cfg()).configure(0, 0, "binary").neighbors["a"]
        count = CFLayer.build(rows, cf_cfg()).configure(0, 0, "count").neighbors["a"]
        self.assertAlmostEqual(binary["b"], binary["c"])                          # 只看“听过没”：两者一样近
        self.assertGreater(count["b"], count["c"])                                 # 看播放次数：b 明显更近

    def test_query_sums_weighted_neighbours(self):
        cf = self.toy()
        # 同时喜欢 a 和 d：b 只与 a 相邻（1.0）；c 与 a 相邻 1/√(2·2)，与 d 相邻 1/√(2·1)
        got = cf.scores([("a", 1.0), ("d", 1.0)])
        self.assertAlmostEqual(got["b"], 1.0)
        self.assertAlmostEqual(got["c"], 0.5 + 0.5 ** 0.5, places=6)
        # 查询权重按倍数放大
        self.assertAlmostEqual(cf.scores([("a", 2.0)])["b"], 2.0)


# ---------------------------------------------------------------- 标签层
class TagLayerTests(unittest.TestCase):
    def test_basic_scores(self):
        layer = TagLayer({"x": ["rock", "guitar"], "y": ["jazz"], "z": []}, cf_cfg())
        self.assertEqual(layer.scores([]), {})
        self.assertEqual(layer.scores(["no-such-tag"]), {})
        self.assertGreater(layer.scores(["rock", "guitar"])["x"], 0.0)
        self.assertNotIn("y", layer.scores(["rock", "guitar"]))

    def test_graph_expansion_is_configurable(self):
        many = {str(i): ["rock", "guitar"] + (["fast"] if i % 2 else []) for i in range(12)}
        many["b"] = ["guitar"]                                                   # 只有 guitar，没有 rock
        off = TagLayer(many, cf_cfg(**{"rec.tag.expand_weight": 0.0})).scores(["rock"])
        on = TagLayer(many, cf_cfg(**{"rec.tag.expand_weight": 0.5})).scores(["rock"])
        self.assertEqual(off.get("b", 0.0), 0.0)                                  # 不扩展：查不到只带 guitar 的歌
        self.assertGreater(on["b"], 0.0)                                          # 一跳扩展：经共现图把它带出来


class RealModeFallbacks(unittest.TestCase):
    def test_popularity_without_data_falls_back_to_catalog_order(self):
        """真实模式刚导入的洛雪曲库没有热度（全是 0）：热度榜不能是空的，否则没有播放历史的用户什么推荐都拿不到。"""
        cat = Catalog({f"t{i}": Track(id=f"t{i}", title=str(i), artist_id=f"a{i}", artist_name="x") for i in range(5)})
        eng = Engine.build(cat, Config.load(), None)
        self.assertEqual(eng.popularity, {})
        recs = eng.popularity_only(3)
        self.assertEqual([r.track_id for r in recs], ["t0", "t1", "t2"])
        self.assertEqual({r.strategy_id for r in recs}, {"popularity"})

    def test_artist_tag_fallback_is_off_by_default_and_on_when_asked(self):
        cat = Catalog({"a1": Track(id="a1", title="x", artist_id="ar", artist_name="周杰伦", tags=[]),
                       "a2": Track(id="a2", title="y", artist_id="ar", artist_name="周杰伦", tags=[]),
                       "b": Track(id="b", title="z", artist_id="other", artist_name="别人", tags=[])})
        self.assertEqual(Engine.build(cat, Config.load(), None).tag.scores(["周杰伦"]), {})      # 默认不开：评测不受影响
        on = Engine.build(cat, Config.load().override("rec.tag_artist_fallback", True), None)
        got = on.tag.scores(["艺人:周杰伦"])
        self.assertGreater(got["a2"], 0.0)
        self.assertNotIn("b", got)


class SubgenreGraph(Base):
    def test_related_subgenres_are_cross_genre_and_sorted(self):
        genre_of = {t.subgenre: t.genre for t in self.cat.tracks.values()}
        graph = self.eng.subgenre_graph()
        self.assertTrue(graph)
        for sub, related in graph.items():
            zs = [z for _, z in related]
            self.assertEqual(zs, sorted(zs, reverse=True))
            for other, _z in related:
                self.assertNotEqual(genre_of[other], genre_of[sub])             # 只跨流派


class RerankUnitTest(unittest.TestCase):
    def test_rerank_never_returns_more_than_available(self):
        cat = Catalog({f"t{i}": Track(id=f"t{i}", title=str(i), artist_id=f"a{i}", artist_name="x") for i in range(5)})
        out = rerank(cat, {f"t{i}": i / 10 for i in range(5)}, 10, Config.load(), None, None, random.Random(1))
        self.assertEqual(len(out), 5)
        self.assertEqual(out[0].rank, 1)


if __name__ == "__main__":
    unittest.main()
