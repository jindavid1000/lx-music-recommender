"""评测框架：指标、标签、对照臂、闭环仿真的冒烟测试。全部用内存里的小数据集。"""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.config import Config  # noqa: E402
from lxrec.data import generator as G  # noqa: E402
from lxrec.eval import benchmark as B  # noqa: E402
from lxrec.eval import hetrec, report  # noqa: E402
from lxrec.eval import metrics as M  # noqa: E402

SMALL = {"n_tracks": 400, "n_artists": 90, "n_users": 120, "plays_min": 40, "plays_max": 80}


class Metrics(unittest.TestCase):
    def test_basics(self):
        self.assertAlmostEqual(M.precision([True, False, True, True]), 0.75)
        self.assertEqual(M.precision([]), 0.0)
        self.assertAlmostEqual(M.jaccard("abc", "abd"), 2 / 4)
        self.assertEqual(M.jaccard([], []), 1.0)
        self.assertAlmostEqual(M.mean_pairwise_jaccard([["a"], ["a"]]), 1.0)
        self.assertAlmostEqual(M.mean_pairwise_jaccard([["a"], ["b"]]), 0.0)
        self.assertEqual(M.mean_pairwise_jaccard([["a"]]), 1.0)

    def test_auc_prefers_earlier_and_higher(self):
        self.assertAlmostEqual(M.auc([0, 1]), 0.5)
        self.assertGreater(M.auc([1, 1, 1]), M.auc([0, 1, 1]))
        self.assertAlmostEqual(M.auc([0.5]), 0.5)

    def test_diversity(self):
        from lxrec.catalog import Catalog, Track

        cat = Catalog({f"t{i}": Track(id=f"t{i}", title=str(i), artist_id=f"a{i // 2}", artist_name="x",
                                       subgenre=f"s{i % 3}", genre="g") for i in range(8)})
        self.assertAlmostEqual(M.artist_diversity(["t0", "t1", "t2", "t3"], cat), 0.5)     # 两两同艺人
        self.assertEqual(M.subgenre_count(["t0", "t1", "t2", "t3"], cat), 3)
        self.assertEqual(M.max_per_artist(["t0", "t1", "t2", "t3"], cat), 2)
        self.assertAlmostEqual(M.top_subgenre_share(["t0", "t3", "t6", "t1"], cat), 0.75)   # s0 占 3/4

    def test_bootstrap_intervals(self):
        ci = M.bootstrap_ci([1.0] * 50)
        self.assertEqual(ci, (1.0, 1.0))
        diff, interval = M.paired_diff_ci([0.9] * 60, [0.3] * 60)
        self.assertAlmostEqual(diff, 0.6, places=3)
        self.assertGreater(interval[0], 0.0)                         # 区间不含 0：差异显著
        flat = M.paired_diff_ci([0.5, 0.6] * 30, [0.6, 0.5] * 30)
        self.assertLess(flat[1][0], 0.0)                             # 区间含 0：不显著
        self.assertGreater(flat[1][1], 0.0)


class LabelsAndArms(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config.load()
        cls.bench = B.Bench.from_bundle(cls.cfg, G.generate(cls.cfg, SMALL))

    def test_labels_follow_the_rule(self):
        cat, labels = self.bench.catalog, self.bench.labels
        tracks = list(cat.tracks.values())
        x = tracks[0]
        same_sub = next(t for t in tracks if t.id != x.id and t.subgenre == x.subgenre)
        other = next(t for t in tracks if t.subgenre != x.subgenre and not (t.genre == x.genre and t.mood == x.mood))
        self.assertTrue(labels.relevant(x.id, same_sub.id))
        self.assertFalse(labels.relevant(x.id, other.id))
        self.assertTrue(labels.same_genre(x.id, same_sub.id))
        cross = labels.cross_associated(x.id, other.id)
        self.assertIn(cross, (True, False))
        self.assertFalse(labels.cross_associated(x.id, same_sub.id))       # 同流派不算跨流派

    def test_arm_config_only_touches_weights(self):
        cfg = self.cfg
        strict = B.arm_config(cfg, "explicit_strict")
        for name in cfg.get("signals.implicit_signals"):
            self.assertEqual(strict.get(f"signals.weights.{name}"), 0.0)
        self.assertEqual(strict.get("signals.weights.manual_play"), 0.0)
        self.assertEqual(strict.get("signals.weights.like"), cfg.get("signals.weights.like"))
        self.assertEqual(strict.get("session.half_life_days"), cfg.get("session.half_life_days"))
        manual = B.arm_config(cfg, "explicit_manual")
        self.assertEqual(manual.get("signals.weights.manual_play"), cfg.get("signals.weights.manual_play"))
        self.assertEqual(manual.get("signals.weights.listen_complete"), 0.0)
        self.assertEqual(B.arm_config(cfg, "all_signals").get("signals.weights"), cfg.get("signals.weights"))
        with self.assertRaises(ValueError):
            B.arm_config(cfg, "no_such_arm")

    def test_sample_is_reproducible_and_disjoint(self):
        ids = self.bench.catalog.ids()
        a = self.bench.sample(30, ids, "x")
        b = self.bench.sample(30, ids, "x")
        self.assertEqual(a, b)
        other = self.bench.sample(30, ids, "x", exclude=a)
        self.assertFalse(set(a) & set(other))

    def test_cold_start_table_has_all_configs(self):
        seeds = self.bench.sample(12, self.bench.catalog.ids(), "t1")
        table = self.bench.exp_cold_start(seeds, self.bench.cfg.get("rec.layer_weights"))
        for name in ("random", "popularity", "tag", "audio", "cf", "fusion", "fusion_no_serendipity"):
            self.assertIn(name, table)
            self.assertIn("p@10", table[name])
            self.assertEqual(len(table[name]["p@10_ci"]), 2)
        self.assertEqual(len(table["per_seed"]["fusion"]["p@10"]), 12)
        self.assertIn("fusion_no_serendipity", table["per_seed"])

    def test_fusion_beats_random_and_popularity(self):
        seeds = self.bench.sample(40, self.bench.catalog.ids(), "t2")
        table = self.bench.exp_cold_start(seeds, self.bench.cfg.get("rec.layer_weights"))
        self.assertGreater(table["fusion"]["p@10"], table["random"]["p@10"])
        self.assertGreater(table["fusion"]["p@10"], table["popularity"]["p@10"])

    def test_selection_uses_validation_seeds(self):
        val = self.bench.sample(10, self.bench.catalog.ids(), "val")
        cf = self.bench.select_cf(val)
        self.assertIn("weighting", cf["selected"])
        self.assertEqual(len(cf["grid_results"]), len(self.cfg.get("eval.cf_grid.weighting"))
                         * len(self.cfg.get("eval.cf_grid.shrink")) * len(self.cfg.get("eval.cf_grid.top_k")))
        weights = self.bench.select_weights(val[:6])
        self.assertAlmostEqual(sum(weights["weights"].values()), 1.0, delta=0.35)


class Convergence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config.load()
        cls.bench = B.Bench.from_bundle(cls.cfg, G.generate(cls.cfg, SMALL))

    def test_run_convergence_shape(self):
        users = self.bench.sample(4, sorted(self.bench.test.keys()), "c")
        out = self.bench.run_convergence(users, 5, 0.1, B.arm_config(self.cfg, "all_signals"))
        self.assertEqual(out["n_users"], 4)
        self.assertEqual(out["steps"], 5)
        for metric in B.CONV_METRICS:
            self.assertEqual(len(out["per_step"][metric]), 5)
        self.assertEqual(out["pollution"], {"false_quick_skips": 0, "tracks_falsely_hard_excluded": 0})
        self.assertIn("listen_complete", out["signal_counts"])

    def test_naive_collector_pollutes_with_false_skips(self):
        """关闭噪音过滤后，音源失败会被误记成“快速跳过”——这是噪音过滤必须存在的理由。"""
        users = self.bench.sample(6, sorted(self.bench.test.keys()), "c2")
        clean = self.bench.run_convergence(users, 6, 0.1, B.arm_config(self.cfg, "all_signals"))
        naive = self.bench.run_convergence(users, 6, 0.1, B.arm_config(self.cfg, "all_signals"), naive_noise=True)
        self.assertEqual(clean["pollution"]["false_quick_skips"], 0)
        self.assertGreater(naive["pollution"]["false_quick_skips"], 0)
        self.assertGreater(naive["signal_counts"].get("quick_skip", 0), clean["signal_counts"].get("quick_skip", 0))

    def test_drift_changes_taste_midway(self):
        users = self.bench.sample(3, sorted(self.bench.test.keys()), "c3")
        out = self.bench.run_convergence(users, 6, 0.0, B.arm_config(self.cfg, "all_signals"),
                                         step_seconds=12 * 3600, drift=True)
        self.assertTrue(out["drift"])
        self.assertEqual(out["drift_step"], 4)                       # steps // 2 + 1
        self.assertIn("post_drift", out["summary"])
        before, after = out["per_step"]["cos_pref_taste"][0], out["per_step"]["cos_pref_taste"][4]
        self.assertLess(after, before)                                # 换口味后偏好立刻“跟不上”

    def test_all_signals_beats_explicit_only(self):
        users = self.bench.sample(10, sorted(self.bench.test.keys()), "c4")
        strict = self.bench.run_convergence(users, 8, 0.0, B.arm_config(self.cfg, "explicit_strict"))
        everything = self.bench.run_convergence(users, 8, 0.0, B.arm_config(self.cfg, "all_signals"))
        self.assertGreater(everything["summary"]["last"]["cos_pref_taste"], strict["summary"]["last"]["cos_pref_taste"])
        self.assertGreater(everything["summary"]["auc"]["cum_recall"], strict["summary"]["auc"]["cum_recall"])


class Reports(unittest.TestCase):
    def test_markdown_table_escapes_nothing_fancy(self):
        text = report.table(["a", "b"], [[1, 2], ["x", "y"]])
        self.assertEqual(text.splitlines()[0], "| a | b |")
        self.assertEqual(text.splitlines()[2], "| 1 | 2 |")

    def test_update_marked_section(self):
        import tempfile

        path = Path(tempfile.mkdtemp()) / "doc.md"
        path.write_text("头\n<!-- RESULTS:START -->\n旧内容\n<!-- RESULTS:END -->\n尾\n", "utf-8")
        self.assertTrue(report.update_marked_section(path, "RESULTS", "新内容"))
        text = path.read_text("utf-8")
        self.assertIn("头\n<!-- RESULTS:START -->\n新内容\n<!-- RESULTS:END -->\n尾", text)
        self.assertFalse(report.update_marked_section(path, "MISSING", "x"))       # 没有标记：不改动

    def test_svg_chart_is_well_formed(self):
        svg = report.svg_chart([("A", [0.1, 0.5, 0.9], "#000000", False)], "标题", "y")
        self.assertTrue(svg.startswith("<svg") and svg.rstrip().endswith("</svg>"))
        self.assertIn("标题", svg)
        self.assertIn('stroke-dasharray', report.svg_chart([("A", [0.1, 0.5], "#000", True)], "t", "y"))

    def test_ndcg(self):
        self.assertAlmostEqual(hetrec._ndcg([True, False, False]), 1.0)          # 命中排第 1
        self.assertAlmostEqual(hetrec._ndcg([False, True]), 1 / math.log2(3))  # 命中排第 2：1 / log2(3)
        self.assertAlmostEqual(hetrec._ndcg([False, False, True]), 0.5)        # 命中排第 3：1 / log2(4)
        self.assertEqual(hetrec._ndcg([False, False, False]), 0.0)
        self.assertAlmostEqual(hetrec._ndcg([True, True]), 1.0)


class ConfigCompleteness(unittest.TestCase):
    def test_every_signal_in_the_spec_has_a_weight_and_thresholds(self):
        cfg = Config.load()
        weights = cfg.get("signals.weights")
        for name in ("listen_complete", "listen_effective", "listen_shallow", "mid_switch", "quick_skip",
                     "like", "unlike", "dislike", "loop", "loop_extra", "loop_cap_per_track", "seek_back",
                     "manual_play", "playlist_add", "impression_not_played", "abandon_after_pause"):
            self.assertIn(name, weights, f"信号 {name} 缺少权重配置")
        th = cfg.get("signals.thresholds")
        for key in ("complete_ratio", "complete_min_seconds", "effective_min_ratio", "shallow_min_ratio",
                    "mid_switch_min_seconds", "mid_switch_max_seconds", "quick_skip_seconds", "quick_skip_ratio",
                    "flash_skip_seconds", "burst_skip_window_seconds", "burst_skip_min_count",
                    "source_error_skip_window_seconds", "loop_consecutive_plays", "seek_back_seconds",
                    "long_pause_minutes"):
            self.assertIn(key, th, f"阈值 {key} 缺少配置")
        self.assertEqual(cfg.get("session.gap_minutes"), 30)
        self.assertEqual(cfg.get("session.half_life_days"), 30)
        self.assertEqual(cfg.get("session.exclusion.soft_skip_count"), 3)
        self.assertEqual(cfg.get("session.exclusion.dislike_hard"), True)
        self.assertEqual(cfg.get("session.exclusion.soft_ttl_days"), 7)

    def test_defaults_match_the_spec_table(self):
        w = Config.load().get("signals.weights")
        self.assertEqual([w["listen_complete"], w["listen_effective"], w["listen_shallow"]], [3.0, 1.5, 0.5])
        self.assertEqual([w["mid_switch"], w["quick_skip"]], [-0.5, -1.0])
        self.assertEqual([w["like"], w["unlike"], w["dislike"]], [5.0, -3.0, -6.0])
        self.assertEqual([w["loop"], w["seek_back"], w["manual_play"], w["playlist_add"]], [4.0, 2.0, 4.0, 4.0])
        self.assertEqual(w["impression_not_played"], -0.3)
        self.assertEqual(w["abandon_after_pause"], 0.0)

    def test_override_does_not_mutate_original(self):
        cfg = Config.load()
        other = cfg.override("signals.weights.quick_skip", -9.0)
        self.assertEqual(cfg.get("signals.weights.quick_skip"), -1.0)
        self.assertEqual(other.get("signals.weights.quick_skip"), -9.0)
        self.assertEqual(cfg.get("no.such.key", "dflt"), "dflt")


if __name__ == "__main__":
    unittest.main()
