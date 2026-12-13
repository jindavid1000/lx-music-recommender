"""标签补全（MusicBrainz / Wikidata）、音频向量流水线里不依赖 torch 的部分：CDP 帧编解码、流式取音频与解码、
零样本标签的选取逻辑、真实模式下音频层的装配。CLAP 模型本身只在 .venv-audio 里跑，这里不加载。"""
import io
import json
import math
import socket
import struct
import sys
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec.catalog import Catalog, Track  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec import server  # noqa: E402
from lxrec.lx import cdp, enrich  # noqa: E402
from lxrec.lx import audio_capture, audio_features, embed_audio, lyrics  # noqa: E402
from lxrec.lx.clap_embed import PROMPT_GROUPS, select_tags, softmax, strip_audio_tags, vocal_tag  # noqa: E402


# ---------------------------------------------------------------- CDP 帧编解码
class Frames(unittest.TestCase):
    def test_round_trip_small_medium_large(self):
        for size in (0, 5, 125, 126, 70000):
            payload = bytes((i * 7) % 256 for i in range(size))
            frames = list(cdp.decode_frames(cdp.encode_frame(payload) + b"trailing-garbage-that-is-not-a-frame"))
            self.assertEqual(len(frames), 1, size)
            opcode, got, consumed, fin = frames[0]
            self.assertEqual((opcode, got, fin), (0x1, payload, True), size)
            self.assertEqual(consumed, len(cdp.encode_frame(payload)))

    def test_incomplete_frame_is_left_for_later(self):
        frame = cdp.encode_frame(b"hello")
        self.assertEqual(list(cdp.decode_frames(frame[:-1])), [])          # 差一个字节：解不出
        self.assertEqual(list(cdp.decode_frames(frame))[0][1], b"hello")

    def test_fragmented_message(self):
        first = bytes([0x01, 0x02]) + b"he"                              # FIN=0 文本帧
        second = bytes([0x80, 0x03]) + b"llo"                             # FIN=1 续帧
        frames = list(cdp.decode_frames(first + second))
        self.assertEqual([(o, p, f) for o, p, _c, f in frames], [(0x1, b"he", False), (0x0, b"llo", True)])

    def test_media_url_filter(self):
        self.assertTrue(cdp.is_media_url("http://a/b.mp3?bitrate$128&format$mp3"))
        self.assertTrue(cdp.is_media_url("https://x/y.M4A"))
        self.assertFalse(cdp.is_media_url("http://a/cover.jpg"))
        self.assertFalse(cdp.is_media_url(""))


# ---------------------------------------------------------------- 流式取音频 + 解码
def sine_wav(seconds=2.0, rate=48000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * t / rate))) for t in range(int(rate * seconds))))
    return buf.getvalue()


class _RangeHandler(BaseHTTPRequestHandler):
    data = sine_wav(2.0)

    def log_message(self, *_args):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        lo, hi = 0, len(self.data) - 1
        if rng:
            lo, hi = (int(x) for x in rng.split("=")[1].split("-"))
            hi = min(hi, len(self.data) - 1)
        body = self.data[lo:hi + 1]
        self.send_response(206 if rng else 200)
        if rng:
            self.send_header("Content-Range", f"bytes {lo}-{hi}/{len(self.data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class AudioCapture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}/song.wav"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.server_close = cls.httpd.server_close()

    def test_stream_reads_a_range_and_reports_total(self):
        data, total = audio_capture.stream_audio(self.url, 1000)
        self.assertEqual(len(data), 1000)
        self.assertEqual(total, len(_RangeHandler.data))
        self.assertEqual(data[:4], b"RIFF")

    def test_decode_pcm_with_ffmpeg(self):
        if not audio_capture.ffmpeg_available():
            self.skipTest("没有 ffmpeg")
        pcm = audio_capture.decode_pcm(_RangeHandler.data, seconds=1.0, start=0.5)
        samples = struct.unpack("<%df" % (len(pcm) // 4), pcm)
        self.assertEqual(len(samples), 48000)                            # 1 秒
        self.assertTrue(0.05 < max(abs(s) for s in samples) < 0.3)        # 8000/32768 的正弦
        self.assertGreater(sum(abs(s) for s in samples[:480]), 50)             # 0.24 幅度的 440Hz 正弦 10ms 的绝对值和 ≈ 75


# ---------------------------------------------------------------- 零样本标签的选取
class ZeroShotTags(unittest.TestCase):
    def test_softmax_normalises(self):
        self.assertAlmostEqual(sum(softmax([0.1, 0.2, 0.3])), 1.0)

    def test_only_the_clear_leader_is_kept_per_group(self):
        # 真机曲线：《十年》编曲组 0.126 / 0.103 / 0.093 —— 都低于下限且不分伯仲，不该贴标签
        groups = [("情绪", {"伤感": "sad", "欢快": "happy", "舒缓": "calm"}, 0.15, 1)]
        self.assertEqual(select_tags({"情绪": {"伤感": 0.28, "欢快": 0.226, "舒缓": 0.18}}, groups=groups), ["情绪:伤感"])
        self.assertEqual(select_tags({"情绪": {"伤感": 0.28, "欢快": 0.27, "舒缓": 0.18}}, groups=groups), [])        # 领先不够：不贴
        self.assertEqual(select_tags({"情绪": {"伤感": 0.126, "欢快": 0.103, "舒缓": 0.09}}, groups=groups), [])     # 太低：不贴
        self.assertEqual(select_tags({"情绪": {"欢快": 0.10, "舒缓": -0.5}}, groups=groups), [])                       # 只有一个候选但低于下限

    def test_prompt_groups_are_well_formed(self):
        for group, prompts, min_cos, max_tags in PROMPT_GROUPS:
            self.assertTrue(prompts and 0 < min_cos < 1 and 1 <= max_tags <= 3, group)
            self.assertEqual(len(set(prompts.values())), len(prompts))     # 提示词不重复
        self.assertEqual([g for g, *_ in PROMPT_GROUPS], ["情绪", "人声", "编曲"])

    def test_audio_only_decides_instrumental(self):
        # 男女声不由音频判（真机上《冻结》被判成女声、《我很想爱他》被判成纯音乐）；只在高置信时判纯音乐
        self.assertIsNone(vocal_tag({"男声": 0.30, "女声": 0.10, "纯音乐": 0.05, "合唱": 0.0}))
        self.assertIsNone(vocal_tag({"男声": 0.10, "女声": 0.11, "纯音乐": 0.05, "合唱": 0.0}))
        self.assertEqual(vocal_tag({"男声": 0.02, "女声": 0.00, "纯音乐": 0.20, "合唱": -0.1}), "人声:纯音乐")
        self.assertIsNone(vocal_tag({"男声": 0.087, "女声": 0.03, "纯音乐": 0.09, "合唱": 0.0}))     # 要 ≥ 0.9：拿不准就不标
        self.assertIsNone(vocal_tag({"男声": 0.08, "女声": 0.00, "纯音乐": 0.12, "合唱": -0.1}))   # 只领先 0.04：人声稀疏的段落常被当成器乐，不标
        self.assertIsNone(vocal_tag({}))
        self.assertEqual(select_tags({"人声": {"男声": 0.30, "女声": 0.10, "纯音乐": 0.05, "合唱": 0.0}}), [])   # 不会被贴上男声


# ---------------------------------------------------------------- 节奏 / 能量 / 歌词情绪
class ContentProfile(unittest.TestCase):
    def test_tempo_and_energy_bands(self):
        self.assertEqual(audio_features.band_tag(66, audio_features.TEMPO_BANDS), "节奏:慢歌")
        self.assertEqual(audio_features.band_tag(95, audio_features.TEMPO_BANDS), "节奏:中速")
        self.assertEqual(audio_features.band_tag(150, audio_features.TEMPO_BANDS), "节奏:快歌")
        self.assertEqual(audio_features.band_tag(-20, audio_features.ENERGY_BANDS), "能量:安静")
        self.assertEqual(audio_features.band_tag(-13, audio_features.ENERGY_BANDS), "能量:适中")
        self.assertEqual(audio_features.band_tag(-6, audio_features.ENERGY_BANDS), "能量:强烈")

    def test_windows_avoid_the_intro_and_cover_the_middle(self):
        self.assertEqual(embed_audio.analysis_windows(30, 15), [15, 45])

    def test_default_writes_only_the_vector(self):
        cfg = Config.load()                                       # 默认：三类推断标签都关
        prof = {"vector": [0.1, 0.2], "tags": ["情绪:伤感"]}
        feats = {"bpm": 61.8, "energy_db": -15.0, "tags": ["节奏:慢歌"]}
        got = embed_audio.collect_profile(cfg, prof, feats, ["歌词情绪:甜蜜"])
        self.assertEqual(got, {"tags": [], "bpm": None, "energy_db": None})     # 《十年》不再被标成“歌词情绪:甜蜜”
        on = (cfg.override("lx.tags_from_clap", True).override("lx.tags_from_audio_features", True)
                .override("lx.tags_from_lyrics", True))
        got = embed_audio.collect_profile(on, prof, feats, ["歌词情绪:甜蜜", "情绪:伤感"])
        self.assertEqual(got, {"tags": ["节奏:慢歌", "情绪:伤感", "歌词情绪:甜蜜"], "bpm": 61.8, "energy_db": -15.0})

    def test_profile_tags(self):
        self.assertEqual(embed_audio.profile_tags({"bpm": 61.8, "energy_db": -15.7}), ["节奏:慢歌", "能量:适中"])
        self.assertEqual(embed_audio.profile_tags({"bpm": None, "energy_db": None}), [])

    def test_lyrics_mood_tags(self):
        sad = "[00:01.00]眼泪\n[00:05.00]你说再见 我心碎\n[00:09.00]回忆是痛的 哭了\n[ti:歌]"
        self.assertEqual(lyrics.mood_tags(sad), ["歌词情绪:伤感"])
        sweet = "爱你 拥抱 幸福 甜 心动 亲吻"
        self.assertEqual(lyrics.mood_tags(sweet), ["歌词情绪:甜蜜"])
        self.assertEqual(lyrics.mood_tags("眼泪" * 20), [])                       # 同一个词重复二十遍：只算 2 次
        self.assertEqual(lyrics.mood_tags("眼泪 心碎 寂寞 孤独 拥抱 亲吻 心动"), ["歌词情绪:伤感"])  # 4:3 领先才贴，且只贴一个
        self.assertEqual(lyrics.mood_tags("眼泪 心碎 寂寞 拥抱 亲吻 心动"), [])   # 3:3 分不清：不贴
        self.assertEqual(lyrics.mood_tags("啦啦啦啦"), [])                      # 没命中：不硬贴标签
        self.assertEqual(lyrics.mood_tags(""), [])
        self.assertEqual(lyrics.strip_lrc("[ar:谁]\n[00:01.00]你好\n"), "你好")          # 元数据行整行去掉，时间戳去掉




# ---------------------------------------------------------------- 标签补全
class FakeMB:
    def __init__(self, table, genres=("mandopop", "ballad")):
        self.table, self.calls, self.genres = table, [], list(genres)

    def search_artist(self, name):
        self.calls.append(name)
        hit = self.table.get(name)
        return {"mbid": hit["mbid"], "name": name, "country": "SG", "type": "Person"} if hit else None

    def artist(self, mbid):
        return {"tags": {"mandopop": 3, "ballad": 1}, "genres": self.genres, "begin": "2003", "end": "", "gender": "Male"}

    def release_groups(self, mbid):
        return [{"title": "第二天堂", "norm": enrich.norm_album("第二天堂"), "primary": "Album", "secondary": [], "year": 2004},
                {"title": "JJ20", "norm": enrich.norm_album("JJ20"), "primary": "Album", "secondary": ["Live"], "year": 2025},
                {"title": "江南", "norm": enrich.norm_album("江南"), "primary": "Single", "secondary": [], "year": 2003}]


class FakeWD:
    def find_qid(self, name, mbid):
        return "Q1"

    def music_facts(self, qid):
        # 真机上 Wikidata 给林俊杰的流派就是这两条（“中国摇滚乐”是它的数据错误）
        return {"genres": ["华语流行音乐", "中国摇滚乐"], "instruments": ["钢琴"], "occupations": ["歌手", "演员"]}


class Enrich(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config.load().override("paths.data_dir", str(self.tmp)).override("paths.output_dir", str(self.tmp / "out"))

    def test_album_tags_by_exact_and_prefix_match_and_decade(self):
        rgs = FakeMB({}).release_groups("x")
        self.assertEqual(enrich.album_tags("第二天堂", rgs), ["专辑", "年代:00年代"])
        self.assertEqual(enrich.album_tags("第二天堂 (Deluxe)", rgs), ["专辑", "年代:00年代"])     # 后缀不同也算
        self.assertEqual(enrich.album_tags("JJ20", rgs), ["专辑", "现场", "年代:20年代"])
        self.assertEqual(enrich.album_tags("没这张专辑", rgs), [])
        self.assertEqual(enrich.decade_tag(1998), "年代:90年代")
        self.assertIsNone(enrich.decade_tag(0))

    def test_cache_writes_and_offline_only_reads(self):
        path = self.tmp / "cache.json"
        cache = enrich.MetaCache(path)
        self.assertEqual(cache.get("k", lambda: {"v": 1}), {"v": 1})
        self.assertEqual((cache.hits, cache.misses), (0, 1))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"k": {"v": 1}})
        offline = enrich.MetaCache(path, offline=True)
        self.assertEqual(offline.get("k", lambda: None), {"v": 1})
        with self.assertRaises(enrich.Offline):
            offline.get("other", lambda: None)

    def test_enrich_catalog_tags_tracks_and_handles_collabs(self):
        cat = Catalog({"t1": Track(id="t1", title="江南", artist_id="a", artist_name="林俊杰", album="第二天堂"),
                       "t2": Track(id="t2", title="小酒窝", artist_id="b", artist_name="林俊杰、蔡卓妍", album=""),
                       "t3": Track(id="t3", title="x", artist_id="c", artist_name="查无此人", album="")})
        mb = FakeMB({"林俊杰": {"mbid": "e5d8"}, "林俊杰、蔡卓妍": {"mbid": "col"}})
        cache = enrich.MetaCache(None)
        with mock.patch.object(enrich, "MusicBrainz", lambda _c: mb), mock.patch.object(enrich, "Wikidata", lambda _c: FakeWD()):
            stats = enrich.enrich_catalog(cat, cache)
        self.assertEqual((stats["artists"], stats["found"]), (3, 2))
        self.assertEqual(stats["unfound"], ["查无此人"])
        self.assertEqual(cat.get("t1").artist_mbid, "e5d8")
        for tag in ("mandopop", "ballad", "专辑", "年代:00年代"):
            self.assertIn(tag, cat.get("t1").tags)
        self.assertNotIn("华语流行音乐", cat.get("t1").tags)                # MusicBrainz 已有流派：不采信 Wikidata 的
        self.assertIn("乐器:钢琴", cat.get("t1").tags)                      # 乐器 / 职业来自 Wikidata
        self.assertIn("人声:男声", cat.get("t1").tags)                      # 人声来自 MusicBrainz 的艺人性别
        self.assertNotIn("演员", cat.get("t1").tags)                      # 职业“演员”不是音乐标签
        self.assertEqual(cat.get("t2").artist_mbid, "col")                 # 整体找不到才拆开；这里整体能找到
        self.assertEqual(mb.calls.count("林俊杰"), 1)
        self.assertNotIn("mandopop", cat.get("t3").tags)

    def test_wikidata_genres_only_fill_in_when_musicbrainz_has_none(self):
        # Wikidata 给林俊杰标了“中国摇滚乐”：MusicBrainz 有流派时不采信 Wikidata 的流派
        cat = Catalog({"t1": Track(id="t1", title="x", artist_id="a", artist_name="林俊杰", album="")})
        with mock.patch.object(enrich, "MusicBrainz", lambda _c: FakeMB({"林俊杰": {"mbid": "e5d8"}})), \
                mock.patch.object(enrich, "Wikidata", lambda _c: FakeWD()):
            enrich.enrich_catalog(cat, enrich.MetaCache(None))
        self.assertNotIn("华语流行音乐", cat.get("t1").tags)                # 真机：WD 给林俊杰的流派是“中国摇滚乐”这条错标签；这里用假数据验证“MB 有流派就不采信 WD”的规则
        with mock.patch.object(enrich, "MusicBrainz", lambda _c: FakeMB({"林俊杰": {"mbid": "e5d8"}}, genres=())), \
                mock.patch.object(enrich, "Wikidata", lambda _c: FakeWD()):
            enrich.enrich_catalog(cat, enrich.MetaCache(None))
        self.assertEqual(cat.get("t1").auto_tags.count("华语流行音乐"), 1)    # MB 没有流派：才用 WD 的，且受管标签整体替换而不是累加
        self.assertIn("华语流行音乐", cat.get("t1").tags)
        self.assertIn("中国摇滚乐", cat.get("t1").auto_tags)              # 规则是“MB 没有流派时才整体采信 WD”，不逐条审核 WD

    def test_managed_tags_are_replaced_on_rerun(self):
        # auto_tags 机制之前的旧运行：没登记 auto_tags，但 Wikidata 的流派名仍在受管词表里 → 一样清掉
        cat = Catalog({"t1": Track(id="t1", title="x", artist_id="a", artist_name="林俊杰", album="",
                                  tags=["情绪:伤感", "中国摇滚乐", "华语流行音乐"], auto_tags=[])})
        with mock.patch.object(enrich, "MusicBrainz", lambda _c: FakeMB({"林俊杰": {"mbid": "e5d8"}})), \
                mock.patch.object(enrich, "Wikidata", lambda _c: FakeWD()):
            enrich.enrich_catalog(cat, enrich.MetaCache(None))
        self.assertNotIn("中国摇滚乐", cat.get("t1").tags)                  # 上一次的错误受管标签被清掉
        self.assertNotIn("华语流行音乐", cat.get("t1").tags)                # 旧的 WD 流派同样清掉（MB 已有流派，不再补）
        self.assertIn("情绪:伤感", cat.get("t1").tags)                      # 非受管标签（音频 / 歌词）保留
        self.assertIn("mandopop", cat.get("t1").auto_tags)
        cat.get("t1").auto_tags = ["过时的标签"]
        cat.get("t1").tags.append("过时的标签")
        with mock.patch.object(enrich, "MusicBrainz", lambda _c: FakeMB({"林俊杰": {"mbid": "e5d8"}})), \
                mock.patch.object(enrich, "Wikidata", lambda _c: FakeWD()):
            enrich.enrich_catalog(cat, enrich.MetaCache(None))
        self.assertNotIn("过时的标签", cat.get("t1").tags)                  # 登记过的受管标签同样整体替换

    def test_enrich_catalog_reports_offline_without_cache(self):
        cache = enrich.MetaCache(None, offline=True)
        cat = Catalog({"t1": Track(id="t1", title="x", artist_id="a", artist_name="谁", album="")})
        stats = enrich.enrich_catalog(cat, cache)
        self.assertEqual(stats["found"], 0)
        self.assertEqual(len(stats["errors"]), 1)

    def test_http_get_retries_on_503_then_succeeds(self):
        state = {"n": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                state["n"] += 1
                if state["n"] < 3:
                    self.send_response(503)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    return
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(enrich.time, "sleep") as slept:        # 不真的等
                self.assertEqual(enrich.http_get_json(f"http://127.0.0.1:{httpd.server_address[1]}/x"), {"ok": True})
            self.assertEqual(slept.call_count, 2)
        finally:
            httpd.shutdown()
            httpd.server_close()


# ---------------------------------------------------------------- 真实模式下的音频层装配
class RealModeAudioLayer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = (Config.load().override("paths.data_dir", str(self.tmp)).override("paths.output_dir", str(self.tmp / "out"))
                    .override("rec.tag_artist_fallback", True))
        cat = Catalog({"t1": Track(id="t1", title="a", artist_id="x", artist_name="X", tags=["mandopop"]),
                       "t2": Track(id="t2", title="b", artist_id="x", artist_name="X", tags=["mandopop"]),
                       "t3": Track(id="t3", title="c", artist_id="x", artist_name="X", tags=["mandopop"])})
        cat.save(self.cfg.path("paths.data_dir") / "runtime_catalog.json")

    def make_app(self):
        app = server.App(self.cfg, demo=False)
        self.addCleanup(app.store.close)
        return app

    def test_audio_tags_are_replaced_not_accumulated(self):
        app = self.make_app()
        t1 = app.catalog.get("t1")
        t1.tags += ["情绪:怀旧", "风格:R&B", "节奏:快歌", "歌词情绪:伤感", "人声:纯音乐", "人声:男声", "专辑"]
        app.set_embedding("t1", [0.1] * 512, tags=["节奏:慢歌", "人声:男声", "歌词情绪:伤感"], bpm=61.8, energy_db=-15.0, save=False)
        self.assertIn("歌词情绪:伤感", t1.tags)                                # 上一轮也有这个标签：重算后仍要保留（真机上曾因去重顺序被丢掉）
        self.assertEqual(t1.tags, ["mandopop", "人声:男声", "专辑", "节奏:慢歌", "歌词情绪:伤感"])   # 上一轮的音频标签清掉，其它来源保留
        self.assertEqual((t1.bpm, t1.energy_db), (61.8, -15.0))

    def test_without_embeddings_audio_layer_has_zero_weight(self):
        app = self.make_app()
        self.assertEqual(app.engine.audio.provider, "tag-hash")
        self.assertEqual(app.cfg.get("rec.layer_weights.audio"), 0.0)          # 哈希特征不算音频层
        self.assertEqual(app.cfg.get("rec.layer_weights.tag"), 0.3)

    def test_runtime_embeddings_switch_on_the_audio_layer(self):
        emb = self.cfg.path("paths.runtime_embeddings_file")
        vec = [1.0] + [0.0] * 511
        emb.parent.mkdir(parents=True, exist_ok=True)
        emb.write_text(json.dumps({"t1": vec, "t2": vec, "t3": vec}), encoding="utf-8")
        app = self.make_app()
        self.assertEqual(app.engine.audio.provider, "clap")
        self.assertEqual(app.cfg.get("rec.layer_weights.audio"), 0.5)
        self.assertEqual(app.engine.audio.vector("t1")[0], 1.0)

    def test_set_embedding_persists_and_missing_tracks_get_zero_vectors(self):
        app = self.make_app()
        app.set_embedding("t1", [0.5] * 512, tags=["情绪:伤感"])
        self.assertEqual(app.engine.audio.provider, "clap")
        self.assertEqual(app.engine.audio.vector("t1"), app.engine.audio.vectors["t1"])
        self.assertIn("情绪:伤感", app.catalog.get("t1").tags)
        self.assertEqual(json.loads(app.runtime_embeddings_path.read_text(encoding="utf-8")).keys(), {"t1"})
        # 新向量进来后，其余歌在 CLAP 空间里是零向量（中性），而不是标签哈希
        app2 = self.make_app()
        self.assertEqual(app2.engine.audio.vector("t2"), [0.0] * 512)
        self.assertEqual(app2.cfg.get("rec.layer_weights.audio"), 0.0)      # 覆盖不足 3 首：音频层仍不占权重

    def test_enrich_tags_refreshes_hashed_features(self):
        app = self.make_app()
        before = list(app.engine.audio.vector("t1"))
        with mock.patch.object(enrich, "MetaCache", lambda *_a, **_k: mock.Mock(hits=1, misses=0)), \
                mock.patch.object(enrich, "enrich_catalog", lambda cat, _cache: cat.get("t1").tags.append("ballad") or
                                 {"artists": 1, "found": 1, "tracks_tagged": 1, "tags_added": 1, "unfound": [], "errors": []}):
            stats = app.enrich_tags()
        self.assertEqual(stats["found"], 1)
        self.assertIn("ballad", app.catalog.get("t1").tags)
        self.assertNotEqual(app.engine.audio.vector("t1"), before)           # 标签变了，哈希特征跟着变

    def test_is_playing_predicate(self):
        ok = embed_audio.is_playing("十年")
        self.assertTrue(ok({"name": "十年", "status": "playing"}))
        self.assertFalse(ok({"name": "十年", "status": "paused"}))
        self.assertFalse(ok({"name": "江南", "status": "playing"}))


if __name__ == "__main__":
    unittest.main()


class ManagedAudioTags(unittest.TestCase):
    def test_only_audio_tags_are_managed(self):
        old = ["情绪:怀旧", "风格:R&B", "编曲:R&B", "节奏:快歌", "歌词情绪:伤感", "人声:纯音乐", "人声:男声", "mandopop", "专辑"]
        self.assertEqual(strip_audio_tags(old), ["人声:男声", "mandopop", "专辑"])


class VocalsFromMetadata(unittest.TestCase):
    def test_vocals_from_artist_gender(self):
        genders = {"林俊杰": "Male", "蔡卓妍": "Female", "张梦羽": "", "周传雄": "male"}
        self.assertEqual(enrich.catalog_vocals("林俊杰", genders), "人声:男声")
        self.assertEqual(enrich.catalog_vocals("蔡卓妍", genders), "人声:女声")
        self.assertEqual(enrich.catalog_vocals("林俊杰、蔡卓妍", genders), "人声:对唱")
        self.assertEqual(enrich.catalog_vocals("林俊杰、张梦羽", genders), None)      # 有一方性别未知：不下结论
        self.assertEqual(enrich.catalog_vocals("林俊杰 / 蔡卓妍", genders), "人声:对唱")
        self.assertEqual(enrich.catalog_vocals("", genders), None)

    def test_duet_gets_vocal_tag_and_instrumental_audio_wins(self):
        cat = Catalog({
            "d": Track(id="d", title="duet", artist_id="a", artist_name="林俊杰、蔡卓妍", album=""),
            "i": Track(id="i", title="instr", artist_id="b", artist_name="林俊杰", album="", tags=["人声:纯音乐"]),
        })
        table = {"林俊杰": {"mbid": "jj"}, "林俊杰、蔡卓妍": {"mbid": "x"}, "蔡卓妍": {"mbid": "char"}}

        class MB(FakeMB):
            def artist(self, mbid):
                base = super().artist(mbid)
                base["gender"] = {"jj": "Male", "char": "Female"}.get(mbid, "")
                return base
        with mock.patch.object(enrich, "MusicBrainz", lambda _c: MB(table)), mock.patch.object(enrich, "Wikidata", lambda _c: FakeWD()):
            enrich.enrich_catalog(cat, enrich.MetaCache(None))
        self.assertIn("人声:对唱", cat.get("d").tags)                       # 对唱：两位艺人性别不同
        self.assertNotIn("人声:男声", cat.get("i").tags)                    # 音频已判定纯音乐：不被艺人性别覆盖
