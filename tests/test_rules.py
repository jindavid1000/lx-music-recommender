"""行为信号判定规则：逐条对应《任务需求文档 v4》的信号清单与噪音过滤要求。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.config import Config  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402


def record(listened, duration=200.0, end="next", loop=False, seek=0, replay=0, source="queue", noise=(), wall=None):
    return R.PlayRecord(play_id="p", track_id="t1", duration=duration, listened=listened,
                        wall=listened if wall is None else wall, end_reason=end, loop_mode=loop,
                        replay_count=replay, seek_back_count=seek, recommend_source=source, noise=tuple(noise))


def names(rec, loop=None):
    return [s.name for s in R.score_play(rec, Config.load(), loop)]


class ListenSignals(unittest.TestCase):
    """收听类信号互斥，按 快速跳过 > 中途切走 > 完整 > 有效 > 浅收听 取一个。"""

    def test_complete(self):                       # ratio ≥ 0.9 且收听 ≥ 30s → +3
        sigs = R.score_play(record(195), Config.load())
        self.assertEqual([(s.name, s.weight) for s in sigs], [("listen_complete", 3.0)])

    def test_effective(self):                      # 0.5 ≤ ratio < 0.9 → +1.5
        sigs = R.score_play(record(100), Config.load())
        self.assertEqual([(s.name, s.weight) for s in sigs], [("listen_effective", 1.5)])

    def test_shallow(self):                        # 0.15 ≤ ratio < 0.5 → +0.5（听了 ≥ 60s）
        self.assertEqual(names(record(70)), ["listen_shallow"])

    def test_mid_switch(self):                     # 15s ≤ 收听 < 60s 且 ratio < 0.5，之后切歌 → -0.5
        self.assertEqual(names(record(40)), ["mid_switch"])
        # 不是“切到别的歌”（例如直接退出程序）：不能算负向，但听过的时长仍可作为弱正向证据
        self.assertNotIn("mid_switch", names(record(40, end="stop")))
        self.assertNotIn("quick_skip", names(record(8, end="stop")))

    def test_quick_skip_by_seconds(self):           # 收听 < 15s → -1
        self.assertEqual(names(record(8)), ["quick_skip"])

    def test_quick_skip_by_ratio(self):             # ratio < 0.10 → -1（哪怕听了 40s）
        self.assertEqual(names(record(40, duration=1000)), ["quick_skip"])

    def test_quick_skip_not_in_loop(self):          # 开了循环就不算快速跳过
        self.assertEqual(names(record(8, loop=True)), [])

    def test_short_song_needs_30s(self):            # 25s 的歌听完也只算“有效收听”
        self.assertEqual(names(record(25, duration=25, end="ended")), ["listen_effective"])

    def test_between_10_and_15_percent_is_neutral(self):
        # 听了 100s、比例 0.125：不够“浅收听”(0.15)，也不是跳过 → 不产生信号
        self.assertEqual(names(record(100, duration=800)), [])


class OtherSignals(unittest.TestCase):
    def test_seek_back(self):                      # 回退重听 ≥ 10s → +2，每次播放最多结算一次
        self.assertIn(("seek_back", 2.0), [(s.name, s.weight) for s in R.score_play(record(200, seek=1), Config.load())])
        self.assertIn(("seek_back", 2.0), [(s.name, s.weight) for s in R.score_play(record(200, seek=5), Config.load())])

    def test_manual_play_only_for_manual(self):     # 主动搜索后播放 +4；“队列来源不明”不享受
        got = {s.name for s in R.score_play(record(200, source="manual"), Config.load())}
        self.assertIn("manual_play", got)
        for source in ("queue", "similar", "explore", "none"):
            self.assertNotIn("manual_play", {s.name for s in R.score_play(record(200, source=source), Config.load())},
                             f"来源 {source} 不应记主动点播")

    def test_explicit_feedback(self):
        cfg = Config.load()
        w = cfg.get("signals.weights")
        for kind, name in (("like", "like"), ("unlike", "unlike"), ("dislike", "dislike"), ("playlist_add", "playlist_add")):
            sig = R.score_event(R.explicit_event(kind, "t1", 1.0), cfg)[0]
            self.assertEqual((sig.name, sig.weight), (name, w[name]))
        imp = R.score_event(R.explicit_event("impression", "t1", 1.0), cfg)[0]
        self.assertEqual(imp.weight, w["impression_not_played"])

    def test_loop_bonus_and_cap(self):              # 首次 +4，之后每次 +1，单曲累计上限 8
        cfg = Config.load()
        loop = R.LoopState()
        got = []
        for i in range(6):
            sigs = R.score_play(record(195, end="ended", loop=True), cfg, loop)
            got.append(sum(s.weight for s in sigs if s.name == "loop"))
        self.assertEqual(got[:5], [4.0, 1.0, 1.0, 1.0, 1.0])       # 4+1+1+1+1 = 8 封顶
        self.assertEqual(got[5], 0.0)                              # 超出上限不再加分（该信号被关闭）

    def test_loop_by_consecutive_plays(self):       # 同一首连续播放 ≥ 2 次
        loop = R.LoopState()
        first = [s.name for s in R.score_play(record(195), Config.load(), loop)]
        second = [s.name for s in R.score_play(record(195), Config.load(), loop)]
        self.assertNotIn("loop", first)
        self.assertIn("loop", second)


class NoiseFilter(unittest.TestCase):
    """音源失败、崩溃、暂停、卡顿一律不计入任何正负信号。"""

    def test_source_error_is_never_a_dislike(self):
        self.assertEqual(R.score_play(record(8, end="error", noise=["source_error"]), Config.load()), [])

    def test_crash_is_neutral(self):
        self.assertEqual(R.score_play(record(200, end="crash", noise=["crash"]), Config.load()), [])

    def test_long_pause_then_abandon_is_neutral(self):
        self.assertEqual(R.score_play(record(40, end="abandon", wall=740), Config.load()), [])
        self.assertEqual(R.score_play(record(195, end="abandon", wall=900), Config.load()), [])  # 连正向也不计

    def test_mostly_paused_play_cannot_be_a_skip(self):    # 40s 里 30s 在暂停，不算用户主动跳过
        self.assertEqual(names(record(10, wall=40)), [])

    def test_unobserved_play_cannot_be_a_skip(self):
        """回归（真机联调）：一首暂停已久的歌被别的歌替换，观察到的时间为 0——曾被判成快速跳过。"""
        self.assertEqual(names(record(0, wall=0)), [])
        ev = R.PlayRecord(play_id="p", track_id="t1", duration=200, listened=0, wall=0, end_reason="next").to_event()
        self.assertEqual(R.score_event(ev, Config.load()), [])

    def test_short_play_while_mostly_paused_is_not_a_skip(self):
        self.assertEqual(names(record(8, wall=40)), [])

    def test_stutter_time_is_not_listening(self):
        self.assertEqual(names(record(40, wall=130, noise=["stutter"])), ["listen_shallow"])


class ZeroWeightDisables(unittest.TestCase):
    def test_zero_weight_signal_has_no_effect_including_exclusion(self):
        from lxrec.catalog import Catalog, Track
        from lxrec.signals.session import PreferenceModel

        base = Config.load()
        full = base
        strict = base.override("signals.weights", {**base.get("signals.weights"), "quick_skip": 0.0})
        catalog = Catalog({"t1": Track(id="t1", title="a", artist_id="ar", artist_name="A")})
        # 同一首歌被快速跳过 3 次
        events = [R.PlayRecord(play_id=f"p{i}", track_id="t1", duration=200, listened=5, ts=i).to_event()
                  for i in range(3)]
        on, off = PreferenceModel(catalog, full), PreferenceModel(catalog, strict)
        on.apply(events)
        off.apply(events)
        self.assertEqual(on.exclusion.skip_count.get("t1"), 3)       # 开启：跳过 3 次
        self.assertEqual(off.exclusion.skip_count.get("t1"), None)    # 关闭：完全不计，也不进排除


if __name__ == "__main__":
    unittest.main()
