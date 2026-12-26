"""server/web 一体化模式、无头解析适配、令牌鉴权与多用户隔离测试。全程不访问网络、不读写仓库 data/。"""
import http.client
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec import qr, remote, server  # noqa: E402
from lxrec.accounts import AccountStore  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.data import generator as G  # noqa: E402
from lxrec.lx import source_host  # noqa: E402
from lxrec.signals.store import EventStore, ScopedStore  # noqa: E402

TINY = {"n_tracks": 120, "n_artists": 40, "n_users": 40, "plays_min": 15, "plays_max": 30}


def _make_demo_app(mode="server", extra=None, tmp=None):
    tmp = Path(tmp or tempfile.mkdtemp(prefix="lxrec-web-test-"))
    cfg = (Config.load().override("paths.data_dir", str(tmp / "data"))
           .override("paths.output_dir", str(tmp / "out")))
    if extra:
        for k, v in extra.items():
            cfg = cfg.override(k, v)
    if mode:
        cfg = cfg.override("server.mode", mode)
    bundle = G.generate(cfg, TINY)
    train, _test, _ = G.split_interactions(bundle["interactions"], 0.2)
    with mock.patch.object(server.App, "_load_catalog", return_value=(bundle["catalog"], train, None)):
        app = server.App(cfg, demo=True)
    tracks = [t for t in bundle["catalog"].tracks.values() if t.tags]
    return app, cfg, tracks


class StoreMigrationAndScope(unittest.TestCase):
    def test_old_database_migrates_to_default_with_backup_and_user_scope(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "old.db"
            con = sqlite3.connect(str(db))
            con.executescript("""
                CREATE TABLE events (event_id TEXT PRIMARY KEY, ts REAL, type TEXT, track_id TEXT, play_id TEXT, payload TEXT);
                CREATE TABLE settled_plays (play_id TEXT PRIMARY KEY, event_id TEXT);
                CREATE TABLE pushes (key TEXT, track_id TEXT, payload TEXT, ts REAL);
                CREATE TABLE state (k TEXT PRIMARY KEY, v TEXT);
            """)
            con.execute("INSERT INTO events VALUES ('e1', 100.0, 'like', 't1', NULL, '{\"user_id\":\"default\"}')")
            con.execute("INSERT INTO settled_plays VALUES ('p1', 'e1')")
            con.execute("INSERT INTO pushes VALUES ('k1', 't1', '{\"ttl_days\":7,\"track_id\":\"t1\"}', ?)", (time.time(),))
            con.execute("INSERT INTO state VALUES ('mix', '{\"preset\":\"fresh\"}')")
            con.commit()
            con.close()
            store = EventStore(db)
            try:
                self.assertTrue((Path(td) / "old.db.pre-multiuser.bak").exists())
                rows = store.load_events(user_id="default")
                self.assertEqual([r["event_id"] for r in rows], ["e1"])
                self.assertEqual(rows[0]["user_id"], "default")
                self.assertEqual(store.load_events(user_id="alice"), [])
                self.assertEqual(store.find_push("k1", 7, user_id="default")["track_id"], "t1")
                self.assertIsNone(store.find_push("k1", 7, user_id="alice"))
                self.assertEqual(store.load_state("mix", "default")["preset"], "fresh")
                self.assertIsNone(store.load_state("mix", "alice"))
                # 模拟旧代码的读取方式（不指定 user_id / 列名读取）仍可读回默认用户数据
                self.assertEqual(len(store.load_events()), 1)
                self.assertEqual(store.load_state("mix")["preset"], "fresh")
            finally:
                store.close()

    def test_scoped_store_isolates_state_and_events_between_two_users(self):
        with tempfile.TemporaryDirectory() as td:
            inner = EventStore(Path(td) / "u.db")
            a = ScopedStore(inner, "alice")
            b = ScopedStore(inner, "bob")
            try:
                a.save_state("autodj", {"enabled": True, "scope": "discover"})
                b.save_state("autodj", {"enabled": False, "scope": "library"})
                self.assertEqual(a.load_state("autodj")["scope"], "discover")
                self.assertEqual(b.load_state("autodj")["scope"], "library")
                a.insert_events([{"event_id": "a1", "type": "like", "track_id": "t1", "ts": 1.0}])
                b.insert_events([{"event_id": "b1", "type": "dislike", "track_id": "t2", "ts": 2.0}])
                self.assertEqual([e["event_id"] for e in a.load_events()], ["a1"])
                self.assertEqual([e["event_id"] for e in b.load_events()], ["b1"])
                a.record_push([{"key": "k", "track_id": "t1", "strategy_id": "x"}])
                self.assertEqual(len(a.load_pushes()), 1)
                self.assertEqual(len(b.load_pushes()), 0)
            finally:
                inner.close()


class SourceHostScriptSources(unittest.TestCase):
    def test_fetch_script_url_caches_and_falls_back_to_stale_cache(self):
        import http.server
        hits = {"n": 0}
        body = b"/* @name TestSource @version 9.9 */\nconst { EVENT_NAMES, on, send } = globalThis.lx; ..."
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits["n"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *a):
                pass
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}/latest.js"
        with tempfile.TemporaryDirectory() as td:
            cfg = (Config.load().override("paths.data_dir", td).override("source.script", "")
                   .override("source.script_url", url).override("source.script_url_fallbacks", [])
                   .override("source.cache_file", "source_cache/test.js").override("source.cache_ttl_seconds", 3600))
            try:
                cache = source_host.fetch_script(cfg, force=True)
                self.assertEqual(cache.read_text("utf-8"), body.decode("utf-8"))
                self.assertTrue(cache.exists())
                self.assertEqual(hits["n"], 1)
                # TTL 内再次调用直接用缓存，不再请求网络
                self.assertEqual(source_host.fetch_script(cfg), cache)
                self.assertEqual(hits["n"], 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
            # 网络不可用但旧缓存同 URL：force 刷新失败也要回退到旧缓存
            cache2 = source_host.fetch_script(cfg, force=True)
            self.assertEqual(cache2.read_text("utf-8"), body.decode("utf-8"))
            # 换成另一个 URL 且无缓存可回退：必须明确报错，不静默用旧脚本
            cfg_other = cfg.override("source.script_url", url + "?v=2")
            with self.assertRaises(source_host.SourceHostError):
                source_host.fetch_script(cfg_other, force=True)

    def test_node_host_loads_gz_script_and_falls_back_across_sources(self):
        import shutil
        import socket
        import subprocess
        import urllib.parse
        import zlib
        node = shutil.which("node")
        if not node:
            self.skipTest("没有安装 node")
        fake = r"""
const { EVENT_NAMES, request, on, send } = globalThis.lx
on(EVENT_NAMES.request, async ({ action, source, info }) => {
  if (action === 'search') {
    if (source === 'kw') return [{ name: '晴天', singer: '周杰伦', id: '1', source: 'kw', interval: '00:00' }]
    throw new Error(source + ' search down')
  }
  if (action === 'musicUrl') {
    if (source === 'kw') return 'http://33000.example/a.mp3'
    throw new Error(source + ' url down')
  }
  throw new Error('unsupported ' + action)
})
send(EVENT_NAMES.inited, {
  sources: {
    wy: { name: 'wy', actions: ['search', 'musicUrl'] },
    kw: { name: 'kw', actions: ['search', 'musicUrl'] },
  },
})
"""
        packed = "gz_" + __import__("base64").b64encode(zlib.compress(fake.encode("utf-8"))).decode("ascii")
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "gz-source.js"
            script.write_text(packed, encoding="utf-8")
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            proc = subprocess.Popen([node, str(Path(__file__).resolve().parents[1] / "src" / "lxrec" / "lx" / "source_host.mjs"),
                                     "--port", str(port), "--script", str(script)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                base = f"http://127.0.0.1:{port}"
                health = None
                for _ in range(40):
                    try:
                        with urlopen(base + "/health", timeout=1) as r:
                            health = json.loads(r.read())
                        break
                    except Exception:
                        time.sleep(0.1)
                self.assertIsNotNone(health, "gz_ 脚本未能加载")
                self.assertTrue(health["inited"])
                self.assertIn("wy", health["sources"])
                q = urllib.parse.urlencode({"source": "wy", "q": "晴天", "limit": 2})
                with urlopen(base + "/search?" + q, timeout=5) as r:
                    res = json.loads(r.read())
                self.assertTrue(res["ok"])
                self.assertEqual(res["source"], "kw")           # wy 搜索失败 -> 自动降级 kw
                self.assertTrue(res["fallback"])
                self.assertTrue(any("wy:" in e for e in res["errors"]))
                q = urllib.parse.urlencode({"source": "wy", "id": "x1", "name": "晴天", "singer": "周杰伦"})
                with urlopen(base + "/resolve?" + q, timeout=5) as r:
                    res = json.loads(r.read())
                self.assertTrue(res["ok"])
                self.assertEqual(res["source"], "kw")            # wy 解析失败 -> 自动降级 kw
                self.assertEqual(res["url"], "http://33000.example/a.mp3")
                self.assertTrue(res["fallback"])
                self.assertTrue(any("wy:" in e for e in res["attempts"]))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()

    def test_cli_accepts_script_url_and_script_overrides(self):
        from lxrec.cli import build_parser
        parser = build_parser()
        args = parser.parse_args(["web", "--script-url", "https://example.com/x.js", "--port", "23345"])
        self.assertEqual(args.script_url, "https://example.com/x.js")
        self.assertEqual(args.port, 23345)
        args2 = parser.parse_args(["serve", "--script", "/tmp/a.js", "--refresh-script"])
        self.assertEqual(args2.script, "/tmp/a.js")
        self.assertTrue(args2.refresh_script)


class ServiceStagePreservesOnlineDb(unittest.TestCase):
    def test_stage_runtime_never_overwrites_existing_online_db(self):
        from lxrec.lx import service
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_data = root / "repo_data"
            src_data.mkdir()
            (src_data / "lxrec.db").write_bytes(b"repo-old-snapshot")
            dst = root / "runtime"
            (dst / "data").mkdir(parents=True)
            (dst / "data" / "lxrec.db").write_bytes(b"online-live-db")
            # 让仓库快照 mtime 比在线库新：旧实现会覆盖在线库
            future = time.time() + 999
            os.utime(src_data / "lxrec.db", (future, future))
            cfg = Config.load().override("paths.data_dir", str(src_data))
            service.stage_runtime(cfg, Path(__file__).resolve().parents[1], dst)
            self.assertEqual((dst / "data" / "lxrec.db").read_bytes(), b"online-live-db")


class AccountTokens(unittest.TestCase):
    def test_token_persisted_chmod_and_rotation_and_revoke(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Config.load().override("paths.data_dir", td)
            t1 = remote.ensure_token(cfg)
            self.assertTrue(t1 and len(t1) >= 24)
            self.assertEqual(remote.ensure_token(cfg), t1)          # 持久化：重复读取不变
            mode = stat.S_IMODE(os.stat(remote.token_path(cfg)).st_mode)
            self.assertEqual(mode, 0o600)
            acct = AccountStore(Path(td) / "a.db")
            try:
                acct.ensure_token_for("default", t1)
                self.assertEqual(acct.resolve_token(t1)["user_id"], "default")
                tok2 = acct.issue_token("default", label="phone")
                acct.create_user("alice", "Alice")
                ta = acct.issue_token("alice", label="laptop")
                self.assertEqual(acct.resolve_token(ta)["user_id"], "alice")
                self.assertTrue(acct.revoke_token(ta))
                self.assertIsNone(acct.resolve_token(ta))
                ta2 = acct.issue_token("alice", label="after")
                self.assertEqual(acct.resolve_token(ta2)["user_id"], "alice")
                acct.set_disabled("alice", True)
                self.assertIsNone(acct.resolve_token(ta2))       # 禁用用户后其所有令牌立即失效
                self.assertNotEqual(tok2, t1)
            finally:
                acct.close()

    def test_loopback_detection(self):
        self.assertTrue(remote.is_loopback("127.0.0.1"))
        self.assertTrue(remote.is_loopback("::1"))
        self.assertTrue(remote.is_loopback("::ffff:127.0.0.1"))
        self.assertFalse(remote.is_loopback("192.168.3.200"))
        self.assertFalse(remote.is_loopback("100.76.1.71"))
        self.assertFalse(remote.is_loopback("not-an-ip"))

    def test_access_urls_include_token_for_lan_only(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = (Config.load().override("paths.data_dir", td).override("server.host", "0.0.0.0")
                   .override("server.port", 23341))
            info = remote.access_urls(cfg, token="tok123", include_tailscale=False)
            self.assertEqual(info["local"], "http://127.0.0.1:23341")
            self.assertTrue(info["lan"])
            self.assertTrue(all("token=tok123" in u and ":23341" in u for u in info["lan"]))

    def test_qr_encoder_shape_and_terminal_render(self):
        text = "http://192.168.3.200:23341/?token=abcdefghijklmnopqrstuvwxyz123456"
        m = qr.encode(text)
        self.assertEqual(len(m), len(m[0]))
        self.assertIn(len(m), (21, 25, 29, 33, 37, 41))
        out = qr.terminal_qr(text)
        self.assertIn("\x1b[40m", out)
        self.assertIn("\x1b[47m", out)
        self.assertGreater(len(out.splitlines()), len(m))


class WebAdapterAndAutoDJ(unittest.TestCase):
    def tearDown(self):
        if getattr(self, "app", None) is not None:
            try:
                self.app.stop_watchers()
            except Exception:
                pass
            try:
                self.app.close()
            except Exception:
                pass

    def test_default_mode_is_lx_and_switches_to_web_adapter(self):
        lx_app, _cfg, _tracks = _make_demo_app(mode="lx")
        try:
            self.assertEqual(lx_app.mode, "lx")
            self.assertEqual(lx_app.adapter.name, "lx")
        finally:
            lx_app.close()
        self.app, _cfg, _tracks = _make_demo_app(mode="server")
        self.assertEqual(self.app.mode, "server")
        self.assertEqual(self.app.adapter.name, "server")
        with mock.patch.object(source_host, "health", return_value={"ok": True, "script": "t", "sources": {"kw": {}}}):
            st = self.app.player_state()
            self.assertEqual(st["mode"], "server")
            self.assertTrue(st["running"])
            self.assertEqual(st["state"]["status"], "stoped")

    def test_web_player_control_roundtrip(self):
        self.app, _cfg, _tracks = _make_demo_app(mode="server")
        app = self.app
        with mock.patch.object(source_host, "resolve", return_value={"ok": True, "url": "http://audio.local/a.mp3",
                                                                     "source": "kw", "item": {}}):
            app.adapter.push_rows([{"track_id": "x", "title": "晴天", "singer": "周杰伦", "duration": 200.0}],
                                  play_later=False)
            self.assertEqual(app.player_control("pause")["action"], "pause")
            self.assertEqual(app.adapter.player.status, "paused")
            app.player_control("play")
            self.assertEqual(app.adapter.player.status, "playing")
            app.player_control("seek", 42.5)
            self.assertEqual(app.adapter.player.progress, 42.5)
            app.player_control("volume", 30)
            self.assertAlmostEqual(app.adapter.player.public_state()["volume"], 0.30, places=3)
            app.player_control("mute", True)
            self.assertTrue(app.adapter.player.mute)
            with self.assertRaises(ValueError):
                app.player_control("volume", 120)

    def test_web_adapter_prequeue_then_ended_advances_and_reports_events(self):
        self.app, cfg, tracks = _make_demo_app(mode="server", extra={
            "autodj.enabled": True,
            "autodj.prequeue_on_start_seconds": 0.0,
            "autodj.prequeue_seconds": 0.5,
            "autodj.min_played_seconds": 0.0,
            "autodj.prequeue_ratio": 0.0,
        })
        app = self.app
        resolved = []

        def fake_resolve(cfg_, **kw):
            resolved.append(kw)
            return {"ok": True, "url": f"http://audio.local/{len(resolved)}.mp3", "source": "kw",
                    "item": {"name": kw.get("name"), "singer": kw.get("singer"), "interval": "03:20"}}

        with mock.patch.object(source_host, "resolve", side_effect=fake_resolve), \
                mock.patch.object(source_host, "health", return_value={"ok": True, "script": "t", "sources": {"kw": {}}}):
            app.set_collecting(True)
            app.autodj.ensure_queue()
            app.autodj.start()
            rows, _note, _meta = app.autodj.get_queue_view(limit=3)
            head = rows[0]
            res = app.push([{"track_id": head["track_id"], "recommend_source": head["recommend_source"],
                             "strategy_id": head["strategy_id"], "rank_position": 1}], play_later=False)
            self.assertTrue(res[0]["opened"])
            self.assertEqual(app.adapter.player.status, "playing")
            self.assertEqual(len(resolved), 1)                 # 立即播放会真实解析 URL
            # 上报播放进度（模拟网页播放器心跳）
            snap = app.adapter.player.snapshot()
            for prog in (1.0, 4.0, 8.0):
                app.adapter.report_client_state({
                    "event": "state", "status": "playing", "progress": prog, "duration": 200.0,
                    "volume": 70, "mute": False, "track_id": snap["track_id"], "name": snap["name"],
                    "singer": snap["singer"],
                })
                app.autodj.evaluate_once()
            # Auto-DJ 已静默预排下一首进后端待播队列（未解析 URL，省解析调用）
            self.assertGreaterEqual(len(app.adapter.player.queue), 1)
            self.assertEqual(app.adapter.player.queue[0]["url"], "")
            self.assertEqual(app.autodj.status()["phase"], "prequeued")
            before_resolve = len(resolved)
            # 自然播完：后端推进队首、解析 URL 并开始播放
            ended = app.adapter.report_client_state({
                "event": "ended", "status": "playing", "progress": 200.0, "duration": 200.0,
                "track_id": snap["track_id"], "name": snap["name"], "singer": snap["singer"],
            })
            st = ended["state"]
            self.assertEqual(st["status"], "playing")
            self.assertTrue(st["has_url"])
            self.assertNotEqual(st["play_id"], snap["play_id"])
            self.assertGreater(len(resolved), before_resolve)
            # 采集事件：上一首以 play_end 结算入库
            types = [e.get("type") for e in app.processor.pref.events]
            self.assertIn("play_end", types)
            # 手动下一首：队列为空时回退到推荐队首立即播放
            app.adapter.player.queue.clear()
            app.autodj.configure(enabled=True, limit=3)
            app.adapter.command("next")
            self.assertEqual(app.adapter.player.status, "playing")
            self.assertTrue(app.adapter.player.current is not None)


class AuthAndMultiUserHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.cfg, cls.tracks = _make_demo_app(mode="server")
        cls.app.ensure_default_token()
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.app))
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.default_token = remote.ensure_token(cls.cfg)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.close()

    def request(self, method, path, body=None, headers=None, port=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(f"http://127.0.0.1:{port or self.port}{path}", data=data, method=method,
                      headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_non_loopback_requires_valid_token_and_accepts_query_bearer_cookie(self):
        tok = self.default_token
        with mock.patch.object(server.remote, "is_loopback", return_value=False):
            st, _h, raw = self.request("GET", "/api/status")
            self.assertEqual(st, 401)
            self.assertIn("token", json.loads(raw)["error"].lower())
            st, _h, raw = self.request("GET", "/api/status?token=" + tok)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["user_id"], "default")
            st, _h, raw = self.request("GET", "/api/status", headers={"Authorization": "Bearer " + tok})
            self.assertEqual(st, 200)
            st, _h, raw = self.request("GET", "/api/status", headers={"Cookie": f"lxrec_token={tok}"})
            self.assertEqual(st, 200)
            st, h, raw = self.request("GET", "/?token=" + tok)
            self.assertEqual(st, 200)
            self.assertIn("lxrec_token=", h.get("Set-Cookie", ""))
            self.assertIn(b"player-card", raw)
            st, _h, raw = self.request("GET", "/api/status?token=revoked-nope")
            self.assertEqual(st, 401)
            st, _h, _raw = self.request("GET", "/api/remote?token=" + tok)
            self.assertEqual(st, 403)
            st, _h, _raw = self.request("GET", "/api/users?token=" + tok)
            self.assertEqual(st, 403)

    def test_two_users_preferences_mix_and_player_do_not_leak(self):
        st, _h, raw = self.request("POST", "/api/users", {"action": "create", "user_id": "alice", "display_name": "Alice"})
        self.assertEqual(st, 200)
        st, _h, raw = self.request("POST", "/api/users", {"action": "create", "user_id": "bob"})
        self.assertEqual(st, 200)
        st, _h, raw = self.request("POST", "/api/users", {"action": "token", "user_id": "alice", "label": "phone"})
        tok_a = json.loads(raw)["token"]
        st, _h, raw = self.request("POST", "/api/users", {"action": "token", "user_id": "bob", "label": "laptop"})
        tok_b = json.loads(raw)["token"]
        tid = self.tracks[0].id
        st, _h, _ = self.request("POST", f"/api/feedback?token={tok_a}", {"track_id": tid, "type": "like"})
        self.assertEqual(st, 200)
        st, _h, raw = self.request("GET", f"/api/preferences?token={tok_a}")
        pa = json.loads(raw)
        st, _h, raw = self.request("GET", f"/api/preferences?token={tok_b}")
        pb = json.loads(raw)
        self.assertEqual(pa["user_id"], "alice")
        self.assertEqual(pb["user_id"], "bob")
        self.assertGreater(pa["n_events"], 0)
        self.assertEqual(pb["n_events"], 0)
        # 推荐配方按用户隔离
        st, _h, raw = self.request("POST", f"/api/mix?token={tok_a}", {"discover_ratio": 0.9})
        self.assertEqual(st, 200)
        st, _h, ma = self.request("GET", f"/api/mix?token={tok_a}")
        st, _h, mb = self.request("GET", f"/api/mix?token={tok_b}")
        self.assertNotEqual(json.loads(ma)["discover_ratio"], json.loads(mb)["discover_ratio"])
        # 播放状态隔离（bob 播放不影响 alice）
        with mock.patch.object(source_host, "resolve", return_value={"ok": True, "url": "http://audio.local/x.mp3",
                                                                     "source": "kw", "item": {}}):
            item = {"name": "晴天", "singer": "周杰伦", "id": "1", "source": "kw"}
            st, _h, raw = self.request("POST", f"/api/player/play?token={tok_b}", {"item": item})
            self.assertEqual(st, 200)
            st, _h, raw = self.request("GET", f"/api/player?token={tok_a}")
            self.assertEqual(json.loads(raw)["state"]["name"], "")
            st, _h, raw = self.request("GET", f"/api/player?token={tok_b}")
            self.assertEqual(json.loads(raw)["state"]["name"], "晴天")
        # 吊销 alice 令牌后（模拟非回环）立即失效
        st, _h, raw = self.request("POST", "/api/users", {"action": "revoke", "token": tok_a})
        self.assertTrue(json.loads(raw)["revoked"])
        st, _h, raw = self.request("GET", f"/api/status?token={tok_a}")
        self.assertEqual(json.loads(raw)["user_id"], "default")   # 回环且令牌无效 -> 回落默认用户
        with mock.patch.object(server.remote, "is_loopback", return_value=False):
            st, _h, _raw = self.request("GET", f"/api/status?token={tok_a}")
            self.assertEqual(st, 401)
        # 禁用 bob 后令牌失效（回环也回落 default）
        st, _h, raw = self.request("POST", "/api/users", {"action": "disable", "user_id": "bob"})
        self.assertTrue(json.loads(raw)["user"]["disabled"])
        with mock.patch.object(server.remote, "is_loopback", return_value=False):
            st, _h, _raw = self.request("GET", f"/api/status?token={tok_b}")
            self.assertEqual(st, 401)


if __name__ == "__main__":
    unittest.main()
