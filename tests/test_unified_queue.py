"""统一推荐队列（所见即所播）单元测试与 HTTP/SSE 集成测试。

覆盖核心不变量：
1. 看板切换 mode / scope / seed_ids 后，Auto-DJ 严格从同一份新列表取队首（next_up.track_id == items[0].track_id）；
2. 队列稳定性：无新行为/未手动刷新时，重复拉取列表顺序与内容严格不变，不重复刷曝光；
3. 列表中点「设为下一首」（pin_next）后直接置顶为队首，尾声触发时 Auto-DJ 严格预排该曲目；
4. 「跳过 / 换一首」（reroll/skip）与「不喜欢」（dislike）立即移出目标曲目并顺延到列表下一首，尾部补齐；
5. 预排曲目接播消费后，队列自动前进到原第 2 首，且 /api/status、/api/autodj、/api/recommendations 三处队首严格一致；
6. 重启后 mode / scope / seed_ids / limit 持久化恢复，无网页时后台仍按同一视图续播；
7. SSE /api/stream 同步推送 queue_version 与 next_up 变更；前端单页模板无重复范围选择器且通过 node --check。

全部推送均使用 mock，绝不触碰本机运行中的洛雪桌面版或仓库 data/、outputs/。
"""
from __future__ import annotations

import http.client
import json
import os
import re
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
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec import server  # noqa: E402
from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.web import load_dashboard_html  # noqa: E402


def _make_catalog() -> Catalog:
    return Catalog({
        "d:rnb1": Track(id="d:rnb1", title="迷", artist_id="ar:cxk", artist_name="蔡徐坤", album="迷",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "华语流行"], duration=228, origin="discover"),
        "d:rnb2": Track(id="d:rnb2", title="Spotlight", artist_id="ar:cxk", artist_name="蔡徐坤", album="Spotlight",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "华语流行"], duration=203, origin="discover"),
        "d:rnb3": Track(id="d:rnb3", title="特别的人", artist_id="ar:fdt", artist_name="方大同", album="危险世界",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "都会氛围"], duration=258, origin="discover"),
        "d:rnb4": Track(id="d:rnb4", title="三人游", artist_id="ar:fdt", artist_name="方大同", album="橙月",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "抒情"], duration=245, origin="discover"),
        "d:pop1": Track(id="d:pop1", title="其实", artist_id="ar:xzq", artist_name="薛之谦", album="意外",
                        genre="流行", subgenre="华语流行", tags=["华语流行", "叙事抒情"], duration=242, origin="discover"),
        "d:pop2": Track(id="d:pop2", title="演员", artist_id="ar:xzq", artist_name="薛之谦", album="绅士",
                        genre="流行", subgenre="华语流行", tags=["华语流行", "叙事抒情"], duration=261, origin="discover"),
        "d:pop3": Track(id="d:pop3", title="说好不哭", artist_id="ar:jay", artist_name="周杰伦", album="单曲",
                        genre="流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=222, origin="discover"),
        "l:lib1": Track(id="l:lib1", title="修炼爱情", artist_id="ar:jj", artist_name="林俊杰", album="因你而在",
                        genre="流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=287, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "1001", "types": [{"type": "128k"}], "playable": True}]),
        "l:lib2": Track(id="l:lib2", title="江南", artist_id="ar:jj", artist_name="林俊杰", album="第二天堂",
                        genre="流行", subgenre="华语流行", tags=["华语流行", "抒情"], duration=266, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "1002", "types": [{"type": "128k"}], "playable": True}]),
        "l:lib3": Track(id="l:lib3", title="晴天", artist_id="ar:jay", artist_name="周杰伦", album="叶惠美",
                        genre="流行", subgenre="华语流行", tags=["华语流行", "校园民谣"], duration=269, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "1003", "types": [{"type": "128k"}], "playable": True}]),
        "l:lib4": Track(id="l:lib4", title="爱爱爱", artist_id="ar:fdt", artist_name="方大同", album="爱爱爱",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐"], duration=215, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "1004", "types": [{"type": "128k"}], "playable": True}]),
        "d:rock1": Track(id="d:rock1", title="金属风暴", artist_id="ar:met", artist_name="重金属乐队", album="风暴",
                         genre="摇滚", subgenre="重金属", tags=["重金属", "硬摇滚"], duration=210, origin="discover"),
    })


def _make_app(tmp: Path, catalog: Catalog = None):
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load().override("paths.data_dir", str(data_dir)).override("paths.output_dir", str(out_dir))
    cat = catalog if catalog is not None else _make_catalog()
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


class TestUnifiedQueueCore(unittest.TestCase):
    def test_view_switching_mode_scope_seeds_syncs_queue_and_autodj_head(self):
        """看板切换 mode / scope / seed_ids 后，Auto-DJ 严格从新列表取队首，绝不各算各的。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            try:
                app.collector = FakeCollector({"status": "playing", "name": "修炼爱情", "singer": "林俊杰",
                                               "duration": 287.0, "progress": 20.0, "volume": 100, "mute": False})
                app.autodj.configure(enabled=True, scope="discover", limit=6)
                app.autodj.stop()

                # 1) discover 范围：列表全为 discover，且队首与 autodj.next_up 严格一致
                rows1, _n1, meta1 = app.autodj.get_queue_view(record_impressions=True)
                st1 = app.autodj.status()
                self.assertTrue(rows1)
                self.assertTrue(all(r["origin"] == "discover" for r in rows1))
                self.assertEqual(st1["next_up"]["track_id"], rows1[0]["track_id"])
                self.assertEqual(meta1["next_up_track_id"], rows1[0]["track_id"])
                self.assertEqual(st1["queue_track_ids"], [r["track_id"] for r in rows1])
                self.assertNotIn("l:lib1", [r["track_id"] for r in rows1])

                # 2) 切到 library 范围：列表中全是曲库条目，Auto-DJ 立即切到新列表第 1 首
                rows2, _n2, _m2 = app.autodj.get_queue_view(scope="library", record_impressions=True)
                st2 = app.autodj.status()
                self.assertTrue(rows2)
                self.assertTrue(all(r["origin"] == "library" for r in rows2))
                self.assertEqual(st2["scope"], "library")
                self.assertEqual(st2["next_up"]["track_id"], rows2[0]["track_id"])
                self.assertNotIn("l:lib1", [r["track_id"] for r in rows2])      # 当前正在播的不入列

                # 3) 切到 similar + 多种子 + mixed 范围：排除全部种子，队首严格一致
                rows3, _n3, _m3 = app.autodj.get_queue_view(
                    mode="similar", scope="mixed", seed_ids=["d:rnb1", "d:rnb3"], limit=5, record_impressions=True,
                )
                st3 = app.autodj.status()
                self.assertEqual(st3["mode"], "similar")
                self.assertEqual(st3["scope"], "mixed")
                self.assertEqual(st3["seed_ids"], ["d:rnb1", "d:rnb3"])
                self.assertNotIn("d:rnb1", [r["track_id"] for r in rows3])
                self.assertNotIn("d:rnb3", [r["track_id"] for r in rows3])
                self.assertEqual(st3["next_up"]["track_id"], rows3[0]["track_id"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_queue_stability_no_jitter_and_no_duplicate_impressions(self):
        """无新行为、未手动刷新时，反复拉取列表顺序严格固定，不抖动且不重复记录曝光。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                rows_a, _na, meta_a = app.autodj.get_queue_view(mode="personalized", scope="mixed", limit=8)
                imp_after_first = app.processor.pref.signal_counts.get("impression", 0)
                self.assertEqual(imp_after_first, len(rows_a))

                # 连续再次拉取（模拟页面刷新 / SSE 同步）
                rows_b, _nb, meta_b = app.autodj.get_queue_view()
                rows_c, _nc, meta_c = app.autodj.get_queue_view(mode="personalized", scope="mixed", limit=8)
                self.assertEqual([r["track_id"] for r in rows_a], [r["track_id"] for r in rows_b])
                self.assertEqual([r["track_id"] for r in rows_a], [r["track_id"] for r in rows_c])
                self.assertEqual(meta_a["queue_version"], meta_b["queue_version"])
                self.assertEqual(meta_a["queue_version"], meta_c["queue_version"])
                # 曝光数不膨胀！
                self.assertEqual(app.processor.pref.signal_counts.get("impression", 0), imp_after_first)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_pin_next_promotes_to_head_and_autodj_prequeues_that_exact_track(self):
        """在底部列表任意一首上点「设为下一首」，立即置顶为第 1 首，尾声时 Auto-DJ 严格预排该首。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "修炼爱情", "singer": "林俊杰",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="mixed", limit=8, prequeue_seconds=25.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    rows_before, _, _ = app.autodj.get_queue_view()
                    target = rows_before[3]["track_id"]         # 选列表第 4 首

                    # 点击「设为下一首」
                    st_pin = app.autodj.action("pin_next", track_id=target)
                    self.assertEqual(st_pin["next_up"]["track_id"], target)
                    self.assertTrue(st_pin["next_up"]["pinned"])
                    self.assertEqual(st_pin["pinned_track_id"], target)

                    rows_after, _, _ = app.autodj.get_queue_view()
                    self.assertEqual(rows_after[0]["track_id"], target)
                    self.assertTrue(rows_after[0]["is_next_up"])
                    self.assertTrue(rows_after[0]["pinned"])

                    # 播至尾声：Auto-DJ 必须静默预排用户置顶的 target！
                    col.latest["progress"] = 182.0
                    st_preq = app.autodj.evaluate_once(now=1182.0)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0][0]["track_id"], target)
                    self.assertTrue(calls[0][1]["play_later"])
                    self.assertEqual(st_preq["phase"], "prequeued")
                    self.assertEqual(st_preq["next_up"]["track_id"], target)
                    self.assertTrue(st_preq["next_up"]["prequeued"])

                    # 此时列表第 1 首也同步标为 prequeued
                    rows_preq, _, _ = app.autodj.get_queue_view()
                    self.assertEqual(rows_preq[0]["track_id"], target)
                    self.assertTrue(rows_preq[0]["prequeued"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_skip_and_dislike_smoothly_advance_to_next_in_list(self):
        """「跳过 / 换一首」与「不喜欢」均移出当前队首并顺延到列表原第 2 首，同时尾部补齐。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                app.autodj.configure(enabled=False, scope="mixed", limit=6)
                rows0, _, _ = app.autodj.get_queue_view()
                self.assertEqual(len(rows0), 6)
                first, second, third, fourth = [r["track_id"] for r in rows0[:4]]

                # 1) 跳过队首 -> 原第 2 首顺延成为新队首，原第 3 首成为第 2 首
                st_skip = app.autodj.action("reroll")
                rows1, _, _ = app.autodj.get_queue_view()
                self.assertEqual(st_skip["next_up"]["track_id"], second)
                self.assertEqual(rows1[0]["track_id"], second)
                self.assertEqual(rows1[1]["track_id"], third)
                self.assertNotIn(first, [r["track_id"] for r in rows1])
                self.assertEqual(len(rows1), 6)                 # 尾部自动补齐至 6 首

                # 2) 对新队首点「不喜欢」-> 立即移除，原第 3 首顺延成为新队首
                st_dis = app.autodj.action("dislike")
                rows2, _, _ = app.autodj.get_queue_view()
                self.assertEqual(st_dis["next_up"]["track_id"], third)
                self.assertEqual(rows2[0]["track_id"], third)
                self.assertEqual(rows2[1]["track_id"], fourth)
                self.assertNotIn(second, [r["track_id"] for r in rows2])
                self.assertEqual(app.preferences()["signal_counts"].get("dislike"), 1)

                # 3) 对列表中非队首（当前第 2 首 fourth）通过 /api/feedback 点不喜欢 -> 队首 third 保持不变，fourth 立刻移出
                app.ingest([R.explicit_event(R.EV_DISLIKE, fourth, time.time(), "default", "manual", "dashboard", None)])
                rows3, _, _ = app.autodj.get_queue_view()
                self.assertEqual(rows3[0]["track_id"], third)
                self.assertNotIn(fourth, [r["track_id"] for r in rows3])
                self.assertEqual(app.autodj.status()["next_up"]["track_id"], third)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_prequeue_consumption_advances_queue_and_keeps_top_bottom_in_lockstep(self):
        """预排的队首歌曲开始接播后，自动消费并前进到原第 2 首，且上下队首 ID 严格一致。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            calls = []
            try:
                col = FakeCollector({"status": "playing", "name": "修炼爱情", "singer": "林俊杰",
                                     "duration": 200.0, "progress": 10.0, "volume": 100, "mute": False})
                app.collector = col
                with mock.patch.object(app, "push", side_effect=lambda items, **kw: (calls.append((items, kw)), [{"url": "u", "opened": True}])[1]):
                    app.autodj.configure(enabled=True, scope="discover", limit=5, prequeue_seconds=25.0, min_played_seconds=15.0)
                    app.autodj.stop()
                    app.autodj._last_play_id = None
                    app.autodj.evaluate_once(now=1000.0)

                    rows0, _, meta0 = app.autodj.get_queue_view()
                    t1_id, t2_id = rows0[0]["track_id"], rows0[1]["track_id"]
                    t1_track = app.catalog.get(t1_id)

                    # 尾声预排 t1
                    col.latest["progress"] = 180.0
                    st_preq = app.autodj.evaluate_once(now=1180.0)
                    self.assertEqual(calls[0][0][0]["track_id"], t1_id)
                    self.assertTrue(st_preq["next_up"]["prequeued"])
                    self.assertGreater(st_preq["queue_version"], meta0["queue_version"])

                    # 洛雪无缝接播 t1：队列消费 t1，原第 2 首 t2 自动前进为新队首 #1！
                    col.latest.update({
                        "status": "playing",
                        "name": t1_track.title,
                        "singer": t1_track.artist_name,
                        "duration": float(t1_track.duration),
                        "progress": 1.0,
                    })
                    st_after = app.autodj.evaluate_once(now=1205.0)
                    rows_after, _, meta_after = app.autodj.get_queue_view()

                    self.assertEqual(st_after["next_up"]["track_id"], t2_id)
                    self.assertFalse(st_after["next_up"]["prequeued"])
                    self.assertEqual(rows_after[0]["track_id"], t2_id)
                    self.assertNotIn(t1_id, [r["track_id"] for r in rows_after])
                    self.assertEqual(st_after["queue_version"], meta_after["queue_version"])
                    self.assertGreater(st_after["queue_version"], st_preq["queue_version"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_view_config_persists_across_restart_even_without_webpage(self):
        """重启服务后持久化恢复 mode / scope / seed_ids / limit；无网页后台续播与重开网页看到的首曲一致。"""
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td))
            try:
                app.autodj.configure(enabled=True, mode="similar", scope="discover", seed_ids=["l:lib1"], limit=6)
                app.autodj.stop()
            finally:
                app.autodj.stop()
                app.store.close()

            # 模拟重启：不打开网页，先由后台 Auto-DJ 维护队列
            app2 = server.App(cfg, demo=False)
            try:
                app2.autodj.poll_seconds = 60.0
                st_boot = app2.autodj.status()
                self.assertTrue(st_boot["enabled"])
                self.assertEqual(st_boot["mode"], "similar")
                self.assertEqual(st_boot["scope"], "discover")
                self.assertEqual(st_boot["seed_ids"], ["l:lib1"])
                self.assertEqual(st_boot["limit"], 6)
                self.assertIsNotNone(st_boot["next_up"])

                # 随后用户重新打开网页拉取 /api/recommendations（无覆盖参数）：第 1 首即 Auto-DJ 正在预告的那一首！
                rows, _note, meta = app2.autodj.get_queue_view()
                self.assertEqual(meta["mode"], "similar")
                self.assertEqual(meta["scope"], "discover")
                self.assertEqual(meta["seed_ids"], ["l:lib1"])
                self.assertEqual(rows[0]["track_id"], st_boot["next_up"]["track_id"])
            finally:
                app2.autodj.stop()
                app2.store.close()


class TestUnifiedQueueHttpAndFrontend(unittest.TestCase):
    def test_http_endpoints_and_sse_keep_status_autodj_and_recommendations_identical(self):
        """集成测试：/api/status、/api/autodj、/api/recommendations 与 /api/stream 队首严格一致。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            app.autodj.poll_seconds = 60.0
            with mock.patch.object(server.openapi, "probe", return_value=(False, "离线")):
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
                port = httpd.server_address[1]
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{port}"

                def get_json(path):
                    with urlopen(f"{base}{path}", timeout=5) as r:
                        return json.loads(r.read().decode("utf-8"))

                def post_json(path, body):
                    req = Request(
                        f"{base}{path}",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urlopen(req, timeout=5) as r:
                        return json.loads(r.read().decode("utf-8"))

                try:
                    # 1) 切视图为 discover
                    dj = post_json("/api/autodj", {"enabled": True, "scope": "discover", "limit": 6})
                    recs = get_json("/api/recommendations")
                    st = get_json("/api/status")
                    self.assertEqual(dj["next_up"]["track_id"], recs["items"][0]["track_id"])
                    self.assertEqual(st["autodj"]["next_up"]["track_id"], recs["items"][0]["track_id"])
                    self.assertEqual(st["autodj"]["queue_version"], recs["queue_version"])

                    # 2) 在列表中点「设为下一首」
                    pick_tid = recs["items"][2]["track_id"]
                    dj_pin = post_json("/api/autodj/action", {"action": "pin_next", "track_id": pick_tid})
                    recs_pin = get_json("/api/recommendations")
                    self.assertEqual(dj_pin["next_up"]["track_id"], pick_tid)
                    self.assertEqual(recs_pin["items"][0]["track_id"], pick_tid)
                    self.assertTrue(recs_pin["items"][0]["pinned"])
                    self.assertGreater(recs_pin["queue_version"], recs["queue_version"])

                    # 3) SSE /api/stream 推送包含最新 queue_version 与同一队首
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/api/stream")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    ev_line = resp.readline().decode("utf-8").strip()
                    data_line = resp.readline().decode("utf-8").strip()
                    conn.close()
                    self.assertEqual(ev_line, "event: status")
                    stream_st = json.loads(data_line.split("data: ", 1)[1])
                    self.assertEqual(stream_st["autodj"]["next_up"]["track_id"], pick_tid)
                    self.assertEqual(stream_st["autodj"]["queue_version"], recs_pin["queue_version"])

                    # 4) 刷新队列（refresh=1）同步更新顶部与底部
                    recs_ref = get_json("/api/recommendations?refresh=1")
                    dj_ref = get_json("/api/autodj")
                    self.assertEqual(dj_ref["next_up"]["track_id"], recs_ref["items"][0]["track_id"])
                    self.assertEqual(dj_ref["queue_version"], recs_ref["queue_version"])
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    app.autodj.stop()
                    app.store.close()

    def test_frontend_unified_ui_and_node_syntax_check(self):
        """看板去除冗余双 scope 选择器、含统一连播队列文案与按钮，且 JS 通过 node --check。"""
        html = load_dashboard_html()
        self.assertIn("推荐连播队列", html)
        self.assertIn("设为下一首", html)
        self.assertIn("即将自动续播（下一首）", html)
        self.assertIn("已预排进洛雪", html)
        # 确认旧的顶部冗余范围选择器已移除
        self.assertNotIn("dj-scope-discover", html)
        self.assertNotIn("dj-scope-mixed", html)
        self.assertNotIn("dj-scope-library", html)

        node = shutil.which("node")
        if node:
            script = re.search(r"<script>(.*)</script>", html, re.S).group(1)
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
                fh.write(script)
                path = fh.name
            try:
                res = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()
