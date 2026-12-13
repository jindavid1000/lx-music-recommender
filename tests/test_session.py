"""会话聚合、时间衰减、饱和保护、软/硬排除、事件幂等。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.signals.pipeline import SignalProcessor  # noqa: E402
from lxrec.signals.session import PreferenceModel, decay_factor, split_sessions  # noqa: E402
from lxrec.rec.rerank import RecContext  # noqa: E402
from lxrec.signals.store import EventStore  # noqa: E402

HOUR = 3600.0
DAY = 86400.0


def catalog(n=3):
    """n 首歌，每首歌给一个“独占一维”的单位向量，方便断言偏好向量的方向。"""
    tracks = {}
    for i in range(n):
        tracks[f"t{i}"] = Track(id=f"t{i}", title=f"s{i}", artist_id=f"a{i % 2}", artist_name=f"A{i % 2}",
                                genre="rock", subgenre="grunge", tags=["rock"])
    cat = Catalog(tracks)
    cat.audio = {tid: [1.0 if k == i else 0.0 for k in range(n)] for i, tid in enumerate(tracks)}
    return cat


def play(pid, tid, listened, ts, end="ended", source="queue"):
    return R.PlayRecord(play_id=pid, track_id=tid, duration=200, listened=listened, end_reason=end,
                        recommend_source=source, ts=ts).to_event()


class Sessions(unittest.TestCase):
    def test_split_on_gap_over_30_minutes(self):
        evs = [{"event_id": "1", "ts": 0}, {"event_id": "2", "ts": 10 * 60}, {"event_id": "3", "ts": 41 * 60}]
        self.assertEqual([[e["event_id"] for e in s] for s in split_sessions(evs, 30 * 60)], [["1", "2"], ["3"]])
        # 间隔按“相邻事件”算：0 → 29 分 → 31 分 仍是一个会话
        same = [{"event_id": "1", "ts": 0}, {"event_id": "2", "ts": 29 * 60}, {"event_id": "3", "ts": 31 * 60}]
        self.assertEqual(len(split_sessions(same, 30 * 60)), 1)

    def test_decay_half_life(self):
        self.assertAlmostEqual(decay_factor(0, 30 * DAY, 30), 0.5)
        self.assertAlmostEqual(decay_factor(0, 60 * DAY, 30), 0.25)
        self.assertAlmostEqual(decay_factor(0, 0, 30), 1.0)

    def test_decay_advances_with_now(self):
        """回归：已结束的会话不能把“衰减后的权重”缓存住，否则时间衰减永远不会推进。"""
        cat = catalog()
        pref = PreferenceModel(cat, Config.load())
        pref.apply([play("p1", "t0", 195, 0.0), play("p2", "t1", 195, 60.0 * DAY)], 61 * DAY)
        # t0 已是 61 天前（半衰期 30 天 → 约 0.24），t1 是 1 天前（约 0.98）
        self.assertGreater(pref.track_scores["t1"]["pos"], pref.track_scores["t0"]["pos"] * 3)
        self.assertAlmostEqual(pref.track_scores["t0"]["pos"], 3.0 * 0.5 ** (61 / 30), places=4)

    def test_saturation_caps(self):
        cfg = Config.load()
        cat = catalog(4)
        pref = PreferenceModel(cat, cfg)
        # 同一首歌完整收听 10 次（+3 每次），远超单曲上限 12
        pref.apply([play(f"p{i}", "t0", 195, i * 60.0) for i in range(10)])
        self.assertAlmostEqual(pref.track_scores["t0"]["pos"], float(cfg.get("session.saturation.track")))
        # 同一艺人的多首歌：受艺人上限约束
        events = [play(f"q{i}", f"t{i}", 195, 10000 + i * 60.0) for i in range(4)]        # a0, a1, a0, a1
        pref2 = PreferenceModel(cat, cfg)
        pref2.apply(events)
        for artist in ("A0", "A1"):
            self.assertLessEqual(pref2.bias["artist"][artist], float(cfg.get("session.saturation.artist")) + 1e-6)


class Exclusion(unittest.TestCase):
    def test_soft_then_hard_then_revoke(self):
        cfg = Config.load()
        cat = catalog()
        pref = PreferenceModel(cat, cfg)
        skips = [play(f"s{i}", "t0", 5, i * HOUR, end="next") for i in range(2)]
        pref.apply(skips, 3 * HOUR)
        self.assertFalse(pref.is_excluded("t0", 3 * HOUR))
        self.assertEqual(pref.soft_penalty("t0", 3 * HOUR), float(cfg.get("session.exclusion.soft_penalty")))
        pref.apply([play("s9", "t0", 5, 9 * HOUR, end="next")], 10 * HOUR)          # 第 3 次：升级硬排除
        self.assertTrue(pref.is_excluded("t0", 10 * HOUR))
        pref.apply([R.explicit_event("like", "t0", 11 * HOUR)], 11 * HOUR)            # 喜欢 → 撤销
        self.assertFalse(pref.is_excluded("t0", 11 * HOUR))
        self.assertEqual(pref.soft_penalty("t0", 11 * HOUR), 0.0)

    def test_hard_exclusion_expires(self):
        cfg = Config.load()
        pref = PreferenceModel(catalog(), cfg)
        pref.apply([play(f"s{i}", "t0", 5, i * HOUR, end="next") for i in range(3)], 3 * HOUR)
        later = 3 * HOUR + (float(cfg.get("session.exclusion.hard_ttl_days")) + 1) * DAY
        self.assertFalse(pref.is_excluded("t0", later))

    def test_manual_revoke(self):
        pref = PreferenceModel(catalog(), Config.load())
        pref.apply([play(f"s{i}", "t0", 5, i * HOUR, end="next") for i in range(5)], 5 * HOUR)
        self.assertTrue(pref.is_excluded("t0", 5 * HOUR))
        pref.revoke_exclusion("t0")
        self.assertFalse(pref.is_excluded("t0", 5 * HOUR))

    def test_dislike_is_a_soft_exclusion_and_like_revokes_it(self):
        """回归：需求写明“标记不喜欢 → -6，同时进入软排除”；此前 dislike 只进了偏好向量，种子推荐里照样出现。"""
        cfg = Config.load()
        soft = float(cfg.get("session.exclusion.soft_penalty"))
        pref = PreferenceModel(catalog(), cfg)
        pref.apply([R.explicit_event("dislike", "t0", HOUR)], 2 * HOUR)
        self.assertFalse(pref.is_excluded("t0", 2 * HOUR))                 # 不是硬排除
        self.assertEqual(pref.soft_penalty("t0", 2 * HOUR), soft)          # 软排除：排序降权
        self.assertGreater(pref.track_scores["t0"]["neg"], 0.0)            # 同时在偏好向量里记负向分量
        ctx = RecContext.from_pref(pref, cfg, 2 * HOUR)
        self.assertEqual((ctx.soft_penalty, ctx.hard_excluded), ({"t0": soft}, set()))
        later = HOUR + (float(cfg.get("session.exclusion.soft_ttl_days")) + 1) * DAY
        self.assertEqual(pref.soft_penalty("t0", later), 0.0)               # 留存期过后自动失效
        pref.apply([R.explicit_event("like", "t0", 3 * HOUR)], 3 * HOUR)
        self.assertEqual(pref.soft_penalty("t0", 3 * HOUR), 0.0)            # 喜欢 → 撤销


class Idempotency(unittest.TestCase):
    def test_same_play_settled_once(self):
        proc = SignalProcessor(catalog(), Config.load())
        ev = play("p1", "t0", 195, 0.0)
        self.assertEqual(proc.ingest([ev]), {"accepted": 1, "duplicate": 0})
        self.assertEqual(proc.ingest([ev]), {"accepted": 0, "duplicate": 1})
        self.assertEqual(proc.pref.signal_counts["listen_complete"], 1)

    def test_same_play_id_with_new_event_id_rejected(self):
        proc = SignalProcessor(catalog(), Config.load())
        proc.ingest([play("p1", "t0", 195, 0.0)])
        other = play("p1", "t0", 5, 50.0, end="next")
        other["event_id"] = "another-id"
        self.assertEqual(proc.ingest([other])["accepted"], 0)
        self.assertNotIn("quick_skip", proc.pref.signal_counts)

    def test_store_is_idempotent_and_threadsafe(self):
        import threading

        store = EventStore()
        rows = [play(f"p{i}", "t0", 195, i) for i in range(200)]
        self.assertEqual(store.insert_events(rows), (200, 0))
        self.assertEqual(store.insert_events(rows), (0, 200))                     # 全部重复
        errors = []

        def worker(chunk):
            try:
                store.insert_events(chunk)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(rows[:50],)) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(store.load_events()), 200)
        self.assertEqual(store.export_jsonl(_tmp("export.jsonl")), 200)


def _tmp(name):
    import tempfile

    return Path(tempfile.mkdtemp()) / name


class OutOfOrderArrival(unittest.TestCase):
    def test_event_landing_in_the_middle_of_a_session_is_scored(self):
        """回归：会话缓存曾以（首事件, 末事件）为键。新事件的时间戳落在会话中间时首末都不变，
        缓存被原样复用，这条事件就永远不会被计分（并发上报时表现为偶发少计）。"""
        proc = SignalProcessor(catalog(3), Config.load())
        proc.ingest([play("p1", "t0", 195, 0.0), play("p3", "t1", 195, 600.0)])
        self.assertEqual(proc.pref.signal_counts["listen_complete"], 2)
        late = play("p2", "t2", 5, 300.0, end="next")                 # 时间上夹在中间，到达得最晚
        self.assertEqual(proc.ingest([late]), {"accepted": 1, "duplicate": 0})
        self.assertEqual(proc.pref.signal_counts["quick_skip"], 1)
        self.assertEqual(proc.pref.signal_counts["listen_complete"], 2)
        self.assertGreater(proc.pref.track_scores["t2"]["neg"], 0.0)

    def test_unchanged_closed_session_still_uses_its_cache(self):
        """修缓存键不能把缓存本身弄失效：已结束且没变的会话仍应复用上次的计分对象。"""
        pref = PreferenceModel(catalog(3), Config.load())
        pref.apply([play("p1", "t0", 195, 0.0), play("p2", "t1", 195, 60.0)])
        old_key, cached = next(iter(pref._session_cache.items()))
        pref.apply([play("p9", "t2", 195, 2 * HOUR)])                   # 间隔 2 小时：新的会话
        self.assertEqual(len(pref._session_cache), 2)
        self.assertIs(pref._session_cache[old_key], cached)


class Impressions(unittest.TestCase):
    def test_only_impressions_inside_the_window_lower_the_rank(self):
        """回归：rec.impression_window_days 曾是未使用的配置项——几个月前展示过没点的歌会永远排在后面。"""
        cfg = Config.load().override("rec.impression_window_days", 3)
        pref = PreferenceModel(catalog(3), cfg)
        pref.apply([R.explicit_event(R.EV_IMPRESSION, "t0", 0.0), R.explicit_event(R.EV_IMPRESSION, "t0", 1.0),
                    R.explicit_event(R.EV_IMPRESSION, "t1", 10 * DAY)])
        self.assertEqual(RecContext.from_pref(pref, cfg, now=10 * DAY + HOUR).impressions, {"t1": 1.0})   # t0 的曝光已出窗口
        self.assertEqual(RecContext.from_pref(pref, cfg, now=2 * DAY).impressions, {"t0": 2.0})          # 窗口内的两次都算


class Attribution(unittest.TestCase):
    def test_attribution_fields_carried(self):
        proc = SignalProcessor(catalog(), Config.load())
        ev = R.PlayRecord(play_id="p9", track_id="t0", duration=200, listened=195, end_reason="ended",
                          recommend_source="explore", strategy_id="fusion", rank_position=7, ts=0).to_event()
        proc.ingest([ev])
        kept = proc.pref.events[0]
        self.assertEqual((kept["recommend_source"], kept["strategy_id"], kept["rank_position"], kept["play_id"]),
                         ("explore", "fusion", 7, "p9"))

    def test_export_contains_attribution(self):
        proc = SignalProcessor(catalog(), Config.load())
        proc.ingest([R.PlayRecord(play_id="p9", track_id="t0", duration=200, listened=195, end_reason="ended",
                                  recommend_source="similar", strategy_id="s", rank_position=2, ts=0).to_event()])
        path = _tmp("events.jsonl")
        proc.export(path)
        text = path.read_text("utf-8")
        for field in ('"recommend_source": "similar"', '"strategy_id": "s"', '"rank_position": 2', '"play_id": "p9"'):
            self.assertIn(field, text)


if __name__ == "__main__":
    unittest.main()
