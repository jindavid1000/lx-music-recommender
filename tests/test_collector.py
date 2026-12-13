"""采集器状态机：把洛雪开放 API 的状态样本变成行为事件。离线回放样本序列，不需要洛雪在运行。"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.config import Config  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.signals.collector import PlayTracker  # noqa: E402

STEP = 3.0          # 采样粒度 3 秒


class Tracker:
    """测试辅助：按 3 秒一格回放播放器状态。"""

    def __init__(self, resolver=None):
        self.tracker = PlayTracker(Config.load(), resolver=resolver)
        self.events = []
        self.now = 1000.0

    def feed(self, **state):
        base = {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0, "progress": 0.0,
                "playbackRate": 1.0, "collect": False, "volume": 1.0, "mute": False}
        base.update(state)
        self.events += self.tracker.on_sample(base, self.now)
        self.now += STEP
        return self

    def play(self, samples, progress=None, **state):
        """连续播放 samples 个采样点；progress(i) 给出第 i 个点的进度。"""
        for i in range(samples):
            self.feed(progress=(i * STEP if progress is None else progress(i)), **state)
        return self

    def play_end(self):
        return [e for e in self.events if e["type"] == R.EV_PLAY_END]


class ListenMeasurement(unittest.TestCase):
    def test_effective_listen_uses_3s_samples(self):
        t = Tracker().play(36)                     # 35 个间隔 × 3s = 105s，比例 0.525
        self.assertIsNotNone(t.tracker.current)
        t.feed(name="歌B", singer="乙")            # 切到别的歌
        ev = t.play_end()[0]
        self.assertAlmostEqual(ev["listened"], 105.0, delta=0.01)
        self.assertEqual(ev["end_reason"], R.END_NEXT)
        self.assertEqual([s.name for s in R.score_event(ev, Config.load())], ["listen_effective"])

    def test_switch_to_same_song_from_start_starts_a_new_play(self):
        """换到“别的歌”时即使歌名相同、进度从 0 开始，也要结算上一条并另开一条。"""
        t = Tracker().play(66)                     # 进度到 195s / 200s：已播到结尾
        t.feed(progress=0.0)                       # 进度回到起点（循环 / 重播）
        self.assertEqual(len(t.play_end()), 1)
        self.assertEqual(t.play_end()[0]["end_reason"], R.END_ENDED)
        self.assertTrue(t.tracker.current["loop_mode"])
        self.assertNotEqual(t.tracker.current["play_id"], t.play_end()[0]["play_id"])

    def test_natural_end_detected(self):
        t = Tracker().play(65)                     # 进度到 192s / 200s，在“剩余 ≤ 采样容差”内
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertEqual(ev["end_reason"], R.END_ENDED)
        self.assertEqual([s.name for s in R.score_event(ev, Config.load())], ["listen_complete"])

    def test_quick_skip(self):
        t = Tracker().play(4)                      # 听了约 9 秒就切歌
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertLess(ev["listened"], 15)
        self.assertEqual([s.name for s in R.score_event(ev, Config.load())], ["quick_skip"])

    def test_pause_time_is_not_counted(self):
        t = Tracker().play(10)
        t.feed(status="paused")
        for _ in range(3):                         # 暂停 3 个采样点（约 9 秒）
            t.now += STEP
        t.feed(status="paused", progress=27.0)    # 仍暂停：进度不动
        t.play(5, progress=lambda i: 27.0 + i * STEP)
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertLess(ev["listened"], 40.0)                      # 暂停期间不计入有效收听
        self.assertGreater(ev["wall"] - ev["listened"], 5.0)      # 但计入墙钟时间

    def test_seek_back(self):
        def progress(i):
            return i * STEP if i < 10 else max(0.0, i * STEP - 40.0)   # 第 10 个点一下往回拖了 ≥ 10 秒
        t = Tracker().play(16, progress=progress)
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertGreaterEqual(ev["seek_back_count"], 1)
        self.assertIn("seek_back", [s.name for s in R.score_event(ev, Config.load())])

    def test_stutter_is_not_counted_as_listening(self):
        t = Tracker().play(6, progress=lambda i: i * STEP)
        t.play(5, progress=lambda i: 15.0)          # 播放中进度卡住 5 个采样点：缓冲/卡顿
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertLess(ev["listened"], 30.0)
        self.assertIn(R.N_STUTTER, ev["noise"])

    def test_muted_time_is_not_counted(self):
        t = Tracker().play(4)
        t.play(6, progress=lambda i: 9.0 + i * STEP, mute=True)       # 静音期间进度照走，但不算收听
        t.feed(name="歌B", singer="乙")
        self.assertLessEqual(t.play_end()[0]["listened"], 9.0 + 1e-6)


class NoiseFilter(unittest.TestCase):
    def test_source_error_never_becomes_a_dislike(self):
        t = Tracker().play(3)                       # 放了约 6 秒，然后音源报错
        t.feed(status="error")
        types = [e["type"] for e in t.events]
        self.assertIn(R.EV_SOURCE_ERROR, types)           # 单独记为 source_error
        ev = t.play_end()[0]
        self.assertEqual(ev["end_reason"], R.END_ERROR)
        self.assertIn("source_error", ev["noise"])
        self.assertEqual(R.score_event(ev, Config.load()), [])     # 绝不产生任何正负信号

    def test_long_pause_then_abandon_is_neutral(self):
        t = Tracker().play(8)                       # 听了约 21 秒
        t.feed(status="paused")
        t.now += 11 * 60                            # 暂停 11 分钟没有任何操作
        t.feed(status="paused", progress=21.0)
        t.feed(name="歌B", singer="乙")              # 然后直接切歌
        ev = t.play_end()[0]
        self.assertEqual(ev["end_reason"], R.END_ABANDON)
        self.assertEqual(R.score_event(ev, Config.load()), [])

    def test_external_noise_flag(self):
        tracker = PlayTracker(Config.load())
        tracker.set_noise("unfocused", True)
        self.assertIn("unfocused", tracker.external_noise)
        tracker.set_noise("unfocused", False)
        self.assertNotIn("unfocused", tracker.external_noise)

    def test_external_noise_lease_expires_without_renewal(self):
        """回归：外部上报的噪音带租约。上报脚本崩掉时不能把“人不在”永久钉住——到期自动恢复计分。"""
        tracker = PlayTracker(Config.load())
        tracker.set_noise("unfocused", True, ttl_seconds=60, now=1000.0)
        self.assertEqual(tracker.active_external_noise(1059.0), {"unfocused"})
        self.assertEqual(tracker.active_external_noise(1060.0), set())           # 租约到期
        self.assertNotIn("unfocused", tracker.external_noise)
        tracker.set_noise("unfocused", True, ttl_seconds=60, now=1100.0)
        tracker.set_noise("unfocused", True, ttl_seconds=60, now=1140.0)         # 续约
        self.assertEqual(tracker.active_external_noise(1159.0), {"unfocused"})
        tracker.set_noise("unfocused", True)                                     # 不带租约：一直有效直到显式关闭
        self.assertEqual(tracker.active_external_noise(1e9), {"unfocused"})
        tracker.set_noise("unfocused", False)
        self.assertEqual(tracker.active_external_noise(1e9), set())

    def test_noise_lease_only_neutralizes_samples_while_active(self):
        """租约内的采样不计收听，到期后恢复；噪音时段占多数时不产生负向信号。"""
        t = Tracker()
        t.tracker.set_noise("unfocused", True, ttl_seconds=9, now=t.now)        # 覆盖前两个间隔
        t.play(4)
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertIn("unfocused", ev["noise"])
        self.assertAlmostEqual(ev["listened"], STEP, delta=0.01)                 # 4 个采样点里只有最后 1 个间隔计收听
        self.assertAlmostEqual(ev["wall"], 3 * STEP, delta=0.01)
        self.assertEqual(R.score_event(ev, Config.load()), [])                    # 大部分时间“人不在”：不能算快速跳过

    def test_interrupted_is_neutral(self):
        t = Tracker().play(5)
        events = t.tracker.interrupted(t.now)        # 重连时发现上一条播放没有正常结束
        ev = [e for e in events if e["type"] == R.EV_PLAY_END][0]
        self.assertEqual(ev["end_reason"], R.END_CRASH)
        self.assertEqual(R.score_event(ev, Config.load()), [])

    def test_flush_is_neutral(self):
        t = Tracker().play(3)
        ev = [e for e in t.tracker.flush(t.now) if e["type"] == R.EV_PLAY_END][0]
        self.assertEqual(ev["end_reason"], R.END_STOP)
        self.assertEqual(R.score_event(ev, Config.load()), [])


class CollectorThreads(unittest.TestCase):
    def test_start_runs_the_sampler_and_stop_flushes(self):
        """回归：start() 曾只起读线程，采样循环只在阻塞的 run() 里——看板的“开始采集”其实从不采样。"""
        import socket
        import time as _time
        from lxrec.signals.collector import Collector

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]                                   # 一个确定没有服务的端口：SSE 连不上没关系
        sock.close()
        cfg = Config.load().override("lx.sample_seconds", 0.05)
        t = Tracker()
        seen = []
        collector = Collector(cfg, t.tracker, seen.extend, "127.0.0.1", port)
        with collector.lock:
            collector.latest.update({"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0,
                                     "progress": 0.0, "albumName": "专辑A", "playbackRate": 1.0, "mute": False,
                                     "volume": 1.0, "collect": False})
        collector.start()
        collector.start()                                              # 重复 start 不应再起一组线程
        _time.sleep(0.4)
        self.assertIsNotNone(t.tracker.current)                       # 采样线程已经开了一个播放实例
        self.assertGreaterEqual(t.tracker.stats["samples"], 3)
        collector.stop()
        ends = [e for e in seen if e["type"] == "play_end"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["end_reason"], "stop")
        self.assertEqual(ends[0]["album"], "专辑A")                  # 专辑名随事件带回，供真实模式补全目录
        self.assertFalse(collector.running)


class SourceErrorWithoutPlayback(unittest.TestCase):
    def test_zero_duration_error_is_recorded_once_and_never_scored(self):
        """真机：音源解析失败时洛雪报 status=error、duration=0，这首歌根本没开始播。
        不开播放实例（绝不会算成“不喜欢”），但记一条 source_error；同一首连续报错只记一次。"""
        t = Tracker()
        for _ in range(4):
            t.feed(status="error", name="晴天", singer="周杰伦", duration=0.0)
        self.assertEqual([e["type"] for e in t.events], ["source_error"])
        self.assertEqual(t.events[0]["track_id"], "unknown:晴天|周杰伦")
        self.assertIsNone(t.tracker.current)                       # 没有播放实例
        self.assertEqual(R.score_event(t.events[0], Config.load()), [])   # 中性
        t.play(40)                                                  # 洛雪自动跳到了一首能播的
        t.feed(status="error", name="晴天", singer="周杰伦", duration=0.0)   # 中间又碰到同一首失败：再记一条
        self.assertEqual(sum(1 for e in t.events if e["type"] == "source_error"), 2)
        self.assertEqual(t.play_end(), [])                          # 失败的那首没有播放实例；正在播的那首也没被误结算
        t.feed(name="歌B", singer="乙")                              # 之后正常切歌：能播的那首照常结算
        self.assertEqual([s.name for s in R.score_event(t.play_end()[-1], Config.load())], ["listen_effective"])


class StatusEventSourceError(unittest.TestCase):
    """读线程里的 status 事件：出错的歌可能根本没开始播、只持续一两秒，采样会漏。"""

    def _collector(self, seen):
        import socket
        from lxrec.signals.collector import Collector

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        cfg = Config.load()
        c = Collector(cfg, PlayTracker(cfg, resolver=lambda t, s: (f"id:{t}", None)), seen.extend, "127.0.0.1", port)
        c._connected_at = 900.0
        song_a = {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0, "progress": 0.0}
        c.tracker.on_sample(song_a, 1000.0)
        c.tracker.on_sample(dict(song_a, progress=3.0), 1003.0)       # 当前在播 歌A
        with c.lock:
            c.latest.update(song_a)
        return c

    def test_error_for_a_song_that_never_started_is_recorded_once(self):
        seen = []
        c = self._collector(seen)
        c.error_debounce = 0.05
        with c.lock:
            c.latest.update({"status": "error", "name": "晴天", "singer": "周杰伦", "duration": 0.0})
        for _ in range(3):
            c._on_status("error", 1005.0)                            # 连续几帧 error：只记一条
        time.sleep(0.3)
        self.assertEqual([(e["type"], e["track_id"]) for e in seen], [("source_error", "id:晴天")])
        c._on_status("playing", 1006.0)                               # 洛雪自动跳到了下一首
        time.sleep(0.1)
        c._on_status("error", 1007.0)                                 # 再次出错：再记一条
        time.sleep(0.3)
        self.assertEqual(len(seen), 2)

    def test_transient_error_at_a_song_change_is_not_a_failure(self):
        """真机：洛雪切歌时会先报一个瞬时的 error（上一个音频加载被中止），随后才是 playing。
        曾被当成失败并触发了换源重试，把正在正常播放的流换成了会失败的音源。"""
        seen = []
        c = self._collector(seen)
        c.error_debounce = 0.05
        with c.lock:
            c.latest.update({"status": "error", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0})
        c._on_status("error", 1010.0)
        c._on_status("playing", 1010.4)                               # 0.4 秒后就正常播放了
        time.sleep(0.3)
        self.assertEqual(seen, [])
        # 过渡期拖得再久也不算：被中止的歌时长是已知的（> 0），真正没开始播的失败时长为 0
        with c.lock:
            c.latest.update({"status": "error", "name": "美人鱼", "singer": "林俊杰", "duration": 254.0})
        c._on_status("error", 1020.0)
        time.sleep(0.3)
        self.assertEqual(seen, [])
        # 歌刚切过去时：error + 时长 0 + 新歌名，几秒后才播出来（真机 2–3.5 秒）。洛雪随后会发“加载中”之类的状态文字：
        # 任何非 error 的状态都让还没触发的确认作废
        with c.lock:
            c.latest.update({"status": "error", "name": "江南", "singer": "林俊杰", "duration": 0.0})
        c._on_status("error", 1025.0)
        c._on_status("加载中…", 1025.5)
        time.sleep(0.3)
        self.assertEqual(seen, [])
        # 真正没开始播的失败：一直是 error、时长 0、没有别的状态
        with c.lock:
            c.latest.update({"status": "error", "name": "晴天", "singer": "周杰伦", "duration": 0.0})
        c._on_status("error", 1030.0)
        time.sleep(0.3)
        self.assertEqual([e["track_id"] for e in seen], ["id:晴天"])

    def test_error_of_the_current_song_is_settled_by_the_sampler_without_duplicates(self):
        seen = []
        c = self._collector(seen)
        with c.lock:
            c.latest.update({"status": "error"})
        c._on_status("error", 1004.0)                                 # 当前播放实例自己的错：留给采样路径
        self.assertEqual(seen, [])
        c.tick(now=1006.0)
        self.assertEqual([e["type"] for e in seen], ["play_end", "source_error"])
        self.assertEqual(seen[0]["end_reason"], "error")
        self.assertEqual(seen[1]["play_id"], seen[0]["play_id"])
        self.assertEqual(R.score_event(seen[0], Config.load()), [])   # 中性：绝不算成“这首歌不好听”


class ExplicitFeedback(unittest.TestCase):
    def test_collect_then_uncollect(self):
        t = Tracker().play(5, collect=False)
        t.play(5, collect=True)                      # 播放中点了“收藏”
        t.play(3, collect=False)                     # 又取消了
        types = [e["type"] for e in t.events]
        self.assertEqual(types.count(R.EV_LIKE), 1)
        self.assertEqual(types.count(R.EV_UNLIKE), 1)

    def test_collect_state_of_new_song_does_not_fire(self):
        t = Tracker().play(5, collect=False)
        t.play(5, name="歌B", singer="乙", collect=True)      # 换歌后 collect 变 True，是另一首歌的状态
        types = [e["type"] for e in t.events]
        self.assertNotIn(R.EV_LIKE, types)
        self.assertNotIn(R.EV_UNLIKE, types)


class EventDrivenCollect(unittest.TestCase):
    """收藏变化不等采样：SSE 的 collect 事件一到就结算（用户点完喜欢马上切歌是常见动作）。"""

    def test_like_survives_an_immediate_switch(self):
        """回归（真机联调）：收藏翻转后不到一个采样间隔就切歌，按 3 秒采样会漏掉。"""
        t = Tracker().play(4)                               # 当前这首歌已有基线（collect=False）
        t.events += t.tracker.on_collect(True, t.now)      # 用户点了“喜欢”（采集器的读线程会把事件交给 on_events）
        self.assertEqual([e["type"] for e in t.events if e["type"] == "like"], ["like"])
        self.assertEqual([e for e in t.events if e["type"] == "like"][0]["play_id"], t.tracker.current["play_id"])
        t.feed(name="歌B", singer="乙")                    # 马上切歌
        self.assertEqual(sum(1 for e in t.events if e["type"] == "like"), 1)     # 记到了，且只记一次

    def test_baseline_and_unchanged_values_emit_nothing(self):
        t = Tracker().play(2)
        self.assertEqual(t.tracker.on_collect(False, t.now), [])   # 与基线相同
        self.assertEqual([e["type"] for e in t.tracker.on_collect(True, t.now)], ["like"])
        self.assertEqual(t.tracker.on_collect(True, t.now), [])    # 没有变化
        self.assertEqual([e["type"] for e in t.tracker.on_collect(False, t.now)], ["unlike"])

    def _collector_with_current_song(self, seen):
        import socket
        from lxrec.signals.collector import Collector

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]                                   # 一个确定没有服务的端口：SSE 连不上没关系
        sock.close()
        cfg = Config.load()
        c = Collector(cfg, PlayTracker(cfg, resolver=lambda t, s: (f"id:{t}", None)), seen.extend, "127.0.0.1", port)
        song_a = {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0, "progress": 0.0, "collect": False}
        c._connected_at = 900.0                                        # 早已过了连接保护期
        c.tracker.on_sample(song_a, 1000.0)
        c.tracker.on_sample(dict(song_a, progress=3.0), 1003.0)
        c.tracker.on_sample(dict(song_a, progress=6.0), 1006.0)       # 基线 collect=False，实例已过稳定期
        with c.lock:
            c.latest.update(song_a)
        return c, song_a

    def test_quick_like_then_switch_is_settled_before_the_switch(self):
        """用户点了喜欢、不到一个采样间隔就切歌：读线程在看到 name 变化时补结算。"""
        seen = []
        c, _song_a = self._collector_with_current_song(seen)
        with c.lock:
            c._pending_collect.append((1008.0, True))
        c._settle_collect_before_switch(1010.0)
        self.assertEqual([(e["type"], e["track_id"]) for e in seen], [("like", "id:歌A")])

    def test_collect_from_the_switch_batch_is_not_a_user_action(self):
        """洛雪切歌时把新歌的 collect 排在 name 前面连着推：和切歌几乎同时到达的 collect 不算。"""
        seen = []
        c, _song_a = self._collector_with_current_song(seen)
        with c.lock:
            c._pending_collect.append((1009.9, True))
        c._settle_collect_before_switch(1010.0)
        self.assertEqual(seen, [])

    def test_collect_right_after_a_song_change_is_ignored(self):
        """真机：切歌后几秒内洛雪的 collect 会先 true 后 false 地抖动（歌明明在收藏里）。"""
        seen = []
        c, _song_a = self._collector_with_current_song(seen)
        with c.lock:
            c._pending_collect.append((1002.0, True))
        c._settle_collect_before_switch(1010.0)
        self.assertEqual(seen, [])

    def test_collect_during_the_connection_grace_period_is_ignored(self):
        """真机：连接刚建立时洛雪的收藏列表可能还没加载完。读线程与采样路径都受保护期约束。"""
        seen = []
        c, _song_a = self._collector_with_current_song(seen)
        c._connected_at = 1000.0
        with c.lock:
            c._pending_collect.append((1008.0, True))
        c._settle_collect_before_switch(1010.0)
        with c.lock:
            c.latest["collect"] = True
        c.tick(now=1012.0)
        self.assertEqual(seen, [])
        c._connected_at = 900.0
        c.tick(now=1020.0)                                             # 保护期过后：采样看到的收藏变化照常结算
        self.assertEqual([e["type"] for e in seen], ["like"])


class Attribution(unittest.TestCase):
    def test_attribution_from_push_record(self):
        def resolver(title, singer):
            return ("t001", {"recommend_source": "explore", "strategy_id": "fusion", "rank_position": 7})
        t = Tracker(resolver=resolver).play(4)
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertEqual(ev["track_id"], "t001")
        self.assertEqual((ev["recommend_source"], ev["strategy_id"], ev["rank_position"]), ("explore", "fusion", 7))
        self.assertTrue(ev["play_id"])                              # play_id 唯一，用于幂等
        self.assertEqual(ev["event_id"], f"{ev['play_id']}:{R.EV_PLAY_END}")

    def test_unknown_origin_is_queue_not_manual(self):
        """洛雪里分不清“主动点播”和“队列自动播到下一首”：来源不明记 queue，不享受主动搜索的 +4。"""
        t = Tracker().play(4)
        t.feed(name="歌B", singer="乙")
        ev = t.play_end()[0]
        self.assertEqual(ev["recommend_source"], "queue")
        self.assertNotIn("manual_play", [s.name for s in R.score_event(ev, Config.load())])

    def test_single_loop_gives_each_replay_its_own_play(self):
        """单曲循环：洛雪仍上报同一首歌，只有进度跳回开头。每一遍都要是独立的播放实例。"""
        t = Tracker(lambda title, singer: ("t001", None)).play(65)     # 歌A 第一遍：进度到 192s
        t.play(65)                                                     # 第二遍从头播（歌名没变）
        t.feed(name="歌B", singer="乙")                                 # 之后切到别的歌
        plays = t.play_end()
        self.assertEqual(len(plays), 2)
        self.assertEqual(len({p["play_id"] for p in plays}), 2)        # 两条不同的 play_id
        self.assertFalse(plays[0]["loop_mode"])                         # 第一遍：普通的完整收听
        self.assertTrue(plays[1]["loop_mode"])                          # 第二遍：循环模式
        self.assertEqual([s.name for s in R.score_event(plays[0], Config.load())], ["listen_complete"])
        second = {s.name: s.weight for s in R.score_event(plays[1], Config.load(), R.LoopState())}
        self.assertEqual(second.get("loop"), 4.0)                      # 循环模式下听完：+4
        self.assertEqual(plays[1]["recommend_source"], "queue")       # 归因不跨播放残留


if __name__ == "__main__":
    unittest.main()
