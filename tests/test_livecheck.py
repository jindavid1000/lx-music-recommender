"""真机联调工具里可以离线测试的部分：事件判定、去静音重放、真实模式下偏好向量的维度对齐。不需要洛雪在运行。"""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.linalg import add_scaled  # noqa: E402
from lxrec.lx import livecheck as LC  # noqa: E402
from lxrec.lx import restore_guard  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.signals.collector import PlayTracker  # noqa: E402
from lxrec.signals.session import PreferenceModel  # noqa: E402

CFG = Config.load()
EXPECTED = {"muted": True, "a_id": "A", "b_id": "B", "similar_strategy": "livecheck", "manual_strategy": "dashboard_search_play"}


def play(pid, track, end="next", listened=0.0, wall=10.0, noise=("volume_zero",), seek=0, source="queue",
         strategy="none", rank=None):
    return {"event_id": f"{pid}:play_end", "type": "play_end", "ts": 1.0, "play_id": pid, "track_id": track,
            "duration": 200.0, "listened": listened, "wall": wall, "end_reason": end, "noise": list(noise),
            "seek_back_count": seek, "recommend_source": source, "strategy_id": strategy, "rank_position": rank}


def explicit(kind, track):
    return {"event_id": f"{kind}:{track}", "type": kind, "ts": 1.0, "track_id": track}


def well_formed_events():
    return [play("p1", "A"), play("p2", "B", seek=1), explicit("like", "B"), explicit("unlike", "B"),
            play("p3", "A", source="similar", strategy="livecheck", rank=1),
            play("p4", "B", source="manual", strategy="dashboard_search_play"), play("p5", "B", end="stop")]


def verdicts(events):
    cat = Catalog({"A": Track(id="A", title="a", artist_id="x", artist_name="x"),
                   "B": Track(id="B", title="b", artist_id="y", artist_name="y")})
    return {row[0]: row[2] for row in LC.analyze_events(events, cat, CFG, EXPECTED)}


class AnalyzeEvents(unittest.TestCase):
    def test_a_well_formed_run_passes_every_item(self):
        rows = verdicts(well_formed_events())
        self.assertEqual(set(rows), {f"I{i}" for i in range(1, 12)})
        self.assertTrue(all(v is True for v in rows.values()), rows)

    def test_each_defect_is_caught(self):
        rows = verdicts([play("p1", "A", end="stop", listened=5.0)])       # 静音期间居然计了收听，其余都没有
        for item in ("I2", "I3", "I5", "I6", "I7", "I8"):
            self.assertFalse(rows[item], item)
        self.assertTrue(rows["I4"], "最后一条确实是 stop 结算")
        self.assertTrue(rows["I9"], "来源 queue 的播放存在")
        self.assertTrue(rows["I10"], "没有音源失败")

    def test_duplicate_play_id_breaks_idempotency(self):
        events = well_formed_events() + [play("p1", "A")]
        self.assertFalse(verdicts(events)["I1"])

    def test_source_error_must_be_neutral(self):
        events = well_formed_events() + [play("p9", "A", end="error"), dict(explicit("source_error", "A"), play_id="p9")]
        self.assertTrue(verdicts(events)["I10"])
        orphan = well_formed_events() + [dict(explicit("source_error", "A"), play_id="no-such-play")]
        self.assertFalse(verdicts(orphan)["I10"])                        # 记了 source_error 却没有对应的 error 结算

    def test_seek_is_judged_on_the_unmuted_replay_and_attribution_may_be_unverifiable(self):
        """静音期间按需求不记回退信号 → 用去静音的重放判定；洛雪播的不是推过去的那首 → 归因无从验证（跳过，不算失败）。"""
        cat = Catalog({"A": Track(id="A", title="a", artist_id="x", artist_name="x"),
                       "B": Track(id="B", title="b", artist_id="y", artist_name="y")})
        expected = dict(EXPECTED, seek_plays=[play("r1", "B", seek=1)], similar_matched=False, manual_matched=False,
                        a_title="a", played_for_a="别的歌", b_title="b", played_for_b="另一首")
        rows = {row[0]: row[2] for row in LC.analyze_events([play("p1", "A", end="stop")], cat, CFG, expected)}
        self.assertTrue(rows["I6"], "回退要在重放的事件里找")
        self.assertIsNone(rows["I7"])
        self.assertIsNone(rows["I8"])
        strict = {row[0]: row[2] for row in LC.analyze_events([play("p1", "A", end="stop")], cat, CFG, EXPECTED)}
        self.assertFalse(strict["I6"])                                      # 没有重放事件时就看真实事件：没有回退 → 未通过
        self.assertFalse(strict["I7"])                                      # 没有标记“洛雪播错了” → 归因缺失就是未通过

    def test_muted_run_with_a_negative_signal_fails(self):
        """静音本不该产生负向信号（多数时间不可收听 → 不判跳过）；如果采集器没识别出静音，就会出现快速跳过。"""
        events = well_formed_events() + [play("p1", "A", end="next", listened=5.0, wall=5.0, noise=())]
        rows = verdicts(events)
        self.assertFalse(rows["I11"])
        self.assertFalse(rows["I3"])                                       # 这条没有被标 volume_zero，还计了收听


class Replay(unittest.TestCase):
    def test_replay_without_noise_recovers_what_the_signals_would_have_been(self):
        """同一组真实状态样本：静音时有效收听为 0；去掉静音重放后按规则判成“有效收听”。"""
        samples, now = [], 1000.0
        for i in range(41):                                               # 40 个 3 秒间隔 = 120 秒，比例 0.6
            samples.append((now, {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0,
                                  "progress": i * 3.0, "playbackRate": 1.0, "mute": True, "volume": 1.0, "collect": False}))
            now += 3.0
        samples.append((now, {"status": "playing", "name": "歌B", "singer": "乙", "duration": 200.0, "progress": 0.0,
                              "playbackRate": 1.0, "mute": True, "volume": 1.0, "collect": False}))
        real = PlayTracker(CFG, resolver=lambda t, s: (None, None))
        real_events = [ev for ts, st in samples for ev in real.on_sample(dict(st), ts)]
        muted = [e for e in real_events if e["type"] == "play_end"][0]
        self.assertEqual(muted["listened"], 0.0)
        self.assertIn("volume_zero", muted["noise"])
        self.assertEqual(R.score_event(muted, CFG), [])

        replayed = [e for e in LC.replay_without_noise(samples, CFG) if e["type"] == "play_end"]
        song_a = [e for e in replayed if "歌A" in e["track_id"]]
        self.assertEqual(len(song_a), 1)                                    # 歌A 以“切到别的歌”结算；歌B 那条是 flush 出来的 stop
        self.assertEqual(song_a[0]["end_reason"], "next")
        self.assertAlmostEqual(song_a[0]["listened"], 120.0, delta=0.01)
        self.assertEqual([s.name for s in R.score_event(song_a[0], CFG)], ["listen_effective"])
        text = "\n".join(LC.describe_replay(LC.replay_without_noise(samples, CFG), CFG))
        self.assertIn("listen_effective(+1.5)", text)
        self.assertIn("60%", text)


class RestoreGuard(unittest.TestCase):
    """联调被强杀时，由独立的守护进程把洛雪的静音 / 播放状态还原。用一个假的开放 API 记录请求。"""

    def setUp(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        state = {"mute": True, "status": "playing", "requests": []}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                state["requests"].append(self.path)
                if self.path.startswith("/status"):
                    body, kind = {"status": state["status"], "mute": state["mute"]}, "json"
                elif self.path.startswith("/mute?mute="):
                    state["mute"] = self.path.endswith("true")
                    body, kind = "OK", "text"
                elif self.path == "/pause":
                    state["status"] = "paused"
                    body, kind = "OK", "text"
                else:
                    body, kind = "OK", "text"
                raw = json.dumps(body).encode("utf-8") if kind == "json" else body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json" if kind == "json" else "text/plain")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]
        self.state = state

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    @staticmethod
    def dead_pid():
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        return proc.pid

    def test_unmutes_and_pauses_once_the_parent_is_gone(self):
        message = restore_guard.watch("127.0.0.1", self.port, original_mute=False, was_playing=False,
                                      parent_pid=self.dead_pid(), ttl=30, poll=0.05)
        self.assertEqual((self.state["mute"], self.state["status"]), (False, "paused"))
        self.assertIn("联调进程已退出", message)

    def test_waits_while_the_parent_is_alive_then_times_out(self):
        parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            t0 = time.time()
            message = restore_guard.watch("127.0.0.1", self.port, original_mute=False, was_playing=False,
                                          parent_pid=parent.pid, ttl=0.5, poll=0.05)
            self.assertGreaterEqual(time.time() - t0, 0.5)
            self.assertIn("超过最长等待时间", message)
        finally:
            parent.kill()
            parent.wait()

    def test_touches_nothing_when_the_state_already_matches(self):
        self.state.update(mute=False, status="paused")
        restore_guard.watch("127.0.0.1", self.port, original_mute=False, was_playing=False,
                            parent_pid=self.dead_pid(), ttl=30, poll=0.05)
        self.assertEqual([r for r in self.state["requests"] if not r.startswith("/status")], [])

    def test_command_line_entry_point(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
        result = subprocess.run([sys.executable, "-m", "lxrec.lx.restore_guard", "127.0.0.1", str(self.port), "0", "0",
                                 str(self.dead_pid()), "10"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state["mute"], self.state["status"]), (False, "paused"))

    def test_lx_gone_is_not_an_error(self):
        sock = __import__("socket").socket()
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
        sock.close()
        message = restore_guard.watch("127.0.0.1", closed, False, False, parent_pid=self.dead_pid(), ttl=5, poll=0.05)
        self.assertIn("无需还原", message)


class RealModeFirstFeature(unittest.TestCase):
    def test_preference_vector_aligns_to_the_first_real_feature(self):
        """回归：真实模式下曲库“边播边长”，第一首歌到来前偏好向量的维度只是 32 的占位值；特征是 64 维时会越界。"""
        catalog, features = Catalog({}), {}
        pref = PreferenceModel(catalog, CFG, features)
        self.assertEqual(pref.dim, 32)
        track = Track(id="x:歌|人", title="歌", artist_id="artist:人", artist_name="人")
        catalog.add(track)
        features[track.id] = [1.0] + [0.0] * 63
        pref.apply([R.PlayRecord(play_id="p1", track_id=track.id, duration=200, listened=195, end_reason="ended", ts=0).to_event()])
        self.assertEqual((len(pref.vector), len(pref.session_vector)), (64, 64))
        self.assertGreater(pref.vector[0], 0.0)

    def test_add_scaled_refuses_mismatched_lengths(self):
        with self.assertRaises(ValueError):
            add_scaled([0.0] * 32, [1.0] * 64, 1.0)


if __name__ == "__main__":
    unittest.main()
