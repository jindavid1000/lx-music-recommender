"""同歌手滚动窗口（跨刷新生效的同歌手上限 / 队首冷却）与「最近已播歌手」单元测试。

对应线上反馈：「推荐列表实时刷新后，最上面一首总是林俊杰」。根因（用真实事件库回放查实，见
tools/replay_queue_heads.py）：
1. 队首 = 候选池里剩余分数最高的发现池曲目；max_per_artist / 陌生歌手占比只在「一次生成的批次内部」生效，
   跨刷新的「最近已播 + 已预排 + 当前队列」滚动窗口没有任何同歌手约束 —— 曲目级去重（最近 20 首排除）
   只能保证不重复同一首歌，保证不了不重复同一位歌手；
2. 口味变化（完播 / 红心 / 加歌单）触发的全量重建会把「已预排进洛雪的队首」从第 1 位挤掉（它作为已交付
   曲目出现在排除集里），于是每次刷新都重新选「分数最高的下一首」，单批内的「同歌手不相邻」编排被绕过；
3. 重启后内存里的最近交付历史清空，队首立刻回到最近霸屏的歌手。

全部推送均使用 mock，绝不触碰本机运行中的洛雪桌面版或仓库 data/、outputs/。
"""
from __future__ import annotations

import json
import random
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
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec import server  # noqa: E402
from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.lx import autodj as autodj_mod  # noqa: E402
from lxrec.rec.rerank import ArtistWindow, MixProfile, _rerank_with_mix, track_artist_keys  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.web import load_dashboard_html  # noqa: E402

JJ = "林俊杰"
JJ_DISCOVER = ["醉赤壁", "小酒窝", "曹操", "交换余生", "孤独娱乐", "对的时间点", "黑暗騎士", "裹着心的光"]
JJ_LIBRARY = ["江南", "修炼爱情", "学不会", "她说"]
JJ_TAGS = ["华语流行", "抒情", "钢琴", "R&B", "唱作人", "经典华语", "旋律流行"]
OTHERS = {
    "方大同": ["特别的人", "三人游"],
    "周杰伦": ["告白气球", "晴天"],
    "薛之谦": ["演员", "其实"],
    "王力宏": ["你的爱", "依然爱你"],
    "任然": ["疑心病", "空空如也"],
    "周传雄": ["黄昏", "青花"],
    "邓紫棋": ["泡沫", "光年之外"],
    "陶喆": ["爱我还是他", "Melody"],
    "梁静茹": ["慢冷", "勇气"],
    "毛不易": ["消愁", "像我这样的人"],
}


def _track(tid: str, title: str, artist: str, *, origin: str, tags: list, playable: bool = False) -> Track:
    return Track(
        id=tid, title=title, artist_id=f"ar:{artist}", artist_name=artist, album=title,
        genre="华语流行", subgenre="华语流行", tags=tags, duration=240, origin=origin,
        lx_entries=[{"source": "wy", "songmid": tid, "types": [{"type": "128k"}], "playable": True}] if playable else [],
    )


def _window_catalog(others: dict = None) -> Catalog:
    """模仿真实口味结构：林俊杰 8 首发现 + 4 首曲库，且带 7 个进入偏好查询的标签 → 标签层分数恒为最高（1.0）；
    其它歌手各 2 首发现曲（10 位歌手：窗口里即使 10 首全是不同歌手，严格约束下也凑得出 10 首队列），
    完整听过之后分数也明显低于林俊杰 —— 无论怎么刷新，「分数最高的下一首」都是林俊杰，正是线上反馈的单歌手跑步机。"""
    tracks = {}
    for title in JJ_DISCOVER:
        tracks[f"d:{title}"] = _track(f"d:{title}", title, JJ, origin="discover", tags=list(JJ_TAGS))
    for title in JJ_LIBRARY:
        tracks[f"l:{title}"] = _track(f"l:{title}", title, JJ, origin="library", tags=list(JJ_TAGS), playable=True)
    for artist, titles in (OTHERS if others is None else others).items():
        for title in titles:
            tracks[f"d:{title}"] = _track(f"d:{title}", title, artist, origin="discover", tags=["华语流行", "抒情"])
    return Catalog(tracks)


class FakeCollector:
    def __init__(self, latest=None):
        self.lock = threading.Lock()
        self.latest = dict(latest or {})
        self.running = True
        self.sample_seconds = 3.0
        self.last_read = time.time()
        self.last_error = None

    def describe(self):
        return {"running": True, "sample_seconds": 3.0, "stats": {"samples": 1, "plays": 1, "reconnects": 0},
                "last_error": None, "sse_last_event_age": 0.1}

    def stop(self):
        self.running = False


def _make_app(tmp: Path, catalog: Catalog):
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load().override("paths.data_dir", str(data_dir)).override("paths.output_dir", str(out_dir))
    catalog.save(data_dir / "runtime_catalog.json")
    return cfg, server.App(cfg, demo=False)


def _like(tid: str, ts: float) -> dict:
    return R.explicit_event(R.EV_LIKE, tid, ts, "default", "similar", "autodj+fusion[audio+tag]", 1)


def _play_end(tid: str, play_id: str, ts: float, listened: float = 240.0) -> dict:
    return {
        "event_id": f"{play_id}:{R.EV_PLAY_END}", "type": R.EV_PLAY_END, "ts": ts, "user_id": "default",
        "track_id": tid, "play_id": play_id, "recommend_source": "queue", "strategy_id": "none", "rank_position": None,
        "album": "", "duration": 240.0, "listened": listened, "wall": listened,
        "end_reason": R.END_ENDED, "loop_mode": False, "replay_count": 0, "seek_back_count": 0, "noise": [],
    }


class Sim:
    """按真实时序驱动 Auto-DJ（与线上事件库回放一致）：

    某曲开播 → +1s 切歌结算（已预排曲接播 / 手选跟随，队列为尾部补齐）
            → +2s 上一首的 play_end 事件到达（口味变化 → 全量重建，这正是看板「实时刷新」的时刻）
            → +4s 稳定开播 3s → 预排队首（push 已 mock，但与真实 push 一样登记归因）。
    """

    def __init__(self, app, dj):
        self.app, self.dj = app, dj
        self.col = FakeCollector()
        app.collector = self.col
        self.pushes = []
        app.push = self._push
        app.load_lx_rows_for_lists = lambda: ([], "")
        self.seq = 0
        self.prev = None

    def _push(self, items, dry_run=False, **kw):
        rows = [{"key": it["track_id"], "track_id": it["track_id"], "title": "", "singer": "",
                 "album": "", "interval": "", "recommend_source": it.get("recommend_source") or "similar",
                 "strategy_id": it.get("strategy_id") or "", "rank_position": it.get("rank_position"),
                 "ttl_days": 7.0, "mode": "search", "relaxed": False} for it in items]
        self.pushes.append(([dict(i) for i in items], dict(kw)))
        if not dry_run:
            self.app.store.record_push(rows)
        return [{"url": "mock://replay", "opened": True} for _ in items]

    def _playing(self, tid: str) -> None:
        tr = self.app.catalog.get(tid)
        self.col.latest = {"status": "playing", "name": tr.title, "singer": tr.artist_name,
                           "duration": float(tr.duration), "progress": 1.0, "mute": False, "volume": 100}

    def play(self, tid: str, start: float, *, finish_prev: bool = True) -> dict:
        """tid 于 start 时刻开播；返回稳定 3s 后的状态（next_up 即刚预排的新队首 = 用户接下来会听到的）。"""
        self._playing(tid)
        self.dj.evaluate_once(now=start + 1.0)
        if finish_prev and self.prev is not None:
            self.app.ingest([_play_end(self.prev, f"sim-{self.seq}-{self.prev}", start + 2.0)])
        self.seq += 1
        self.prev = tid
        return self.dj.evaluate_once(now=start + 4.0)


def _artist_of(obj, tid: str) -> str:
    """obj 可以是 App（obj.catalog）或 Catalog。"""
    catalog = obj.catalog if hasattr(obj, "catalog") else obj
    tr = catalog.get(str(tid))
    return tr.artist_name if tr is not None else ""


def _keys_of(app, tid: str) -> set:
    return set(track_artist_keys(app.catalog.get(str(tid))))


def _window_union_counts(app, dj) -> dict:
    """滚动窗口（最近 N 首已播 / 已预排）+ 当前队列内各歌手键的出现次数（断言上限用）。

    已预排的现任队首同时出现在交付历史与队列里，只能计一次（与重排层的 skip_ids 去重一致）。"""
    counts: dict = {}
    ids = list(dict.fromkeys([t for t, _ts, _w in dj._recent_history][-int(dj.artist_window_tracks):] + dj.queue.track_ids()))
    for tid in ids:
        for key in _keys_of(app, tid):
            counts[key] = counts.get(key, 0) + 1
    return counts


def _running_app(tmp: Path, catalog: Catalog, *, limit: int = 10):
    """建 App + 模拟器，并预热口味：喜欢并完播几首林俊杰 → 「分数最高的下一首」恒为林俊杰。"""
    cfg, app = _make_app(tmp, catalog)
    dj = app.autodj
    dj.enabled = True
    dj.stop()
    dj.queue.set_view(scope="mixed", limit=limit)
    sim = Sim(app, dj)
    app.ingest([_like("l:江南", 100.0), _like("l:修炼爱情", 110.0), _like("l:学不会", 120.0),
                _play_end("l:江南", "warm-1", 300.0), _play_end("l:修炼爱情", "warm-2", 540.0)])
    return cfg, app, sim


def _assert_cap_holds(test: unittest.TestCase, app, dj) -> None:
    counts = _window_union_counts(app, dj)
    cap = int(app.mix.max_per_artist)
    test.assertLessEqual(max(counts.values()), cap, counts)


class TestArtistWindowCore(unittest.TestCase):
    def test_consecutive_heads_never_repeat_same_artist_after_refresh(self):
        """刷新后队首不重复同歌手：每次交付 + 口味变化全量重建后，新队首都不是刚交付过的歌手，且窗口 + 队列不超上限。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            try:
                heads = []
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                heads.append(st["next_up"]["singer"])
                _assert_cap_holds(self, app, dj)
                self.assertNotEqual(heads[0], JJ)                 # 正在播林俊杰 → 下一首不再是林俊杰
                tid, start = st["next_up"]["track_id"], 1241.0
                for i in range(9):
                    st = sim.play(tid, start)
                    head = st["next_up"]
                    self.assertEqual(st["prequeued_track_id"], head["track_id"])   # 已预排 = 队首
                    self.assertNotEqual(head["singer"], heads[-1], f"第 {i + 2} 次刷新后队首仍是上一位歌手：{heads}")
                    # 再来一次红心（口味变化 → 全量重建）：已预排队首保持锁定，不会被换成同歌手的另一首
                    app.ingest([_like(tid, start + 30.0)])
                    st2 = dj.status()
                    self.assertEqual(st2["next_up"]["track_id"], head["track_id"])
                    self.assertEqual(st2["prequeued_track_id"], head["track_id"])
                    _assert_cap_holds(self, app, dj)
                    heads.append(head["singer"])
                    tid, start = head["track_id"], start + 241.0
                self.assertLessEqual(heads.count(JJ), 3, heads)   # 10 次刷新里林俊杰不再是队首常客
                self.assertGreaterEqual(len(set(heads)), 4, heads)
                st = dj.status()
                win = st["artist_window"]
                self.assertTrue(win["enabled"])
                self.assertEqual(win["window_tracks"], 10)
                self.assertEqual(win["max_per_artist"], int(app.mix.max_per_artist))
            finally:
                dj.stop()
                app.store.close()

    def test_prequeued_track_is_delivered_locked_then_never_returns_as_head(self):
        """已预排曲目：预排后锁定在队首（刷新 / 口味变化都不换成同歌手），接播后立即消费、刷新后绝不再成为队首。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            try:
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                h1 = st["next_up"]["track_id"]
                self.assertEqual(st["prequeued_track_id"], h1)
                self.assertNotEqual(st["next_up"]["singer"], JJ)
                self.assertIn(h1, [t for t, _ts, _w in dj._recent_history])  # 已预排 = 已交付

                # 手动「刷新队列」：换一批，但已预排进洛雪的队首保持不变，且绝不触发顶替（不打断当前播放）
                n_before = len(sim.pushes)
                st_ref = dj.action("refresh")
                self.assertEqual(st_ref["next_up"]["track_id"], h1)
                self.assertEqual(st_ref["prequeued_track_id"], h1)
                self.assertEqual(len(sim.pushes), n_before)

                # 已预排曲接播：从队列消费，第 2 首顺延为新队首，且不是同一位歌手（冷却）
                st_land = sim.play(h1, 1241.0)
                self.assertFalse(dj.queue.has(h1))
                self.assertNotEqual(st_land["next_up"]["track_id"], h1)
                self.assertNotEqual(st_land["next_up"]["singer"], _artist_of(app, h1))

                # 之后无论怎么刷新 / 重建，已交付的 h1 都不再出现在队列里（最近 20 首交付排除）
                for k in range(4):
                    dj.action("refresh")
                    app.ingest([_like(h1, 1300.0 + k)])
                    self.assertFalse(dj.queue.has(h1))
                    self.assertNotEqual(dj.status()["next_up"]["track_id"], h1)
                delivered = [t for t, _ts, _w in dj._recent_history]
                self.assertIn(h1, delivered)
                locked = dj.status()["prequeued_track_id"]            # 仅「已预排进洛雪」的现任队首允许同时在交付历史里
                for row in dj.queue.items:
                    if row["track_id"] != locked:
                        self.assertNotIn(row["track_id"], delivered[-20:])
            finally:
                dj.stop()
                app.store.close()

    def test_artist_cap_applies_across_rolling_window_not_only_within_batch(self):
        """同歌手上限跨窗口生效：窗口内已有 2 首林俊杰后，刷新出的整份队列 0 首林俊杰；旧行为（关闭窗口）则立刻回来。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            try:
                self.assertEqual(dj.artist_window_tracks, 10)
                self.assertEqual(dj.artist_cooldown_slots, 2)
                dj._push_history("d:醉赤壁", 900.0)                  # 模拟「上一首、上上首都是林俊杰」
                dj._push_history("d:小酒窝", 950.0)
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                self.assertNotEqual(st["next_up"]["singer"], JJ)
                queue_artists = [_artist_of(app, r["track_id"]) for r in dj.queue.items]
                self.assertNotIn(JJ, queue_artists)                  # 窗口 2 首林俊杰 + 队列 0 首 ≤ 上限 2
                self.assertEqual(len(dj.queue.items), 10)
                win = st["artist_window"]
                self.assertGreaterEqual(win["window_counts"].get(JJ), 2)   # 窗口里的林俊杰（含正在播的《江南》）
                self.assertIn(JJ, win["capped"])
                self.assertIn(JJ, win["cooldown"])
                self.assertEqual(win["queue_counts"].get(JJ, 0), 0)

                # 对照：关闭滚动窗口与冷却（旧行为）——已预排的队首照常接播后，「分数最高的下一首」林俊杰立刻回到队首
                dj.artist_window_tracks = 0
                dj.artist_cooldown_slots = 0
                st_legacy = sim.play(st["next_up"]["track_id"], 1241.0)
                self.assertEqual(st_legacy["next_up"]["singer"], JJ)
                dj.artist_window_tracks = 10
                dj.artist_cooldown_slots = 2

                # 窗口滚过去：把窗口缩到 4 首并再交付几首其它歌手后，林俊杰重新获得名额（仍不超过上限）
                dj.artist_window_tracks = 4
                tid, start = st_legacy["next_up"]["track_id"], 1482.0
                seen_jj = False
                for _ in range(6):
                    st2 = sim.play(tid, start)                    # 接播 → +2s 全量重建（重新按窗口约束）→ +4s 预排
                    _assert_cap_holds(self, app, dj)
                    if JJ in [_artist_of(app, r["track_id"]) for r in dj.queue.items]:
                        seen_jj = True
                    tid, start = st2["next_up"]["track_id"], start + 241.0
                self.assertTrue(seen_jj)                           # 旧预排（林俊杰）接播并滚出窗口后，林俊杰回到队列
                self.assertEqual(dj.artist_window_tracks, 4)
                self.assertLessEqual(_window_union_counts(app, dj).get(JJ, 0), 2)
            finally:
                dj.stop()
                app.store.close()

    def test_window_relaxes_when_pool_is_exhausted_without_refill_churn(self):
        """小曲库 / 单歌手占比极高：窗口约束下候选不足时放宽窗口补位（仍守单批上限），队列不留空位抖动。"""
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td), _window_catalog({"周杰伦": ["告白气球"], "王力宏": ["你的爱"]}))
            dj = app.autodj
            dj.enabled = True
            dj.stop()
            dj.queue.set_view(scope="mixed", limit=8)
            sim = Sim(app, dj)
            try:
                app.ingest([_like("l:江南", 100.0), _like("d:醉赤壁", 110.0)])
                dj._push_history("d:小酒窝", 900.0)
                dj._push_history("d:曹操", 950.0)
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                ids = dj.queue.track_ids()
                # 候选池只剩 5 首林俊杰发现曲 + 4 首林俊杰曲库 + 2 首其它：窗口内林俊杰已满 → 先取 2 首其它，
                # 再放宽窗口补位；单批上限 2 首歌手 × 3 位歌手 = 4 首，队列不留空位但也不会超上限
                self.assertEqual(len(ids), 4)
                self.assertEqual(sum(1 for t in ids if _artist_of(app, t) == JJ), int(app.mix.max_per_artist))
                self.assertNotEqual(st["next_up"]["singer"], JJ)         # 队首冷却仍尽量生效
                # 反复评估 / 读取状态：队列稳定，不出现「剔除 → 补齐 → 再剔除」的抖动
                rev = dj.queue.revision
                for k in range(6):
                    dj.evaluate_once(now=1010.0 + k * 2)
                    dj.status()
                    dj.ensure_queue(now=1020.0 + k)
                self.assertEqual(dj.queue.track_ids(), ids)
                self.assertEqual(dj.queue.revision, rev)
            finally:
                dj.stop()
                app.store.close()

    def test_manual_pick_of_capped_artist_rebuilds_queue(self):
        """用户手选一首不在队列里的林俊杰：滚动窗口多了一次林俊杰占用 → 立即平滑重建，队列不再超限。"""
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td), _window_catalog())
            dj = app.autodj
            dj.enabled = True
            dj.stop()
            dj.queue.set_view(scope="mixed", limit=10)
            sim = Sim(app, dj)
            app.ingest([_like("l:江南", 100.0), _like("l:修炼爱情", 110.0), _like("l:学不会", 120.0)])
            try:
                st = sim.play("d:演员", 1000.0, finish_prev=False)  # 窗口里还没有林俊杰 → 队列照常可放 2 首林俊杰
                self.assertEqual(st["next_up"]["singer"], JJ)      # 分数最高的林俊杰领衔（正在播的薛之谦在冷却）
                self.assertEqual([_artist_of(app, r["track_id"]) for r in dj.queue.items].count(JJ), 2)
                # 用户在洛雪列表里点了《学不会》（曲库里的林俊杰，不在队列中）
                sim._playing("l:学不会")
                dj.evaluate_once(now=1100.0)
                dj.evaluate_once(now=1103.0)
                self.assertIn("l:学不会", [t for t, _ts, _w in dj._recent_history])
                after = [_artist_of(app, r["track_id"]) for r in dj.queue.items].count(JJ)
                self.assertEqual(after, 0)                         # 窗口 2 首林俊杰（预排队首 + 手选）→ 队列 0 首
                _assert_cap_holds(self, app, dj)
                # 尊重用户手选：没有任何接管 / 顶替推送
                self.assertFalse(any(kw.get("play_later") is False for _items, kw in sim.pushes))
            finally:
                dj.stop()
                app.store.close()

    def test_cooldown_only_mode_keeps_artist_density_but_breaks_streaks(self):
        """只开队首冷却（窗口上限关闭）：林俊杰仍会回来，但绝不在刚交付后紧接着再领衔。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            try:
                dj.artist_window_tracks = 0
                dj.artist_cooldown_slots = 2
                heads = []
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                tid, start = st["next_up"]["track_id"], 1241.0
                heads.append(st["next_up"]["singer"])
                for _ in range(9):
                    st = sim.play(tid, start)
                    singer = st["next_up"]["singer"]
                    self.assertNotIn(singer, heads[-2:], heads)    # 冷却 2 槽：最近两次交付的歌手都不领衔
                    heads.append(singer)
                    tid, start = st["next_up"]["track_id"], start + 241.0
                self.assertIn(JJ, heads)                            # 不开窗口上限时林俊杰照样能回来
            finally:
                dj.stop()
                app.store.close()

    def test_legacy_mode_reproduces_single_artist_treadmill(self):
        """对照（旧行为）：窗口与冷却都关闭时，同一曲库下每次刷新后队首全是林俊杰——即线上反馈的现象。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            try:
                dj.artist_window_tracks = 0
                dj.artist_cooldown_slots = 0
                heads = []
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                tid, start = st["next_up"]["track_id"], 1241.0
                heads.append(st["next_up"]["singer"])
                for _ in range(5):
                    st = sim.play(tid, start)
                    heads.append(st["next_up"]["singer"])
                    tid, start = st["next_up"]["track_id"], start + 241.0
                self.assertEqual(heads, [JJ] * 6)                  # 每次刷新后最上面一首都是林俊杰
            finally:
                dj.stop()
                app.store.close()

    def test_prequeued_head_survives_taste_change_rebuild(self):
        """已预排进洛雪的队首在口味变化触发的全量重建中保持锁定（回归：旧实现会把它从第 1 位挤掉，看板与实际接播不一致）。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            try:
                dj.artist_window_tracks = 0
                dj.artist_cooldown_slots = 0
                st = sim.play("l:江南", 1000.0, finish_prev=False)
                h1 = st["next_up"]["track_id"]
                self.assertEqual(st["next_up"]["singer"], JJ)       # 旧行为下队首是林俊杰
                app.ingest([_like("l:江南", 1010.0), _play_end("l:江南", "p-jiangnan", 1011.0)])
                st2 = dj.status()
                self.assertEqual(st2["next_up"]["track_id"], h1)    # 重建后队首仍是已预排的那首
                self.assertEqual(st2["prequeued_track_id"], h1)
                self.assertTrue(st2["next_up"]["prequeued"])
                rows = None
                with mock.patch.object(app.autodj, "get_queue_view", wraps=app.autodj.get_queue_view):
                    rows, _note, meta = app.autodj.get_queue_view(record_impressions=False)
                self.assertEqual(rows[0]["track_id"], h1)
                self.assertTrue(rows[0]["prequeued"])
                self.assertEqual(meta["prequeued_track_id"], h1)
            finally:
                dj.stop()
                app.store.close()


class TestArtistWindowPersistence(unittest.TestCase):
    def test_delivery_history_restored_from_event_store_after_restart(self):
        """重启后从事件库（Auto-DJ 推送记录 + 播放结束事件）恢复滚动窗口：队首不会因为重启又回到刚霸屏的歌手。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            catalog = _window_catalog()
            cfg, app = _make_app(tmp, catalog)
            dj = app.autodj
            dj.configure(enabled=True, scope="mixed", limit=10)   # 经 configure 持久化 enabled / scope / limit
            dj.stop()
            sim = Sim(app, dj)
            app.ingest([_like("l:江南", 100.0), _like("l:修炼爱情", 110.0), _play_end("l:江南", "warm-1", 300.0)])
            start = time.time() - 1200.0
            delivered = []
            tid = "l:江南"
            st = sim.play(tid, start, finish_prev=False)
            delivered.append(st["next_up"]["track_id"])
            for _ in range(3):
                tid, start = delivered[-1], start + 241.0
                st = sim.play(tid, start)
                delivered.append(st["next_up"]["track_id"])
            self.assertEqual(len(sim.pushes), 4)
            live_hist = [t for t, _ts, _w in dj._recent_history]
            dj.stop()
            app.store.close()

            # 重启：同一个事件库 → 交付序列与滚动窗口恢复；队首不再是刚连续交付的歌手
            app2 = server.App(cfg, demo=False)
            dj2 = app2.autodj
            dj2.stop()
            try:
                self.assertTrue(dj2.enabled)
                hist = [t for t, _ts, _w in dj2._recent_history]
                self.assertEqual(hist, live_hist)
                self.assertEqual(hist[-4:], delivered)               # 顺序 = 交付顺序
                st = dj2.status()
                win = st["artist_window"]
                self.assertTrue(win["enabled"])
                self.assertEqual(win["window_tracks"], 10)
                recent = [a["artist"] for a in st["recent_artists"]]
                self.assertEqual(recent[0], _artist_of(app2, delivered[-1]))
                self.assertIn(_artist_of(app2, delivered[-1]), win["cooldown"])
                self.assertIn(_artist_of(app2, delivered[-2]), win["cooldown"])
                self.assertNotIn(st["next_up"]["singer"], [_artist_of(app2, delivered[-1]), _artist_of(app2, delivered[-2])])
                # 对照：关闭滚动窗口与冷却后刷新，队首立刻回到分数最高的林俊杰（旧行为）
                dj2.artist_window_tracks = 0
                dj2.artist_cooldown_slots = 0
                dj2.action("refresh")
                self.assertEqual(dj2.status()["next_up"]["singer"], JJ)
            finally:
                dj2.stop()
                app2.store.close()

    def test_store_load_pushes_filters_by_time_and_parses_payload(self):
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td), _window_catalog())
            try:
                store = app.store
                store.record_push([
                    {"key": "k1", "track_id": "d:醉赤壁", "strategy_id": "autodj+fusion[audio+tag]", "ttl_days": 7.0},
                    {"key": "k2", "track_id": "l:江南", "strategy_id": "manual_push", "ttl_days": 7.0},
                ])
                time.sleep(0.01)
                cut = time.time()
                time.sleep(0.01)
                store.record_push([{"key": "k3", "track_id": "d:小酒窝", "strategy_id": "autodj+fusion", "ttl_days": 7.0}])
                rows = store.load_pushes()
                self.assertEqual([r["track_id"] for r in rows], ["d:醉赤壁", "l:江南", "d:小酒窝"])
                self.assertEqual(rows[0]["strategy_id"], "autodj+fusion[audio+tag]")
                self.assertTrue(all(isinstance(r["ts"], float) for r in rows))
                self.assertEqual([r["key"] for r in store.load_pushes(since=cut)], ["k3"])
            finally:
                app.autodj.stop()
                app.store.close()

    def test_restore_only_counts_autodj_pushes_and_audible_plays_within_ttl(self):
        """恢复规则：只取 strategy 以 autodj 开头的推送、真正听到过的播放结束事件，且限定在 TTL 内。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg, app = _make_app(tmp, _window_catalog())
            store = app.store
            now = time.time()
            store.record_push([
                {"key": "a", "track_id": "d:醉赤壁", "strategy_id": "autodj+fusion[audio+tag]", "ttl_days": 7.0},
                {"key": "b", "track_id": "l:江南", "strategy_id": "manual_push", "ttl_days": 7.0},
                {"key": "c", "track_id": "d:特别的人", "strategy_id": "autodj_now+fusion", "ttl_days": 7.0},
            ])
            time.sleep(0.01)
            store.insert_events([
                _play_end("d:醉赤壁", "pe-1", time.time(), listened=200.0),
                _play_end("d:演员", "pe-2", time.time(), listened=12.0),           # 极短闪过且 wall < 3s？wall=listened=12 → 计入
                _play_end("d:丑八怪", "pe-3", time.time(), listened=0.0),          # 没真正听到：不计
                dict(_play_end("d:暧昧", "pe-old", now - 7 * 86400, listened=200.0)),  # TTL（6 小时）之外：不计
            ])
            app.store.close()
            app2 = server.App(cfg, demo=False)
            dj2 = app2.autodj
            dj2.stop()
            try:
                hist = [t for t, _ts, _w in dj2._recent_history]
                self.assertEqual(sorted(hist), sorted(["d:醉赤壁", "d:特别的人", "d:演员"]))
                self.assertEqual(sorted(t for t in hist if t.startswith("l:")), [])
            finally:
                app2.store.close()

    def test_window_entries_expire_only_when_both_clocks_pass_ttl(self):
        """TTL：墙钟与逻辑时钟都超过 TTL 才算过期（单测 / 回放可步进逻辑时钟而不被墙钟干扰）。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td), _window_catalog())
            dj = app.autodj
            dj.stop()
            try:
                dj.artist_window_ttl_seconds = 3600.0
                wall = [100000.0]
                with mock.patch.object(autodj_mod.time, "time", side_effect=lambda: wall[0]):
                    dj._push_history("d:醉赤壁", 1000.0)
                    dj._eval_now = 1000.0
                    self.assertEqual([t for t, _ts, _w in dj._delivery_window_locked()], ["d:醉赤壁"])
                    wall[0] += 7200.0                                  # 只过墙钟：逻辑时钟没动 → 仍有效
                    self.assertEqual(len(dj._delivery_window_locked()), 1)
                    dj._eval_now = 1000.0 + 7200.0                     # 逻辑时钟也过了 TTL → 过期
                    self.assertEqual(dj._delivery_window_locked(), [])
                    self.assertEqual(dj._cooldown_window_locked(), [])
                    dj.artist_window_ttl_seconds = 0.0                 # 0 = 不过期
                    self.assertEqual(len(dj._delivery_window_locked()), 1)
            finally:
                app.store.close()

    def test_play_end_only_refreshes_timestamp_and_keeps_delivery_order(self):
        """播放结束只刷新时间戳、不改变交付顺序：上一首的 play_end 不会排到刚预排的队首之后打乱冷却。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td), _window_catalog())
            dj = app.autodj
            dj.stop()
            try:
                dj._push_history("d:醉赤壁", 1000.0)            # 正在播
                dj._push_history("d:演员", 1010.0)              # 刚预排的队首
                dj._push_history("d:醉赤壁", 1240.0, heard=True)   # 《醉赤壁》播完
                self.assertEqual([t for t, _ts, _w in dj._recent_history], ["d:醉赤壁", "d:演员"])
                self.assertEqual(dj._recent_history[0][1], 1240.0)
                self.assertEqual([t for t, _ts, _w in dj._cooldown_window_locked()], ["d:醉赤壁", "d:演员"])
                # 再次交付（接播 / 重播）才移到末尾
                dj._push_history("d:醉赤壁", 1300.0)
                self.assertEqual([t for t, _ts, _w in dj._recent_history], ["d:演员", "d:醉赤壁"])
            finally:
                app.store.close()


class TestArtistWindowStatusAndDashboard(unittest.TestCase):
    def test_status_and_recommendations_api_expose_recent_artists_and_window(self):
        """/api/status、/api/autodj、/api/recommendations 都带「最近已播歌手」与滚动窗口状态，且三处一致。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app, sim = _running_app(Path(td), _window_catalog())
            dj = app.autodj
            httpd = None
            try:
                sim.play("l:江南", 1000.0, finish_prev=False)
                st = dj.status()
                self.assertIsInstance(st["recent_artists"], list)
                self.assertEqual(st["recent_artists"][0]["artist"], st["next_up"]["singer"])   # 最新交付 = 刚预排的队首
                self.assertIn(JJ, [a["artist"] for a in st["recent_artists"][:2]])           # 正在播的林俊杰紧随其后
                jj_entry = next(a for a in st["recent_artists"] if a["artist"] == JJ)
                self.assertEqual(jj_entry["artists"], [JJ])
                win = st["artist_window"]
                for key in ("enabled", "window_tracks", "cooldown_slots", "ttl_minutes", "max_per_artist",
                            "window_counts", "queue_counts", "cooldown", "capped"):
                    self.assertIn(key, win)
                self.assertEqual(win["ttl_minutes"], 360.0)
                self.assertGreaterEqual(win["window_counts"].get(JJ, 0), 1)
                with mock.patch.object(server.openapi, "probe", return_value=(False, "离线")):
                    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
                    port = httpd.server_address[1]
                    threading.Thread(target=httpd.serve_forever, daemon=True).start()
                    with urlopen(f"http://127.0.0.1:{port}/api/recommendations", timeout=5) as resp:
                        recs = json.loads(resp.read().decode("utf-8"))
                    with urlopen(f"http://127.0.0.1:{port}/api/autodj", timeout=5) as resp:
                        dj_api = json.loads(resp.read().decode("utf-8"))
                    with urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as resp:
                        st_api = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(recs["next_up_track_id"], dj_api["next_up"]["track_id"])
                    self.assertEqual(recs["artist_window"]["window_counts"], dj_api["artist_window"]["window_counts"])
                    self.assertEqual(recs["recent_artists"], dj_api["recent_artists"])
                    self.assertEqual(st_api["autodj"]["artist_window"]["cooldown"], win["cooldown"])
                    self.assertEqual(recs["recent_artists"][0]["artist"], dj_api["next_up"]["singer"])
            finally:
                if httpd is not None:
                    httpd.shutdown()
                    httpd.server_close()
                dj.stop()
                app.store.close()

    def test_collaboration_counts_every_featured_artist(self):
        """合作曲按拆分后的每位歌手计数：窗口里的《小酒窝 (feat. 蔡卓妍)》同时占用林俊杰与蔡卓妍的名额。"""
        with tempfile.TemporaryDirectory() as td:
            catalog = _window_catalog()
            catalog.tracks["d:小酒窝"] = _track("d:小酒窝", "小酒窝 (feat. 蔡卓妍)", "林俊杰、蔡卓妍", origin="discover",
                                            tags=["华语流行", "抒情", "钢琴"])
            catalog.tracks["d:孤独娱乐"].title = "孤独娱乐 (feat. 五月天)"     # 标题里的 feat. 嘉宾
            catalog.rebuild_tag_index()
            cfg, app = _make_app(Path(td), catalog)
            dj = app.autodj
            dj.stop()
            try:
                dj._push_history("d:小酒窝", 1000.0)
                win = dj.status()["artist_window"]
                self.assertEqual(win["window_counts"].get("林俊杰"), 1)
                self.assertEqual(win["window_counts"].get("蔡卓妍"), 1)
                chip = dj.status()["recent_artists"][0]
                self.assertEqual(chip["artist"], "林俊杰、蔡卓妍")
                self.assertEqual(chip["artists"], ["林俊杰", "蔡卓妍"])
                # 标题里的 feat. 嘉宾同样单独计数、单独展示，不会被算到主打歌手头上
                from lxrec.rec.rerank import artist_display_map, summarize_mix
                feat = app.catalog.get("d:孤独娱乐")
                self.assertEqual(artist_display_map(feat), {"林俊杰": "林俊杰", "五月天": "五月天"})
                dj._push_history("d:孤独娱乐", 1001.0)
                win2 = dj.status()["artist_window"]
                self.assertEqual(win2["window_counts"], {"林俊杰": 2, "蔡卓妍": 1, "五月天": 1})
                stats = summarize_mix([{"track_id": "d:孤独娱乐"}, {"track_id": "d:孤独娱乐"}], catalog, set())
                self.assertEqual((stats["max_artist_count"], stats["top_artist"]), (2, "林俊杰"))
                with app.lock:
                    aw = app._artist_window_of(["d:小酒窝"], [], skip_ids=())
                self.assertEqual(aw.seed_counts, {"林俊杰": 1, "蔡卓妍": 1})
                self.assertEqual(app._artist_window_of(["d:小酒窝"], [], skip_ids=("d:小酒窝",)).seed_counts, {})
                self.assertIsNone(app._artist_window_of([], []))
            finally:
                app.store.close()

    def test_autodj_off_never_pushes_but_still_tracks_recent_artists(self):
        """Auto-DJ 关闭：零推送 / 零接管；播放结束仍进入「最近已播歌手」，看板队列（仅展示）同样避让刚霸屏的歌手。"""
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td), _window_catalog())
            dj = app.autodj
            sim = Sim(app, dj)
            try:
                self.assertFalse(dj.enabled)
                app.ingest([_like("l:江南", 100.0), _like("l:修炼爱情", 110.0)])
                for i, tid in enumerate(("d:醉赤壁", "d:小酒窝", "d:曹操")):
                    app.ingest([_play_end(tid, f"off-{i}", 200.0 + i * 240.0)])
                st = dj.status()
                self.assertEqual(st["phase"], "off")
                self.assertEqual(sim.pushes, [])
                self.assertEqual(st["recent_artists"][0]["artist"], JJ)
                self.assertGreaterEqual(st["artist_window"]["window_counts"].get(JJ, 0), 2)
                self.assertNotEqual(st["next_up"]["singer"], JJ)
            finally:
                app.store.close()

    def test_frontend_shows_recent_artists_and_passes_node_check(self):
        """看板 Auto-DJ 区新增「最近已播歌手」一行（上限 / 冷却高亮），队列行直接显示歌手，JS 通过 node --check。"""
        html = load_dashboard_html()
        self.assertIn('id="autodj-artists"', html)
        self.assertIn("最近已播歌手", html)
        self.assertIn("renderRecentArtists", html)
        self.assertIn("同歌手上限跨刷新生效", html)
        self.assertIn('class="rec-singer"', html)
        self.assertIn(".artist-chip.capped", html)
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
                Path(path).unlink()

    def test_rerank_artist_window_directly(self):
        """重排层：seed_counts 占用上限、head_banned 让第 1 首避让冷却歌手；候选不足时放宽窗口但守单批上限。"""
        catalog = _window_catalog()
        cfg = Config.load()
        scores = {tid: (1.0 if t.artist_name == JJ else 0.5) for tid, t in catalog.tracks.items()}
        mix = MixProfile.from_preset("balanced")
        fam = {"林俊杰"}                                          # 林俊杰是熟人，其余都是「陌生歌手」
        rng = lambda: random.Random(1)  # noqa: E731

        base = _rerank_with_mix(catalog, scores, 10, cfg, {}, rng(), "fusion", None, mix, fam, "mixed", ())
        self.assertEqual(_artist_of(catalog, base[0].track_id), JJ)   # 无窗口：分最高的林俊杰领衔
        self.assertEqual(sum(1 for r in base if catalog.get(r.track_id).artist_name == JJ), 2)

        win = ArtistWindow(seed_counts={"林俊杰": 2}, head_banned={"林俊杰"})
        rows = _rerank_with_mix(catalog, scores, 10, cfg, {}, rng(), "fusion", None, mix, fam, "mixed", (), win)
        picked = [r.track_id for r in rows]
        self.assertNotIn(JJ, [_artist_of(catalog, t) for t in picked])   # 窗口内已 2 首林俊杰 → 本批 0 首
        self.assertEqual(len(picked), 10)

        win2 = ArtistWindow(seed_counts={"林俊杰": 1}, head_banned=set())
        rows2 = _rerank_with_mix(catalog, scores, 10, cfg, {}, rng(), "fusion", None, mix, fam, "mixed", (), win2)
        self.assertEqual(sum(1 for r in rows2 if catalog.get(r.track_id).artist_name == JJ), 1)
        self.assertEqual(_artist_of(catalog, rows2[0].track_id), JJ)      # 未冷却 → 仍可领衔

        # 队首冷却：只是冷却（窗口未满）时第 1 首避让林俊杰，但本批仍可有 2 首林俊杰排在后面
        win3 = ArtistWindow(seed_counts={"方大同": 2}, head_banned={"林俊杰"})
        rows3 = _rerank_with_mix(catalog, scores, 10, cfg, {}, rng(), "fusion", None, mix, fam, "mixed", (), win3)
        self.assertNotEqual(_artist_of(catalog, rows3[0].track_id), JJ)
        for a, b in zip(rows3, rows3[1:]):                              # 单批内同歌手不相邻
            self.assertNotEqual(_artist_of(catalog, a.track_id), _artist_of(catalog, b.track_id))
        self.assertEqual(sum(1 for r in rows3 if catalog.get(r.track_id).artist_name == JJ), 2)
        self.assertFalse(any(catalog.get(r.track_id).artist_name == "方大同" for r in rows3))

        # 已在队列里的曲目（existing_ids）与窗口合计不超上限：队列里已有 1 首林俊杰 + 窗口 1 首 → 本批不再有林俊杰
        rows4 = _rerank_with_mix(catalog, scores, 9, cfg, {}, rng(), "fusion", None, mix, fam, "mixed",
                                 ("d:醉赤壁",), ArtistWindow(seed_counts={"林俊杰": 1}, head_banned=set()))
        self.assertFalse(any(catalog.get(r.track_id).artist_name == JJ for r in rows4))

        # 候选不足：其它歌手只有 3 首时放宽窗口补齐，但单批内林俊杰仍 ≤ 2
        small = _window_catalog({"周杰伦": ["告白气球"], "王力宏": ["你的爱"], "方大同": ["特别的人"]})
        small_scores = {tid: (1.0 if t.artist_name == JJ else 0.5) for tid, t in small.tracks.items()}
        rows5 = _rerank_with_mix(small, small_scores, 10, cfg, {}, rng(), "fusion", None, mix, fam, "mixed", (),
                                 ArtistWindow(seed_counts={"林俊杰": 2}, head_banned={"林俊杰"}))
        self.assertEqual(len(rows5), 5)                           # 林俊杰 2 首 + 3 位歌手各 1 首：候选耗尽即止
        self.assertLessEqual(sum(1 for r in rows5 if small.get(r.track_id).artist_name == JJ), 2)


if __name__ == "__main__":
    unittest.main()
