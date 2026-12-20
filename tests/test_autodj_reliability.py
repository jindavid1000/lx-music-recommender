"""Auto-DJ 队列可靠性、searchPlay 参数清洗与预排落空/30s 试听截断自动接管测试。

全部推送与外部调用均使用 mock，绝不触碰本机运行中的洛雪桌面版或仓库 data/、outputs/。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import unquote
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec import server  # noqa: E402
from lxrec.catalog import Catalog, Track, normalize_key, to_simplified, tracks_equivalent  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.lx import pusher  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.web import load_dashboard_html  # noqa: E402


class FakeCollector:
    def __init__(self, latest=None):
        self.lock = threading.Lock()
        self.latest = dict(latest or {})
        self.running = True
        self.sample_seconds = 3.0
        self.last_read = time.time()
        self.last_error = None

    def describe(self):
        return {
            "running": self.running,
            "sample_seconds": self.sample_seconds,
            "stats": {"samples": 1, "plays": 1, "reconnects": 0},
            "last_error": self.last_error,
            "sse_last_event_age": 0.1,
        }

    def stop(self):
        self.running = False


def _reliability_catalog() -> Catalog:
    return Catalog({
        "d:now": Track(
            id="d:now", title="你还要我怎样", artist_id="ar:xzq", artist_name="薛之谦", album="意外",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=200, origin="discover",
        ),
        "d:trad": Track(
            id="d:trad", title="偉大的渺小", artist_id="ar:jj", artist_name="林俊杰", album="偉大的渺小",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情", "钢琴"], duration=277, origin="discover",
        ),
        "d:faxue": Track(
            id="d:faxue", title="发如雪", artist_id="ar:jay", artist_name="周杰伦", album="11月的萧邦",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情", "中国风"], duration=301, origin="discover",
        ),
        "d:yanyuan": Track(
            id="d:yanyuan", title="演員", artist_id="ar:xzq", artist_name="薛之谦", album="初学者",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=261, origin="discover",
        ),
        "d:qiangwei": Track(
            id="d:qiangwei", title="手心的蔷薇 (feat. 邓紫棋)", artist_id="ar:jj", artist_name="林俊杰", album="新地球",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=280, origin="discover",
        ),
        "d:placeholder": Track(
            id="d:placeholder", title="拼命无恙", artist_id="ar:ljq", artist_name="林家谦", album="拼命无恙 - Single",
            genre="粤语流行", subgenre="港乐粤语抒情", tags=["华语流行", "抒情"], duration=240, origin="discover",
        ),
        "l:jiangnan": Track(
            id="l:jiangnan", title="江南", artist_id="ar:jj", artist_name="林俊杰", album="第二天堂",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=267, origin="library",
            lx_entries=[
                {"source": "kw", "songmid": "93157", "types": [{"type": "128k", "size": "4.1Mb"}], "playable": True},
                {"source": "wy", "songmid": "108914", "types": [{"type": "128k", "size": "4.1Mb"}], "playable": True},
            ],
        ),
        "l:default_slip": Track(
            id="l:default_slip", title="美人鱼", artist_id="ar:jj", artist_name="林俊杰", album="第二天堂",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=254, origin="library",
            lx_entries=[
                {"source": "kw", "songmid": "93151", "types": [{"type": "128k", "size": "4.0Mb"}], "playable": True},
            ],
        ),
        "l:manual_pick": Track(
            id="l:manual_pick", title="爱笑的眼睛", artist_id="ar:jj", artist_name="林俊杰", album="她说",
            genre="华语流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=253, origin="library",
            lx_entries=[
                {"source": "wy", "songmid": "108915", "types": [{"type": "128k", "size": "4.0Mb"}], "playable": True},
            ],
        ),
    })


def _make_app(tmp: Path, catalog: Catalog = None):
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load().override("paths.data_dir", str(data_dir)).override("paths.output_dir", str(out_dir))
    cat = catalog if catalog is not None else _reliability_catalog()
    cat.save(data_dir / "runtime_catalog.json")
    return cfg, server.App(cfg, demo=False)


class TestSearchPlayAndPlaySanitization(unittest.TestCase):
    def test_search_play_cleans_traditional_nfkc_suffixes_album_and_long_singers(self):
        """按洛雪 v2.12.7 findMusic 规则清洗繁简/兼容字/冗余后缀/iTunes单曲标/超长多艺人，保留真实版本标记。"""
        # 繁简 + NFKC 兼容汉字，同时保留陶喆/杨千嬅等专名用字
        self.assertEqual(to_simplified("偉大的渺小"), "伟大的渺小")
        self.assertEqual(to_simplified("演員 剛剛好 一葷一素 凉城 给我⼀场噩梦也好"), "演员 刚刚好 一荤一素 凉城 给我一场噩梦也好")
        self.assertEqual(to_simplified("陶喆 杨千嬅 毕雯珺"), "陶喆 杨千嬅 毕雯珺")
        self.assertEqual(normalize_key("偉大的渺小"), normalize_key("伟大的渺小"))
        self.assertEqual(normalize_key("演員"), normalize_key("演员"))

        # (feat. ...) / [with ...] / (剧集《...》主题曲) / (Lover) 被清洗，(Live) 被保留
        c1 = pusher.clean_search_params("手心的蔷薇 (feat. 邓紫棋)", "林俊杰", "新地球", "04:40")
        self.assertEqual(c1, {"name": "手心的蔷薇", "singer": "林俊杰", "albumName": "新地球", "interval": "04:40"})

        c2 = pusher.clean_search_params("凤凰于飞 (Live)", "林俊杰", "梦想的声音第二季 第7期", "05:38")
        self.assertEqual(c2["name"], "凤凰于飞 (Live)")

        c3 = pusher.clean_search_params("我对缘分小心翼翼 (剧集《逐玉》主题曲)", "林俊杰", "我对缘分小心翼翼 (剧集《逐玉》主题曲) - Single", "04:42")
        self.assertEqual(c3["name"], "我对缘分小心翼翼")
        self.assertEqual(c3["albumName"], "")                   # - Single 丢弃，避免 Pass 3 严格相等拦截

        c4 = pusher.clean_search_params("交换余生", "林俊杰", "倖存者 - EP", "04:36")
        self.assertEqual(c4["albumName"], "")                   # - EP 丢弃

        c5 = pusher.clean_search_params("浪漫血液", "林俊杰", "新地球 - 人 (Special Edition)", "04:32")
        self.assertEqual(c5["albumName"], "新地球 - 人")

        # 超长多艺人裁剪 + relaxed 模式进一步精简为第一主艺人且省去 albumName/interval
        many_singers = ", ".join(f"艺人{i}" for i in range(1, 21))
        c6 = pusher.clean_search_params("Forever (Live)", many_singers, "合集", "03:44", relaxed=False)
        self.assertEqual(c6["name"], "Forever (Live)")
        self.assertEqual(c6["singer"], "艺人1、艺人2")
        c6_rel = pusher.clean_search_params("Forever (Live)", many_singers, "合集", "03:44", relaxed=True)
        self.assertEqual(c6_rel, {"name": "Forever (Live)", "singer": "艺人1", "albumName": "", "interval": ""})

        # search_play_url 编码后的 JSON 不含冗余脏字段
        url = pusher.search_play_url("偉大的渺小", "林俊杰", "偉大的渺小 - Single", interval="04:37", play_later=True)
        payload = json.loads(unquote(url.split("data=", 1)[1]))
        self.assertEqual(payload, {"name": "伟大的渺小", "singer": "林俊杰", "interval": "04:37", "playLater": True})

    def test_app_push_omits_placeholder_duration_and_supports_relaxed_search(self):
        """App.push 对 discover 占位默认时长 240s 不传 interval，且 relaxed_search=True 省去 albumName 与 interval。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            urls = []
            try:
                with mock.patch.object(pusher, "open_url", side_effect=lambda u, d=False: (urls.append(u), {"url": u, "opened": True})[1]):
                    app.push([{"track_id": "d:placeholder", "recommend_source": "similar", "strategy_id": "autodj"}], play_later=True)
                    p1 = json.loads(unquote(urls[0].split("data=", 1)[1]))
                    self.assertNotIn("interval", p1)
                    self.assertNotIn("albumName", p1)

                    app.push([{"track_id": "d:yanyuan", "recommend_source": "similar", "strategy_id": "autodj"}],
                             play_later=False, force_search=True, relaxed_search=True)
                    p2 = json.loads(unquote(urls[1].split("data=", 1)[1]))
                    self.assertEqual(p2, {"name": "演员", "singer": "薛之谦", "playLater": False})
            finally:
                app.autodj.stop()
                app.store.close()

    def test_play_url_and_entry_problem_enforce_lx_music_validation_rules(self):
        """play_url / entry_problem 严格对齐洛雪 qualityFilter 与 dataVerify，防止弹窗抢焦点。"""
        # 仅含洛雪不支持的音质类型
        bad_q = {"source": "kw", "songmid": "123", "types": [{"type": "ape", "size": "30Mb"}]}
        self.assertIn("支持的音质", pusher.entry_problem(bad_q))

        # 含混杂音质与数字 size、超长标题：自动过滤并规范化
        mixed = {
            "source": "wy",
            "songmid": "456",
            "album_name": "专辑" * 120,
            "types": [{"type": "ape", "size": "30Mb"}, {"type": "128k", "size": 4096}],
        }
        self.assertEqual(pusher.entry_problem(mixed), "")
        url = pusher.play_url("歌" * 250, "人" * 250, mixed)
        payload = json.loads(unquote(url.split("data=", 1)[1]))
        self.assertEqual(len(payload["name"]), 200)
        self.assertEqual(len(payload["singer"]), 200)
        self.assertEqual(len(payload["albumName"]), 200)
        self.assertEqual(payload["types"], [{"type": "128k", "size": "4096"}])


class TestAutoDJTakeoverAndSovereignty(unittest.TestCase):
    def test_normal_play_later_hit_with_traditional_to_simplified_and_collab_singer(self):
        """繁简差异（偉大的渺小 vs 伟大的渺小）与合作艺人展示差异均能识别为无缝接播，绝不误接管。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.action("pin_next", track_id="d:trad")
                    app.autodj.evaluate_once(now=1000.0)

                    # 播到尾声预排《偉大的渺小》
                    col.latest["progress"] = 175.0
                    st_preq = app.autodj.evaluate_once(now=1175.0)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], "d:trad")
                    self.assertTrue(calls[0][1]["play_later"])
                    self.assertTrue(st_preq["next_up"]["prequeued"])

                    # 播完后洛雪无缝接播简体名《伟大的渺小 - 林俊杰》
                    col.latest["progress"] = 199.0
                    app.autodj.evaluate_once(now=1199.0)
                    col.latest.update({"name": "伟大的渺小", "singer": "林俊杰", "duration": 277.0, "progress": 1.0})
                    st_hit = app.autodj.evaluate_once(now=1201.0)
                    self.assertEqual(len(calls), 1)             # 零接管推送！
                    self.assertEqual(st_hit["prequeue_miss_count"], 0)
                    self.assertEqual(st_hit["takeover_count"], 0)
                    self.assertIn("已无缝接播", st_hit["last_action"])
                    self.assertNotEqual(st_hit["next_up"]["track_id"], "d:trad")

                    # 合作艺人展示差异：预排《手心的蔷薇 (feat. 邓紫棋) - 林俊杰》，洛雪实际播《手心的蔷薇 - 林俊杰、邓紫棋》
                    app.autodj.action("pin_next", track_id="d:qiangwei")
                    col.latest["progress"] = 250.0
                    app.autodj.evaluate_once(now=1450.0)
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][0][0]["track_id"], "d:qiangwei")
                    col.latest["progress"] = 276.0
                    app.autodj.evaluate_once(now=1476.0)
                    col.latest.update({"name": "手心的蔷薇", "singer": "林俊杰、邓紫棋", "duration": 280.0, "progress": 1.0})
                    st_collab = app.autodj.evaluate_once(now=1478.0)
                    self.assertEqual(len(calls), 2)             # 同样识别为无缝接播，不误接管！
                    self.assertEqual(st_collab["prequeue_miss_count"], 0)
                    self.assertEqual(st_collab["takeover_count"], 0)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_short_30s_song_prequeues_early_enough_before_10s_preload_window(self):
        """短歌/30s 试听片段（duration=30s）在播满 9s（30%）即预排，为跨源搜索与 <10s 预加载留足 21s 余量。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 30.0, "progress": 1.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    self.assertEqual(len(calls), 0)

                    # 播到 9.5s（≥ 30 * 0.30 = 9.0s，剩余 20.5s <= 35s）即触发预排
                    col.latest["progress"] = 9.5
                    st = app.autodj.evaluate_once(now=1009.5)
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0][1]["play_later"])
                    self.assertEqual(st["phase"], "prequeued")
            finally:
                app.autodj.stop()
                app.store.close()

    def test_prequeue_silent_miss_triggers_relaxed_retry_then_advances_without_loop(self):
        """库外曲 playLater 静默未命中滑入试听列表：先精简关键词接管重试 1 次；若仍未响应则顺延下一首且不死循环。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.action("pin_next", track_id="d:yanyuan")
                    app.autodj.evaluate_once(now=1000.0)

                    # 尾声预排《演員》
                    col.latest["progress"] = 175.0
                    app.autodj.evaluate_once(now=1175.0)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], "d:yanyuan")
                    self.assertTrue(calls[0][1]["play_later"])

                    # 《你还要我怎样》自然播完（198/200），却滑入试听列表的《美人鱼》！
                    col.latest["progress"] = 198.0
                    app.autodj.evaluate_once(now=1198.0)
                    col.latest.update({"name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                    st1 = app.autodj.evaluate_once(now=1201.0)
                    self.assertEqual(st1["prequeue_miss_count"], 1)
                    self.assertEqual(st1["takeover_count"], 1)
                    self.assertEqual(len(calls), 2)
                    # 第 1 步：对《演員》退一步用精简 name+singer 立即接管重试（play_later=False, relaxed_search=True）
                    self.assertEqual(calls[1][0][0]["track_id"], "d:yanyuan")
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertTrue(calls[1][1].get("relaxed_search"))
                    self.assertIn("精简关键词接管重试", st1["last_action"])

                    # 4 秒后仍在等待接管响应：不重复推
                    col.latest["progress"] = 5.0
                    app.autodj.evaluate_once(now=1205.0)
                    self.assertEqual(len(calls), 2)

                    # 9 秒后若精简重试仍静默未开播（仍停在《美人鱼》）：自动把《演員》送冷却，顺延接管下一首！
                    col.latest["progress"] = 10.0
                    st2 = app.autodj.evaluate_once(now=1210.0)
                    self.assertEqual(len(calls), 3)
                    next_tid = calls[2][0][0]["track_id"]
                    self.assertNotEqual(next_tid, "d:yanyuan")
                    self.assertFalse(calls[2][1]["play_later"])
                    self.assertEqual(st2["takeover_count"], 2)
                    self.assertIn("d:yanyuan", app.autodj._failed_ids)

                    # 若顺延曲也超时未响应：can_advance=False 止损，绝不再继续接管推送（不死循环）！
                    col.latest["progress"] = 20.0
                    app.autodj.evaluate_once(now=1220.0)
                    takeover_calls = [c for c in calls if not c[1].get("play_later")]
                    self.assertEqual(len(takeover_calls), 2)       # 仍只有 2 次接管推送，没有第 3 次
                    # 旧预排曲（ghost）滞留期间只待命不追加，之后任何预排（play_later=True）都不算接管
                    self.assertTrue(all(c[1].get("play_later") for c in calls[3:]))
            finally:
                app.autodj.stop()
                app.store.close()

    def test_prequeue_flash_fail_skips_wasted_retry_and_takes_over_next_song(self):
        """复现线上真实《发如雪》场景：预排曲出队后后台瞬时报错（duration=0/error）滑入《美人鱼》→ 立刻跳过坏歌接管下一首。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.action("pin_next", track_id="d:faxue")
                    app.autodj.evaluate_once(now=1000.0)

                    # 预排《发如雪》
                    col.latest["progress"] = 175.0
                    app.autodj.evaluate_once(now=1175.0)
                    self.assertEqual(calls[0][0][0]["track_id"], "d:faxue")

                    # 播完前更新进度；随后 SSE 闪现《发如雪》duration=0 / status=error，0.8s 后滑入《美人鱼》
                    col.latest["progress"] = 199.0
                    app.autodj.evaluate_once(now=1199.0)
                    app.autodj.on_player_state({"status": "error", "name": "发如雪", "singer": "周杰伦", "duration": 0.0, "progress": 0.0})
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st = app.autodj.evaluate_once(now=1200.5)

                    # 直接推进到队列下一首（绝不重复推已证实源失效的《发如雪》）
                    self.assertEqual(len(calls), 2)
                    self.assertNotEqual(calls[1][0][0]["track_id"], "d:faxue")
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertEqual(st["prequeue_miss_count"], 1)
                    self.assertEqual(st["takeover_count"], 1)
                    self.assertIn("d:faxue", app.autodj._failed_ids)
                    self.assertIn("顺延接管", st["last_action"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_prequeue_miss_on_multisource_library_track_switches_to_healthy_exact_source(self):
        """复现线上真实《江南》场景：库内多源曲预排滑入试听列表 → 优先切换健康精确源（wy）直推接管同一首歌。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            # 模拟 kw 近期异常、wy 健康
            app._note_source_result("kw", False, "Too Bad")
            app._note_source_result("kw", False, "江南")
            app._note_source_result("wy", True)
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="mixed", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.action("pin_next", track_id="l:jiangnan")
                    app.autodj.evaluate_once(now=1000.0)

                    col.latest["progress"] = 175.0
                    app.autodj.evaluate_once(now=1175.0)
                    self.assertEqual(calls[0][0][0]["track_id"], "l:jiangnan")

                    col.latest["progress"] = 199.0
                    app.autodj.evaluate_once(now=1199.0)
                    col.latest.update({"name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                    st = app.autodj.evaluate_once(now=1201.0)

                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][0][0]["track_id"], "l:jiangnan")
                    self.assertEqual(calls[1][0][0]["source"], "wy")        # 优先选健康精确源 wy！
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertEqual(st["prequeue_miss_count"], 1)
                    self.assertEqual(st["takeover_count"], 1)
                    self.assertIn("切换健康源 wy", st["last_action"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_30s_trial_truncation_unprequeued_triggers_immediate_head_takeover(self):
        """30s 试听截断（总长 >60s 但在 ~29.5s 突然自然跳歌、且尚未预排）→ 立刻接管播放 RecQueue 队首。
        关闭开播即预排（prequeue_on_start_seconds=0）以覆盖“开播预排落空/未预排”的兜底路径。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 240.0, "progress": 2.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.prequeue_on_start_seconds = 0.0
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    expected_head = app.autodj.status()["next_up"]["track_id"]

                    # 播到 29.5s（远未到预排窗口）
                    col.latest["progress"] = 29.5
                    app.autodj.evaluate_once(now=1027.5)
                    self.assertEqual(len(calls), 0)

                    # 0.8s 后 30s 试听截断自动跳到了试听列表里的《美人鱼》！
                    col.latest.update({"name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st = app.autodj.evaluate_once(now=1028.3)

                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], expected_head)
                    self.assertFalse(calls[0][1]["play_later"])
                    self.assertEqual(st["prequeue_miss_count"], 0)
                    self.assertEqual(st["takeover_count"], 1)
                    self.assertIn("30s 试听截断", st["last_action"])
                    # 队列单一真相源：接管队首已被消费，列表与 next_up 严格一致
                    rows, _, _ = app.autodj.get_queue_view(record_impressions=False)
                    self.assertEqual(st["next_up"]["track_id"], rows[0]["track_id"])
                    self.assertNotIn(expected_head, [r["track_id"] for r in rows])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_user_sovereignty_mid_song_paused_loop_and_dashboard_manual_never_takeover(self):
        """严守用户主权：中途手切、暂停后手切、单曲循环、看板点播绝不误触发自动接管。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 240.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    # 1) 歌曲中途（95s / 240s）用户自己在洛雪手切到《爱笑的眼睛》：绝不抢播！
                    col.latest["progress"] = 95.0
                    app.autodj.evaluate_once(now=1085.0)
                    col.latest.update({"name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 1.0})
                    st1 = app.autodj.evaluate_once(now=1086.0)
                    self.assertEqual([c for c in calls if not c[1].get("play_later")], [])
                    self.assertEqual(len(calls), 1)               # 仅开播稳定 3s 后的正常静默预排
                    self.assertTrue(calls[0][1]["play_later"])
                    self.assertEqual(st1["takeover_count"], 0)
                    self.assertIn("跟随你刚点的", st1["last_action"])

                    # 2) 用户在 30s 处先暂停，再手动点另一首歌：绝不误判为 30s 试听截断！
                    col.latest["progress"] = 30.0
                    app.autodj.evaluate_once(now=1115.0)
                    col.latest["status"] = "paused"
                    app.autodj.evaluate_once(now=1116.0)
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                    st2 = app.autodj.evaluate_once(now=1118.0)
                    self.assertEqual([c for c in calls if not c[1].get("play_later")], [])
                    self.assertEqual(st2["takeover_count"], 0)

                    # 3) 单曲循环重播（同一首歌播到末尾后以新 play_id 从头重播）：绝不接管！
                    col.latest["progress"] = 252.0
                    app.autodj.evaluate_once(now=1369.0)
                    app.tracker.current = {
                        "play_id": "replay_new_pid",
                        "key": (normalize_key("美人鱼"), normalize_key("林俊杰")),
                        "track_id": "l:default_slip",
                        "status": "playing",
                        "listened": 1.0,
                        "last_ts": 1371.0,
                    }
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                    st_loop = app.autodj.evaluate_once(now=1371.0)
                    takeover_calls = [c for c in calls if not c[1].get("play_later")]
                    self.assertEqual(takeover_calls, [])        # 单曲循环绝不触发接管（play_later=False）
                    self.assertEqual(st_loop["takeover_count"], 0)

                    # 4) 看板点击立即播放《爱笑的眼睛》（即使当前曲已到 250/254s）：绝不接管覆盖！
                    app.tracker.current = None
                    col.latest["progress"] = 250.0
                    app.autodj.evaluate_once(now=1620.0)
                    app.autodj.on_track_played_now("l:manual_pick")
                    col.latest.update({"status": "playing", "name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 0.5})
                    st3 = app.autodj.evaluate_once(now=1621.0)
                    self.assertEqual(st3["takeover_count"], 0)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_takeover_circuit_breaker_prevents_infinite_loop_and_exposes_http_metrics(self):
        """连续接管达到上限自动熔断，且 /api/autodj、/api/status 与看板均清晰暴露接管与未命中计数。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app.autodj.takeover_cooldown_seconds = 0.0
            app.autodj.max_consecutive_takeovers = 2
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 195.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=35.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    # 连续 3 次自然播完均滑入非预期曲目，第 3 次触发熔断上限（max=2）
                    slips = [
                        ("美人鱼", "林俊杰", 254.0),
                        ("爱笑的眼睛", "林俊杰", 253.0),
                        ("江南", "林俊杰", 267.0),
                    ]
                    t = 1002.0
                    for sname, ssinger, sdur in slips:
                        col.latest.update({"status": "playing", "name": sname, "singer": ssinger, "duration": sdur, "progress": 1.0})
                        app.autodj.evaluate_once(now=t)
                        col.latest["progress"] = sdur - 2.0
                        app.autodj.evaluate_once(now=t + 2.0)
                        t += 5.0

                    st = app.autodj.status()
                    self.assertEqual(st["takeover_count"], 2)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("上限", st["last_action"])

                # HTTP /api/autodj 与 /api/status 暴露新指标且与 /api/recommendations 单一真相源一致
                with mock.patch.object(server.openapi, "probe", return_value=(False, "离线")):
                    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
                    port = httpd.server_address[1]
                    threading.Thread(target=httpd.serve_forever, daemon=True).start()
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/api/autodj", timeout=3) as r:
                            dj = json.loads(r.read().decode("utf-8"))
                        with urlopen(f"http://127.0.0.1:{port}/api/recommendations", timeout=3) as r:
                            recs = json.loads(r.read().decode("utf-8"))
                        self.assertEqual(dj["takeover_count"], 2)
                        self.assertIn("prequeue_miss_count", dj)
                        self.assertEqual(dj["next_up"]["track_id"], recs["items"][0]["track_id"])
                    finally:
                        httpd.shutdown()
                        httpd.server_close()

                # 看板展示接管/未命中统计与统一连播按钮，并通过 node --check
                html = load_dashboard_html()
                self.assertIn("自动接管", html)
                self.assertIn("预排未命中", html)
                self.assertIn("startUnifiedAutoDJ", html)
                node = shutil.which("node")
                if node:
                    res = subprocess.run([node, "--check", str(ROOT / "src/lxrec/web/app.js")],
                                         capture_output=True, text=True, timeout=15)
                    self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario6_manual_next_takeover_when_list_slips_to_next_list_track(self):
        """场景 6：Auto-DJ 开启 + 用户在非尾声点「下一首」→ 洛雪稍后列表为空、滑到试听列表顺序下一首 → 立刻兑现推荐队列队首。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                # 模拟洛雪 default 列表顺序：麦恩莉(0) → 美人鱼(1) → 爱笑的眼睛(2)
                app._lx_list_rows = [
                    {"name": "麦恩莉", "singer": "方大同", "list_id": "default", "order": 10, "entry": {"list_ids": ["default"]}},
                    {"name": "美人鱼", "singer": "林俊杰", "list_id": "default", "order": 20, "entry": {"list_ids": ["default"]}},
                    {"name": "爱笑的眼睛", "singer": "林俊杰", "list_id": "default", "order": 30, "entry": {"list_ids": ["default"]}},
                ]
                app._lx_list_rows_ts = time.time()
                col = FakeCollector({"status": "playing", "name": "麦恩莉", "singer": "方大同",
                                     "duration": 288.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    # 开播仅 1s（未满开播稳定 3s 预排判定）→ 尚未预排，稍后列表为空
                    col.latest["progress"] = 10.5
                    app.autodj.evaluate_once(now=1001.0)
                    self.assertEqual(calls, [])

                    # 用户立刻点「下一首」：洛雪 tempPlayList 为空，按列表顺序滑到试听列表下一首《美人鱼》！
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st = app.autodj.evaluate_once(now=1001.5)

                    self.assertEqual(len(calls), 1)
                    self.assertFalse(calls[0][1]["play_later"])
                    self.assertIn("autodj_manual_next", calls[0][0][0]["strategy_id"])
                    self.assertEqual(st["manual_next_takeover_count"], 1)
                    self.assertEqual(st["takeover_count"], 0)
                    self.assertIn("你点了下一首", st["last_action"])
                    # 被跳过的《麦恩莉》不进入 _failed_ids（它没坏）
                    self.assertNotIn("x:麦恩莉", [str(k) for k in app.autodj._failed_ids])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario7_manual_next_burst_advances_queue_without_bombing(self):
        """场景 7：用户连续快速点 3 次 next → 按队列顺序逐次推进（不重复推同一首），超过熔断上限后停止。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app.autodj.max_manual_next_burst = 3
            app.autodj.max_consecutive_takeovers = 5
            calls = []
            try:
                app._lx_list_rows = [
                    {"name": "麦恩莉", "singer": "方大同", "list_id": "default", "order": 10, "entry": {"list_ids": ["default"]}},
                    {"name": "美人鱼", "singer": "林俊杰", "list_id": "default", "order": 20, "entry": {"list_ids": ["default"]}},
                    {"name": "爱笑的眼睛", "singer": "林俊杰", "list_id": "default", "order": 30, "entry": {"list_ids": ["default"]}},
                    {"name": "十年", "singer": "陈奕迅", "list_id": "default", "order": 40, "entry": {"list_ids": ["default"]}},
                ]
                app._lx_list_rows_ts = time.time()
                col = FakeCollector({"status": "playing", "name": "麦恩莉", "singer": "方大同",
                                     "duration": 288.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=6)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    app.autodj._last_takeover_ts = 0.0

                    # 第 1 次 next：麦恩莉 → 美人鱼（列表顺序下一首）
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    app.autodj.evaluate_once(now=1002.0)
                    self.assertEqual(len(calls), 1)
                    # 第 2 次 next：用户对推荐曲不满意又点 next → 美人鱼 → 爱笑的眼睛
                    col.latest.update({"status": "playing", "name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 0.5})
                    app.autodj.evaluate_once(now=1005.0)
                    self.assertEqual(len(calls), 2)
                    # 第 3 次 next：爱笑的眼睛 → 十年
                    col.latest.update({"status": "playing", "name": "十年", "singer": "陈奕迅", "duration": 205.0, "progress": 0.5})
                    app.autodj.evaluate_once(now=1008.0)
                    self.assertEqual(len(calls), 3)
                    # 每次兑现的推荐曲都不同（严格按队列顺序推进，绝不重复推同一首）
                    pushed_ids = [c[0][0]["track_id"] for c in calls]
                    self.assertEqual(len(set(pushed_ids)), 3)
                    self.assertEqual(app.autodj.manual_next_takeover_count, 3)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario8_manual_next_boundaries_off_specific_pick_paused_and_dashboard(self):
        """场景 8：Auto-DJ 关闭零干预；用户点选具体歌曲不接管；暂停态 next 不抢播；看板操作不误接管。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                app._lx_list_rows = [
                    {"name": "麦恩莉", "singer": "方大同", "list_id": "default", "order": 10, "entry": {"list_ids": ["default"]}},
                    {"name": "美人鱼", "singer": "林俊杰", "list_id": "default", "order": 20, "entry": {"list_ids": ["default"]}},
                    {"name": "爱笑的眼睛", "singer": "林俊杰", "list_id": "default", "order": 30, "entry": {"list_ids": ["default"]}},
                ]
                app._lx_list_rows_ts = time.time()
                col = FakeCollector({"status": "playing", "name": "麦恩莉", "singer": "方大同",
                                     "duration": 288.0, "progress": 95.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    # a) Auto-DJ 关闭：手动 next 零干预（evaluate_once 直接返回 off）
                    app.autodj.configure(enabled=False, scope="discover")
                    app.autodj.stop()
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st_off = app.autodj.evaluate_once(now=1002.0)
                    self.assertEqual(st_off["phase"], "off")
                    self.assertEqual(calls, [])

                    # b) Auto-DJ 开启：用户在列表里点选具体歌曲（不是顺序下一首：麦恩莉 → 爱笑的眼睛，跳过了美人鱼）
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    col.latest.update({"status": "playing", "name": "麦恩莉", "singer": "方大同", "progress": 10.0})
                    app.autodj.evaluate_once(now=2000.0)
                    col.latest["progress"] = 95.0
                    app.autodj.evaluate_once(now=2085.0)
                    self.assertEqual(len(calls), 1)                    # 稳定开播 3s 后已静默预排 1 首
                    self.assertTrue(calls[0][1]["play_later"])
                    col.latest.update({"status": "playing", "name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 0.5})
                    st_pick = app.autodj.evaluate_once(now=2086.0)
                    self.assertEqual(len(calls), 1)                    # 不接管、也不重复预排，只跟随
                    self.assertIn("跟随你刚点的", st_pick["last_action"])

                    # c) 暂停态下点 next：洛雪切到下一首但保持 paused → 不抢播
                    col.latest.update({"status": "paused", "name": "爱笑的眼睛", "progress": 20.0})
                    app.autodj.evaluate_once(now=2100.0)
                    app.tracker.current = {
                        "play_id": "paused_next_pid", "key": (normalize_key("十年"), normalize_key("陈奕迅")),
                        "track_id": "x:ten", "status": "paused", "listened": 0.0, "last_ts": 2102.0,
                    }
                    app._lx_list_rows = app._lx_list_rows + [
                        {"name": "十年", "singer": "陈奕迅", "list_id": "default", "order": 40, "entry": {"list_ids": ["default"]}},
                    ]
                    col.latest.update({"status": "paused", "name": "十年", "singer": "陈奕迅", "duration": 205.0, "progress": 0.0})
                    st_paused = app.autodj.evaluate_once(now=2102.0)
                    self.assertEqual([c for c in calls if not c[1].get("play_later")], [])   # 暂停态绝不抢播
                    self.assertEqual(st_paused["phase"], "paused")

                    # d) 看板「立即播放」绝不误判为手动 next
                    app.tracker.current = None
                    app.autodj._last_play_id = None
                    col.latest.update({"status": "playing", "name": "麦恩莉", "singer": "方大同", "duration": 288.0, "progress": 10.0})
                    app.autodj.evaluate_once(now=3000.0)
                    st_now = app.autodj.action("play_now")
                    dash_pushes = [c for c in calls if not c[1].get("play_later")]
                    self.assertEqual(len(dash_pushes), 1)
                    self.assertIn("autodj_now", dash_pushes[0][0][0]["strategy_id"])
                    self.assertEqual(st_now["manual_next_takeover_count"], 0)
            finally:
                app.autodj.stop()
                app.store.close()


class TestMidSongErrorPulseAndEquivalence(unittest.TestCase):
    def test_scenario1_mid_song_error_pulse_slip_rescues_same_song_first(self):
        """场景 1：曲目播到 60s 突发 1s status=error（即使伴随 pause）→ 洛雪跳进试听列表 Y → 绝不误判手切，优先抢救同一首歌。"""
        # 1a) 库内多源曲（江南：kw 故障 + wy 健康）→ 优先切健康源 wy 抢回同一首歌
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app._note_source_result("kw", False, "江南")
            app._note_source_result("wy", True)
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "江南", "singer": "林俊杰",
                                     "duration": 267.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="mixed", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    # 正常播到第 60s（稳定开播 3s 后已静默预排队首 1 首）
                    col.latest["progress"] = 60.0
                    app.autodj.evaluate_once(now=1050.0)
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0][1]["play_later"])

                    # SSE 闪出 1 秒 status=error（随后洛雪 handleError -> setStop 可能发 paused）
                    app.autodj.on_player_state({"status": "error", "name": "江南", "singer": "林俊杰", "duration": 267.0, "progress": 60.0})
                    app.autodj.on_player_state({"status": "paused", "name": "江南", "singer": "林俊杰", "duration": 267.0, "progress": 60.0})

                    # 1 秒后洛雪 autoSkipOnError 跳入试听列表《美人鱼》！
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st = app.autodj.evaluate_once(now=1051.5)

                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][0][0]["track_id"], "l:jiangnan")
                    self.assertEqual(calls[1][0][0]["source"], "wy")
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertEqual(st["same_song_rescued_count"], 1)
                    self.assertEqual(st["takeover_count"], 0)
                    self.assertIn("抢救同一首歌", st["last_action"])
            finally:
                app.autodj.stop()
                app.store.close()

        # 1b) 库外发现曲（发如雪）播到 60s 突发 error 跳进试听列表 → 用精简 searchPlay 抢救同一首歌
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "发如雪", "singer": "周杰伦",
                                     "duration": 301.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=2000.0)
                    col.latest["progress"] = 60.0
                    app.autodj.evaluate_once(now=2050.0)
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0][1]["play_later"])

                    app.autodj.on_player_state({"status": "error", "name": "发如雪", "singer": "周杰伦", "duration": 301.0, "progress": 60.0})
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st = app.autodj.evaluate_once(now=2051.2)

                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][0][0]["track_id"], "d:faxue")
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertTrue(calls[1][1].get("relaxed_search"))
                    self.assertEqual(st["same_song_rescued_count"], 1)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario2_repeated_rescue_failure_advances_queue_and_trips_circuit_breaker(self):
        """场景 2：同歌抢救后再次报错跳进试听列表 → 立刻推进 RecQueue 接管下一首推荐，绝不滞留试听列表，且达熔断上限不死循环。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app.autodj.max_consecutive_takeovers = 3
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "发如雪", "singer": "周杰伦",
                                     "duration": 301.0, "progress": 60.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    # 第 1 次出错跳入《美人鱼》→ 抢救同一首歌《发如雪》(consecutive=1)
                    app.autodj.on_player_state({"status": "error", "name": "发如雪", "singer": "周杰伦", "duration": 301.0, "progress": 60.0})
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st1 = app.autodj.evaluate_once(now=1002.0)
                    self.assertEqual(st1["same_song_rescued_count"], 1)
                    self.assertEqual(st1["takeover_count"], 0)
                    self.assertEqual(calls[0][0][0]["track_id"], "d:faxue")

                    # 抢救后的《发如雪》刚开播又爆 error 跳回《美人鱼》→ 同歌抢救已耗尽，立刻推进 RecQueue 下一首！(consecutive=2)
                    col.latest.update({"status": "playing", "name": "发如雪", "singer": "周杰伦", "duration": 301.0, "progress": 1.0})
                    app.autodj.evaluate_once(now=1004.0)
                    app.autodj.on_player_state({"status": "error", "name": "发如雪", "singer": "周杰伦", "duration": 301.0, "progress": 2.0})
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st2 = app.autodj.evaluate_once(now=1006.0)
                    self.assertEqual(len(calls), 2)
                    next_tid = calls[1][0][0]["track_id"]
                    self.assertNotEqual(next_tid, "d:faxue")
                    self.assertEqual(st2["takeover_count"], 1)
                    self.assertIn("d:faxue", app.autodj._failed_ids)

                    # 接管曲再次刚开播就闪错跳回《美人鱼》→ 再次抢救/推进到第 3 次（consecutive=3）
                    next_tr = app.catalog.get(next_tid)
                    col.latest.update({"status": "playing", "name": next_tr.title, "singer": next_tr.artist_name, "duration": float(next_tr.duration), "progress": 1.0})
                    app.autodj.evaluate_once(now=1008.0)
                    app.autodj.on_player_state({"status": "error", "name": next_tr.title, "singer": next_tr.artist_name, "duration": float(next_tr.duration), "progress": 2.0})
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    app.autodj.evaluate_once(now=1010.0)
                    self.assertEqual(len(calls), 3)

                    # 第 4 次连续失败触发熔断上限（max=3），绝不死循环！
                    third_tr = app.catalog.get(calls[2][0][0]["track_id"])
                    col.latest.update({"status": "playing", "name": third_tr.title, "singer": third_tr.artist_name, "duration": float(third_tr.duration), "progress": 1.0})
                    app.autodj.evaluate_once(now=1012.0)
                    app.autodj.on_player_state({"status": "error", "name": third_tr.title, "singer": third_tr.artist_name, "duration": float(third_tr.duration), "progress": 2.0})
                    col.latest.update({"status": "playing", "name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 0.5})
                    st4 = app.autodj.evaluate_once(now=1014.0)
                    self.assertEqual(len(calls), 3)
                    self.assertIn("上限", st4["last_action"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario3_lx_self_recovery_stays_hands_off_and_subsequent_manual_switch_respected(self):
        """场景 3：X 报 error 但洛雪自行换源恢复留在 X → 零干预、零推送；之后用户手切 Y 依然完全尊重手切。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "发如雪", "singer": "周杰伦",
                                     "duration": 301.0, "progress": 60.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    # 爆 error，但洛雪自己换源成功、仍留在《发如雪》恢复 playing
                    app.autodj.on_player_state({"status": "error", "name": "发如雪", "singer": "周杰伦", "duration": 301.0, "progress": 60.0})
                    app.autodj.on_player_state({"status": "playing", "name": "发如雪", "singer": "周杰伦", "duration": 301.0, "progress": 62.0})
                    col.latest["progress"] = 62.0
                    st_rec = app.autodj.evaluate_once(now=1003.0)
                    self.assertEqual([c for c in calls if not c[1].get("play_later")], [])
                    self.assertEqual(len(calls), 1)               # 稳定开播 3s 后的正常静默预排，不算干预
                    self.assertTrue(calls[0][1]["play_later"])
                    self.assertEqual(st_rec["same_song_rescued_count"], 0)
                    self.assertEqual(st_rec["takeover_count"], 0)

                    # 之后用户在 70s 手动切到《爱笑的眼睛》：绝不误接管！
                    col.latest.update({"status": "playing", "name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 1.0})
                    st_manual = app.autodj.evaluate_once(now=1011.0)
                    self.assertEqual([c for c in calls if not c[1].get("play_later")], [])
                    self.assertEqual(st_manual["same_song_rescued_count"], 0)
                    self.assertEqual(st_manual["takeover_count"], 0)
                    self.assertIn("跟随你刚点的", st_manual["last_action"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario4_mid_song_manual_switch_without_error_never_hijacked(self):
        """场景 4：X 正常播到 60s（期间从未出现 status=error）→ 用户手动切到 Y → 100% 尊重手切、绝不抢播。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "发如雪", "singer": "周杰伦",
                                     "duration": 301.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 60.0
                    app.autodj.evaluate_once(now=1050.0)
                    self.assertEqual(len(calls), 1)                # 稳定开播后的正常静默预排
                    self.assertTrue(calls[0][1]["play_later"])

                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                    st = app.autodj.evaluate_once(now=1052.0)
                    self.assertEqual([c for c in calls if not c[1].get("play_later")], [])
                    self.assertEqual(st["same_song_rescued_count"], 0)
                    self.assertEqual(st["takeover_count"], 0)
                    self.assertIn("跟随你刚点的", st["last_action"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_scenario5_equivalent_track_matching_legacy_25s_migration_and_radio_unification(self):
        """场景 5：跨来源等价匹配（手心的蔷薇/繁简）、旧 prequeue_seconds=25.0 迁移到 35.0、Radio 让位消除与快速失败。"""
        # 5a) 跨来源等价匹配：d:手心的蔷薇|林俊杰 vs 洛雪回报「手心的蔷薇 - 林俊杰、G.E.M.邓紫棋」
        cat = _reliability_catalog()
        matched = cat.lookup_key("手心的蔷薇", "林俊杰、G.E.M.邓紫棋")
        self.assertIsNotNone(matched)
        self.assertEqual(matched.id, "d:qiangwei")
        self.assertTrue(tracks_equivalent("手心的蔷薇 (feat. 邓紫棋)", "林俊杰", "手心的蔷薇", "林俊杰、G.E.M.邓紫棋"))
        self.assertTrue(tracks_equivalent("醜八怪", "薛之谦", "丑八怪", "薛之谦"))
        self.assertTrue(tracks_equivalent("黑暗騎士 (feat. 五月天)", "林俊杰", "黑暗骑士", "林俊杰、五月天"))

        # 5b) 旧持久化 state["autodj"]（无 schema 且 prequeue_seconds=25.0）重启自动迁移到 35.0；显式 20.0 保留
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td))
            try:
                app.store.save_state("autodj", {
                    "enabled": True, "mode": "personalized", "scope": "mixed",
                    "seed_ids": [], "limit": 10, "prequeue_seconds": 25.0,
                    "prequeue_ratio": 0.75, "min_played_seconds": 15.0,
                })
            finally:
                app.autodj.stop()
                app.store.close()

            app2 = server.App(cfg, demo=False)
            try:
                self.assertEqual(app2.autodj.prequeue_seconds, 35.0)
                saved_after = app2.store.load_state("autodj")
                self.assertEqual(saved_after.get("schema"), 2)
                self.assertEqual(saved_after.get("prequeue_seconds"), 35.0)
                # 用户在 v2 显式设置为 25.0 时则尊重不改
                app2.autodj.configure(prequeue_seconds=25.0)
            finally:
                app2.autodj.stop()
                app2.store.close()

            app3 = server.App(cfg, demo=False)
            try:
                self.assertEqual(app3.autodj.prequeue_seconds, 25.0)
            finally:
                app3.autodj.stop()
                app3.store.close()

        # 5c) Auto-DJ _is_autodj_track 等价识别 + 开启 Auto-DJ 自动停旧 Radio + wait_lx_recovery 跳走即快速失败
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                # 登记跨源副本，验证 _is_autodj_track 仍能识别出它是正在播的 Auto-DJ 曲目
                app.catalog.add(Track(id="x:手心的蔷薇|林俊杰、g.e.m.邓紫棋", title="手心的蔷薇",
                                      artist_id="ar:jj_gem", artist_name="林俊杰、G.E.M.邓紫棋", duration=280))
                app.autodj._playing_autodj_track = {"track_id": "d:qiangwei", "title": "手心的蔷薇 (feat. 邓紫棋)", "singer": "林俊杰"}
                self.assertTrue(app.autodj._is_autodj_track("x:手心的蔷薇|林俊杰、g.e.m.邓紫棋", time.time()))

                # 开启 Auto-DJ 时若旧 Radio 仍在运行，自动停止旧 Radio 不让位
                app.radio["on"] = True
                app.autodj.configure(enabled=True)
                app.autodj.stop()
                self.assertFalse(app.radio["on"])

                # wait_lx_recovery：洛雪已跳到别的歌 playing(duration>0) → 毫秒级立刻返回 failed，绝不白等 6s！
                app.collector = FakeCollector({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                t0 = time.time()
                outcome = app.wait_lx_recovery(app.catalog.get("d:faxue"), grace_seconds=5.0)
                self.assertEqual(outcome, "failed")
                self.assertLess(time.time() - t0, 1.0)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_collector_tick_never_bypasses_error_debounce_on_switch_or_transient_error(self):
        """回归（18:24《当你》+0.85s 虚假 source_error 根因）：Collector.tick() 在 error_debounce 期内绝不提前发射 EV_SOURCE_ERROR。"""
        import socket
        from lxrec.signals.collector import Collector, PlayTracker

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        seen = []
        cfg = (
            Config.load()
            .override("lx.source_error_debounce_seconds", 10.0)
            .override("lx.source_error_skip_confirm_seconds", 3.5)
        )
        tracker = PlayTracker(cfg, resolver=lambda t, s: (f"id:{t}", None))
        col = Collector(cfg, tracker, seen.extend, "127.0.0.1", port)
        t0 = 1000.0
        # 1) 切歌启动期：name=当你, duration=0, status=error → 0.35s / 3.0s 采样 tick 均不得绕过 10s 防抖发 source_error
        with col.lock:
            col.latest.update({"status": "error", "name": "当你", "singer": "林俊杰", "duration": 0.0, "progress": 0.0})
        col._on_status("error", t0)
        self.assertEqual(col.tick(now=t0 + 0.35), [])
        self.assertEqual(col.tick(now=t0 + 3.0), [])
        self.assertEqual(seen, [])

        # 随后洛雪正常加载起播：取消防抖，打开正常播放实例，零虚假 source_error！
        with col.lock:
            col.latest.update({"status": "playing", "duration": 251.3, "progress": 0.5, "volume": 100, "mute": False})
        col._on_status("playing", t0 + 1.2)
        col.tick(now=t0 + 1.3)
        self.assertIsNotNone(tracker.current)
        self.assertEqual(tracker.current["name"], "当你")
        self.assertEqual(seen, [])

        # 2) 播放中途出现 0.5s 瞬时 error 且 duration > 0：tick() 在防抖期内按缓冲暂停处理，绝不提前结算 END_ERROR
        with col.lock:
            col.latest.update({"status": "error", "progress": 60.0})
        col._on_status("error", t0 + 60.0)
        evs_mid = col.tick(now=t0 + 60.5)
        self.assertEqual(evs_mid, [])
        self.assertIsNotNone(tracker.current)
        self.assertEqual(seen, [])
        # 取消后台 timer 防止测试后泄露
        col._on_status("playing", t0 + 61.0)

    def test_source_health_dedup_and_kw_bad_alert_prefers_healthy_non_kw_recovery(self):
        """同一次失败不双计 source_health；kw 明确故障时暴露 source_alert 且 mixed 救场优先挑非 kw 健康源。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            try:
                # 1) 同一次失败同时经 _health_watch 与 _note_entry_failure 仅计 1 次（不再 2x 虚高）
                entry_kw = app.catalog.get("l:default_slip").lx_entries[0]
                app.ingest([{"event_id": "se_dedup", "type": R.EV_SOURCE_ERROR, "ts": time.time(), "track_id": "l:default_slip"}])
                app._note_entry_failure("l:default_slip", entry_kw)
                self.assertEqual(app.source_health["kw"]["fail"], 1)

                # 2) 让 kw 达到 bad（3 次不同曲目失败，rate=0.0），wy 为 ok → 触发 source_alert 且救场优先选带 wy 的曲目
                app._note_source_result("kw", False, "歌2", track_id="t_bad_2")
                app._note_source_result("kw", False, "歌3", track_id="t_bad_3")
                app._note_source_result("wy", True, track_id="l:manual_pick")

                app.autodj.configure(enabled=True, scope="mixed", limit=6)
                app.autodj.stop()
                st = app.autodj.status()
                self.assertIn("kw", st["source_alert"])
                self.assertIn("wy", st["source_alert"])

                # 队列队首放一首 discover 曲，后面包含带健康 wy 源的库内曲 → _pick_recovery_candidate_locked 优先选非 kw 健康曲
                app.autodj.action("pin_next", track_id="d:faxue")
                picked = app.autodj._pick_recovery_candidate_locked(time.time())
                self.assertIsNotNone(picked)
                picked_tr = app.catalog.get(picked["track_id"])
                self.assertTrue(any(e["source"] == "wy" for e in picked_tr.playable_entries))

                # 3) 非 Auto-DJ 管控曲目启动瞬间（duration=0, status=error）不误立 _error_pulse
                app.autodj._track_progress = None
                app.autodj._error_pulse = None
                app.autodj._active_prequeued_track = None
                app.autodj._playing_autodj_track = None
                app.autodj._pending_takeover = None
                app.autodj.on_player_state({"status": "error", "name": "爱笑的眼睛", "singer": "林俊杰", "duration": 0.0, "progress": 0.0})
                self.assertIsNone(app.autodj._error_pulse)
            finally:
                app.autodj.stop()
                app.store.close()


class TestPrequeueOnStartAndStaleHandling(unittest.TestCase):
    """开播即预排策略：稳定开播 3s 静默预排、自然消费、看板顶替与 ghost 跳过、清空/重播冷却补排、零推送边界。"""

    def test_recommended_track_start_prequeues_next_and_manual_next_consumes_naturally(self):
        """推荐曲开播同样 3s 后预排下一首；用户手动 next 命中已预排曲由洛雪自然消费，不触发任何接管推送。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    self.assertEqual(calls, [])

                    # 稳定播放 3s → 立刻预排队首（play_later=True）
                    col.latest["progress"] = 13.0
                    st = app.autodj.evaluate_once(now=1003.0)
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0][1]["play_later"])
                    tid0 = calls[0][0][0]["track_id"]
                    self.assertEqual(st["prequeued_track_id"], tid0)
                    self.assertTrue(st["next_up"]["prequeued"])
                    self.assertIsNotNone(st["next_up"].get("prequeued_at"))

                    # 用户 20s 时手动点「下一首」：洛雪 playNext 消费 tempPlayList[0] → 自然接到 tid0
                    tr0 = app.catalog.get(tid0)
                    col.latest.update({"name": tr0.title, "singer": tr0.artist_name,
                                       "duration": float(tr0.duration), "progress": 1.0})
                    st_land = app.autodj.evaluate_once(now=1020.0)
                    self.assertEqual(len(calls), 1)                  # 自然消费，绝无 play_later=False 接管
                    self.assertIn("已无缝接播", st_land["last_action"])
                    self.assertEqual(st_land["manual_next_takeover_count"], 0)
                    self.assertEqual(st_land["takeover_count"], 0)
                    self.assertNotEqual(st_land["next_up"]["track_id"], tid0)

                    # 推荐曲开播稳定 3s 后，同样立刻预排下一首
                    col.latest["progress"] = 4.5
                    st2 = app.autodj.evaluate_once(now=1023.5)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(calls[1][1]["play_later"])
                    tid1 = calls[1][0][0]["track_id"]
                    self.assertNotEqual(tid1, tid0)
                    self.assertEqual(st2["prequeued_track_id"], tid1)
                    self.assertEqual(st2["phase"], "prequeued")

                    # 尾声窗口兜底绝不重复推
                    col.latest["progress"] = 195.0
                    app.autodj.evaluate_once(now=1215.0)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(all(c[1].get("play_later") for c in calls))
            finally:
                app.autodj.stop()
                app.store.close()

    def test_dashboard_reroll_supersedes_stale_prequeue_and_ghost_surfaces_skipped(self):
        """看板「换一首」旧预排无法移除 → 立即以新队首 playLater=False 顶替并记 ghost；目标落地不重复，ghost 浮出自动跳过。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                t0 = time.time()
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=t0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=t0 + 3.0)
                    self.assertEqual(len(calls), 1)
                    old_tid = calls[0][0][0]["track_id"]
                    self.assertTrue(calls[0][1]["play_later"])

                    # 看板点「换一首」：旧预排记 ghost，立即顶替为新队首
                    st_rr = app.autodj.action("reroll")
                    self.assertEqual(len(calls), 2)
                    self.assertFalse(calls[1][1]["play_later"])
                    new_tid = calls[1][0][0]["track_id"]
                    self.assertNotEqual(new_tid, old_tid)
                    self.assertIn("autodj_supersede", calls[1][0][0]["strategy_id"])
                    self.assertIn("换一首", st_rr["last_action"])
                    self.assertIsNone(st_rr["prequeued_track_id"])
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [old_tid])

                    # 自动队列刷新（尾部补齐/配方微调）绝不触发再次顶替
                    app.autodj.ensure_queue(now=t0 + 4.0)
                    app.autodj.on_mix_updated()
                    self.assertEqual(len(calls), 2)
                    self.assertIsNotNone(app.autodj._pending_takeover)

                    # 顶替目标开播：识别为目标落地而非 ghost 浮出，不重复推送
                    tr_new = app.catalog.get(new_tid)
                    col.latest.update({"name": tr_new.title, "singer": tr_new.artist_name,
                                       "duration": float(tr_new.duration), "progress": 1.0})
                    st_land = app.autodj.evaluate_once(now=t0 + 5.0)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("已自动接管开播", st_land["last_action"])
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [old_tid])

                    # ghost 滞留期间绝不往后追加预排（即使已稳定播放 >3s）
                    col.latest["progress"] = 6.0
                    st_wait = app.autodj.evaluate_once(now=t0 + 9.0)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("旧预排曲", st_wait["phase_label"])

                    # 旧预排曲终于被洛雪消费浮出 → 自动跳过并接管当前队首（不重复播放旧曲）
                    head_tid = app.autodj.queue.head()["track_id"]
                    tr_old = app.catalog.get(old_tid)
                    col.latest.update({"name": tr_old.title, "singer": tr_old.artist_name,
                                       "duration": float(tr_old.duration), "progress": 0.5})
                    st_ghost = app.autodj.evaluate_once(now=t0 + 20.0)
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(calls[2][0][0]["track_id"], head_tid)
                    self.assertFalse(calls[2][1]["play_later"])
                    self.assertIn("已跳过作废的旧预排曲", st_ghost["last_action"])
                    self.assertEqual(app.autodj._stale_prequeued_tracks, [])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_dashboard_pin_next_and_paused_supersede_no_push_and_no_storm(self):
        """看板「设为下一首」顶替一次后不风暴；暂停态改主意只记录提示、绝不抢播。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                t0 = time.time()
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=t0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=t0 + 3.0)
                    old_tid = calls[0][0][0]["track_id"]

                    # 设为下一首 → 顶替新队首一次
                    st_pin = app.autodj.action("pin_next", track_id="d:faxue")
                    self.assertEqual(len(calls), 2)
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertEqual(calls[1][0][0]["track_id"], "d:faxue")
                    self.assertIn("设为下一首", st_pin["last_action"])
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [old_tid])

                    # 连续看板操作不再产生第 3 次推送（无风暴）
                    app.autodj.action("dislike", track_id="d:yanyuan")
                    app.autodj.action("reroll", track_id="d:trad")
                    self.assertEqual(len(calls), 2)
            finally:
                app.autodj.stop()
                app.store.close()

        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                t0 = time.time()
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=t0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=t0 + 3.0)
                    self.assertEqual(len(calls), 1)
                    old_tid = calls[0][0][0]["track_id"]

                    col.latest["status"] = "paused"
                    app.autodj.evaluate_once(now=t0 + 10.0)
                    st_paused = app.autodj.action("pin_next", track_id="d:faxue")
                    self.assertEqual(len(calls), 1)                  # 暂停态绝不抢播
                    self.assertIn("恢复播放后将自动跳过", st_paused["last_action"])
                    self.assertIsNone(st_paused["prequeued_track_id"])
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [old_tid])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_replay_current_song_requeues_after_cooldown_without_storm(self):
        """用户重播当前曲（洛雪 playListById 清空稍后列表）→ 不记 ghost，稳定 3s 且过同曲冷却后按队首补排一次，防风暴。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=1003.0)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], app.autodj.queue.head()["track_id"])

                    # 开播 3s 预排后不久（距上次预排仅 3s）用户重播当前曲：进度从 60s 跳回 1.0（同一播放实例）
                    col.latest["progress"] = 60.0
                    app.autodj.evaluate_once(now=1005.0)
                    col.latest["progress"] = 1.0
                    st_rep = app.autodj.evaluate_once(now=1006.0)
                    self.assertEqual(len(calls), 1)
                    self.assertIsNone(st_rep["prequeued_track_id"])
                    self.assertIn("检测到重播", st_rep["last_action"])
                    self.assertEqual(app.autodj._stale_prequeued_tracks, [])

                    # 稳定不足 3s：不补排
                    col.latest["progress"] = 3.0
                    app.autodj.evaluate_once(now=1008.0)
                    self.assertEqual(len(calls), 1)

                    # 稳定已满 3s 但距上次预排仅 7s（同曲冷却 15s）：仍不补排
                    col.latest["progress"] = 5.0
                    app.autodj.evaluate_once(now=1010.0)
                    self.assertEqual(len(calls), 1)

                    # 冷却过后（16s ≥ 15s）稳定开播：按队首补排一次
                    col.latest["progress"] = 14.0
                    st_re = app.autodj.evaluate_once(now=1019.0)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(calls[1][1]["play_later"])
                    self.assertEqual(calls[1][0][0]["track_id"], st_re["next_up"]["track_id"])
                    self.assertEqual(st_re["prequeued_track_id"], calls[1][0][0]["track_id"])
                    self.assertEqual(st_re["phase"], "prequeued")

                    # 幂等：后续 tick 不再重复推
                    col.latest["progress"] = 20.0
                    app.autodj.evaluate_once(now=1022.0)
                    self.assertEqual(len(calls), 2)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_prev_button_keeps_prequeue_while_manual_pick_clears_and_requeues(self):
        """点上一首（playPrev 不清空 tempPlayList）保留预排不重复；在列表点选非相邻歌曲（playList 清空）则稳定后补排。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                # 列表顺序：《爱笑的眼睛》→《美人鱼》（当前）→《江南》。上一首 / 点选的都是曲库歌：
                # discover 范围的队列里不会出现它们，也就不会恰好等于已预排的队首（队首冷却会让队首避开正在播的林俊杰）。
                app._lx_list_rows = [
                    {"name": "爱笑的眼睛", "singer": "林俊杰", "list_id": "default", "order": 10, "entry": {"list_ids": ["default"]}},
                    {"name": "美人鱼", "singer": "林俊杰", "list_id": "default", "order": 20, "entry": {"list_ids": ["default"]}},
                    {"name": "江南", "singer": "林俊杰", "list_id": "default", "order": 30, "entry": {"list_ids": ["default"]}},
                ]
                app._lx_list_rows_ts = time.time()
                col = FakeCollector({"status": "playing", "name": "美人鱼", "singer": "林俊杰",
                                     "duration": 254.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 13.0
                    st0 = app.autodj.evaluate_once(now=1003.0)
                    self.assertEqual(len(calls), 1)
                    x_tid = calls[0][0][0]["track_id"]
                    self.assertEqual(st0["prequeued_track_id"], x_tid)

                    # 点「上一首」切到列表顺序上一首：洛雪 playPrev 不清空稍后列表 → 保留预排、不重复推
                    col.latest.update({"name": "爱笑的眼睛", "singer": "林俊杰", "duration": 253.0, "progress": 1.0})
                    st_prev = app.autodj.evaluate_once(now=1010.0)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(st_prev["prequeued_track_id"], x_tid)
                    self.assertIn("跟随你刚点的", st_prev["last_action"])
                    col.latest["progress"] = 15.0
                    app.autodj.evaluate_once(now=1025.0)
                    self.assertEqual(len(calls), 1)

                    # 在列表点选非相邻的《江南》：洛雪 playList 清空稍后列表 → 旧预排不作 ghost
                    col.latest.update({"name": "江南", "singer": "林俊杰", "duration": 267.0, "progress": 1.0})
                    st_pick = app.autodj.evaluate_once(now=1030.0)
                    self.assertEqual(len(calls), 1)
                    self.assertIsNone(st_pick["prequeued_track_id"])
                    self.assertIn("清空", st_pick["last_action"])
                    self.assertEqual(app.autodj._stale_prequeued_tracks, [])

                    # 新歌稳定开播 3s 后按当前上下文队首补排一次
                    col.latest["progress"] = 5.0
                    st_re = app.autodj.evaluate_once(now=1034.0)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(calls[1][1]["play_later"])
                    self.assertEqual(calls[1][0][0]["track_id"], st_re["next_up"]["track_id"])
                    self.assertEqual(st_re["phase"], "prequeued")
            finally:
                app.autodj.stop()
                app.store.close()

    def test_rescue_with_prequeued_track_keeps_valid_ghost_then_lands_naturally(self):
        """中途报错抢救同一首歌时旧预排曲仍留在稍后列表且仍是队首：不追加预排、不重复推送，播完后自然接播并续排下一首。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            app._note_source_result("kw", False, "江南")
            app._note_source_result("wy", True)
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "江南", "singer": "林俊杰",
                                     "duration": 267.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="mixed", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=1003.0)
                    self.assertEqual(len(calls), 1)
                    x_tid = calls[0][0][0]["track_id"]
                    self.assertEqual(app.autodj.queue.head()["track_id"], x_tid)

                    # 播到 60s 中途 error 滑入《美人鱼》→ 抢救同一首歌（wy 健康源）
                    col.latest["progress"] = 60.0
                    app.autodj.evaluate_once(now=1050.0)
                    app.autodj.on_player_state({"status": "error", "name": "江南", "singer": "林俊杰", "duration": 267.0, "progress": 60.0})
                    app.autodj.on_player_state({"status": "paused", "name": "江南", "singer": "林俊杰", "duration": 267.0, "progress": 60.0})
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st_res = app.autodj.evaluate_once(now=1051.5)
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][0][0]["track_id"], "l:jiangnan")
                    self.assertEqual(calls[1][0][0]["source"], "wy")
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertEqual(st_res["same_song_rescued_count"], 1)

                    # 抢救曲落地开播：旧预排 X 仍是队首，保留 ghost 且不追加预排
                    col.latest.update({"status": "playing", "name": "江南", "singer": "林俊杰", "duration": 267.0, "progress": 1.0})
                    st_land = app.autodj.evaluate_once(now=1053.0)
                    self.assertIn("已自动接管开播", st_land["last_action"])
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [x_tid])
                    col.latest["progress"] = 8.0
                    st_wait = app.autodj.evaluate_once(now=1060.0)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("旧预排曲仍待接播", st_wait["phase_label"])

                    # 抢救曲播完，洛雪自然消费稍后列表里的 X：识别为有效队首接播，不重复推送、不触发接管
                    tr_x = app.catalog.get(x_tid)
                    col.latest.update({"name": tr_x.title, "singer": tr_x.artist_name,
                                       "duration": float(tr_x.duration), "progress": 1.0})
                    st_x = app.autodj.evaluate_once(now=1300.0)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("已无缝接播", st_x["last_action"])
                    self.assertEqual(app.autodj._stale_prequeued_tracks, [])
                    self.assertEqual(st_x["takeover_count"], 0)
                    self.assertNotEqual(st_x["next_up"]["track_id"], x_tid)

                    # X 开播稳定 3s 后正常预排新的队首
                    col.latest["progress"] = 5.0
                    st_next = app.autodj.evaluate_once(now=1304.0)
                    self.assertEqual(len(calls), 3)
                    self.assertTrue(calls[2][1]["play_later"])
                    self.assertNotEqual(calls[2][0][0]["track_id"], x_tid)
                    self.assertEqual(st_next["phase"], "prequeued")
            finally:
                app.autodj.stop()
                app.store.close()

    def test_recipe_and_scope_switch_supersede_stale_prequeue_once_without_storm(self):
        """看板切换推荐配方/推荐范围：旧预排记 ghost 并立即顶替新队首一次；随后自动刷新/再切换不风暴。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                t0 = time.time()
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=t0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=t0 + 3.0)
                    old_tid = calls[0][0][0]["track_id"]

                    # 切换推荐配方（联动 scope）：顶替一次
                    app.autodj.on_mix_updated(target_scope="mixed")
                    self.assertEqual(len(calls), 2)
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertIn("autodj_supersede", calls[1][0][0]["strategy_id"])
                    self.assertIn("切换推荐配方", app.autodj.last_action)
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [old_tid])

                    # 配方再次刷新 / 连续看板操作：绝不再追加推送
                    app.autodj.on_mix_updated()
                    app.autodj.action("dislike", track_id="d:faxue")
                    self.assertEqual(len(calls), 2)
            finally:
                app.autodj.stop()
                app.store.close()

        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                t0 = time.time()
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=t0)
                    col.latest["progress"] = 13.0
                    app.autodj.evaluate_once(now=t0 + 3.0)
                    old_tid = calls[0][0][0]["track_id"]

                    # 切换推荐范围：顶替一次
                    st_scope = app.autodj.configure(scope="mixed")
                    self.assertEqual(len(calls), 2)
                    self.assertFalse(calls[1][1]["play_later"])
                    self.assertIn("切换推荐范围/种子", st_scope["last_action"])
                    self.assertEqual([g["track_id"] for g in app.autodj._stale_prequeued_tracks], [old_tid])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_autodj_off_never_pushes_even_on_start_or_manual_next(self):
        """Auto-DJ 关闭时：开播 3s、手动 next 滑入试听列表等任何路径都零推送。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                app._lx_list_rows = [
                    {"name": "你还要我怎样", "singer": "薛之谦", "list_id": "default", "order": 10, "entry": {"list_ids": ["default"]}},
                    {"name": "美人鱼", "singer": "林俊杰", "list_id": "default", "order": 20, "entry": {"list_ids": ["default"]}},
                ]
                app._lx_list_rows_ts = time.time()
                col = FakeCollector({"status": "playing", "name": "你还要我怎样", "singer": "薛之谦",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=False, scope="discover", limit=5)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)
                    col.latest["progress"] = 13.0
                    st1 = app.autodj.evaluate_once(now=1003.0)
                    self.assertEqual(st1["phase"], "off")
                    col.latest.update({"name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 0.5})
                    st2 = app.autodj.evaluate_once(now=1010.0)
                    self.assertEqual(st2["phase"], "off")
                    col.latest["progress"] = 5.0
                    app.autodj.evaluate_once(now=1020.0)
                    self.assertEqual(calls, [])
                    self.assertEqual(st2["queued_count"], 0)
            finally:
                app.autodj.stop()
                app.store.close()


if __name__ == "__main__":
    unittest.main()
