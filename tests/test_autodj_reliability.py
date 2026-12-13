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
from lxrec.catalog import Catalog, Track, normalize_key, to_simplified  # noqa: E402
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

                    # 若顺延曲也超时未响应：can_advance=False 止损，绝不死循环！
                    col.latest["progress"] = 20.0
                    app.autodj.evaluate_once(now=1220.0)
                    self.assertEqual(len(calls), 3)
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
        """30s 试听截断（总长 >60s 但在 ~29.5s 突然自然跳歌、尚未进入预排窗）→ 立刻接管播放 RecQueue 队首。"""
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
                    self.assertEqual(calls, [])
                    self.assertEqual(st1["takeover_count"], 0)
                    self.assertIn("跟随你刚点的", st1["last_action"])

                    # 2) 用户在 30s 处先暂停，再手动点另一首歌：绝不误判为 30s 试听截断！
                    col.latest["progress"] = 30.0
                    app.autodj.evaluate_once(now=1115.0)
                    col.latest["status"] = "paused"
                    app.autodj.evaluate_once(now=1116.0)
                    col.latest.update({"status": "playing", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0, "progress": 1.0})
                    st2 = app.autodj.evaluate_once(now=1118.0)
                    self.assertEqual(calls, [])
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

                # 看板展示接管/未命中统计并通过 node --check
                html = load_dashboard_html()
                self.assertIn("自动接管", html)
                self.assertIn("预排未命中", html)
                node = shutil.which("node")
                if node:
                    res = subprocess.run([node, "--check", str(ROOT / "src/lxrec/web/app.js")],
                                         capture_output=True, text=True, timeout=15)
                    self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                app.autodj.stop()
                app.store.close()


if __name__ == "__main__":
    unittest.main()
