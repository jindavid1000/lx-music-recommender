"""行为反馈闭环加固 & 无感自动续播（Auto-DJ）单元测试与集成测试。

全部推送与外部调用均使用 mock，绝不触碰本机运行中的洛雪桌面版。
"""
from __future__ import annotations

import http.client
import io
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec import cli, server  # noqa: E402
from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.lx import pusher  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.signals.collector import Collector, PlayTracker  # noqa: E402


def _rich_catalog() -> Catalog:
    return Catalog({
        "d:a1": Track(id="d:a1", title="迷", artist_id="ar:cxk", artist_name="蔡徐坤", album="迷",
                      genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "华语流行"], duration=228, origin="discover"),
        "d:a2": Track(id="d:a2", title="Spotlight", artist_id="ar:cxk", artist_name="蔡徐坤", album="Spotlight",
                      genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "华语流行"], duration=203, origin="discover"),
        "d:b1": Track(id="d:b1", title="特别的人", artist_id="ar:fdt", artist_name="方大同", album="危险世界",
                      genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "都会氛围"], duration=258, origin="discover"),
        "d:c1": Track(id="d:c1", title="其实", artist_id="ar:xzq", artist_name="薛之谦", album="意外",
                      genre="流行", subgenre="华语流行", tags=["华语流行", "叙事抒情"], duration=242, origin="discover"),
        "d:d1": Track(id="d:d1", title="修炼爱情", artist_id="ar:jj", artist_name="林俊杰", album="因你而在",
                      genre="流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=287, origin="library",
                      lx_entries=[{"source": "kw", "songmid": "3244328", "types": [{"type": "128k", "size": "4M"}], "playable": True}]),
        "d:e1": Track(id="d:e1", title="晴天", artist_id="ar:jay", artist_name="周杰伦", album="叶惠美",
                      genre="流行", subgenre="华语流行", tags=["华语流行", "校园民谣"], duration=269, origin="library",
                      lx_entries=[{"source": "wy", "songmid": "186016", "types": [{"type": "128k", "size": "4M"}], "playable": True}]),
        "d:f1": Track(id="d:f1", title="金属风暴", artist_id="ar:met", artist_name="重金属乐队", album="风暴",
                      genre="摇滚", subgenre="重金属", tags=["重金属", "硬摇滚"], duration=210, origin="discover"),
    })


def _make_app(tmp: Path, catalog: Catalog = None):
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load().override("paths.data_dir", str(data_dir)).override("paths.output_dir", str(out_dir))
    cat = catalog if catalog is not None else _rich_catalog()
    cat.save(data_dir / "runtime_catalog.json")
    return cfg, server.App(cfg, demo=False)


class FakeCollector:
    def __init__(self, latest=None):
        self.lock = threading.Lock()
        self.latest = dict(latest or {})
        self.running = True
        self.sample_seconds = 3.0
        self.last_read = time.time()
        self.last_error = None

    def describe(self):
        return {"running": self.running, "sample_seconds": self.sample_seconds,
                "stats": {"samples": 1, "plays": 1, "reconnects": 0},
                "last_error": self.last_error, "sse_last_event_age": 0.1}

    def stop(self):
        self.running = False


class TestBehaviorFeedbackLoop(unittest.TestCase):
    def test_missing_volume_is_not_falsely_treated_as_muted(self):
        """回归：SSE 首帧缺失 volume（None）时曾被 float(None or 0.0) <= 0.0 误判成静音导致收听归零。"""
        cfg = Config.load()
        tracker = PlayTracker(cfg, resolver=lambda t, s: (f"t:{t}", None))
        now = 1000.0
        for i in range(40):                                # 39 × 3s = 117s / 200s = 58.5%
            state = {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0,
                     "progress": i * 3.0, "playbackRate": 1.0, "mute": False}   # 刻意不传 volume
            tracker.on_sample(state, now + i * 3.0)
        evs = tracker.on_sample({"status": "playing", "name": "歌B", "singer": "乙",
                                 "duration": 200.0, "progress": 0.0}, now + 40 * 3.0)
        pe = [e for e in evs if e["type"] == R.EV_PLAY_END][0]
        self.assertNotIn(R.N_VOLUME_ZERO, pe["noise"])
        self.assertGreater(pe["listened"], 110.0)
        self.assertEqual([s.name for s in R.score_event(pe, cfg)], ["listen_effective"])

        # 显式 volume=0 仍应被识别为静音
        tracker2 = PlayTracker(cfg, resolver=lambda t, s: (f"t:{t}", None))
        for i in range(6):
            tracker2.on_sample({"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0,
                                "progress": i * 3.0, "mute": False, "volume": 0}, now + i * 3.0)
        evs2 = tracker2.on_sample({"status": "playing", "name": "歌B", "singer": "乙",
                                   "duration": 200.0, "progress": 0.0}, now + 18.0)
        pe2 = [e for e in evs2 if e["type"] == R.EV_PLAY_END][0]
        self.assertIn(R.N_VOLUME_ZERO, pe2["noise"])
        self.assertEqual(pe2["listened"], 0.0)

    def test_paused_zero_progress_does_not_trigger_false_replay_loop(self):
        """暂停态进度归零绝不应被误判为单曲循环重播（loop_mode=True）。"""
        cfg = Config.load()
        tracker = PlayTracker(cfg, resolver=lambda t, s: ("t1", None))
        for i in range(65):
            tracker.on_sample({"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0,
                               "progress": i * 3.0, "volume": 80, "mute": False}, 1000.0 + i * 3.0)
        prev_id = tracker.current["play_id"]
        evs = tracker.on_sample({"status": "paused", "name": "歌A", "singer": "甲", "duration": 200.0,
                                 "progress": 0.0, "volume": 80, "mute": False}, 1000.0 + 65 * 3.0)
        self.assertEqual([e for e in evs if e["type"] == R.EV_PLAY_END], [])
        self.assertEqual(tracker.current["play_id"], prev_id)
        self.assertFalse(tracker.current["loop_mode"])

    def test_like_right_after_collect_settle_before_next_tick_is_not_swallowed(self):
        """回归：t=0 开播 collect=False，用户在 t=5.2s（刚过 5s 稳定期、尚未到 t=6s 采样）点红心时不应被吞掉。"""
        cfg = Config.load()
        tracker = PlayTracker(cfg, resolver=lambda t, s: ("t1", None))
        base = {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0, "volume": 100, "mute": False}
        tracker.on_sample({**base, "progress": 0.0, "collect": False}, 1000.0)
        tracker.on_sample({**base, "progress": 3.0, "collect": False}, 1003.0)
        # 用户在 t=5.2s 点了红心，下一次 3s 采样在 t=6.0s 到来
        evs = tracker.on_sample({**base, "progress": 6.0, "collect": True}, 1006.0)
        self.assertEqual([e["type"] for e in evs], [R.EV_LIKE])

    def test_fast_skip_under_3s_captured_via_catch_up_while_paused_stays_neutral(self):
        """开播 2.2s 闪切由 catch_up 准确记时长但按极短闪过(<3s)判中性；4.2s 主动快切记 quick_skip；暂停曲目保持中性。"""
        cfg = Config.load()
        tracker = PlayTracker(cfg, resolver=lambda t, s: (f"t:{t}", None))
        tracker.on_sample({"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0,
                           "progress": 0.2, "volume": 100, "mute": False}, 1000.0)
        # 切歌前 SSE 已记录到播放至 2.4s（< 3s 极短闪过：准确记录 listened，但规则判中性不扣分）
        tracker.catch_up_before_switch("歌A", "甲", 2.4, "playing", False, 1002.2)
        evs = tracker.on_sample({"status": "playing", "name": "歌B", "singer": "乙", "duration": 200.0,
                                 "progress": 0.0, "volume": 100, "mute": False}, 1002.6)
        pe = [e for e in evs if e["type"] == R.EV_PLAY_END][0]
        self.assertAlmostEqual(pe["listened"], 2.2, delta=0.05)
        self.assertEqual(R.score_event(pe, cfg), [])

        # 播放 4.2s（≥ 3s 且 < 15s）主动切走：准确判 quick_skip
        tracker_q = PlayTracker(cfg, resolver=lambda t, s: (f"t:{t}", None))
        tracker_q.on_sample({"status": "playing", "name": "歌C", "singer": "丙", "duration": 200.0,
                             "progress": 0.2, "volume": 100, "mute": False}, 1100.0)
        tracker_q.catch_up_before_switch("歌C", "丙", 4.4, "playing", False, 1104.2)
        evs_q = tracker_q.on_sample({"status": "playing", "name": "歌D", "singer": "丁", "duration": 200.0,
                                     "progress": 0.0, "volume": 100, "mute": False}, 1104.6)
        pe_q = [e for e in evs_q if e["type"] == R.EV_PLAY_END][0]
        self.assertAlmostEqual(pe_q["listened"], 4.2, delta=0.05)
        self.assertEqual([s.name for s in R.score_event(pe_q, cfg)], ["quick_skip"])

        # 暂停态曲目调用 catch_up_before_switch 绝不记收听，也不误判为快切
        tracker2 = PlayTracker(cfg, resolver=lambda t, s: (f"t:{t}", None))
        tracker2.on_sample({"status": "paused", "name": "歌P", "singer": "甲", "duration": 200.0,
                            "progress": 50.0, "volume": 100, "mute": False}, 2000.0)
        tracker2.catch_up_before_switch("歌P", "甲", 50.0, "paused", False, 2002.0)
        evs2 = tracker2.on_sample({"status": "playing", "name": "歌B", "singer": "乙", "duration": 200.0,
                                   "progress": 0.0, "volume": 100, "mute": False}, 2002.5)
        pe2 = [e for e in evs2 if e["type"] == R.EV_PLAY_END][0]
        self.assertEqual(pe2["listened"], 0.0)
        self.assertEqual(R.score_event(pe2, cfg), [])

    def test_end_to_end_behaviors_change_preference_and_recommendations(self):
        """完播 / 收藏 / 快切 / 回听 / 重播全链路进入 PreferenceModel 并真实改变个性化推荐结果。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                now = time.time()
                app.ingest([
                    R.PlayRecord(play_id="p1", track_id="d:a1", duration=228, listened=225, wall=228,
                                 end_reason="ended", ts=now - 300).to_event(),
                    R.explicit_event(R.EV_LIKE, "d:a1", now - 250),
                    R.PlayRecord(play_id="p2", track_id="d:f1", duration=210, listened=5, wall=5,
                                 end_reason="next", ts=now - 100).to_event(),
                    R.PlayRecord(play_id="p3", track_id="d:b1", duration=258, listened=180, wall=180,
                                 end_reason="next", seek_back_count=1, ts=now - 50).to_event(),
                ])
                prefs = app.preferences()
                counts = prefs["signal_counts"]
                self.assertEqual(counts.get("listen_complete"), 1)
                self.assertEqual(counts.get("like"), 1)
                self.assertEqual(counts.get("quick_skip"), 1)
                self.assertEqual(counts.get("listen_effective"), 1)
                self.assertEqual(counts.get("seek_back"), 1)

                recs, _note = app.recommend("personalized", None, 5, scope="discover")
                titles = [r["title"] for r in recs]
                self.assertIn("Spotlight", titles[:2])          # R&B/蔡徐坤风格排在最前
                self.assertNotEqual(titles[0], "金属风暴")        # 被快切的重金属不再排首位
            finally:
                app.store.close()

    def test_channel2_incremental_love_and_playlist_sync_idempotent_no_historical_flood(self):
        """通道 2（歌单增量同步）：首次建立基线不刷历史存量；后续新增收藏与自建歌单幂等入库，且不与 SSE 通道 1 重复计数。"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lx_db = td_p / "lx.data.db"
            con = sqlite3.connect(str(lx_db))
            con.execute("CREATE TABLE my_list (id TEXT, name TEXT, source TEXT)")
            con.execute("CREATE TABLE my_list_music_info (listId TEXT, id TEXT, name TEXT, singer TEXT, source TEXT, interval TEXT, meta TEXT)")
            meta = json.dumps({"songId": "101", "albumName": "叶惠美", "qualitys": [{"type": "128k", "size": "4M"}]})
            con.execute("INSERT INTO my_list VALUES ('love', '收藏', 'wy')")
            con.execute("INSERT INTO my_list VALUES ('user_pl_1', '深夜单曲', 'wy')")
            # 历史存量：晴天已在收藏里
            con.execute("INSERT INTO my_list_music_info VALUES ('love', 'wy_101', '晴天', '周杰伦', 'wy', '04:29', ?)", (meta,))
            con.commit()

            _cfg, app = _make_app(td_p / "app")
            try:
                # 第 1 次同步：建立基线，0 条新信号（绝不把存量历史刷成新事件）
                st1 = app.import_library(db=str(lx_db))
                self.assertEqual(st1["sync_signals"], {"like": 0, "unlike": 0, "playlist_add": 0})
                self.assertEqual(app.preferences()["signal_counts"].get("like", 0), 0)

                # 用户在洛雪里把未在播放的《特别的人》加入收藏，并把《其实》加入自建歌单
                meta2 = json.dumps({"songId": "202", "albumName": "危险世界", "qualitys": [{"type": "128k", "size": "4M"}]})
                meta3 = json.dumps({"songId": "303", "albumName": "意外", "qualitys": [{"type": "128k", "size": "4M"}]})
                con.execute("INSERT INTO my_list_music_info VALUES ('love', 'wy_202', '特别的人', '方大同', 'wy', '04:18', ?)", (meta2,))
                con.execute("INSERT INTO my_list_music_info VALUES ('user_pl_1', 'wy_303', '其实', '薛之谦', 'wy', '04:02', ?)", (meta3,))
                con.commit()

                st2 = app.import_library(db=str(lx_db))
                self.assertEqual(st2["sync_signals"], {"like": 1, "unlike": 0, "playlist_add": 1})
                sc = app.preferences()["signal_counts"]
                self.assertEqual(sc.get("like"), 1)
                self.assertEqual(sc.get("playlist_add"), 1)

                # 重复同步同一快照：严格幂等，不再新增
                st3 = app.import_library(db=str(lx_db))
                self.assertEqual(st3["sync_signals"], {"like": 0, "unlike": 0, "playlist_add": 0})
                self.assertEqual(app.preferences()["signal_counts"].get("like"), 1)

                # 若 SSE 通道 1 刚刚已经为《迷》记了 like，紧接着同步发现它进 love 时绝不重复记两次
                app.ingest([R.explicit_event(R.EV_LIKE, "d:a1", time.time())])
                meta4 = json.dumps({"songId": "404", "albumName": "迷", "qualitys": [{"type": "128k", "size": "4M"}]})
                con.execute("INSERT INTO my_list_music_info VALUES ('love', 'wy_404', '迷', '蔡徐坤', 'wy', '03:48', ?)", (meta4,))
                con.commit()
                st4 = app.import_library(db=str(lx_db))
                self.assertEqual(st4["sync_signals"]["like"], 0)
                self.assertEqual(app.preferences()["signal_counts"].get("like"), 2)  # 1 (特别的人) + 1 (迷 via SSE)

                # 取消收藏《特别的人》后再重新收藏：正常记录 unlike 与新的 like
                con.execute("DELETE FROM my_list_music_info WHERE listId='love' AND name='特别的人'")
                con.commit()
                st5 = app.import_library(db=str(lx_db))
                self.assertEqual(st5["sync_signals"]["unlike"], 1)
                self.assertEqual(app.preferences()["signal_counts"].get("unlike"), 1)
            finally:
                app.store.close()
                con.close()

    def test_macos_opener_uses_background_flag_g(self):
        with mock.patch.object(pusher.platform, "system", return_value="Darwin"):
            self.assertEqual(pusher._opener(), ["open", "-g"])


class TestAutoDJ(unittest.TestCase):
    def test_persistence_across_restart_and_never_interrupts_on_enable(self):
        """开启 Auto-DJ 持久化到 SQLite，重启自动恢复，且开启瞬间绝不向洛雪发送切歌推送。"""
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td))
            pushed = []
            try:
                app.collector = FakeCollector({"status": "playing", "name": "迷", "singer": "蔡徐坤",
                                               "duration": 228.0, "progress": 30.0, "volume": 100, "mute": False})
                with mock.patch.object(pusher, "open_url", side_effect=lambda u, d=False: (pushed.append(u), {"url": u, "opened": True})[1]):
                    st = app.autodj.configure(enabled=True, scope="discover", prequeue_seconds=20.0)
                    self.assertTrue(st["enabled"])
                    self.assertEqual(st["scope"], "discover")
                    self.assertEqual(st["prequeue_seconds"], 20.0)
                    self.assertIsNotNone(st["next_up"])
                    self.assertFalse(st["next_up"]["prequeued"])
                    self.assertEqual(pushed, [])                # 开启时不打断、不推送！
            finally:
                app.autodj.stop()
                app.store.close()

            # 重启新 App：自动恢复 enabled / scope / prequeue_seconds
            app2 = server.App(cfg, demo=False)
            try:
                st2 = app2.autodj.status()
                self.assertTrue(st2["enabled"])
                self.assertEqual(st2["scope"], "discover")
                self.assertEqual(st2["prequeue_seconds"], 20.0)
            finally:
                app2.autodj.stop()
                app2.store.close()

    def test_prequeue_timing_anti_jitter_and_strict_idempotency(self):
        """开播即预排：新歌稳定播放 >=3s 立刻静默预排队首一次；同曲严格幂等，尾声兜底不重复推。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0                      # 测控时手动步进 evaluate_once
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "迷", "singer": "蔡徐坤",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", prequeue_seconds=25.0, min_played_seconds=15.0)
                    app.autodj.stop()                           # 停止后台轮询，完全由测试时钟步进
                    app.autodj._last_play_id = None
                    # t=1000: 刚开播 progress=10s -> 待命，尚未满稳定阈值
                    st = app.autodj.evaluate_once(now=1000.0)
                    self.assertEqual(st["phase"], "standby")
                    self.assertEqual(len(calls), 0)

                    # 防抖：t=1001.5 才播了 1.5s（即使进度已到 180s）不预排，避免加载/拖动抖动误触发
                    col.latest["progress"] = 180.0
                    st = app.autodj.evaluate_once(now=1001.5)
                    self.assertEqual(len(calls), 0)

                    # t=1003.5 稳定播放 3.5s >= 3s：立刻开播预排 1 次 play_later=True（不再等尾声）！
                    col.latest["progress"] = 181.0
                    st = app.autodj.evaluate_once(now=1003.5)
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0][1]["play_later"])
                    self.assertEqual(st["phase"], "prequeued")
                    self.assertTrue(st["next_up"]["prequeued"])
                    self.assertEqual(st["queued_count"], 1)

                    # 严格幂等：之后多次 tick（含尾声 180s/195s）绝不再推第 2 次
                    for prog, ts in ((182.0, 1182.0), (188.0, 1188.0), (195.0, 1195.0)):
                        col.latest["progress"] = prog
                        app.autodj.evaluate_once(now=ts)
                    self.assertEqual(len(calls), 1)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_user_manual_switch_keeps_autodj_on_and_adapts_context(self):
        """用户在洛雪点选另一首歌（playList 会清空 tempPlayList）：Auto-DJ 保持开启不退出，旧预排曲不作 ghost，
        新歌稳定开播并过同曲冷却后自动补排队首一次；播完/next 时洛雪自然接到它，之后按新歌重新开播预排。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "迷", "singer": "蔡徐坤",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="mixed", prequeue_seconds=25.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=1003.0)          # 开播 3s 即预排
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(app.autodj.phase, "prequeued")
                    preq_tid = calls[0][0][0]["track_id"]

                    # 用户在洛雪点选《晴天 - 周杰伦》：洛雪 playList 清空稍后列表，旧预排不作 ghost、也不立刻重推
                    col.latest.update({"name": "晴天", "singer": "周杰伦", "duration": 269.0, "progress": 2.0})
                    st = app.autodj.evaluate_once(now=1005.0)
                    self.assertTrue(st["enabled"])              # 绝不退出！
                    self.assertEqual(len(calls), 1)             # 新歌未稳定满 3s 不补排
                    self.assertIsNone(st["prequeued_track_id"])
                    self.assertIn("晴天", st["last_action"])
                    self.assertIn("清空", st["last_action"])
                    self.assertEqual(app.autodj._stale_prequeued_tracks, [])

                    # 稳定开播满 3s：按当前上下文队首自动补排一次（旧预排已随清空失效，新队首不重复）
                    col.latest["progress"] = 8.0
                    st_requeue = app.autodj.evaluate_once(now=1012.0)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(calls[1][1]["play_later"])
                    preq_tid2 = calls[1][0][0]["track_id"]
                    self.assertEqual(preq_tid2, st_requeue["next_up"]["track_id"])
                    self.assertEqual(st_requeue["phase"], "prequeued")

                    # 严格幂等：同一播放实例后续 tick 绝不再推第 3 次
                    col.latest["progress"] = 16.0
                    app.autodj.evaluate_once(now=1019.0)
                    self.assertEqual(len(calls), 2)

                    # 《晴天》播到尾声/播完，洛雪自然接到补排的队首：无缝接播并顺延队首
                    col.latest["progress"] = 268.0
                    app.autodj.evaluate_once(now=1275.0)
                    preq_tr = app.catalog.get(preq_tid2)
                    col.latest.update({"name": preq_tr.title, "singer": preq_tr.artist_name,
                                       "duration": float(preq_tr.duration), "progress": 1.0})
                    st2 = app.autodj.evaluate_once(now=1277.0)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("已无缝接播", st2["last_action"])
                    self.assertNotEqual(st2["next_up"]["track_id"], preq_tid2)

                    # 推荐曲稳定播放 3s 后立刻预排下一首，真正做到“永远有一首在待播”
                    col.latest["progress"] = 5.0
                    st3 = app.autodj.evaluate_once(now=1280.5)
                    self.assertEqual(len(calls), 3)
                    self.assertTrue(calls[2][1]["play_later"])
                    self.assertNotEqual(calls[2][0][0]["track_id"], preq_tid2)
                    self.assertEqual(st3["phase"], "prequeued")
            finally:
                app.autodj.stop()
                app.store.close()

    def test_paused_and_idle_noise_never_push(self):
        """暂停 / 空闲噪音 / 静音期间安静等待，绝不推送打扰。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "paused", "name": "迷", "singer": "蔡徐坤",
                                     "duration": 200.0, "progress": 190.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="mixed", prequeue_seconds=25.0, min_played_seconds=5.0)
                    st = app.autodj.evaluate_once(now=1000.0)
                    self.assertEqual(st["phase"], "paused")
                    self.assertEqual(calls, [])

                    # 切到播放但处于空闲噪音（unfocused）
                    col.latest["status"] = "playing"
                    app.tracker.set_noise("unfocused", True)
                    st2 = app.autodj.evaluate_once(now=1050.0)
                    self.assertEqual(st2["phase"], "idle_noise")
                    self.assertEqual(calls, [])

                    # 解除空闲噪音但静音
                    app.tracker.set_noise("unfocused", False)
                    col.latest["mute"] = True
                    st3 = app.autodj.evaluate_once(now=1100.0)
                    self.assertEqual(st3["phase"], "idle_noise")
                    self.assertEqual(calls, [])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_source_error_on_autodj_track_recovers_with_next_healthy_candidate(self):
        """发现池曲目（无曲库多源条目）searchPlay 确认失败且洛雪未恢复时，自动平滑切到下一首健康候选。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app.autodj.recovery_grace_seconds = 0.0             # 测试中同步补推，便于确定性断言
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "迷", "singer": "蔡徐坤",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", prequeue_seconds=25.0, min_played_seconds=10.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 180.0
                    app.autodj.evaluate_once(now=1170.0)
                    self.assertEqual(len(calls), 1)
                    queued_tid = calls[0][0][0]["track_id"]

                    # 该预排歌曲切过去后停在 error（未恢复）并触发 source_error
                    col.latest.update({"status": "error", "name": app.catalog.get(queued_tid).title, "duration": 0.0})
                    app.ingest([{"event_id": "err1", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": queued_tid}])
                    self.assertEqual(len(calls), 2)
                    recovered_tid = calls[1][0][0]["track_id"]
                    self.assertNotEqual(recovered_tid, queued_tid)
                    self.assertFalse(calls[1][1]["play_later"])  # 坏源补推立即切过去救场
                    self.assertEqual(app.autodj.recovered_count, 1)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_collector_waits_for_lx_internal_source_switch_recovery(self):
        """洛雪报错后内部自行换源（getOtherSource）并在宽限期内恢复 playing：绝不误判 source_error。"""
        import socket

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        seen = []
        cfg = Config.load().override("lx.source_error_debounce_seconds", 0.35).override("lx.source_error_skip_confirm_seconds", 0.15)
        col = Collector(cfg, PlayTracker(cfg, resolver=lambda t, s: (f"t:{t}", None)), seen.extend, "127.0.0.1", port)
        with col.lock:
            col.latest.update({"status": "error", "name": "晴天", "singer": "周杰伦", "duration": 0.0})
        col._on_status("error", time.time())
        time.sleep(0.12)
        # 洛雪自行换源成功，恢复 playing！
        with col.lock:
            col.latest.update({"status": "playing", "duration": 269.0, "progress": 1.0})
        col._on_status("playing", time.time())
        time.sleep(0.35)
        self.assertEqual(seen, [])                              # 绝不误报 source_error！

        # 反向场景：洛雪真正全源失败，持续 error 超过 error_skip_confirm 后由洛雪 autoSkipOnError 切走 -> 准确记一次
        t0 = time.time()
        with col.lock:
            col.latest.update({"status": "error", "name": "坏歌", "singer": "甲", "duration": 0.0})
        col._on_status("error", t0)
        col._settle_error_before_switch(t0 + 0.25)
        self.assertEqual([(e["type"], e["track_id"]) for e in seen], [(R.EV_SOURCE_ERROR, "t:坏歌")])

    def test_autodj_waits_for_lx_recovery_before_dropping_track(self):
        """Auto-DJ 收到 source_error 时先等洛雪自行换源；宽限期内恢复 playing 则绝不切歌、不扣音源分。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app.autodj.recovery_grace_seconds = 0.5
            calls = []
            try:
                col = FakeCollector({"status": "error", "name": "晴天", "singer": "周杰伦",
                                     "duration": 0.0, "progress": 0.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="library")
                    app.autodj.stop()
                    app.autodj._playing_autodj_track = {"track_id": "d:e1", "title": "晴天", "singer": "周杰伦"}

                    # 0.15s 后洛雪自行换源恢复播放《晴天》
                    def lx_recovers():
                        time.sleep(0.15)
                        with col.lock:
                            col.latest.update({"status": "playing", "name": "晴天", "singer": "周杰伦",
                                               "duration": 269.0, "progress": 1.2})

                    threading.Thread(target=lx_recovers, daemon=True).start()
                    app.ingest([{"event_id": "err_rec", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": "d:e1"}])
                    time.sleep(0.45)
                    self.assertEqual(calls, [])                  # 绝不切歌、绝不重复推！
                    self.assertEqual(app.autodj.recovered_count, 0)
                    self.assertIn("洛雪自行换源恢复", app.autodj.last_action)
                    self.assertNotIn("d:e1", app.autodj._failed_ids)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_autodj_same_song_multisource_and_search_rescue_before_next_song(self):
        """持续失败时优先同首歌换其他音源重推 → 再跨源 searchPlay 抢救一次 → 全源耗尽后才切下一首。"""
        with tempfile.TemporaryDirectory() as td:
            cat = _rich_catalog()
            # 给《修炼爱情》配置 kw + wy 两个音源条目
            cat.get("d:d1").lx_entries = [
                {"source": "kw", "songmid": "kw_1", "types": [{"type": "128k", "size": "4M"}], "playable": True},
                {"source": "wy", "songmid": "wy_1", "types": [{"type": "128k", "size": "4M"}], "playable": True},
            ]
            _cfg, app = _make_app(Path(td), cat)
            app.autodj.poll_seconds = 60.0
            app.autodj.recovery_grace_seconds = 0.0
            calls = []
            try:
                col = FakeCollector({"status": "error", "name": "修炼爱情", "singer": "林俊杰",
                                     "duration": 0.0, "progress": 0.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="library")
                    app.autodj.stop()
                    # 模拟刚用 kw 源推了《修炼爱情》
                    app.autodj._playing_autodj_track = {"track_id": "d:d1", "title": "修炼爱情", "singer": "林俊杰"}
                    app.autodj._record_attempt("d:d1", {"mode": "exact", "entry": cat.get("d:d1").lx_entries[0]})

                    # 第 1 次失败（kw 挂了）→ 绝不丢弃《修炼爱情》，立刻切换同一首歌的 wy 源！
                    app.ingest([{"event_id": "e1", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": "d:d1"}])
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], "d:d1")
                    self.assertEqual(calls[0][0][0]["source"], "wy")
                    self.assertFalse(calls[0][1].get("force_search", False))
                    self.assertEqual(app.autodj.same_song_rescued_count, 1)
                    self.assertEqual(app.autodj.recovered_count, 0)

                    # 第 2 次失败（wy 也挂了）→ 精确条目用尽，再用 searchPlay 跨源检索同一首歌抢救一次！
                    app.ingest([{"event_id": "e2", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": "d:d1"}])
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][0][0]["track_id"], "d:d1")
                    self.assertTrue(calls[1][1].get("force_search", False))
                    self.assertEqual(app.autodj.same_song_rescued_count, 2)
                    self.assertEqual(app.autodj.recovered_count, 0)

                    # 第 3 次失败（所有源 + 跨源检索均耗尽）→ 此时才平滑切换到下一首健康推荐（《晴天》）！
                    app.ingest([{"event_id": "e3", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": "d:d1"}])
                    self.assertEqual(len(calls), 3)
                    self.assertNotEqual(calls[2][0][0]["track_id"], "d:d1")
                    self.assertEqual(calls[2][0][0]["track_id"], "d:e1")
                    self.assertEqual(app.autodj.recovered_count, 1)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_manual_retry_waits_for_lx_recovery_and_falls_back_to_search_rescue(self):
        """非 Auto-DJ 手动点播单源曲库歌失败：宽限期未恢复时尝试一次跨源 searchPlay 抢救同一首歌。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.cfg = app.cfg.override("lx.error_recovery_grace_seconds", 0.05)
            calls = []
            try:
                col = FakeCollector({"status": "error", "name": "晴天", "singer": "周杰伦",
                                     "duration": 0.0, "progress": 0.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(pusher, "open_url", side_effect=lambda u, d=False: (calls.append(u), {"url": u, "opened": True})[1]):
                    app.push([{"track_id": "d:e1", "recommend_source": "similar", "strategy_id": "manual"}], play_later=False)
                    self.assertEqual(len(calls), 1)
                    self.assertIn("lxmusic://music/play?", calls[0])    # 首次走精确播放

                    app.ingest([{"event_id": "merr1", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": "d:e1"}])
                    time.sleep(0.25)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("lxmusic://music/searchPlay?", calls[1])   # 单源失败后走跨源 searchPlay 抢救同一首！
                    self.assertEqual(app.retry_stats["search_rescued"], 1)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_next_up_actions_reroll_dislike_play_now_and_seeds(self):
        """下一首预告支持一键换一首、不想听（软排除+换歌）、立即播放与种子续播切换。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                app.collector = FakeCollector({"status": "playing", "name": "迷", "singer": "蔡徐坤",
                                               "duration": 228.0, "progress": 20.0, "volume": 100, "mute": False})
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    st = app.autodj.configure(enabled=True, scope="mixed")
                    first_tid = st["next_up"]["track_id"]

                    st_reroll = app.autodj.action("reroll")
                    second_tid = st_reroll["next_up"]["track_id"]
                    self.assertNotEqual(second_tid, first_tid)

                    st_dis = app.autodj.action("dislike")
                    self.assertNotEqual(st_dis["next_up"]["track_id"], second_tid)
                    self.assertEqual(app.preferences()["signal_counts"].get("dislike"), 1)

                    third_tid = st_dis["next_up"]["track_id"]
                    st_now = app.autodj.action("play_now")
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], third_tid)
                    self.assertFalse(calls[0][1]["play_later"])
                    self.assertNotEqual(st_now["next_up"]["track_id"], third_tid)

                    # 种子续播与回归个性化漫游
                    st_seed = app.autodj.configure(seed_ids=["d:e1"])
                    self.assertEqual(st_seed["seed_ids"], ["d:e1"])
                    st_clear = app.autodj.action("clear_seeds")
                    self.assertEqual(st_clear["seed_ids"], [])
            finally:
                app.autodj.stop()
                app.store.close()


class TestAutoDJHttpAndCli(unittest.TestCase):
    def test_http_endpoints_sse_and_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # GET /api/autodj
                with urlopen(f"{base}/api/autodj", timeout=3) as r:
                    dj = json.loads(r.read().decode("utf-8"))
                self.assertFalse(dj["enabled"])

                # CLI ./lxrec autodj on --scope discover --port <port>
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(["autodj", "on", "--scope", "discover", "--prequeue-seconds", "22", "--port", str(port)])
                self.assertEqual(rc, 0)
                self.assertIn("已开启", buf.getvalue())

                # GET /api/status 包含 autodj
                with urlopen(f"{base}/api/status", timeout=3) as r:
                    st = json.loads(r.read().decode("utf-8"))
                self.assertTrue(st["autodj"]["enabled"])
                self.assertEqual(st["autodj"]["scope"], "discover")
                self.assertEqual(st["autodj"]["prequeue_seconds"], 22.0)

                # SSE /api/stream 推送包含 autodj 字段
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", "/api/stream")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                event_line = resp.readline().decode("utf-8").strip()
                data_line = resp.readline().decode("utf-8").strip()
                conn.close()
                self.assertEqual(event_line, "event: status")
                stream_payload = json.loads(data_line.split("data: ", 1)[1])
                self.assertTrue(stream_payload["autodj"]["enabled"])

                # POST /api/autodj/action reroll
                req = Request(f"{base}/api/autodj/action", data=json.dumps({"action": "reroll"}).encode("utf-8"),
                              headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(req, timeout=3) as r:
                    act = json.loads(r.read().decode("utf-8"))
                self.assertIsNotNone(act["next_up"])

                # CLI ./lxrec autodj off
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli.main(["autodj", "off", "--port", str(port)])
                self.assertEqual(rc2, 0)
                self.assertIn("已关闭", buf2.getvalue())
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.autodj.stop()
                app.store.close()

    def test_cli_autodj_offline_fallback_persists_to_sqlite(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "local.json"
            cfg_path.write_text(json.dumps({
                "paths": {"data_dir": str(Path(td) / "data"), "output_dir": str(Path(td) / "out")},
                "server": {"port": 59997},
            }), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--config", str(cfg_path), "autodj", "on", "--scope", "library", "--port", "59997"])
            self.assertEqual(rc, 0)
            self.assertIn("离线配置已持久化", buf.getvalue())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["--config", str(cfg_path), "autodj", "status", "--port", "59997", "--json"])
            self.assertEqual(rc2, 0)
            info = json.loads(buf2.getvalue())
            self.assertTrue(info["enabled"])
            self.assertEqual(info["scope"], "library")
            self.assertFalse(info["online"])


if __name__ == "__main__":
    unittest.main()
