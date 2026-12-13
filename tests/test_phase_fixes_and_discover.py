"""回归与集成测试：覆盖 Phase 1-3 全部阻断修复、算法修正、WAL 读取、中文发现池、音源健康、电台竞态、SSE 实时流与常驻服务。"""
import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec import server  # noqa: E402
from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.lx import discover, enrich, library, pusher, service, watchers  # noqa: E402
from lxrec.rec.engine import Engine  # noqa: E402
from lxrec.rec.fusion import fuse, minmax_unit  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402
from lxrec.signals.collector import Collector, PlayTracker  # noqa: E402


def _make_real_app(tmp: Path, catalog: Catalog = None, embeddings: dict = None):
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load().override("paths.data_dir", str(data_dir)).override("paths.output_dir", str(out_dir))
    if catalog is not None:
        catalog.save(data_dir / "runtime_catalog.json")
    if embeddings is not None:
        (data_dir / "runtime_embeddings.json").write_text(json.dumps(embeddings), encoding="utf-8")
    return cfg, server.App(cfg, demo=False)


class Phase1BlockingFixes(unittest.TestCase):
    def test_clap_512_mode_new_track_resolve_does_not_crash(self):
        """回归：CLAP 512 维模式下播放曲库外新歌，App.resolve 曾硬编码 64 维导致 ValueError 崩溃。"""
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "t1": Track(id="t1", title="十年", artist_id="a1", artist_name="陈奕迅", tags=["mandopop"]),
                "t2": Track(id="t2", title="冻结", artist_id="a2", artist_name="林俊杰", tags=["mandopop"]),
                "t3": Track(id="t3", title="爱爱爱", artist_id="a3", artist_name="方大同", tags=["mandopop"]),
            })
            embs = {"t1": [1.0] + [0.0] * 511, "t2": [0.0, 1.0] + [0.0] * 510, "t3": [0.0, 0.0, 1.0] + [0.0] * 509}
            _cfg, app = _make_real_app(Path(td), cat, embs)
            try:
                app.ingest([{"event_id": "p1:play_end", "type": "play_end", "ts": 100.0, "play_id": "p1",
                             "track_id": "t1", "duration": 200.0, "listened": 195.0, "wall": 200.0, "end_reason": "ended"}])
                tid, _attr = app.resolve("晴天", "周杰伦")
                self.assertEqual(len(app.engine.audio.vector(tid)), 512)
                self.assertEqual(app.engine.audio.vector(tid), [0.0] * 512)
                res = app.ingest([{"event_id": "p2:play_end", "type": "play_end", "ts": 200.0, "play_id": "p2",
                                   "track_id": tid, "duration": 269.0, "listened": 260.0, "wall": 269.0, "end_reason": "ended"}])
                self.assertEqual(res, {"accepted": 1, "duplicate": 0})
                self.assertEqual(len(app.processor.pref.vector), 512)
            finally:
                app.store.close()

    def test_revoke_exclusion_persists_across_rebuild_and_restart(self):
        """回归：/api/revoke 曾只改内存，下一次任意事件（含曝光）或重启即反弹失效。"""
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "t1": Track(id="t1", title="江南", artist_id="a1", artist_name="林俊杰", tags=["华语流行"]),
                "t2": Track(id="t2", title="十年", artist_id="a2", artist_name="陈奕迅", tags=["华语流行"]),
            })
            cfg, app = _make_real_app(Path(td), cat)
            now = time.time()
            try:
                app.ingest([{"event_id": "d1", "type": "dislike", "ts": now - 10, "track_id": "t1"}])
                self.assertEqual([x["track_id"] for x in app.preferences()["excluded"]], ["t1"])
                app.revoke_exclusion("t1")
                self.assertEqual(app.preferences()["excluded"], [])
                # 紧接着写入新事件触发 PreferenceModel.rebuild()：仍保持已撤销
                app.ingest([{"event_id": "imp1", "type": "impression", "ts": now + 1, "track_id": "t2"}])
                self.assertEqual(app.preferences()["excluded"], [])
            finally:
                app.store.close()

            # 重启新实例从同一 SQLite 恢复：依然保持已撤销
            app2 = server.App(cfg, demo=False)
            try:
                self.assertEqual(app2.preferences()["excluded"], [])
                # 之后再次点不喜欢（时间晚于撤销）：重新进入排除
                app2.ingest([{"event_id": "d2", "type": "dislike", "ts": now + 5, "track_id": "t1"}])
                self.assertEqual([x["track_id"] for x in app2.preferences()["excluded"]], ["t1"])
            finally:
                app2.store.close()

    def test_revoke_soft_endpoints_persist_across_rebuild_and_restart(self):
        """一键清空软排除（/api/revoke-soft 与 /api/revoke scope=soft）保留明确不喜欢硬排除且跨重启持久化。"""
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "t1": Track(id="t1", title="江南", artist_id="a1", artist_name="林俊杰", tags=["华语流行"], origin="library"),
                "d1": Track(id="d1", title="路人甲", artist_id="a2", artist_name="甲", tags=["华语流行"], origin="discover"),
                "d2": Track(id="d2", title="路人乙", artist_id="a3", artist_name="乙", tags=["华语流行"], origin="discover"),
            })
            cfg, app = _make_real_app(Path(td), cat)
            now = time.time()
            # t1 明确不喜欢（硬排除）；d1 与 d2 各自跨 3 个会话跳过（软排除）
            evs = [
                {"event_id": "dis1", "type": "dislike", "ts": now - 5 * 3600, "track_id": "t1"},
                *[R.PlayRecord(play_id=f"d1s{i}", track_id="d1", duration=200, listened=6.0, wall=6.0,
                               end_reason="next", ts=now - (4 - i) * 3600).to_event() for i in range(3)],
                *[R.PlayRecord(play_id=f"d2s{i}", track_id="d2", duration=200, listened=6.0, wall=6.0,
                               end_reason="next", ts=now - (4 - i) * 3600 + 120).to_event() for i in range(3)],
            ]
            app.ingest(evs)
            prefs0 = app.preferences()
            self.assertEqual((prefs0["hard_excluded_count"], prefs0["soft_excluded_count"]), (1, 2))

            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            def post_json(path, payload):
                req = Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(payload).encode("utf-8"),
                              headers={"Content-Type": "application/json"})
                with urlopen(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                res1 = post_json("/api/revoke-soft", {})
                self.assertEqual(res1, {"ok": True, "cleared": 2})
                prefs1 = app.preferences()
                self.assertEqual([x["track_id"] for x in prefs1["excluded"]], ["t1"])
                self.assertEqual((prefs1["hard_excluded_count"], prefs1["soft_excluded_count"]), (1, 0))

                # 之后 d1 再次跨 3 会话跳过重新进入软排除，再用 /api/revoke {scope:"soft"} 清空
                app.ingest([
                    R.PlayRecord(play_id=f"d1r{i}", track_id="d1", duration=200, listened=6.0, wall=6.0,
                                 end_reason="next", ts=now + (i + 1) * 3600).to_event() for i in range(3)
                ])
                self.assertEqual(app.preferences()["soft_excluded_count"], 1)
                res2 = post_json("/api/revoke", {"scope": "soft"})
                self.assertEqual(res2, {"ok": True, "cleared": 1})
                self.assertEqual([x["track_id"] for x in app.preferences()["excluded"]], ["t1"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.store.close()

            # 重启从同一 SQLite 回放：软排除仍保持清空，明确不喜欢硬排除仍生效
            app2 = server.App(cfg, demo=False)
            try:
                prefs2 = app2.preferences()
                self.assertEqual([x["track_id"] for x in prefs2["excluded"]], ["t1"])
                self.assertEqual((prefs2["hard_excluded_count"], prefs2["soft_excluded_count"]), (1, 0))
            finally:
                app2.store.close()

    def test_real_world_skip_replay_does_not_mis_exclude_loved_tracks_or_negate_artists(self):
        """回归线上真实场景：连切翻歌、音源报错跳走、曲库歌/已收藏歌单次跳过回放后零误拉黑、零负分歌手/流派。"""
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "x:十年|陈奕迅": Track(id="x:十年|陈奕迅", title="十年", artist_id="a:cyx", artist_name="陈奕迅",
                                   genre="华语流行", subgenre="港乐粤语抒情", tags=["粤语"], origin="library"),
                "x:没有泪点|葛东琪": Track(id="x:没有泪点|葛东琪", title="没有泪点", artist_id="a:gdq", artist_name="葛东琪",
                                     genre="华语流行", subgenre="华语独立与氛围", tags=["独立"], origin="library"),
                "x:爱爱爱|方大同": Track(id="x:爱爱爱|方大同", title="爱爱爱", artist_id="a:fdt", artist_name="方大同",
                                    genre="华语流行", subgenre="华语R&B灵魂", tags=["R&B"], origin="library"),
                "x:不为谁而作的歌|林俊杰": Track(id="x:不为谁而作的歌|林俊杰", title="不为谁而作的歌", artist_id="a:jj", artist_name="林俊杰",
                                        genre="华语流行", subgenre="00年代华语抒情", tags=["抒情"], origin="library"),
                "x:deadman|蔡徐坤": Track(id="x:deadman|蔡徐坤", title="Deadman", artist_id="a:cxk", artist_name="蔡徐坤",
                                        genre="华语流行", subgenre="华语R&B灵魂", tags=["R&B"], origin="library"),
                "d:交换余生|林俊杰": Track(id="d:交换余生|林俊杰", title="交换余生", artist_id="a:jj", artist_name="林俊杰",
                                      genre="华语流行", subgenre="00年代华语抒情", tags=["抒情"], origin="discover"),
            })
            cfg, app = _make_real_app(Path(td), cat)
            now = time.time()
            try:
                app.ingest([
                    # 3 首连切翻歌（含首曲 6.15s 与后续 <3s 闪过）
                    R.PlayRecord(play_id="b1", track_id="x:十年|陈奕迅", duration=205, listened=6.15, wall=12.2,
                                 end_reason="next", ts=now - 600).to_event(),
                    R.PlayRecord(play_id="b2", track_id="x:没有泪点|葛东琪", duration=210, listened=2.76, wall=2.76,
                                 end_reason="next", ts=now - 597).to_event(),
                    R.PlayRecord(play_id="b3", track_id="x:爱爱爱|方大同", duration=213, listened=2.25, wall=2.25,
                                 end_reason="next", ts=now - 593).to_event(),
                    # 伴随 source_error 的 0.63s 故障跳走
                    {"event_id": "err1", "type": R.EV_SOURCE_ERROR, "track_id": "x:不为谁而作的歌|林俊杰", "ts": now - 405},
                    R.PlayRecord(play_id="e1", track_id="x:不为谁而作的歌|林俊杰", duration=265, listened=0.63, wall=0.63,
                                 end_reason="next", ts=now - 400).to_event(),
                    # 曲库歌中途切走
                    R.PlayRecord(play_id="m1", track_id="x:deadman|蔡徐坤", duration=235, listened=45.8, wall=70.3,
                                 end_reason="next", ts=now - 200).to_event(),
                    # 库外歌单次偶发跳过
                    R.PlayRecord(play_id="d1", track_id="d:交换余生|林俊杰", duration=276, listened=6.13, wall=6.13,
                                 end_reason="next", ts=now - 60).to_event(),
                ])
                prefs = app.preferences()
                self.assertEqual(prefs["excluded"], [])
                self.assertTrue(all(score >= 0.0 for _name, score in prefs["top_artists"]))
                self.assertTrue(all(score >= 0.0 for _name, score in prefs["top_subgenres"]))
            finally:
                app.store.close()

    def test_wal_safe_read_db_and_import_library_with_path_and_temp_filter(self):
        """回归：read_db 曾用 immutable=1 漏读 WAL 最新行；App.import_library(db=...) 曾缺 Path 导入报 NameError。"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lx_db = td_p / "lx.data.db"
            con = sqlite3.connect(str(lx_db))
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("CREATE TABLE my_list (id TEXT, name TEXT, source TEXT)")
            con.execute("CREATE TABLE my_list_music_info (listId TEXT, id TEXT, name TEXT, singer TEXT, source TEXT, interval TEXT, meta TEXT)")
            meta = json.dumps({"songId": "108965", "albumName": "乐行者", "qualitys": [{"type": "128k", "size": "3M"}]})
            con.execute("INSERT INTO my_list VALUES ('love', '收藏', 'wy')")
            con.execute("INSERT INTO my_list_music_info VALUES ('love', 'wy_108965', '冻结', '林俊杰', 'wy', '04:47', ?)", (meta,))
            con.commit()
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            # 再写入一条留在 WAL 里（不 checkpoint）的曲目 + 一条 temp 临时列表曲目
            meta2 = json.dumps({"songId": "001", "strMediaMid": "001", "albumName": "和自己对话", "qualitys": [{"type": "128k", "size": "3M"}]})
            con.execute("INSERT INTO my_list_music_info VALUES ('default', 'tx_001', '关键词', '林俊杰', 'tx', '03:30', ?)", (meta2,))
            con.execute("INSERT INTO my_list_music_info VALUES ('temp', 'wy_999', '临时推送歌', '别人', 'wy', '03:00', ?)", (meta,))
            con.commit()
            try:
                rows_default = library.read_db(lx_db, include_temp=False)
                names_default = {r["name"] for r in rows_default}
                self.assertEqual(names_default, {"冻结", "关键词"})           # WAL 行读到，temp 过滤掉
                rows_with_temp = library.read_db(lx_db, include_temp=True)
                self.assertIn("临时推送歌", {r["name"] for r in rows_with_temp})

                _cfg, app = _make_real_app(td_p / "app")
                try:
                    stats = app.import_library(db=str(lx_db))                 # 传 db 路径不再 NameError
                    self.assertEqual(stats["tracks"], 2)
                    self.assertEqual(stats["sources"], {"wy": 1, "tx": 1})
                    # 热更新校验：TagLayer 立刻能查到刚导入歌曲的标签，无需重启
                    self.assertGreater(app.engine.tag.describe()["n_tags"], 0)
                    self.assertTrue(app.catalog.lookup_key("关键词", "林俊杰").genre)
                finally:
                    app.store.close()
            finally:
                con.close()

    def test_smart_hetrec_skip_when_zero_artist_overlap(self):
        """中文曲库与欧美 HetRec 2011 艺人重合为 0 时智能跳过 131 万对构建。"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hr = td_p / "data" / "hetrec2011-lastfm-2k"
            hr.mkdir(parents=True)
            (hr / "artists.dat").write_text("id\tname\n1\tRadiohead\n2\tColdplay\n", encoding="utf-8")
            (hr / "user_artists.dat").write_text("userID\tartistID\tweight\n10\t1\t50\n10\t2\t40\n", encoding="utf-8")
            cat = Catalog({"t1": Track(id="t1", title="江南", artist_id="a1", artist_name="林俊杰", tags=["华语流行"])})
            _cfg, app = _make_real_app(td_p, cat)
            try:
                self.assertIsNone(app.engine.cf)
                self.assertIn("重合为 0", app.cf_note)
            finally:
                app.store.close()


class Phase1ScoringAndFusionFixes(unittest.TestCase):
    def test_zero_audio_vector_does_not_steal_weight_and_partial_clap_fairness(self):
        """零向量查询不窃取 62.5% 权重；部分 CLAP 覆盖时未算向量曲目按其余有效层公平竞争。"""
        cfg = Config.load().override("rec.layer_weights", {"audio": 0.5, "tag": 0.3, "cf": 0.0})
        cat = Catalog({
            "seed_no_emb": Track(id="seed_no_emb", title="无向量种子", artist_id="a1", artist_name="甲", tags=["rnb", "soul"]),
            "match_no_emb": Track(id="match_no_emb", title="同风格无向量", artist_id="a2", artist_name="乙", tags=["rnb", "soul"]),
            "match_no_emb2": Track(id="match_no_emb2", title="同风格无向量2", artist_id="a5", artist_name="戊", tags=["rnb"]),
            "seed_emb": Track(id="seed_emb", title="有向量种子", artist_id="a3", artist_name="丙", tags=["rnb", "soul"]),
            "other_emb": Track(id="other_emb", title="无关有向量", artist_id="a4", artist_name="丁", tags=["rock"]),
        }, audio={"seed_emb": [1.0, 0.0, 0.0, 0.0], "other_emb": [0.2, 0.98, 0.0, 0.0]}, meta={"embedding_provider": "clap"})
        eng = Engine.build(cat, cfg)
        eng.audio.add("seed_no_emb", [0.0, 0.0, 0.0, 0.0])
        eng.audio.add("match_no_emb", [0.0, 0.0, 0.0, 0.0])
        eng.audio.add("match_no_emb2", [0.0, 0.0, 0.0, 0.0])

        # 1) 零向量种子：audio 层返回空，不窃取权重；同标签曲目得满分 1.0
        q_zero = eng.query_from_track("seed_no_emb")
        self.assertIsNone(q_zero.audio_vec)
        recs_zero = eng.similar("seed_no_emb", n=2, epsilon=0.0)
        self.assertEqual(recs_zero[0].track_id, "match_no_emb")
        self.assertAlmostEqual(recs_zero[0].score, 1.0, places=3)
        self.assertNotIn("audio", recs_zero[0].parts)

        # 2) 有向量种子：强标签匹配的无向量曲目按 tag 重归一竞争，不被无关有向量曲目轻易碾压
        recs_emb = eng.similar("seed_emb", n=3, epsilon=0.0)
        top_ids = [r.track_id for r in recs_emb]
        self.assertIn("match_no_emb", top_ids[:2])
        match_rec = next(r for r in recs_emb if r.track_id == "match_no_emb")
        self.assertNotIn("audio", match_rec.parts)
        self.assertGreater(match_rec.score, 0.8)

    def test_minmax_unit_preserves_equal_positive_matches(self):
        self.assertEqual(minmax_unit({"a": 0.7, "b": 0.7}, zero_floor=True), {"a": 1.0, "b": 1.0})
        self.assertEqual(minmax_unit({"a": 0.5, "b": 1.0}, zero_floor=True), {"a": 0.5, "b": 1.0})
        self.assertEqual(minmax_unit({"a": 0.0, "b": 0.0}, zero_floor=True), {"a": 0.0, "b": 0.0})
        self.assertEqual(minmax_unit({"a": 0.8, "b": 0.8}, zero_floor=False), {"a": 1.0, "b": 1.0})

    def test_tag_artist_fallback_actually_queries_same_artist(self):
        """回归：rec.tag_artist_fallback 曾只写入索引却不在查询侧携带 艺人:xxx。"""
        cfg = Config.load().override("rec.tag_artist_fallback", True)
        cat = Catalog({
            "t1": Track(id="t1", title="歌1", artist_id="a1", artist_name="周杰伦", tags=[]),
            "t2": Track(id="t2", title="歌2", artist_id="a1", artist_name="周杰伦", tags=[]),
            "t3": Track(id="t3", title="歌3", artist_id="a2", artist_name="别人", tags=[]),
        })
        eng = Engine.build(cat, cfg)
        recs = eng.similar("t1", n=2, epsilon=0.0)
        self.assertEqual(recs[0].track_id, "t2")
        self.assertGreater(recs[0].parts.get("tag", 0.0), 0.0)


class Phase1SourceHealthAndRadioFixes(unittest.TestCase):
    def test_source_health_routes_around_failing_source_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "t1": Track(id="t1", title="美人鱼", artist_id="a1", artist_name="林俊杰", lx_entries=[
                    {"source": "kw", "songmid": "kw1", "types": [{"type": "128k", "size": "3M"}], "playable": True},
                    {"source": "wy", "songmid": "wy1", "types": [{"type": "128k", "size": "3M"}], "playable": True},
                ]),
            })
            cfg, app = _make_real_app(Path(td), cat)
            try:
                # 连续 3 次 kw 失败、wy 成功
                for _ in range(3):
                    app._note_source_result("kw", False, "江南")
                app._note_source_result("wy", True)
                summary = app.source_health_summary()
                self.assertEqual(summary["kw"]["status"], "bad")
                self.assertEqual(summary["wy"]["status"], "ok")
                chosen = app.choose_entry(cat.get("t1"))
                self.assertEqual(chosen["source"], "wy")                      # 自动绕开坏源 kw
            finally:
                app.store.close()

            # 重启后健康记录仍在
            app2 = server.App(cfg, demo=False)
            try:
                self.assertEqual(app2.source_health_summary()["kw"]["status"], "bad")
            finally:
                app2.store.close()

    def test_push_registers_exact_chosen_entry_when_same_source_has_multiple(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "t1": Track(id="t1", title="江南", artist_id="a1", artist_name="林俊杰", lx_entries=[
                    {"source": "kw", "songmid": "bad_mid", "types": [{"type": "128k", "size": "3M"}], "playable": True},
                    {"source": "kw", "songmid": "good_mid", "types": [{"type": "128k", "size": "3M"}], "playable": True},
                ]),
            })
            _cfg, app = _make_real_app(Path(td), cat)
            try:
                app._note_entry_failure("t1", cat.get("t1").lx_entries[0])    # 标记第一条 kw 失败
                with mock.patch.object(pusher, "open_url", return_value={"url": "u", "opened": True}):
                    app.push([{"track_id": "t1", "recommend_source": "similar", "strategy_id": "s"}], play_later=False)
                self.assertEqual(app._exact_pushed["t1"][1]["songmid"], "good_mid")
            finally:
                app.store.close()

    def test_radio_waits_for_play_end_instead_of_false_replaced_after_20s(self):
        """回归：歌播完超过 20s 洛雪立刻切下一首，_radio_wait 应在确认窗口内等 play_end，不能误判 replaced 停机。"""
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "t1": Track(id="t1", title="歌1", artist_id="a1", artist_name="甲", duration=30, lx_entries=[
                    {"source": "wy", "songmid": "1", "types": [{"type": "128k", "size": "2M"}], "playable": True}]),
            })
            _cfg, app = _make_real_app(Path(td), cat)
            app.cfg = app.cfg.override("lx.sample_seconds", 0.5)
            try:
                class FakeCol:
                    latest = {"name": "歌1", "singer": "甲", "status": "playing", "duration": 30.0}

                app.collector = FakeCol()
                app.radio.update(on=True, current="t1")

                # 模拟已播放 >20s 后洛雪自然切歌：0.1s 播放器已显示下一首，0.4s 后 Collector 送达 play_end
                def sim():
                    time.sleep(0.15)
                    app.collector.latest = {"name": "列表下一首", "singer": "乙", "status": "playing", "duration": 200.0}
                    time.sleep(0.35)
                    app.ingest([{"event_id": "rad:play_end", "type": "play_end", "play_id": "rad", "ts": time.time(),
                                 "track_id": "t1", "duration": 30.0, "listened": 29.0, "wall": 30.0, "end_reason": "ended"}])

                threading.Thread(target=sim, daemon=True).start()
                # 通过补丁让 pushed_at 看似 25 秒前（进入 >20s 分支）
                real_time = time.time
                base = real_time()
                calls = {"n": 0}

                def shifted_time():
                    calls["n"] += 1
                    return base - 25.0 if calls["n"] == 1 else real_time()

                with mock.patch.object(server.time, "time", side_effect=shifted_time):
                    outcome = app._radio_wait(cat.get("t1"))
                self.assertEqual(outcome, "done")
            finally:
                app.store.close()

    def test_collector_switch_tick_wakes_immediately(self):
        """切歌防抖后唤醒采样线程，无需等满长 sample_seconds。"""
        cfg = Config.load().override("lx.sample_seconds", 10.0).override("lx.switch_settle_delay_seconds", 0.08)
        seen = []
        col = Collector(cfg, PlayTracker(cfg, resolver=lambda t, s: (f"x:{t}", None)), seen.extend, "127.0.0.1", 1)
        col.running = True
        with col.lock:
            col.latest = {"status": "playing", "name": "歌A", "singer": "甲", "duration": 200.0, "progress": 195.0}
        col.tick(now=1000.0)
        t = threading.Thread(target=col._tick_loop, daemon=True)
        t.start()
        try:
            with col.lock:
                col.latest = {"status": "playing", "name": "歌B", "singer": "乙", "duration": 180.0, "progress": 1.0}
            t0 = time.time()
            col._schedule_switch_tick()
            deadline = time.time() + 2.0
            while not any(e.get("type") == "play_end" for e in seen) and time.time() < deadline:
                time.sleep(0.03)
            self.assertTrue(any(e.get("type") == "play_end" for e in seen))
            self.assertLess(time.time() - t0, 1.5)
        finally:
            col.stop()


class Phase2DiscoverAndNonBlockingJobs(unittest.TestCase):
    def test_discover_dedups_traditional_vs_simplified_and_supports_scopes_and_multiseed(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({
                "x:不为谁而作的歌|林俊杰": Track(id="x:不为谁而作的歌|林俊杰", title="不为谁而作的歌",
                                        artist_id="artist:林俊杰", artist_name="林俊杰", origin="library",
                                        lx_entries=[{"source": "wy", "songmid": "1", "types": [{"type": "128k"}], "playable": True}]),
                "x:爱爱爱|方大同": Track(id="x:爱爱爱|方大同", title="爱爱爱",
                                     artist_id="artist:方大同", artist_name="方大同", origin="library",
                                     lx_entries=[{"source": "wy", "songmid": "2", "types": [{"type": "128k"}], "playable": True}]),
            })
            _cfg, app = _make_real_app(Path(td), cat)

            fake_itunes_rows = {
                "林俊杰": [
                    {"trackName": "不為誰而作的歌", "artistName": "林俊傑", "collectionName": "和自己對話",
                     "primaryGenreName": "華語流行樂", "releaseDate": "2015-12-25", "trackTimeMillis": 265000},
                    {"trackName": "修煉愛情", "artistName": "林俊傑", "collectionName": "因你而在",
                     "primaryGenreName": "華語流行樂", "releaseDate": "2013-03-13", "trackTimeMillis": 287000},
                    {"trackName": "修煉愛情 (伴奏)", "artistName": "林俊傑", "collectionName": "单曲",
                     "primaryGenreName": "華語流行樂", "releaseDate": "2013-03-13", "trackTimeMillis": 287000},
                ],
                "周杰伦": [
                    {"trackName": "擱淺", "artistName": "周杰倫", "collectionName": "七里香",
                     "primaryGenreName": "華語流行樂", "releaseDate": "2004-08-03", "trackTimeMillis": 238000},
                    {"trackName": "晴天", "artistName": "周杰倫", "collectionName": "葉惠美",
                     "primaryGenreName": "華語流行樂", "releaseDate": "2003-07-31", "trackTimeMillis": 269000},
                ],
                "陶喆": [
                    {"trackName": "普通朋友", "artistName": "陶喆", "collectionName": "I'm OK",
                     "primaryGenreName": "R&B/靈魂樂", "releaseDate": "1999-12-11", "trackTimeMillis": 254000},
                    {"trackName": "愛我還是他", "artistName": "陶喆", "collectionName": "太平盛世",
                     "primaryGenreName": "華語流行樂", "releaseDate": "2005-01-21", "trackTimeMillis": 292000},
                ],
            }

            class FakeITunes:
                def search_artist_songs(self, artist, limit=25):
                    return fake_itunes_rows.get(artist, [])

            try:
                with mock.patch.object(discover, "ITunesClient", lambda *_a, **_k: FakeITunes()):
                    stats = app.discover_tracks(max_tracks=20)
                self.assertEqual(stats["added_tracks"], 5)                    # 繁体重复的“不為誰而作的歌”与伴奏均被过滤
                self.assertEqual(stats["skipped_existing"], 1)
                self.assertEqual(stats["total_discover"], 5)
                self.assertEqual(stats["total_library"], 2)
                # 繁体标题已转简体并补齐分类
                self.assertIsNotNone(app.catalog.lookup_key("修炼爱情", "林俊杰"))
                self.assertIsNotNone(app.catalog.lookup_key("搁浅", "周杰伦"))
                self.assertEqual(app.catalog.lookup_key("爱爱爱", "方大同").genre, "R&B/灵魂")

                # scope=discover 只出库外新歌，不混入已有曲库
                disc_rows, _note = app.recommend("personalized", None, 10, scope="discover")
                self.assertTrue(disc_rows)
                self.assertTrue(all(r["origin"] == "discover" for r in disc_rows))

                # scope=library 只出曲库内可精确播放的歌
                lib_rows, _note = app.recommend("personalized", None, 10, scope="library")
                self.assertTrue(lib_rows)
                self.assertTrue(all(r["origin"] == "library" for r in lib_rows))

                # 多种子相似推荐：排除全部种子且融合两首特征
                ms_rows, _note = app.recommend("similar", None, 5,
                                               seed_ids=["x:不为谁而作的歌|林俊杰", "x:爱爱爱|方大同"], scope="discover")
                self.assertEqual(len(ms_rows), 5)
                self.assertNotIn("x:不为谁而作的歌|林俊杰", [r["track_id"] for r in ms_rows])
                self.assertNotIn("x:爱爱爱|方大同", [r["track_id"] for r in ms_rows])
            finally:
                app.store.close()

    def test_enrich_tags_does_not_hold_lock_during_network_io(self):
        """回归：enrich_tags 曾持 self.lock 做网络请求，阻塞整个 HTTP 服务。"""
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({"t1": Track(id="t1", title="江南", artist_id="a1", artist_name="林俊杰")})
            _cfg, app = _make_real_app(Path(td), cat)
            entered = threading.Event()
            release = threading.Event()

            def slow_enrich(snapshot, _cache):
                entered.set()
                release.wait(timeout=5.0)
                snapshot.get("t1").tags.append("mandopop")
                return {"artists": 1, "found": 1, "tracks_tagged": 1, "tags_added": 1, "unfound": [], "errors": []}

            try:
                with mock.patch.object(enrich, "enrich_catalog", side_effect=slow_enrich):
                    app.start_job("enrich", lambda cb: app.enrich_tags(offline=True, on_progress=cb))
                    self.assertTrue(entered.wait(timeout=3.0))
                    # 慢网络请求进行期间，获取 self.lock 与 status() 必须瞬间不阻塞
                    t0 = time.time()
                    acquired = app.lock.acquire(timeout=0.5)
                    self.assertTrue(acquired, "enrich_tags 网络等待期间不应持有 self.lock")
                    app.lock.release()
                    self.assertLess(time.time() - t0, 0.3)
                    release.set()
                    deadline = time.time() + 3.0
                    while app.jobs["enrich"]["running"] and time.time() < deadline:
                        time.sleep(0.05)
                self.assertFalse(app.jobs["enrich"]["running"])
                self.assertIn("mandopop", app.catalog.get("t1").tags)
            finally:
                release.set()
                app.store.close()


class Phase3StreamWatchersAndService(unittest.TestCase):
    def test_sse_stream_endpoint_pushes_status_json(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Catalog({"t1": Track(id="t1", title="江南", artist_id="a1", artist_name="林俊杰", origin="library")})
            _cfg, app = _make_real_app(Path(td), cat)
            with mock.patch.object(server.openapi, "probe", return_value=(False, "离线")):
                httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
                port = httpd.server_address[1]
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/api/stream")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
                    ev_line = resp.readline().decode("utf-8").strip()
                    data_line = resp.readline().decode("utf-8").strip()
                    self.assertEqual(ev_line, "event: status")
                    self.assertTrue(data_line.startswith("data: "))
                    payload = json.loads(data_line[6:])
                    self.assertIn("library", payload)
                    self.assertIn("source_health", payload)
                    self.assertIn("jobs", payload)
                    conn.close()
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    app.store.close()

    def test_idle_and_library_watchers(self):
        events = []
        values = iter([100.0, 650.0, 10.0])
        iw = watchers.IdleWatcher(lambda active, ttl: events.append((active, ttl)),
                                  threshold_seconds=600.0, interval_seconds=30.0, reader=lambda: next(values))
        iw.step()
        iw.step()
        iw.step()
        self.assertEqual([(a, t > 0) for a, t in events], [(True, True), (False, True)])

        synced = []
        fps = iter([("v1",), ("v1",), ("v2",)])
        lw = watchers.LibrarySyncWatcher(lambda: synced.append(1), fingerprint_fn=lambda _p: next(fps))
        lw._last_fp = next(fps)
        self.assertFalse(lw.check_once())
        self.assertTrue(lw.check_once())
        self.assertEqual((len(synced), lw.sync_count), (1, 1))

    def test_service_render_plist_structure(self):
        cfg = Config.load().override("paths.data_dir", "/tmp/lxrec-d")
        plist = service.render_plist(cfg, port=23340, python_bin="/usr/bin/python3", project_root=ROOT)
        self.assertEqual(plist["Label"], service.LABEL)
        self.assertTrue(plist["RunAtLoad"])
        self.assertIn("-u", plist["ProgramArguments"])
        self.assertIn("serve", plist["ProgramArguments"])
        self.assertTrue(plist["StandardOutPath"].endswith("serve.log"))
        self.assertEqual(plist["EnvironmentVariables"]["PYTHONUNBUFFERED"], "1")

    def test_service_stage_runtime_copies_code_and_preserves_newer_db(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src_data = td_p / "src_data"
            src_data.mkdir()
            (src_data / "lxrec.db").write_bytes(b"old-db")
            (src_data / "runtime_catalog.json").write_text('{"meta":{},"tracks":[]}', encoding="utf-8")
            dst = td_p / "staged"
            (dst / "data").mkdir(parents=True)
            (dst / "data" / "lxrec.db").write_bytes(b"newer-live-db")
            # 确保 staged 里的 lxrec.db 时间戳更新
            import os
            future = time.time() + 60
            os.utime(dst / "data" / "lxrec.db", (future, future))
            cfg = Config.load().override("paths.data_dir", str(src_data))
            service.stage_runtime(cfg, ROOT, dst)
            self.assertTrue((dst / "src" / "lxrec" / "cli.py").exists())
            self.assertTrue((dst / "config" / "default.json").exists())
            self.assertEqual((dst / "data" / "lxrec.db").read_bytes(), b"newer-live-db")
            self.assertTrue((dst / "data" / "runtime_catalog.json").exists())


if __name__ == "__main__":
    unittest.main()
