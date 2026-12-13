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
from lxrec.rec.rerank import RecContext, apply_context  # noqa: E402
from lxrec.signals.store import EventStore  # noqa: E402

HOUR = 3600.0
DAY = 86400.0


def catalog(n=3, origin="discover"):
    """n 首歌，每首歌给一个“独占一维”的单位向量，方便断言偏好向量的方向。"""
    tracks = {}
    for i in range(n):
        tracks[f"t{i}"] = Track(id=f"t{i}", title=f"s{i}", artist_id=f"a{i % 2}", artist_name=f"A{i % 2}",
                                genre="rock", subgenre="grunge", tags=["rock"], origin=origin)
    cat = Catalog(tracks)
    cat.audio = {tid: [1.0 if k == i else 0.0 for k in range(n)] for i, tid in enumerate(tracks)}
    return cat


def play(pid, tid, listened, ts, end="ended", source="queue", wall=None, loop=False, noise=()):
    return R.PlayRecord(play_id=pid, track_id=tid, duration=200, listened=listened,
                        wall=listened if wall is None else wall, end_reason=end, loop_mode=loop,
                        recommend_source=source, noise=tuple(noise), ts=ts).to_event()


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
    def test_single_and_double_skip_only_cooldown_not_soft_excluded_or_negative_bias(self):
        """单次 / 偶发跳过（1–2 次）仅进入 2 小时短期防复读冷却，不进软排除、不污染歌手/流派长期画像。"""
        cfg = Config.load()
        cat = catalog(3, origin="discover")
        pref = PreferenceModel(cat, cfg)
        pref.apply([play("s0", "t0", 6, 0.0, end="next")], now=60.0)
        self.assertFalse(pref.is_excluded("t0", 60.0))
        self.assertEqual(pref.soft_penalty("t0", 60.0), 0.0)
        self.assertEqual(pref.active_exclusions(60.0), [])
        self.assertEqual(pref.cooldown_penalty("t0", 60.0), float(cfg.get("session.exclusion.skip_cooldown_penalty")))
        # 不把歌手或流派打成负分
        self.assertEqual(pref.bias["artist"].get("A0", 0.0), 0.0)
        self.assertEqual(pref.bias["subgenre"].get("grunge", 0.0), 0.0)
        # 重排器在冷却期内自然降权避开，2 小时后自动恢复
        ctx_cool = RecContext.from_pref(pref, cfg, now=60.0)
        self.assertEqual(ctx_cool.soft_penalty, {})
        self.assertEqual(ctx_cool.hard_excluded, set())
        self.assertIn("t0", ctx_cool.skip_cooldown)
        reranked = apply_context(cat, {"t0": 1.0, "t1": 1.0}, ctx_cool, cfg, now=60.0)
        self.assertLess(reranked["t0"], reranked["t1"])
        # 超过 2 小时冷却自动过期
        self.assertEqual(pref.cooldown_penalty("t0", 3 * HOUR), 0.0)

        # 第 2 次跨会话跳过：仍仅冷却，不进软排除、不污染画像
        pref.apply([play("s1", "t0", 6, HOUR, end="next")], now=HOUR + 60.0)
        self.assertEqual(pref.soft_penalty("t0", HOUR + 60.0), 0.0)
        self.assertEqual(pref.active_exclusions(HOUR + 60.0), [])
        self.assertEqual(pref.bias["artist"].get("A0", 0.0), 0.0)

    def test_cross_session_three_skips_on_discover_enter_soft_exclusion_and_same_session_does_not(self):
        """库外非收藏曲目：同一会话连跳不累加；跨不同会话（≥30m）累计跳过 ≥3 次才进入 7 天温和软排除。"""
        cfg = Config.load()
        cat = catalog(3, origin="discover")
        # 同一会话内（间隔 5 分钟）跳过 4 次：只计 1 次跨会话跳过，不进软排除
        pref_same = PreferenceModel(cat, cfg)
        pref_same.apply([play(f"ss{i}", "t0", 6, i * 300.0, end="next") for i in range(4)], now=1500.0)
        self.assertEqual(pref_same.exclusion.skip_count.get("t0"), 1)
        self.assertEqual(pref_same.soft_penalty("t0", 1500.0), 0.0)
        self.assertEqual(pref_same.active_exclusions(1500.0), [])

        # 跨 3 个会话（每次间隔 1 小时）跳过 3 次：进入 7 天温和软排除
        pref = PreferenceModel(cat, cfg)
        pref.apply([play(f"s{i}", "t0", 6, i * HOUR, end="next") for i in range(3)], now=3 * HOUR)
        self.assertFalse(pref.is_excluded("t0", 3 * HOUR))                 # 跳过不自动硬排除
        self.assertEqual(pref.soft_penalty("t0", 3 * HOUR), float(cfg.get("session.exclusion.soft_penalty")))
        active = pref.active_exclusions(3 * HOUR)
        self.assertEqual(len(active), 1)
        self.assertEqual((active[0]["track_id"], active[0]["level"], active[0]["skip_count"]), ("t0", "soft", 3))
        # 7 天后软排除自动失效
        after_7d = 2 * HOUR + (float(cfg.get("session.exclusion.soft_ttl_days")) + 0.5) * DAY
        self.assertEqual(pref.soft_penalty("t0", after_7d), 0.0)
        self.assertEqual(pref.active_exclusions(after_7d), [])
        # 喜欢 → 立即撤销软排除
        pref.apply([R.explicit_event("like", "t0", 4 * HOUR)], now=4 * HOUR)
        self.assertEqual(pref.soft_penalty("t0", 4 * HOUR), 0.0)
        self.assertEqual(pref.active_exclusions(4 * HOUR), [])

    def test_burst_skip_and_source_error_skip_are_completely_neutral(self):
        """连切翻歌（30s 内 ≥2 首）与伴随 source_error（20s 内）的跳过：零负分、不计跳过、不冷却、不排除。"""
        cfg = Config.load()
        cat = catalog(4, origin="discover")
        pref = PreferenceModel(cat, cfg)
        events = [
            # 连切翻歌 3 首（间隔 4s, 5s）
            play("b1", "t0", 6.0, 100.0, end="next"),
            play("b2", "t1", 2.5, 104.0, end="next"),
            play("b3", "t2", 8.0, 109.0, end="next"),
            # 伴随音源报错的跳过（10s 前刚报 source_error）
            {"event_id": "se1", "type": R.EV_SOURCE_ERROR, "track_id": "t3", "ts": 500.0},
            play("e1", "t3", 9.0, 510.0, end="next"),
        ]
        pref.apply(events, now=520.0)
        self.assertEqual(pref.signal_counts.get("quick_skip", 0), 0)
        self.assertEqual(pref.exclusion.skip_count, {})
        self.assertEqual(pref.exclusion.cooldown_ts, {})
        self.assertEqual(pref.active_exclusions(520.0), [])
        self.assertEqual(pref.bias["artist"], {})
        self.assertEqual(pref.filtered_skip_counts.get("burst_skip"), 3)
        self.assertEqual(pref.filtered_skip_counts.get("source_error_skip"), 1)

    def test_library_and_positive_history_tracks_protected_from_skip_penalties(self):
        """曲库曲目（origin=library）与有正向历史（like/playlist_add/listen_complete）的曲目：跳过零负分、不拉黑，仅短期冷却。"""
        cfg = Config.load()
        cat = Catalog({
            "lib1": Track(id="lib1", title="十年", artist_id="a_eason", artist_name="陈奕迅",
                          genre="华语流行", subgenre="港乐粤语抒情", tags=["粤语"], origin="library"),
            "disc_loved": Track(id="disc_loved", title="爱笑的眼睛", artist_id="a_jj", artist_name="林俊杰",
                                genre="华语流行", subgenre="00年代华语抒情", tags=["抒情"], origin="discover"),
            "disc_done": Track(id="disc_done", title="特别的人", artist_id="a_fdt", artist_name="方大同",
                               genre="华语流行", subgenre="华语R&B灵魂", tags=["R&B"], origin="discover"),
        })
        pref = PreferenceModel(cat, cfg)
        events = [
            # 曲库歌跨 4 个会话跳过 4 次：绝不扣负分、绝不进排除
            *[play(f"ls{i}", "lib1", 8.0, (i + 1) * HOUR, end="next") for i in range(4)],
            # 库外歌曾被收藏，之后跨 4 个会话跳过 4 次：受保护
            R.explicit_event("like", "disc_loved", 0.0),
            *[play(f"dl{i}", "disc_loved", 8.0, (i + 1) * HOUR + 60, end="next") for i in range(4)],
            # 库外歌曾完整听完，之后跨 4 个会话跳过 4 次：受保护
            play("dd_ok", "disc_done", 195.0, 0.0, end="ended"),
            *[play(f"dd{i}", "disc_done", 8.0, (i + 1) * HOUR + 120, end="next") for i in range(4)],
        ]
        now = 4 * HOUR + 300
        pref.apply(events, now=now)
        self.assertEqual(pref.active_exclusions(now), [])
        self.assertEqual(pref.exclusion.skip_count, {})
        # 绝不把陈奕迅 / 港乐粤语抒情打成负分
        self.assertGreaterEqual(pref.bias["artist"].get("陈奕迅", 0.0), 0.0)
        self.assertGreaterEqual(pref.bias["subgenre"].get("港乐粤语抒情", 0.0), 0.0)
        # 刚跳过不久 → 仍有 2 小时短期防复读冷却
        self.assertGreater(pref.cooldown_penalty("lib1", now), 0.0)
        self.assertGreater(pref.cooldown_penalty("disc_loved", now), 0.0)
        self.assertGreater(pref.cooldown_penalty("disc_done", now), 0.0)
        # 唯有显式点击「不喜欢」才能立即硬排除曲库歌
        pref.apply([R.explicit_event("dislike", "lib1", now + 10)], now=now + 20)
        self.assertTrue(pref.is_excluded("lib1", now + 20))

    def test_hard_exclusion_expires(self):
        cfg = Config.load()
        pref = PreferenceModel(catalog(), cfg)
        pref.apply([R.explicit_event("dislike", "t0", HOUR)], now=2 * HOUR)
        self.assertTrue(pref.is_excluded("t0", 2 * HOUR))
        later = HOUR + (float(cfg.get("session.exclusion.hard_ttl_days")) + 1) * DAY
        self.assertFalse(pref.is_excluded("t0", later))

    def test_manual_revoke_and_revoke_soft_preserves_hard(self):
        cfg = Config.load()
        pref = PreferenceModel(catalog(3, origin="discover"), cfg)
        events = [
            # t0 显式不喜欢 → 硬排除
            R.explicit_event("dislike", "t0", 0.0),
            # t1 跨 3 会话跳过 → 软排除
            *[play(f"s{i}", "t1", 6.0, (i + 1) * HOUR, end="next") for i in range(3)],
        ]
        pref.apply(events, now=4 * HOUR)
        self.assertTrue(pref.is_excluded("t0", 4 * HOUR))
        self.assertGreater(pref.soft_penalty("t1", 4 * HOUR), 0.0)
        # 一键清空软排除（事件形式持久化）：清空 t1 软排除，保留 t0 明确不喜欢硬排除
        rev_soft = R.explicit_event(R.EV_REVOKE_EXCLUSION, "", 4 * HOUR + 10)
        rev_soft["scope"] = "soft"
        pref.apply([rev_soft], now=4 * HOUR + 20)
        self.assertEqual(pref.soft_penalty("t1", 4 * HOUR + 20), 0.0)
        self.assertTrue(pref.is_excluded("t0", 4 * HOUR + 20))
        self.assertEqual([r["track_id"] for r in pref.active_exclusions(4 * HOUR + 20)], ["t0"])
        # 单独撤销硬排除
        pref.revoke_exclusion("t0")
        self.assertFalse(pref.is_excluded("t0", 4 * HOUR + 20))

    def test_dislike_is_immediate_hard_exclusion_and_like_revokes_it(self):
        """显式「不喜欢」按钮保持高确定性：立即硬排除 + 明确负向反馈（-6.0），喜欢可随时撤销。"""
        cfg = Config.load()
        pref = PreferenceModel(catalog(), cfg)
        pref.apply([R.explicit_event("dislike", "t0", HOUR)], 2 * HOUR)
        self.assertTrue(pref.is_excluded("t0", 2 * HOUR))                  # 立即硬排除
        self.assertGreater(pref.track_scores["t0"]["neg"], 0.0)            # 同时在偏好向量里记负向分量
        ctx = RecContext.from_pref(pref, cfg, 2 * HOUR)
        self.assertEqual((ctx.soft_penalty, ctx.hard_excluded), ({}, {"t0"}))
        later = HOUR + (float(cfg.get("session.exclusion.hard_ttl_days")) + 1) * DAY
        self.assertFalse(pref.is_excluded("t0", later))                    # 留存期过后自动失效
        pref.apply([R.explicit_event("like", "t0", 3 * HOUR)], 3 * HOUR)
        self.assertFalse(pref.is_excluded("t0", 3 * HOUR))                 # 喜欢 → 立即撤销
        self.assertEqual(pref.soft_penalty("t0", 3 * HOUR), 0.0)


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
        proc = SignalProcessor(catalog(3, origin="discover"), Config.load())
        proc.ingest([play("p1", "t0", 195, 0.0), play("p3", "t1", 195, 600.0)], now=700.0)
        self.assertEqual(proc.pref.signal_counts["listen_complete"], 2)
        late = play("p2", "t2", 5, 300.0, end="next")                 # 时间上夹在中间，到达得最晚
        self.assertEqual(proc.ingest([late], now=700.0), {"accepted": 1, "duplicate": 0})
        self.assertEqual(proc.pref.signal_counts["quick_skip"], 1)
        self.assertEqual(proc.pref.signal_counts["listen_complete"], 2)
        self.assertGreater(proc.pref.cooldown_penalty("t2", 700.0), 0.0)
        # 迟到的显式负向事件同样立即计分
        late_dislike = R.explicit_event("dislike", "t2", 350.0)
        proc.ingest([late_dislike], now=700.0)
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
