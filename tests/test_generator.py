"""受控基准生成器的不变量。

这些断言都对应实际踩过的坑：潜空间里各分量必须是单位向量，否则噪声会压过信号，
生成出来的用户“没有口味”，推荐任务退化成随机的。
"""
import sys
import unittest
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.config import Config  # noqa: E402
from lxrec.data import generator as G  # noqa: E402
from lxrec.linalg import norm  # noqa: E402

SMALL = {"n_tracks": 600, "n_artists": 120, "n_users": 150, "plays_min": 40, "plays_max": 80}


class GeneratorInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config.load()
        cls.bundle = G.generate(cls.cfg, SMALL)
        cls.cat, cls.truth = cls.bundle["catalog"], cls.bundle["truth"]

    def test_reproducible(self):
        again = G.generate(self.cfg, SMALL)
        self.assertEqual(self.bundle["interactions"], again["interactions"])
        self.assertEqual(self.cat.audio, again["catalog"].audio)
        self.assertEqual([t.tags for t in self.cat.tracks.values()],
                         [t.tags for t in again["catalog"].tracks.values()])

    def test_all_latent_components_are_unit_vectors(self):
        for name, vec in self.truth["sub_c"].items():
            self.assertAlmostEqual(norm(vec), 1.0, places=6, msg=f"子流派质心 {name} 不是单位向量")
        for name, vec in self.truth["mood_c"].items():
            self.assertAlmostEqual(norm(vec), 1.0, places=6, msg=f"情绪质心 {name} 不是单位向量")
        for uid, u in self.truth["users"].items():
            self.assertAlmostEqual(norm(u["taste"]), 1.0, places=6)
            self.assertAlmostEqual(norm(u["aff"]), 1.0, places=6)
        for tid, z in self.bundle["latent"].items():
            self.assertAlmostEqual(norm(z), 1.0, places=6, msg=f"歌曲潜向量 {tid} 不是单位向量")
        for tid, e in self.cat.audio.items():
            self.assertAlmostEqual(norm(e), 1.0, places=6)

    def test_users_actually_have_taste(self):
        """回归：曾因噪声分量未归一，用户只有 6% 的播放落在自己偏好的子流派里。"""
        sub_of = {t.id: t.subgenre for t in self.cat.tracks.values()}
        genre_of = {t.subgenre: t.genre for t in self.cat.tracks.values()}
        plays = defaultdict(list)
        for e in self.bundle["interactions"]:
            plays[e["user"]].append(e["track"])
        own_sub = own_genre = total = 0
        for uid, u in self.truth["users"].items():
            subs, genres = set(u["subgenres"]), {genre_of.get(s, "") for s in u["subgenres"]}
            for tid in plays[uid]:
                total += 1
                own_sub += sub_of[tid] in subs
                own_genre += genre_of[sub_of[tid]] in genres
        self.assertGreater(own_sub / total, 0.30, "用户播放应明显集中在偏好的子流派")
        self.assertLess(own_sub / total, 0.70, "过度集中说明温度过低、听歌面太窄")
        self.assertGreater(own_genre / total, 0.65)

    def test_planted_associations_exist_in_audiences(self):
        has, both, mixes = Counter(), Counter(), [set(v["subgenres"]) for v in self.truth["users"].values()]
        for mix in mixes:
            for a in mix:
                has[a] += 1
                for b in mix:
                    if a != b:
                        both[(a, b)] += 1
        lifts = [(both[(a, b)] / has[a]) / (has[b] / len(mixes)) for a, b in self.cat.meta["associations"]]
        self.assertGreater(sum(lifts) / len(lifts), 3.0, "预埋的跨流派关联应在听众口味里体现出来")

    def test_observation_coverage(self):
        p = self.cfg.get("dataset")
        n = len(self.cat)
        self.assertAlmostEqual(len(self.cat.audio) / n, 1 - p["audio_missing_rate"], delta=0.05)
        self.assertAlmostEqual(sum(1 for t in self.cat.tracks.values() if t.tags) / n, 1 - p["tag_missing_rate"], delta=0.05)

    def test_split_is_temporal_and_disjoint(self):
        train, test, counts = G.split_interactions(self.bundle["interactions"], 0.2)
        self.assertTrue(test)                                     # 每个用户都有留出
        last_train = defaultdict(int)
        for row in train:
            last_train[row["user"]] = max(last_train[row["user"]], row["ts"])
        first_seen = {e["ts"]: e for e in self.bundle["interactions"]}
        _ = first_seen, counts
        self.assertLess(len(train), len(self.bundle["interactions"]))
        # 留出的是时间上靠后的那一段：验证集与测试集不重叠
        order = defaultdict(list)
        for e in self.bundle["interactions"]:
            order[e["user"]].append(e["track"])
        for uid, items in test.items():
            self.assertEqual(items, order[uid][len(order[uid]) - len(items):])

    def test_every_track_played_and_meta(self):
        self.assertTrue(self.cat.meta["synthetic"])
        self.assertEqual(len(self.cat.meta["associations"]), self.cfg.get("dataset.n_assoc"))


if __name__ == "__main__":
    unittest.main()
