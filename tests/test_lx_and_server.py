"""洛雪对接与本地服务：Scheme URL 推送、开放 API 客户端、SSE 解析、HTTP 接口。全程不访问真实洛雪、不读写 data/。"""
import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import unquote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec import server  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.data import generator as G  # noqa: E402
from lxrec.lx import openapi, pusher  # noqa: E402
from lxrec.rec.rerank import RecContext  # noqa: E402

TINY = {"n_tracks": 200, "n_artists": 50, "n_users": 60, "plays_min": 20, "plays_max": 40}


def closed_port() -> int:
    """拿一个确定没有服务在监听的本机端口。"""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# ---------------------------------------------------------------- Scheme URL 推送
class SchemeUrl(unittest.TestCase):
    def test_search_play_url_round_trips(self):
        url = pusher.search_play_url("突然的自我", "伍佰", play_later=True)
        self.assertTrue(url.startswith("lxmusic://music/searchPlay?data="))
        payload = json.loads(unquote(url.split("data=", 1)[1]))
        self.assertEqual(payload, {"name": "突然的自我", "singer": "伍佰", "playLater": True})   # 只传元数据

    def test_interval_is_formatted_and_passed_along(self):
        """时长用洛雪的 "mm:ss" 文本传：跨音源搜索会优先选时长一致的版本，少播成另一个版本。"""
        self.assertEqual(pusher.format_interval(210), "03:30")
        self.assertEqual(pusher.format_interval(59), "00:59")
        self.assertEqual((pusher.format_interval(0), pusher.format_interval(None), pusher.format_interval("x")), ("", "", ""))
        url = pusher.search_play_url("歌", "人", "专辑", interval="03:30")
        self.assertEqual(json.loads(unquote(url.split("data=", 1)[1])),
                         {"name": "歌", "singer": "人", "albumName": "专辑", "interval": "03:30", "playLater": True})
        recs = [{"title": "a", "singer": "b", "album": "", "interval": "04:19"}]
        with mock.patch.object(pusher, "open_url", side_effect=lambda url, dry_run=False: {"url": url, "opened": True}) as opened:
            pusher.push(recs, dry_run=False)
        self.assertEqual(json.loads(unquote(opened.call_args[0][0].split("data=", 1)[1]))["interval"], "04:19")

    def test_special_characters_are_encoded(self):
        url = pusher.search_play_url("A/B", "x & y", play_later=False)
        self.assertNotIn("/", url.split("data=", 1)[1])              # 歌名里的 / 不能破坏路径式解析
        payload = json.loads(unquote(url.split("data=", 1)[1]))
        self.assertEqual((payload["name"], payload["singer"], payload["playLater"]), ("A/B", "x & y", False))

    def test_dry_run_never_launches_anything(self):
        with mock.patch("subprocess.run") as run:
            result = pusher.open_url("lxmusic://player/play", dry_run=True)
        run.assert_not_called()
        self.assertFalse(result["opened"])

    def test_open_url_reports_success_and_failure(self):
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stderr="")):
            self.assertTrue(pusher.open_url("lxmusic://player/play")["opened"])
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stderr="boom")):
            result = pusher.open_url("lxmusic://player/play")
        self.assertFalse(result["opened"])
        self.assertIn("boom", result["error"])

    def test_push_respects_limit_and_interval(self):
        recs = [{"title": f"t{i}", "singer": "s"} for i in range(5)]
        with mock.patch.object(pusher, "open_url", side_effect=lambda url, dry_run=False: {"url": url, "opened": True}) as opened, \
                mock.patch("time.sleep") as slept:
            out = pusher.push(recs, limit=3, interval=0.35)
        self.assertEqual(len(out), 3)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(slept.call_count, 2)                              # 每首之间留间隔，最后一首之后不留


# ---------------------------------------------------------------- 开放 API 客户端
class OpenApiClient(unittest.TestCase):
    def test_probe_reports_connection_refused_with_next_steps(self):
        ok, message = openapi.probe("127.0.0.1", closed_port(), timeout=1.0)
        self.assertFalse(ok)
        self.assertIn("被拒绝", message)
        self.assertIn("开放 API", message)                                   # 给出下一步该检查什么

    def test_wait_until_ready_gives_up(self):
        ok, message = openapi.wait_until_ready("127.0.0.1", closed_port(), attempts=2, interval=0.0)
        self.assertFalse(ok)
        self.assertTrue(message)

    def test_status_parses_json(self):
        payload = {"status": "playing", "name": "歌", "singer": "人", "duration": 200.5, "progress": 5.0}
        with mock.patch("http.client.HTTPConnection") as conn:
            conn.return_value.getresponse.return_value.read.return_value = json.dumps(payload).encode("utf-8")
            got = openapi.get_status("127.0.0.1", 23330)
        self.assertEqual(got, payload)
        self.assertIn("/status?filter=status,name,singer", conn.return_value.request.call_args[0][1])

    def test_sse_long_lived_connection_has_no_read_timeout(self):
        """回归（真机联调）：SSE 长连接曾默认 10 秒读超时。洛雪暂停时不推任何事件，于是每隔 10 秒就
        “断开重连”，把正在暂停的那首歌误记成断线异常退出（crash）。要等一小段时间的事件时才显式传 timeout。"""
        self.assertIsNone(openapi.SSEClient("127.0.0.1", 23330).timeout)
        self.assertEqual(openapi.SSEClient("127.0.0.1", 23330, timeout=4.0).timeout, 4.0)

    def test_abort_unblocks_a_reader_stuck_in_readline(self):
        """回归（真机联调卡了 6 分钟）：停止采集时直接 close SSE 连接，会等读线程里阻塞的 readline 返回；
        没设读超时的连接在洛雪暂停时永远不返回。abort() 先 shutdown 再关。"""
        import socket
        import threading

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def serve():
            conn, _addr = server.accept()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                         b'event: status\ndata: "playing"\n\n')      # 一个事件，然后一直安静
            while True:
                time.sleep(60)

        threading.Thread(target=serve, daemon=True).start()
        client = openapi.SSEClient("127.0.0.1", port)
        client.connect()
        got = []

        def read():
            try:
                for event, _value in client.iter_events():
                    got.append(event)
            except Exception:                   # noqa: BLE001 - 连接被结束
                pass

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.time() + 3
        while not got and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(got, ["status"])       # 此时读线程阻塞在 readline 里等下一个事件
        t0 = time.time()
        client.abort()
        self.assertLess(time.time() - t0, 2.0)
        reader.join(timeout=3)
        self.assertFalse(reader.is_alive())
        server.close()

    def test_sse_parses_events_and_skips_comments(self):
        client = openapi.SSEClient("127.0.0.1", 23330)
        # SSE 是按行读的：每个元素是一行（含换行），空行表示一个事件结束
        stream = [
            b'event: status\n', b'data: "playing"\n', b'\n',
            'event: name\n'.encode("utf-8"), 'data: "歌"\n'.encode("utf-8"), b'\n',
            b': keep-alive comment\n',                                        # 注释/心跳行：忽略
            b'event: progress\n', b'data: 12.5\n', b'\n',
        ]

        class FakeResponse:
            def readline(self):
                return stream.pop(0) if stream else b""                   # 读空 = 连接关闭

        client._resp = FakeResponse()
        got = []
        try:
            for event, value in client.iter_events():
                got.append((event, value))
        except ConnectionError:
            pass                                                            # 流结束时抛连接关闭，由调用方重连
        self.assertEqual(got, [("status", "playing"), ("name", "歌"), ("progress", 12.5)])


# ---------------------------------------------------------------- 本地 HTTP 服务
def make_app():
    """用内存里的小曲库构造服务对象：不读写 data/ 与 outputs/，不探测网络。"""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lxrec-test-"))
    cfg = Config.load().override("paths.data_dir", str(tmp / "data")).override("paths.output_dir", str(tmp / "out"))
    bundle = G.generate(cfg, TINY)
    train, _test, _ = G.split_interactions(bundle["interactions"], 0.2)
    with mock.patch.object(server.App, "_load_catalog", return_value=(bundle["catalog"], train, None)):
        app = server.App(cfg, demo=True)
    tracks = [t.id for t in bundle["catalog"].tracks.values() if t.tags and t.id in bundle["catalog"].audio]
    return app, tracks[0], tracks[1]


class DashboardPage(unittest.TestCase):
    def test_inline_script_is_valid_javascript(self):
        """看板是一大段内联 JS，Python 测试不会执行它；有 node 时至少做一次语法检查，避免改坏整页。"""
        import os
        import re
        import shutil
        import subprocess
        import tempfile

        node = shutil.which("node")
        if not node:
            self.skipTest("没有安装 node")
        script = re.search(r"<script>(.*)</script>", server.INDEX_HTML, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        try:
            result = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            os.unlink(path)


class LocalServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._probe, server.openapi.probe = server.openapi.probe, lambda *a, **k: (False, "测试环境没有连接洛雪")
        cls.app, cls.seed, cls.another = make_app()
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.app))
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server.openapi.probe = cls._probe                                   # 还原，避免影响其它测试类

    # ---- helpers ----
    def request(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, resp.read()
        except HTTPError as exc:                                           # 4xx 也带着 JSON 错误体
            return exc.code, exc.read()

    def get_json(self, path):
        status, raw = self.request("GET", path)
        return status, json.loads(raw.decode("utf-8"))

    def post(self, path, body):
        status, raw = self.request("POST", path, body)
        return status, json.loads(raw.decode("utf-8"))

    # ---- tests ----
    def test_index_is_html(self):
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("推荐看板".encode("utf-8"), body)

    def test_catalog_search_and_recommend(self):
        status, payload = self.get_json("/api/catalog?q=&limit=5")
        self.assertEqual(status, 200)
        self.assertLessEqual(len(payload["items"]), 5)
        status, payload = self.get_json(f"/api/recommendations?mode=similar&seed_id={self.seed}&n=5")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["items"]), 5)
        self.assertNotIn(self.seed, [row["track_id"] for row in payload["items"]])
        row = payload["items"][0]
        self.assertEqual((row["rank"], row["recommend_source"]), (1, "similar"))
        self.assertTrue(row["title"] and row["strategy_id"] and row["reasons"])     # 带归因字段与可读理由
        self.assertTrue(row["push_url"].startswith("lxmusic://music/searchPlay?data="))
        self.assertEqual(payload["degraded"], "")                          # 这个曲库有音频 embedding，不该降级

    def test_personalized_without_history_explains_the_fallback(self):
        app, seed, _ = make_app()                                          # 全新的服务对象：没有任何播放行为
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/recommendations?mode=personalized&n=4", timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertIn("还没有任何播放行为", payload["note"])
        self.assertTrue(payload["items"])

    def test_served_lists_record_impressions_and_dislike_soft_excludes(self):
        """回归 1：种子相似推荐曾不带用户上下文——标记“不喜欢”的歌照样出现（需求：不喜欢 → 软排除）。
        回归 2：真实模式下从来没有人写“曝光未播”事件，展示过的歌从不降权。"""
        app, seed, _ = make_app()                                          # 干净的服务对象
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def get_json(path):
            with urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            served = [row["track_id"] for row in get_json(f"/api/recommendations?mode=similar&seed_id={seed}&n=10")["items"]]
            victim = served[0]
            body = json.dumps({"track_id": victim, "type": "dislike"}).encode("utf-8")
            with urlopen(Request(f"http://127.0.0.1:{port}/api/feedback", data=body,
                                 headers={"Content-Type": "application/json"}), timeout=10) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})
            prefs = get_json("/api/preferences")
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(app.processor.pref.signal_counts.get("impression"), 10)     # 每次下发列表都是一次曝光
        ctx = RecContext.from_pref(app.processor.pref, app.cfg, time.time())
        self.assertEqual(ctx.impressions, {tid: 1.0 for tid in served})               # 展示过、还没播
        soft = float(app.cfg.get("session.exclusion.soft_penalty"))
        self.assertEqual((ctx.soft_penalty, ctx.hard_excluded), ({victim: soft}, set()))   # 不喜欢 = 软排除（降权，可撤销）
        listed = {row["track_id"]: row for row in prefs["excluded"]}
        self.assertEqual((listed[victim]["disliked"], listed[victim]["hard"]), (True, False))

    def test_feedback_updates_preferences(self):
        _status, before = self.get_json("/api/preferences")
        status, payload = self.post("/api/feedback", {"track_id": self.another, "type": "like"})
        self.assertEqual((status, payload), (200, {"ok": True}))
        _status, after = self.get_json("/api/preferences")
        self.assertEqual(after["signal_counts"].get("like", 0), before["signal_counts"].get("like", 0) + 1)
        self.assertNotIn(self.another, [x["track_id"] for x in after["excluded"]])   # 喜欢的歌不该进排除列表

    def test_events_are_idempotent(self):
        event = {"track_id": self.seed, "type": "play_end", "play_id": "srv-p1", "ts": 1,
                 "duration": 200, "listened": 195, "end_reason": "ended"}
        self.assertEqual(self.post("/api/events", event)[1], {"accepted": 1, "duplicate": 0})
        self.assertEqual(self.post("/api/events", event)[1], {"accepted": 0, "duplicate": 1})

    def test_push_dry_run_does_not_register_attribution(self):
        status, payload = self.post("/api/push", {"items": [{"track_id": self.seed, "recommend_source": "similar",
                                                             "strategy_id": "s", "rank_position": 1}], "dry_run": True})
        self.assertEqual(status, 200)
        self.assertFalse(payload["results"][0]["opened"])
        key = self.app.catalog.get(self.seed).key
        self.assertIsNone(self.app.store.find_push(key, 7))             # 演练不应留下归因记录

    def test_immediate_play_registers_short_lived_manual_attribution(self):
        """“立刻播放”= 主动点播：归因来源记 manual，但只保留几分钟——几天后从自己的列表重播不算主动点播。
        普通“推送”进稍后播放队列，归因要保留 7 天（歌可能很久才播到）。"""
        key = self.app.catalog.get(self.another).key
        body = {"items": [{"track_id": self.another, "recommend_source": "manual",
                           "strategy_id": "dashboard_search_play"}], "play_later": False}
        with mock.patch.object(pusher, "open_url", return_value={"url": "u", "opened": True}) as opened:
            status, _payload = self.post("/api/push", body)
        self.assertEqual(status, 200)
        url = opened.call_args[0][0]
        payload = json.loads(unquote(url.split("data=", 1)[1]))
        self.assertIs(payload["playLater"], False)                              # 不带 playLater：洛雪立刻切过去
        self.assertEqual(payload["interval"], pusher.format_interval(self.app.catalog.get(self.another).duration))   # 带时长
        now = time.time()
        row = self.app.store.find_push(key, 7, now=now + 60)
        self.assertEqual((row["recommend_source"], row["strategy_id"]), ("manual", "dashboard_search_play"))
        self.assertIsNone(self.app.store.find_push(key, 7, now=now + 3600))    # 10 分钟后过期

        third = [t.id for t in self.app.catalog.tracks.values() if t.tags and t.id in self.app.catalog.audio][2]
        with mock.patch.object(pusher, "open_url", return_value={"url": "u", "opened": True}) as opened:
            status, _payload = self.post("/api/push", {"items": [{"track_id": third, "recommend_source": "similar",
                                                                  "strategy_id": "s", "rank_position": 3}]})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(unquote(opened.call_args[0][0].split("data=", 1)[1]))["playLater"])   # 默认进稍后播放
        key3 = self.app.catalog.get(third).key
        self.assertEqual(self.app.store.find_push(key3, 7, now=now + 6 * 86400)["rank_position"], 3)
        self.assertIsNone(self.app.store.find_push(key3, 7, now=now + 8 * 86400))

    def test_validation_errors_are_400_with_reason(self):
        cases = [("POST", "/api/feedback", {"track_id": "nope", "type": "like"}),
                 ("POST", "/api/feedback", {"track_id": self.seed, "type": "love"}),
                 ("POST", "/api/noise", {"kind": "volume_zero", "active": True}),
                 ("POST", "/api/push", {"items": []}),
                 ("POST", "/api/events", {"nothing": True}),
                 ("GET", "/api/recommendations?mode=whatever", None)]
        for method, path, body in cases:
            with self.subTest(path=path, body=body):
                status, raw = self.request(method, path, body)
                self.assertEqual(status, 400)
                self.assertIn("error", json.loads(raw.decode("utf-8")))
        self.assertEqual(self.request("GET", "/api/nope")[0], 404)

    def test_noise_toggle_and_revoke(self):
        self.assertEqual(self.post("/api/noise", {"kind": "unfocused", "active": True})[1],
                         {"external_noise": ["unfocused"]})
        self.assertEqual(self.post("/api/noise", {"kind": "unfocused", "active": False})[1],
                         {"external_noise": []})
        self.assertEqual(self.post("/api/revoke", {"track_id": self.seed})[1], {"ok": True})

    def test_export_and_status(self):
        status, body = self.request("GET", "/api/export")
        self.assertEqual(status, 200)
        self.assertTrue(any(line.strip() for line in body.decode("utf-8").splitlines()))
        _status, payload = self.get_json("/api/status")
        self.assertEqual(payload["mode"], "demo")
        self.assertFalse(payload["collecting"])
        self.assertFalse(payload["layers"]["audio"]["degraded"])

    def test_concurrent_requests_do_not_break_sqlite(self):
        """回归：HTTP 服务是多线程的，SQLite 连接曾被另一个线程使用而报错。"""
        errors = []

        def hammer(i):
            try:
                for k in range(8):
                    self.post("/api/events", {"track_id": self.seed, "type": "play_end", "play_id": f"conc-{i}-{k}",
                                              "ts": 100 + i * 10 + k, "duration": 200, "listened": 195,
                                              "end_reason": "ended"})
                    self.get_json("/api/preferences")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=hammer, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertGreaterEqual(self.get_json("/api/preferences")[1]["signal_counts"]["listen_complete"], 48)


class _FakeCollector:
    """电台只用到采集器的 latest（播放器实时状态）；这里不起真实的 SSE 连接。"""

    def __init__(self):
        self.latest = {}

    def describe(self):
        return {"running": True}

    def stop(self):
        pass


class Radio(unittest.TestCase):
    """连续播放的状态机：用假的采集器状态与手工注入的事件驱动，不依赖洛雪。"""

    def setUp(self):
        self.app, _seed, _another = make_app()
        self.app.cfg = self.app.cfg.override("lx.radio_switch_grace_seconds", 0.2)
        # 没有播放历史时电台从热度榜里挑：给最热的 6 首配上可精确播放的条目
        tracks = sorted(self.app.catalog.tracks.values(), key=lambda t: -t.popularity)[:6]
        for i, t in enumerate(tracks):
            t.lx_entries = [{"source": "kw", "songmid": f"m{i}", "types": [{"type": "128k", "size": "1MB"}],
                             "interval": "03:00", "duration": 180, "playable": True, "list_ids": ["love"],
                             "list_names": ["收藏"]}]
        self.tracks = tracks
        self.pushed = []
        self._open = pusher.open_url
        pusher.open_url = lambda url, dry_run=False: self.pushed.append(url) or {"url": url, "opened": True}
        self.app.collector = _FakeCollector()

    def tearDown(self):
        pusher.open_url = self._open
        self.app.radio_stop()
        self.app.store.close()

    def _wait(self, pred, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.05)
        return False

    def _playing(self, track):
        self.app.collector.latest = {"name": track.title, "singer": track.artist_name, "status": "playing", "duration": 200.0}

    def _ended(self, track, reason="ended"):
        self.app.ingest([{"track_id": track.id, "type": "play_end", "play_id": f"radio-{track.id}-{reason}", "ts": time.time(),
                          "duration": 200.0, "listened": 150.0, "wall": 160.0, "end_reason": reason}])

    def test_plays_n_songs_by_exact_id_then_stops(self):
        state = self.app.radio_start(n=2, mode="personalized")
        self.assertTrue(state["on"])
        self.assertEqual(self._wait(lambda: len(self.pushed) == 1), True)
        first = self.app.catalog.get(self.app.radio["current"])
        self.assertIn("lxmusic://music/play?data=", self.pushed[0])
        self.assertIn('"interval": "03:00"', unquote(self.pushed[0]))                    # 带洛雪条目里的时长
        self._playing(first)
        self._ended(first)
        self.assertEqual(self._wait(lambda: len(self.pushed) == 2), True, "第一首放完后应推第二首")
        second = self.app.catalog.get(self.app.radio["current"])
        self.assertNotEqual(second.id, first.id)
        self._playing(second)
        self._ended(second)
        self.assertEqual(self._wait(lambda: not self.app.radio["on"]), True)
        self.assertEqual((self.app.radio["played"], self.app.radio["failed"]), (2, 0))
        self.assertIn("已连续播放 2 首", self.app.radio["note"])
        for track in (first, second):                                           # 每次推送都登记了归因：之后这首歌在洛雪里播起来能对上
            row = self.app.store.find_push(track.key, 7)
            self.assertEqual((row["recommend_source"], row["strategy_id"].startswith("radio+"), row["entry_source"]),
                             ("similar", True, "kw"))

    def test_failure_within_grace_counts_as_skip_not_play(self):
        self.app.radio_start(n=1, mode="personalized")
        self.assertEqual(self._wait(lambda: len(self.pushed) == 1), True)
        first = self.app.catalog.get(self.app.radio["current"])
        self.app.collector.latest = {"name": "别的歌", "singer": "谁", "status": "playing", "duration": 100.0}   # 被顶替：解析失败后洛雪跳走
        self.assertEqual(self._wait(lambda: len(self.pushed) == 2), True, "应立刻换下一首")
        self.assertEqual(self.app.radio["played"], 0)
        self.assertEqual(self.app.radio["failed"], 1)
        self.assertTrue(self.app._entry_failed_recently(first.id, first.playable_entries[0], time.time()))
        second = self.app.catalog.get(self.app.radio["current"])
        self._playing(second)
        self._ended(second)
        self.assertEqual(self._wait(lambda: not self.app.radio["on"]), True)
        self.assertEqual(self.app.radio["played"], 1)
        self.assertIn("1 首解析失败被跳过", self.app.radio["note"])

    def test_user_picking_another_song_pauses_the_radio(self):
        self.app.radio_start(n=3, mode="personalized")
        self.assertEqual(self._wait(lambda: len(self.pushed) == 1), True)
        first = self.app.catalog.get(self.app.radio["current"])
        self._playing(first)
        self._ended(first)
        time.sleep(1.4)                                                   # 歌放完 1 秒多后你在洛雪里点了别的歌（1 秒内续上的算洛雪自己续播）
        self.app.collector.latest = {"name": "你自己点的歌", "singer": "谁", "status": "playing", "duration": 100.0}
        self.assertEqual(self._wait(lambda: not self.app.radio["on"]), True)
        self.assertIn("你在洛雪里播放了《你自己点的歌》", self.app.radio["note"])
        self.assertEqual(len(self.pushed), 1)                             # 没有抢你的歌


class RealModeCatalog(unittest.TestCase):
    """真实模式：曲库“边播边长”，专辑 / 时长在播放结束时补进目录（推送时带给洛雪，搜得更准）。"""

    def test_play_end_backfills_album_and_duration(self):
        import tempfile

        tmp = Path(tempfile.mkdtemp())
        cfg = Config.load().override("paths.data_dir", str(tmp)).override("paths.output_dir", str(tmp / "out"))
        app = server.App(cfg, demo=False)
        try:
            track_id, _attribution = app.resolve("白天不懂夜的黑", "那英")     # 采集器登记一首新歌的真实路径
            track = app.catalog.get(track_id)
            self.assertEqual((track.album, track.duration), ("", 0))             # 登记时只有歌名和歌手
            event = {"track_id": track.id, "type": "play_end", "play_id": "rm-p1", "ts": 1, "duration": 246.0,
                     "listened": 195, "wall": 250, "end_reason": "ended", "album": "征服"}
            self.assertEqual(app.ingest([event]), {"accepted": 1, "duplicate": 0})
            self.assertEqual((app.catalog.get(track.id).album, app.catalog.get(track.id).duration), ("征服", 246))
            saved = server.Catalog.load(app.runtime_path)
            self.assertEqual(saved.get(track.id).album, "征服")                 # 已落盘
            # 新歌进来后偏好向量的维度要与真实特征一致（降级路径是 64 维标签哈希）
            self.assertEqual(len(app.processor.pref.vector), len(app.engine.audio.vector(track.id)))
        finally:
            app.store.close()


if __name__ == "__main__":
    unittest.main()
