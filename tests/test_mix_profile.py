"""自定义推荐配方（MixProfile）单元测试、HTTP/SSE/CLI 集成测试与前端校验。

覆盖核心需求：
1. discover_ratio 精确配额分配（0% / 50% / 70% / 100%）与某池候选不足时由另一池自然补足（绝不空位）；
2. max_per_artist 严格上限（含多艺人合作曲如「林俊杰、蔡卓妍」「韩红 & 林俊杰」及标题 feat. 合并计数防绕过），
   且 RecQueue.refill 尾部补位同样严守整批上限；
3. new_artist_ratio 陌生歌手硬席位保障（自动排除曲库艺人及有 like/playlist_add/listen_complete 正向记录的艺人）；
4. explore_ratio 跨风格探索度联动（0% 无探索位，调高增加跨子流派探索位）；
5. 4 个快捷预设（balanced / less_familiar / fresh / nostalgia）、单条微调自动识别 custom、reset 与边界校验；
6. 与 scope（discover / library / mixed）双向联动、SQLite 持久化跨重启恢复、改配方即时刷新 RecQueue 与 Auto-DJ；
7. /api/mix、/api/status、/api/recommendations（含 mix_stats）、/api/stream、CLI ./lxrec mix 与前端 node --check。

全部推送与外部调用均使用 mock，绝不触碰本机运行中的洛雪桌面版或仓库 data/、outputs/。
"""
from __future__ import annotations

import http.client
import io
import json
import shutil
import subprocess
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
from lxrec.rec.rerank import (  # noqa: E402
    MIX_PRESETS,
    MixProfile,
    familiar_artists_from,
    summarize_mix,
    track_artist_keys,
)
from lxrec.signals import rules as R  # noqa: E402
from lxrec.web import load_dashboard_html  # noqa: E402


def _jj_heavy_catalog() -> Catalog:
    """模拟真实高频歌手霸屏场景：曲库里林俊杰（含合作曲）占比极高，同时配备丰富多子流派库外新歌手。"""
    tracks = {
        # 曲库老歌（林俊杰独唱 + 合作曲占比极高）
        "l:jj1": Track(id="l:jj1", title="江南", artist_id="ar:jj", artist_name="林俊杰", album="第二天堂",
                       genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情", "钢琴"], duration=267, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "1", "types": [{"type": "128k"}], "playable": True}]),
        "l:jj2": Track(id="l:jj2", title="修炼爱情", artist_id="ar:jj", artist_name="林俊杰", album="因你而在",
                       genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情", "钢琴"], duration=287, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "2", "types": [{"type": "128k"}], "playable": True}]),
        "l:jj3": Track(id="l:jj3", title="小酒窝", artist_id="ar:jj_sa", artist_name="林俊杰、蔡卓妍", album="JJ陆",
                       genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=218, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "3", "types": [{"type": "128k"}], "playable": True}]),
        "l:jj4": Track(id="l:jj4", title="不为谁而作的歌 (Live)", artist_id="ar:jj_zmy", artist_name="林俊杰、张梦羽", album="现场",
                       genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=275, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "4", "types": [{"type": "128k"}], "playable": True}]),
        "l:jj5": Track(id="l:jj5", title="黑夜问白天", artist_id="ar:jj", artist_name="林俊杰", album="伟大的渺小",
                       genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情", "钢琴"], duration=292, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "5", "types": [{"type": "128k"}], "playable": True}]),
        "l:fdt1": Track(id="l:fdt1", title="特别的人", artist_id="ar:fdt", artist_name="方大同", album="危险世界",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "抒情"], duration=258, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "6", "types": [{"type": "128k"}], "playable": True}]),
        "l:fdt2": Track(id="l:fdt2", title="爱爱爱", artist_id="ar:fdt", artist_name="方大同", album="爱爱爱",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐"], duration=213, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "7", "types": [{"type": "128k"}], "playable": True}]),
        "l:xzq1": Track(id="l:xzq1", title="认真的雪", artist_id="ar:xzq", artist_name="薛之谦", album="薛之谦",
                        genre="华语流行", subgenre="10/20年代华语流行", tags=["华语流行", "抒情"], duration=259, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "8", "types": [{"type": "128k"}], "playable": True}]),
        "l:xs1": Track(id="l:xs1", title="玫瑰花的葬礼", artist_id="ar:xs", artist_name="许嵩", album="V",
                       genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=258, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "9", "types": [{"type": "128k"}], "playable": True}]),
        "l:cyx1": Track(id="l:cyx1", title="十年", artist_id="ar:cyx", artist_name="陈奕迅", album="黑白灰",
                        genre="粤语流行", subgenre="港乐粤语抒情", tags=["华语流行", "抒情"], duration=205, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "10", "types": [{"type": "128k"}], "playable": True}]),
        "l:gdq1": Track(id="l:gdq1", title="悬溺", artist_id="ar:gdq", artist_name="葛东琪", album="第二街区",
                        genre="独立/另类", subgenre="华语独立与氛围", tags=["华语流行", "抒情"], duration=197, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "11", "types": [{"type": "128k"}], "playable": True}]),
        "l:cxk1": Track(id="l:cxk1", title="迷", artist_id="ar:cxk", artist_name="蔡徐坤", album="迷",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["华语流行", "抒情"], duration=227, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "12", "types": [{"type": "128k"}], "playable": True}]),
        "l:zcx1": Track(id="l:zcx1", title="青花", artist_id="ar:zcx", artist_name="周传雄", album="蓝色土耳其",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=297, origin="library",
                        lx_entries=[{"source": "wy", "songmid": "13", "types": [{"type": "128k"}], "playable": True}]),
        "l:rr1": Track(id="l:rr1", title="关键词", artist_id="ar:rr", artist_name="任然", album="关键词",
                       genre="华语流行", subgenre="10/20年代华语流行", tags=["华语流行", "抒情"], duration=206, origin="library",
                       lx_entries=[{"source": "wy", "songmid": "14", "types": [{"type": "128k"}], "playable": True}]),

        # 库外发现曲：熟悉歌手（林俊杰独唱 + 合作曲 + 标题 feat.）
        "d:jj_a": Track(id="d:jj_a", title="伟大的渺小", artist_id="ar:jj", artist_name="林俊杰", album="伟大的渺小",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情", "钢琴"], duration=277, origin="discover"),
        "d:jj_b": Track(id="d:jj_b", title="飞云之下", artist_id="ar:hh_jj", artist_name="韩红 & 林俊杰", album="单曲",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=272, origin="discover"),
        "d:jj_c": Track(id="d:jj_c", title="某合唱曲 (feat. 林俊杰)", artist_id="ar:other", artist_name="合作嘉宾", album="单曲",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=260, origin="discover"),
        "d:xzq_a": Track(id="d:xzq_a", title="像风一样", artist_id="ar:xzq", artist_name="薛之谦", album="渡",
                         genre="华语流行", subgenre="10/20年代华语流行", tags=["华语流行", "抒情"], duration=255, origin="discover"),

        # 库外发现曲：陌生新面孔歌手（横跨多个子流派）
        "d:jay1": Track(id="d:jay1", title="晴天", artist_id="ar:jay", artist_name="周杰伦", album="叶惠美",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=269, origin="discover"),
        "d:jay2": Track(id="d:jay2", title="发如雪", artist_id="ar:jay", artist_name="周杰伦", album="11月的萧邦",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=301, origin="discover"),
        "d:wlh1": Track(id="d:wlh1", title="你不知道的事", artist_id="ar:wlh", artist_name="王力宏", album="十八般武艺",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情", "钢琴"], duration=280, origin="discover"),
        "d:wlh2": Track(id="d:wlh2", title="花田错", artist_id="ar:wlh", artist_name="王力宏", album="盖世英雄",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=238, origin="discover"),
        "d:dt1": Track(id="d:dt1", title="流沙", artist_id="ar:dt", artist_name="陶喆", album="陶喆",
                       genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "灵魂乐", "华语流行"], duration=242, origin="discover"),
        "d:dzq1": Track(id="d:dzq1", title="光年之外", artist_id="ar:dzq", artist_name="邓紫棋", album="光年之外",
                        genre="华语流行", subgenre="10/20年代华语流行", tags=["华语流行", "抒情"], duration=235, origin="discover"),
        "d:ljr1": Track(id="d:ljr1", title="情歌", artist_id="ar:ljr", artist_name="梁静茹", album="静茹&情歌",
                        genre="华语流行", subgenre="00年代华语抒情", tags=["华语流行", "抒情"], duration=260, origin="discover"),
        "d:mby1": Track(id="d:mby1", title="消愁", artist_id="ar:mby", artist_name="毛不易", album="平凡的一天",
                        genre="华语流行", subgenre="10/20年代华语流行", tags=["华语流行", "民谣"], duration=261, origin="discover"),
        "d:gd1": Track(id="d:gd1", title="凄美地", artist_id="ar:gd", artist_name="郭顶", album="飞行器的执行周期",
                       genre="独立/另类", subgenre="华语独立与氛围", tags=["独立", "氛围"], duration=250, origin="discover"),
        "d:ljq1": Track(id="d:ljq1", title="一人之境", artist_id="ar:ljq", artist_name="林家谦", album="一人之境",
                        genre="粤语流行", subgenre="港乐粤语抒情", tags=["粤语", "治愈"], duration=215, origin="discover"),
        "d:ssh1": Track(id="d:ssh1", title="恒温", artist_id="ar:ssh", artist_name="孙盛希", album="Girls",
                        genre="R&B/灵魂", subgenre="华语R&B灵魂", tags=["R&B", "抒情"], duration=240, origin="discover"),
        "d:zjx1": Track(id="d:zjx1", title="吻得太逼真", artist_id="ar:zjx", artist_name="张敬轩", album="酷爱",
                        genre="粤语流行", subgenre="港乐粤语抒情", tags=["粤语", "抒情"], duration=231, origin="discover"),
    }
    return Catalog(tracks)


def _make_app(tmp: Path, catalog: Catalog = None, seed_jj_bias: bool = True):
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load().override("paths.data_dir", str(data_dir)).override("paths.output_dir", str(out_dir))
    cat = catalog if catalog is not None else _jj_heavy_catalog()
    cat.save(data_dir / "runtime_catalog.json")
    app = server.App(cfg, demo=False)
    if seed_jj_bias:
        now = time.time()
        # 给林俊杰灌入极高正向分，复现真实高频歌手霸屏压力
        app.ingest([
            R.explicit_event(R.EV_LIKE, "l:jj1", now - 600),
            R.explicit_event(R.EV_LIKE, "l:jj2", now - 550),
            R.explicit_event(R.EV_LIKE, "l:jj5", now - 500),
            R.PlayRecord(play_id="jj_p1", track_id="l:jj1", duration=267, listened=265, wall=267,
                         end_reason="ended", ts=now - 400).to_event(),
            R.PlayRecord(play_id="jj_p2", track_id="l:jj2", duration=287, listened=285, wall=287,
                         end_reason="ended", ts=now - 300).to_event(),
        ])
    return cfg, app


class TestMixProfileCore(unittest.TestCase):
    def test_presets_custom_detection_and_bounds(self):
        """预设精确匹配与单条微调转 custom，边界安全夹紧，非法预设抛出 ValueError。"""
        for name, spec in MIX_PRESETS.items():
            m = MixProfile.from_preset(name)
            self.assertEqual(m.preset, name)
            self.assertEqual(m.discover_ratio, spec["discover_ratio"])
            self.assertEqual(m.max_per_artist, spec["max_per_artist"])
            self.assertEqual(m.new_artist_ratio, spec["new_artist_ratio"])
            self.assertEqual(m.explore_ratio, spec["explore_ratio"])

        custom = MixProfile.from_dict({"discover_ratio": 0.55}, base=MixProfile.from_preset("balanced"))
        self.assertEqual(custom.preset, "custom")
        self.assertEqual(custom.preset_label, "自定义")

        # 边界夹紧与非法值检查
        clamped = MixProfile(discover_ratio=1.5, max_per_artist=99, new_artist_ratio=-0.3, explore_ratio=0.9)
        self.assertEqual((clamped.discover_ratio, clamped.max_per_artist, clamped.new_artist_ratio, clamped.explore_ratio),
                         (1.0, 5, 0.0, 0.5))
        with self.assertRaises(ValueError):
            MixProfile.from_preset("not_a_preset")
        with self.assertRaises(ValueError):
            MixProfile(discover_ratio="abc")  # type: ignore[arg-type]

    def test_discover_ratio_quotas_and_shortage_fallback(self):
        """discover_ratio 在 0% / 50% / 70% / 100% 精确按配额分配，某池不足时由另一池自然补足绝不空位。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                for ratio, expected_disc, expected_scope in (
                    (0.0, 0, "library"),
                    (0.5, 5, "mixed"),
                    (0.7, 7, "mixed"),
                    (1.0, 10, "discover"),
                ):
                    res = app.update_mix({
                        "discover_ratio": ratio,
                        "max_per_artist": 2,
                        "new_artist_ratio": 0.3,
                        "explore_ratio": 0.1,
                    })
                    self.assertEqual(res["scope"], expected_scope)
                    rows, _note, meta = app.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                    stats = app.mix_stats(rows)
                    self.assertEqual(len(rows), 10)
                    self.assertEqual(stats["discover"], expected_disc, f"ratio={ratio} stats={stats}")
                    self.assertEqual(stats["library"], 10 - expected_disc)
                    self.assertEqual(meta["scope"], expected_scope)
            finally:
                app.autodj.stop()
                app.store.close()

        # 池不足补齐测试：曲库只有 2 首（2 位不同歌手），要求 50% 曲库 + 50% 新歌共 10 首 → 曲库出 2 首，其余 8 首由发现池自然补足，绝不空位
        with tempfile.TemporaryDirectory() as td:
            small_lib_tracks = {
                tid: tr for tid, tr in _jj_heavy_catalog().tracks.items()
                if tr.origin == "discover" or tid in ("l:fdt1", "l:cyx1")
            }
            _cfg, app2 = _make_app(Path(td), Catalog(small_lib_tracks), seed_jj_bias=False)
            try:
                app2.update_mix({"discover_ratio": 0.5, "max_per_artist": 2, "new_artist_ratio": 0.4, "explore_ratio": 0.2})
                rows, _, _ = app2.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                stats = app2.mix_stats(rows)
                self.assertEqual(stats["total"], 10)
                self.assertEqual(stats["library"], 2)
                self.assertEqual(stats["discover"], 8)
            finally:
                app2.autodj.stop()
                app2.store.close()

    def test_max_per_artist_merges_collaborations_and_holds_across_refill(self):
        """同歌手上限严格合并独唱、合作串（林俊杰、蔡卓妍 / 韩红 & 林俊杰）及标题 feat.；队列 refill 后仍严守上限。"""
        # 验证合作艺人拆分包含全部参与歌手
        cat = _jj_heavy_catalog()
        self.assertIn("林俊杰", track_artist_keys(cat.get("l:jj3")))
        self.assertIn("蔡卓妍", track_artist_keys(cat.get("l:jj3")))
        self.assertIn("林俊杰", track_artist_keys(cat.get("d:jj_b")))
        self.assertIn("韩红", track_artist_keys(cat.get("d:jj_b")))
        self.assertIn("林俊杰", track_artist_keys(cat.get("d:jj_c")))

        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                for cap in (1, 2):
                    app.update_mix({"discover_ratio": 0.5, "max_per_artist": cap, "new_artist_ratio": 0.2, "explore_ratio": 0.0})
                    rows, _, _ = app.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                    stats = app.mix_stats(rows)
                    self.assertLessEqual(stats["max_artist_count"], cap, f"cap={cap} rows={[(r['title'], r['singer']) for r in rows]}")
                    # 明确检查林俊杰（含独唱 + 合作曲 + feat.）总出现次数 <= cap
                    jj_count = sum(1 for r in rows if "林俊杰" in track_artist_keys(app.catalog.get(r["track_id"])))
                    self.assertLessEqual(jj_count, cap)

                # 设为 cap=1 后连续跳过前 3 首触发 RecQueue.refill，整批队列林俊杰仍严守 <= 1 且全批最高单歌手 <= 1
                app.update_mix({"discover_ratio": 0.5, "max_per_artist": 1, "new_artist_ratio": 0.2, "explore_ratio": 0.0})
                app.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                for _ in range(3):
                    app.autodj.action("reroll")
                    rows_after, _, _ = app.autodj.get_queue_view(record_impressions=False, persist=False)
                    self.assertLessEqual(app.mix_stats(rows_after)["max_artist_count"], 1)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_new_artist_ratio_reserves_seats_and_excludes_positively_engaged_artists(self):
        """陌生歌手硬席位保障：不仅排除曲库艺人，还自动排除历史上点过 like/完播的库外艺人。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                # 初始时周杰伦不在曲库也不在正向历史中 → 属于陌生歌手
                self.assertNotIn("周杰伦", familiar_artists_from(app.catalog, app.processor.pref))

                # 用户给《晴天 - 周杰伦》点喜欢 → 周杰伦立刻进入熟悉歌手集合！
                app.ingest([R.explicit_event(R.EV_LIKE, "d:jay1", time.time())])
                fam = familiar_artists_from(app.catalog, app.processor.pref)
                self.assertIn("周杰伦", fam)
                self.assertIn("林俊杰", fam)

                # 设陌生歌手占比 70%（10 首中至少 7 首非熟悉歌手）
                app.update_mix({"discover_ratio": 0.8, "max_per_artist": 1, "new_artist_ratio": 0.7, "explore_ratio": 0.2})
                rows, _, _ = app.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                stats = app.mix_stats(rows)
                self.assertGreaterEqual(stats["new_artists"], 7)
                # 确认标记为 is_new_artist 的曲目都不含熟悉歌手（林俊杰/周杰伦等）
                for r in rows:
                    if r["is_new_artist"]:
                        self.assertFalse(set(track_artist_keys(app.catalog.get(r["track_id"]))) & fam)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_explore_ratio_controls_cross_subgenre_exploration_slots(self):
        """explore_ratio=0 关闭探索位；调高至 0.40 时稳定给出约 40% 跨子流派探索位。"""
        with tempfile.TemporaryDirectory() as td:
            _cfg, app = _make_app(Path(td))
            try:
                app.update_mix({"discover_ratio": 0.8, "max_per_artist": 1, "new_artist_ratio": 0.5, "explore_ratio": 0.0})
                rows0, _, _ = app.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                self.assertEqual(app.mix_stats(rows0)["explore"], 0)

                app.update_mix({"discover_ratio": 0.8, "max_per_artist": 1, "new_artist_ratio": 0.5, "explore_ratio": 0.4})
                rows4, _, _ = app.autodj.get_queue_view(limit=10, record_impressions=False, persist=False)
                self.assertEqual(app.mix_stats(rows4)["explore"], 4)
            finally:
                app.autodj.stop()
                app.store.close()

    def test_mix_persists_across_restart_syncs_scope_and_updates_autodj_head(self):
        """修改配方持久化于 SQLite，重启自动恢复；与 scope 双向同步并实时刷新 RecQueue 与 Auto-DJ 队首。"""
        with tempfile.TemporaryDirectory() as td:
            cfg, app = _make_app(Path(td))
            try:
                app.autodj.configure(enabled=True, scope="mixed", limit=8)
                app.autodj.stop()
                st_before = app.autodj.status()
                v_before = st_before["queue_version"]

                # 应用 less_familiar 预设 → 立刻更新队列版本与 Auto-DJ 队首
                res = app.update_mix({"preset": "less_familiar"})
                st_after = app.autodj.status()
                rows, _, _ = app.autodj.get_queue_view(record_impressions=False, persist=False)
                self.assertEqual(res["preset"], "less_familiar")
                self.assertEqual(st_after["scope"], "mixed")
                self.assertGreater(st_after["queue_version"], v_before)
                self.assertEqual(st_after["next_up"]["track_id"], rows[0]["track_id"])

                # 切 scope=discover → discover_ratio 自动变 1.0；再切回 scope=mixed → 自动恢复之前的 0.80！
                app.autodj.configure(scope="discover")
                self.assertEqual(app.mix.discover_ratio, 1.0)
                app.autodj.configure(scope="mixed")
                self.assertEqual(app.mix.discover_ratio, 0.80)
                self.assertEqual(app.mix.preset, "less_familiar")
            finally:
                app.autodj.stop()
                app.store.close()

            # 重启新实例：从 SQLite state["mix"] 精确恢复 less_familiar 配方
            app2 = server.App(cfg, demo=False)
            try:
                m2 = app2.mix_status()
                self.assertEqual(m2["preset"], "less_familiar")
                self.assertEqual(m2["discover_ratio"], 0.80)
                self.assertEqual(m2["max_per_artist"], 1)
                self.assertEqual(m2["new_artist_ratio"], 0.65)
                self.assertEqual(m2["explore_ratio"], 0.25)
            finally:
                app2.autodj.stop()
                app2.store.close()


class TestMixHttpCliAndFrontend(unittest.TestCase):
    def test_http_mix_sse_cli_and_frontend(self):
        """集成测试：/api/mix、/api/status、/api/recommendations(mix_stats)、/api/stream、CLI 与看板 JS 校验。"""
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
                    # 1) GET /api/mix 返回默认 balanced 与 4 个预设
                    m0 = get_json("/api/mix")
                    self.assertEqual(m0["preset"], "balanced")
                    self.assertEqual(set(m0["presets"].keys()), {"balanced", "less_familiar", "fresh", "nostalgia"})

                    # 2) POST /api/mix 切换 less_familiar 预设并微调
                    m1 = post_json("/api/mix", {"preset": "less_familiar"})
                    self.assertEqual(m1["preset"], "less_familiar")
                    self.assertEqual(m1["max_per_artist"], 1)
                    self.assertIn("mix_stats", m1)

                    # 3) GET /api/recommendations 包含 mix 与 mix_stats，且严守 max_per_artist=1
                    recs = get_json("/api/recommendations?n=10")
                    self.assertEqual(recs["mix"]["preset"], "less_familiar")
                    self.assertEqual(recs["mix_stats"]["total"], 10)
                    self.assertLessEqual(recs["mix_stats"]["max_artist_count"], 1)

                    # 4) GET /api/status 与 SSE /api/stream 均包含 mix
                    st = get_json("/api/status")
                    self.assertEqual(st["mix"]["preset"], "less_familiar")

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/api/stream")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    _ev = resp.readline()
                    data_line = resp.readline().decode("utf-8").strip()
                    conn.close()
                    stream_st = json.loads(data_line.split("data: ", 1)[1])
                    self.assertEqual(stream_st["mix"]["preset"], "less_familiar")

                    # 5) CLI ./lxrec mix set / preset / status（在线模式）
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli.main(["mix", "set", "--discover", "0.6", "--max-artist", "1",
                                       "--new-artist", "0.5", "--explore", "0.25", "--port", str(port), "--json"])
                    self.assertEqual(rc, 0)
                    cli_out = json.loads(buf.getvalue())
                    self.assertTrue(cli_out["online"])
                    self.assertEqual(cli_out["preset"], "custom")
                    self.assertEqual(cli_out["discover_ratio"], 0.6)
                    self.assertEqual(cli_out["max_per_artist"], 1)

                    buf2 = io.StringIO()
                    with redirect_stdout(buf2):
                        rc2 = cli.main(["mix", "preset", "nostalgia", "--port", str(port)])
                    self.assertEqual(rc2, 0)
                    self.assertIn("曲库怀旧", buf2.getvalue())

                    # 6) POST /api/mix reset=True 恢复默认 balanced
                    m_reset = post_json("/api/mix", {"reset": True})
                    self.assertEqual(m_reset["preset"], "balanced")
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    app.autodj.stop()
                    app.store.close()

        # 离线 CLI 回退持久化测试
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "local.json"
            cfg_path.write_text(json.dumps({
                "paths": {"data_dir": str(Path(td) / "data"), "output_dir": str(Path(td) / "out")},
                "server": {"port": 59996},
            }), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--config", str(cfg_path), "mix", "preset", "fresh", "--port", "59996", "--json"])
            self.assertEqual(rc, 0)
            info = json.loads(buf.getvalue())
            self.assertFalse(info["online"])
            self.assertEqual(info["preset"], "fresh")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["--config", str(cfg_path), "mix", "status", "--port", "59996", "--json"])
            self.assertEqual(rc2, 0)
            info2 = json.loads(buf2.getvalue())
            self.assertEqual(info2["preset"], "fresh")
            self.assertEqual(info2["discover_ratio"], 0.9)

        # 前端控件与 JS 语法检查
        html = load_dashboard_html()
        for token in ("推荐配方", "少推熟人", "大胆挖新", "曲库怀旧", "mix-slider-discover", "mix-stats-bar"):
            self.assertIn(token, html)
        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(ROOT / "src/lxrec/web/app.js")],
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
