"""本地 HTTP 服务：推荐 API、实时 SSE 推送、后台任务、音源健康路由、推荐电台与零依赖实时看板。

默认只绑定 127.0.0.1；不设鉴权（仅本机使用）。两种模式：
- --demo：用受控合成曲库演示完整流程；
- 默认（真实模式）：自动同步洛雪曲库（WAL 安全只读）+ 公开元数据华语发现池 + 默认后台行为采集 +
  macOS 空闲检测，事件落在本地 SQLite。
"""
from __future__ import annotations

import json
import random
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, urlparse

from . import remote
from .accounts import AccountStore, DEFAULT_USER
from .adapters import LxAdapter, WebAdapter
from .catalog import Catalog, Track, normalize_key
from .config import Config
from .data import generator as G
from .lx import openapi, pusher, source_host
from .lx import launcher as lx_launcher
from .lx.autodj import AutoDJController
from .lx.library import find_lx_db, import_library, load_rows
from .lx.watchers import IdleWatcher, LibrarySyncWatcher
from .rec.audio_layer import feature_map, hash_tags
from .rec.engine import Engine
from .rec.rerank import (
    MIX_PRESETS,
    ArtistWindow,
    MixProfile,
    RecContext,
    Recommendation,
    familiar_artists_from,
    is_new_artist_track,
    summarize_mix,
    track_artist_keys,
)
from .signals.collector import Collector, PlayTracker
from .signals.pipeline import SignalProcessor
from .signals.rules import (END_ERROR, EV_DISLIKE, EV_IMPRESSION, EV_LIKE, EV_PLAYLIST_ADD, EV_PLAY_END,
                            EV_REVOKE_EXCLUSION, EV_SOURCE_ERROR, EV_UNLIKE, explicit_event)
from .signals.store import EventStore, ScopedStore
from .web import INDEX_HTML, load_dashboard_html

MAX_N = 50
MIX_STATE_KEY = "mix"
NOISE_KINDS = ("unfocused", "headphones_off")
FEEDBACK_TYPES = {"like": EV_LIKE, "unlike": EV_UNLIKE, "dislike": EV_DISLIKE, "playlist_add": EV_PLAYLIST_ADD}
SCOPES = ("mixed", "discover", "library")
KNOWN_SOURCES = ("wy", "tx", "kg", "mg", "kw")


def _log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


class App:
    def __init__(self, cfg: Config, demo: bool = False, user_id: str = DEFAULT_USER, _registry: Optional["App"] = None):
        t0 = time.time()
        self.cfg = cfg if demo else cfg.override("rec.tag_artist_fallback", True)   # 真实模式：同艺人当标签兜底
        cfg = self.cfg
        self.demo = demo
        self.user_id = str(user_id or DEFAULT_USER)
        self.mode = str(cfg.get("server.mode", "lx") or "lx").strip().lower()
        if self.mode not in ("lx", "server"):
            raise ValueError(f"server.mode 只能是 lx 或 server：{self.mode!r}")
        self._registry_root = _registry
        self._registry_lock = threading.RLock()
        self._child_apps: Dict[str, "App"] = {}
        self.accounts = _registry.accounts if _registry is not None else AccountStore(None if demo else cfg.path("paths.db_file"))
        self.lock = threading.RLock()               # 采集线程、后台任务线程与 HTTP 线程共享目录/偏好
        self._job_lock = threading.Lock()
        self._stream_cond = threading.Condition()
        self._stream_seq = 0
        self.catalog_version = 1
        self.taste_version = 0
        self.cf_note = ""
        self.runtime_path = cfg.path("paths.data_dir") / "runtime_catalog.json"
        catalog, interactions, cf_alias = self._load_catalog()
        self.catalog: Catalog = catalog
        self.runtime_embeddings_path = cfg.path("paths.runtime_embeddings_file")
        # 真实模式：有 CLAP 向量时音频层说真话；没有时“音频层”只是标签哈希，不该占权重
        if not demo:
            covered = sum(1 for tid in catalog.audio if tid in catalog.tracks)
            weights = dict(cfg.get("rec.layer_weights", {}))
            weights["audio"] = (float(cfg.get("rec.real_audio_weight", 0.5))
                                if covered >= int(cfg.get("rec.real_audio_min_coverage", 3)) else 0.0)
            cfg = cfg.override("rec.layer_weights", weights)
            self.cfg = cfg
        if cf_alias is not None:
            from .rec.cf_layer import CFLayer

            cf = CFLayer.build(interactions, cfg, cf_alias) if interactions else None
            self.engine = Engine.build(catalog, cfg, cf=cf)
        else:
            self.engine = Engine.build(catalog, cfg, interactions)
        self._ensure_features()                  # 目录条目要有同维度特征向量，偏好与多样性去重才用得上
        self._raw_store = EventStore(None if demo else cfg.path("paths.db_file"))
        self.store = ScopedStore(self._raw_store, self.user_id)
        self.processor = SignalProcessor(catalog, cfg, self.engine.audio.vectors, self.store, user_id=self.user_id)
        # 精确播放失败记录与音源健康统计（均持久化在 EventStore.state）
        self.entry_failures: Dict[Tuple[str, str, str], float] = {}
        self.source_health: Dict[str, Dict[str, Any]] = {}
        self._recent_health_fail: Dict[Tuple[str, str], float] = {}
        self.retry_stats = {"retried": 0, "switched_source": 0, "search_rescued": 0}
        self._exact_pushed: Dict[str, Tuple[float, Dict[str, Any], Dict[str, Any]]] = {}
        self._search_rescued: Dict[str, float] = {}
        self._list_membership: Optional[Dict[str, Any]] = self._load_list_membership()
        self._load_entry_failures()
        self._load_source_health()
        self.last_error: Optional[str] = None
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.radio: Dict[str, Any] = {"on": False, "n": 0, "played": 0, "current": None, "history": [], "note": ""}
        self._radio_cond = threading.Condition()
        self._radio_outcome: Dict[str, str] = {}     # track_id → done / failed
        self._radio_thread: Optional[threading.Thread] = None
        self.tracker = PlayTracker(cfg, resolver=self.resolve, user_id=self.user_id)
        self.collector = None
        self.idle_watcher: Optional[IdleWatcher] = None
        self.sync_watcher: Optional[LibrarySyncWatcher] = None
        self.host = str(cfg.get("lx.openapi_host", "127.0.0.1"))
        self.port = int(cfg.get("lx.openapi_port", 23330))
        self.mix: MixProfile = self._default_mix()
        self._last_mixed_discover_ratio: float = self.mix.discover_ratio if 0.0 < self.mix.discover_ratio < 1.0 else 0.70
        self._mix_has_persisted: bool = False
        self.mix_version: int = 0
        self._load_mix()
        self.autodj = AutoDJController(self)
        self.rec_queue = self.autodj.queue
        if not self._mix_has_persisted:
            if self.autodj.scope == "discover":
                self.mix = MixProfile(1.0, self.mix.max_per_artist, self.mix.new_artist_ratio, self.mix.explore_ratio)
            elif self.autodj.scope == "library":
                self.mix = MixProfile(0.0, self.mix.max_per_artist, self.mix.new_artist_ratio, self.mix.explore_ratio)
        self._listeners: List[Callable[[List[Dict[str, Any]]], None]] = [
            self._health_watch, self._retry_watch, self._radio_watch, self.autodj.on_events, self._notify_events
        ]
        self._lx_launch_lock = threading.Lock()
        self._lx_last_launch = 0.0
        self.auto_launch_lx = bool(cfg.get("lx.auto_launch", True)) and not demo and self.mode == "lx" and _registry is None
        self.adapter = LxAdapter(self) if self.mode == "lx" else WebAdapter(self)
        self.startup_seconds = round(time.time() - t0, 3)

    # ---------- 多用户注册表 / 播放器适配 ----------
    def app_for_user(self, user_id: str) -> "App":
        uid = str(user_id or self.user_id)
        root = self._registry_root or self
        if uid == root.user_id:
            return root
        with root._registry_lock:
            existing = root._child_apps.get(uid)
            if existing is not None:
                return existing
            child = App(root.cfg, demo=root.demo, user_id=uid, _registry=root)
            root._child_apps[uid] = child
            if root.mode == "server":
                try:
                    child.set_collecting(True)
                    child.autodj.ensure_queue()
                    if child.autodj.enabled:
                        child.autodj.start()
                except Exception:                     # noqa: BLE001
                    pass
            return child

    def close(self) -> None:
        if self._registry_root is None:
            for child in list(self._child_apps.values()):
                try:
                    child.stop_watchers()
                    child.adapter.player = None
                    child.store.close()
                except Exception:                     # noqa: BLE001
                    pass
            try:
                self.accounts.close()
            except Exception:                         # noqa: BLE001
                pass
        try:
            self.store.close()
        except Exception:                             # noqa: BLE001
            pass

    def ensure_default_token(self) -> str:
        """启动时确保持久化 remote_token 已绑定到默认用户 default（旧链接继续可用）。"""
        token = remote.ensure_token(self.cfg)
        self.accounts.ensure_token_for(self.user_id, token)
        return token

    def maybe_launch_lx(self, *, background: bool = True, force: bool = False) -> str:
        """洛雪缺席时按项目既有约定（open -g -a lx-music-desktop --args -hidden）安全后台拉起。"""
        if self.mode != "lx" or self.demo or not bool(self.cfg.get("lx.auto_launch", True)):
            return ""
        now = time.time()
        cooldown = float(self.cfg.get("lx.launch_cooldown_seconds", 15.0))
        with self._lx_launch_lock:
            if not force and (now - self._lx_last_launch) < cooldown:
                return "（刚刚已尝试后台启动洛雪，请稍候…）"
            self._lx_last_launch = now
        def _run() -> None:
            ok = lx_launcher.launch_hidden()
            if not ok:
                _log("无法后台拉起洛雪（仅支持 macOS 桌面版；其它系统请手动启动）")
        if background:
            threading.Thread(target=_run, daemon=True, name="lxrec-launch-lx").start()
            return "（已尝试后台启动洛雪，请稍候重试）"
        _run()
        return "（已尝试后台启动洛雪，请稍候重试）"

    def player_state(self) -> Dict[str, Any]:
        return self.adapter.player_state()

    def player_control(self, action: str, value: Any = None) -> Dict[str, Any]:
        res = self.adapter.command(action, value)
        self.notify_stream()
        if hasattr(self.adapter, "collector") and self.adapter.name == "server":
            try:
                self.autodj.wake()
            except Exception:                         # noqa: BLE001
                pass
        return res

    # ---------- 推荐配方（MixProfile）持久化与同步 ----------
    def _default_mix(self) -> MixProfile:
        mcfg = self.cfg.get("mix", {}) or {}
        try:
            return MixProfile.from_dict(mcfg)
        except ValueError:
            return MixProfile.from_preset("balanced")

    def _load_mix(self) -> None:
        if self.store is None:
            return
        try:
            saved = self.store.load_state(MIX_STATE_KEY)
        except Exception:                             # noqa: BLE001
            saved = None
        if not isinstance(saved, dict):
            return
        try:
            self.mix = MixProfile.from_dict(saved, base=self._default_mix())
            self._mix_has_persisted = True
            lm = saved.get("last_mixed_discover_ratio")
            if lm is not None:
                val = float(lm)
                if 0.0 < val < 1.0:
                    self._last_mixed_discover_ratio = round(val, 3)
            elif 0.0 < self.mix.discover_ratio < 1.0:
                self._last_mixed_discover_ratio = self.mix.discover_ratio
        except (TypeError, ValueError):
            pass

    def _save_mix(self) -> None:
        if self.store is None:
            return
        payload = {
            "discover_ratio": self.mix.discover_ratio,
            "max_per_artist": self.mix.max_per_artist,
            "new_artist_ratio": self.mix.new_artist_ratio,
            "explore_ratio": self.mix.explore_ratio,
            "last_mixed_discover_ratio": self._last_mixed_discover_ratio,
        }
        try:
            self.store.save_state(MIX_STATE_KEY, payload)
            self._mix_has_persisted = True
        except Exception as exc:                      # noqa: BLE001
            self.last_error = f"保存推荐配方失败：{exc}"

    def familiar_artists(self) -> Set[str]:
        with self.lock:
            return familiar_artists_from(self.catalog, self.processor.pref)

    def mix_status(self) -> Dict[str, Any]:
        with self.lock:
            cur = self.mix.to_dict()
            ver = self.mix_version
        return {
            **cur,
            "scope": self.autodj.scope,
            "mix_version": ver,
            "presets": {k: dict(v) for k, v in MIX_PRESETS.items()},
        }

    def mix_stats(self, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        with self.lock:
            fam = familiar_artists_from(self.catalog, self.processor.pref)
            return summarize_mix(rows, self.catalog, fam)

    def sync_mix_from_scope(self, scope: str, *, persist: bool = True) -> bool:
        """与 discover / library / mixed 快捷范围按钮双向同步：discover→100%、library→0%、mixed→恢复自定义比例。"""
        with self.lock:
            old = self.mix
            if scope == "discover":
                if 0.0 < old.discover_ratio < 1.0:
                    self._last_mixed_discover_ratio = old.discover_ratio
                new_ratio = 1.0
            elif scope == "library":
                if 0.0 < old.discover_ratio < 1.0:
                    self._last_mixed_discover_ratio = old.discover_ratio
                new_ratio = 0.0
            elif scope == "mixed":
                new_ratio = (
                    self._last_mixed_discover_ratio
                    if (old.discover_ratio <= 0.001 or old.discover_ratio >= 0.999)
                    else old.discover_ratio
                )
            else:
                return False
            if abs(new_ratio - old.discover_ratio) <= 1e-4:
                return False
            self.mix = MixProfile(new_ratio, old.max_per_artist, old.new_artist_ratio, old.explore_ratio)
            self.mix_version += 1
            if persist:
                self._save_mix()
            return True

    def update_mix(self, patch: Dict[str, Any], *, persist: bool = True) -> Dict[str, Any]:
        """更新推荐配方（支持 preset / 部分字段微调 / reset），持久化并立刻刷新统一队列与 SSE。"""
        if not isinstance(patch, dict):
            raise ValueError("配方参数必须是 JSON 对象")
        with self.lock:
            new_mix = MixProfile.from_dict(patch, base=self.mix)
            if new_mix.discover_ratio >= 0.999:
                target_scope = "discover"
            elif new_mix.discover_ratio <= 0.001:
                target_scope = "library"
            else:
                target_scope = "mixed"
                self._last_mixed_discover_ratio = new_mix.discover_ratio
            self.mix = new_mix
            self.mix_version += 1
            if persist:
                self._save_mix()
        rows = self.autodj.on_mix_updated(target_scope=target_scope, persist=persist)
        return {
            **self.mix_status(),
            "queue_version": self.autodj.queue_version,
            "mix_stats": self.mix_stats(rows),
        }

    # ---------- 实时流通知 ----------
    def notify_stream(self) -> None:
        with self._stream_cond:
            self._stream_seq += 1
            self._stream_cond.notify_all()

    def _notify_events(self, _events: List[Dict[str, Any]]) -> None:
        self.notify_stream()

    # ---------- 目录 ----------
    def _load_catalog(self) -> Tuple[Catalog, list, Optional[Dict[str, str]]]:
        if self.demo:
            bundle = G.ensure_bundle(self.cfg)
            train, _test, _counts = G.split_interactions(
                bundle["interactions"], float(self.cfg.get("dataset.test_ratio", 0.2)))
            return bundle["catalog"], train, None
        catalog = Catalog.load(self.runtime_path) if self.runtime_path.exists() else Catalog({})
        emb_path = self.cfg.path("paths.runtime_embeddings_file")
        if emb_path.exists():
            try:
                catalog.audio.update(json.loads(emb_path.read_text(encoding="utf-8")))
                catalog.meta["embedding_provider"] = "clap"
            except ValueError:
                pass                                  # 坏文件就当没有向量
        interactions: list = []
        cf_alias: Optional[Dict[str, str]] = None
        hetrec_dir = self.cfg.path("paths.data_dir") / "hetrec2011-lastfm-2k"
        if (hetrec_dir / "user_artists.dat").exists() and (hetrec_dir / "artists.dat").exists():
            # 公开协同表是艺人粒度：先检查与当前曲库有无艺人重合；重合为 0 时智能跳过 131 万对全量构建，
            # 将真实模式启动耗时从 ~1.9s 降到 <0.1s
            from .data.lastfm_adapter import read_rows

            artists = {r[0]: normalize_key(r[1].strip()) for r in read_rows(hetrec_dir / "artists.dat") if len(r) >= 2}
            artist_keys = set(artists.values())
            cf_alias = {tid: normalize_key(t.artist_name) for tid, t in catalog.tracks.items() if t.artist_name}
            overlap = sum(1 for key in set(cf_alias.values()) if key in artist_keys)
            if overlap > 0:
                interactions = [{"user": r[0], "track": artists[r[1]], "weight": float(r[2])}
                                for r in read_rows(hetrec_dir / "user_artists.dat") if len(r) >= 3 and r[1] in artists]
                self.cf_note = f"已加载 HetRec 2011（匹配 {overlap} 位艺人）"
            else:
                self.cf_note = "HetRec 2011 与当前曲库艺人重合为 0，已智能跳过"
        return catalog, interactions, cf_alias

    def _current_audio_dim(self) -> int:
        return self.engine.audio.dim or int(self.cfg.get("rec.audio_fallback_dim", 64) or 64)

    def _is_clap_mode(self) -> bool:
        return str(self.catalog.meta.get("embedding_provider", "")).startswith("clap")

    def resolve(self, title: str, singer: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """采集器回调：把“歌名+歌手”解析成目录歌曲，并带上推荐归因（线程安全、维度严格对齐）。"""
        with self.lock:
            existed = self.catalog.lookup_key(title, singer) is not None
            track = self.catalog.get_or_create(title, singer)
            if not existed:
                track.origin = "library"
            if self.engine.audio.vector(track.id) is None:     # 新歌特征向量必须与现有音频层维度一致（如 CLAP 512 维）
                dim = self._current_audio_dim()
                vec = [0.0] * dim if self._is_clap_mode() else hash_tags(track.tags or [track.id], dim)
                self.engine.audio.add(track.id, vec)
                self.engine.diversity[track.id] = self.engine.audio.vector(track.id)
                self.processor.pref.features = self.engine.audio.vectors
                if not existed:
                    self.engine.rebuild_tag_and_meta()
                    self.catalog_version += 1
                self.processor.pref.rebuild()
                if not self.demo:
                    self.catalog.save(self.runtime_path)
            push = self.store.find_push(track.key, float(self.cfg.get("lx.attrib_ttl_days", 7)))
        if not existed:
            self.notify_stream()
        return track.id, push

    def _ensure_features(self) -> None:
        """目录里还没有特征向量的歌：音频层是真向量（CLAP）时补同维零向量（中性）；否则用同维标签哈希。"""
        dim = self._current_audio_dim()
        real_audio = self._is_clap_mode()
        added = False
        for tid, track in self.catalog.tracks.items():
            vec = self.engine.audio.vector(tid)
            if vec is None or len(vec) != dim:
                self.engine.audio.set(tid, [0.0] * dim if real_audio else hash_tags(track.tags or [tid], dim))
                added = True
        if added:
            self.engine.diversity = feature_map(self.catalog, self.engine.audio)

    def _rebuild_indices(self) -> None:
        """曲库、标签、向量变更后热更新全部推荐索引（调用方须持有 self.lock）。"""
        self._ensure_features()
        self.engine.rebuild_tag_and_meta()
        if hasattr(self, "processor") and self.processor is not None:
            self.processor.pref.features = self.engine.audio.vectors
            self.processor.pref.rebuild()
        self.catalog_version += 1

    def set_embedding(self, track_id: str, vec: List[float], tags: Optional[List[str]] = None, save: bool = True,
                     bpm: Optional[float] = None, energy_db: Optional[float] = None) -> None:
        """写入一首歌的真实音频向量（其余曲目自动对齐同维零向量），可选补标签与节奏 / 能量档案。"""
        with self.lock:
            track = self.catalog.get(track_id)
            if track is None:
                raise ValueError(f"目录里没有 {track_id}")
            if bpm is not None:
                track.bpm = bpm
            if energy_db is not None:
                track.energy_db = energy_db
            vec_list = list(vec)
            dim = len(vec_list)
            self.catalog.audio[track_id] = vec_list
            self.catalog.meta["embedding_provider"] = "clap"
            # 若此前是 64 维标签哈希，切到 CLAP 512 维时把非真实向量条目统一重置为同维零向量
            for tid, existing in list(self.engine.audio.vectors.items()):
                if tid != track_id and len(existing) != dim:
                    self.engine.audio.set(tid, [0.0] * dim)
            self.engine.audio.set(track_id, vec_list)
            self.engine.diversity[track_id] = self.engine.audio.vector(track_id)
            self.engine.audio.provider, self.engine.audio.degraded, self.engine.audio.reason = "clap", False, ""
            covered = sum(1 for tid in self.catalog.audio if tid in self.catalog.tracks)
            weights = dict(self.cfg.get("rec.layer_weights", {}))
            weights["audio"] = (float(self.cfg.get("rec.real_audio_weight", 0.5))
                               if covered >= int(self.cfg.get("rec.real_audio_min_coverage", 3)) else 0.0)
            self.cfg = self.engine.cfg = self.cfg.override("rec.layer_weights", weights)
            if tags is not None:
                from .lx.clap_embed import strip_audio_tags
                kept = strip_audio_tags(track.tags)
                track.tags = kept + [t for t in tags if t not in kept]
            self._rebuild_indices()
            if save and not self.demo:
                self.runtime_embeddings_path.parent.mkdir(parents=True, exist_ok=True)
                self.runtime_embeddings_path.write_text(json.dumps(self.catalog.audio, ensure_ascii=False), encoding="utf-8")
                self.catalog.save(self.runtime_path)
        self.autodj.on_catalog_updated()
        self.notify_stream()

    # ---------- 非阻塞后台任务 ----------
    def start_job(self, name: str, target: Callable[[Callable[[int, int, str], None]], Dict[str, Any]]) -> Dict[str, Any]:
        """在后台线程运行慢任务（如 discover / enrich），防并发重入，绝不持 self.lock 做网络请求。"""
        with self._job_lock:
            existing = self.jobs.get(name)
            if existing and existing.get("running"):
                return {"started": False, "message": f"{name} 任务正在后台运行中", "job": dict(existing)}
            job: Dict[str, Any] = {
                "name": name, "running": True, "done": 0, "total": 0,
                "message": "准备中…", "error": None, "result": None,
                "started_at": time.time(), "finished_at": None,
            }
            self.jobs[name] = job

        def on_progress(done: int, total: int, message: str) -> None:
            with self._job_lock:
                job.update(done=done, total=total, message=message)
            self.notify_stream()

        def runner() -> None:
            try:
                res = target(on_progress)
                with self._job_lock:
                    summary = self._summarize_job(name, res)
                    job.update(running=False, result=res, message=summary, finished_at=time.time(),
                               done=job["total"] or 1, total=job["total"] or 1)
            except Exception as exc:                  # noqa: BLE001
                with self._job_lock:
                    job.update(running=False, error=f"{type(exc).__name__}: {exc}", finished_at=time.time())
                self.last_error = f"{name} 失败：{type(exc).__name__}: {exc}"
            finally:
                self.notify_stream()

        threading.Thread(target=runner, daemon=True, name=f"lxrec-job-{name}").start()
        self.notify_stream()
        return {"started": True, "job": dict(job)}

    @staticmethod
    def _summarize_job(name: str, res: Dict[str, Any]) -> str:
        if name == "discover":
            return (f"已扩展 {res.get('added_tracks', 0)} 首新歌（发现池共 {res.get('total_discover', 0)} 首，"
                    f"曲库 {res.get('total_library', 0)} 首）")
        if name == "enrich":
            return f"已补全 {res.get('found', 0)}/{res.get('artists', 0)} 位艺人，{res.get('tracks_tagged', 0)} 首歌更新标签"
        return "完成"

    def enrich_tags(self, offline: bool = False,
                    on_progress: Optional[Callable[[int, int, str], None]] = None) -> Dict[str, Any]:
        """用公开元数据（MusicBrainz + Wikidata）给曲库补流派 / 专辑类型 / 年代标签。

        网络请求全程在 self.lock 之外执行，绝不阻塞 HTTP 请求与播放行为采集。
        """
        from .lx import enrich as enrich_mod

        with self.lock:
            snapshot = Catalog({
                tid: Track(**{k: (list(v) if isinstance(v, list) else v) for k, v in vars(t).items()})
                for tid, t in self.catalog.tracks.items()
            })
            cache_path = self.cfg.path("paths.artist_meta_cache_file")

        if on_progress:
            on_progress(0, max(1, len({t.artist_name for t in snapshot.tracks.values() if t.artist_name})),
                        "查询 MusicBrainz / Wikidata 元数据…")
        cache = enrich_mod.MetaCache(cache_path, offline=offline)
        stats = enrich_mod.enrich_catalog(snapshot, cache)
        stats["cache"] = {"hits": cache.hits, "misses": cache.misses}

        with self.lock:
            for tid, updated in snapshot.tracks.items():
                live = self.catalog.get(tid)
                if live is None:
                    continue
                live.artist_mbid = updated.artist_mbid
                live.auto_tags = list(updated.auto_tags)
                live.tags = list(updated.tags)
            self._refresh_hashed_features()
            self._rebuild_indices()
            if not self.demo:
                self.catalog.save(self.runtime_path)
        self.autodj.on_catalog_updated()
        self.notify_stream()
        return stats

    def discover_tracks(self, offline: bool = False, max_tracks: Optional[int] = None,
                        on_progress: Optional[Callable[[int, int, str], None]] = None) -> Dict[str, Any]:
        """基于用户曲库与偏好艺人，用公开元数据扩展华语「发现新歌」候选池（非阻塞、自动热更索引）。"""
        from .lx.discover import discover_catalog
        from .lx.enrich import MetaCache

        with self.lock:
            snapshot = Catalog({
                tid: Track(**{k: (list(v) if isinstance(v, list) else v) for k, v in vars(t).items()})
                for tid, t in self.catalog.tracks.items()
            })
            pref_artists = self.processor.pref.top("artist", 15) if self.processor else []
            cache_path = self.cfg.path("paths.discover_cache_file")
            dcfg = self.cfg.get("discover", {}) or {}

        cache = MetaCache(cache_path, offline=offline)
        stats = discover_catalog(
            snapshot,
            cache,
            pref_artists=pref_artists,
            max_tracks=int(max_tracks or dcfg.get("max_tracks", 500)),
            per_artist_tracks=int(dcfg.get("per_artist_tracks", 16)),
            max_related_artists=int(dcfg.get("max_related_artists", 36)),
            country=str(dcfg.get("itunes_country", "tw")),
            fallback_countries=tuple(dcfg.get("itunes_fallback_countries", ("hk", "us"))),
            timeout=float(dcfg.get("timeout_seconds", 10.0)),
            offline=offline,
            on_progress=on_progress,
        )

        with self.lock:
            for tid, snap_t in snapshot.tracks.items():
                live = self.catalog.get(tid)
                if live is None:
                    self.catalog.add(snap_t)
                else:
                    # 仅回填缺失的分类与元数据，不覆盖用户曲库的 lx_entries 与 origin
                    if not live.genre and snap_t.genre:
                        live.genre = snap_t.genre
                    if not live.subgenre and snap_t.subgenre:
                        live.subgenre = snap_t.subgenre
                    if not live.album and snap_t.album:
                        live.album = snap_t.album
                    if (not live.duration or live.duration == 240) and snap_t.duration and snap_t.duration != 240:
                        live.duration = snap_t.duration
                    for tag in snap_t.tags:
                        if tag not in live.tags:
                            live.tags.append(tag)
            self._refresh_hashed_features()
            self._rebuild_indices()
            if not self.demo:
                self.catalog.save(self.runtime_path)
        self.autodj.on_catalog_updated()
        self.notify_stream()
        return stats

    def _refresh_hashed_features(self) -> None:
        """真实音频向量（CLAP）不动；其它歌的特征向量按新标签重算。"""
        real = set(self.catalog.audio)
        if self._is_clap_mode():
            return                                          # CLAP 模式下没有向量的歌是零向量，不靠标签哈希
        dim = self._current_audio_dim()
        for tid, track in self.catalog.tracks.items():
            if tid not in real:
                self.engine.audio.set(tid, hash_tags(track.tags or [tid], dim))
        self.engine.diversity = feature_map(self.catalog, self.engine.audio)

    def _load_list_membership(self) -> Optional[Dict[str, Any]]:
        if self.store is None:
            return None
        try:
            saved = self.store.load_state("lx_list_membership")
        except Exception:                                 # noqa: BLE001
            return None
        return saved if isinstance(saved, dict) else None

    @staticmethod
    def _extract_list_membership(rows: Sequence[Dict[str, Any]]) -> Tuple[set, Dict[str, set]]:
        love_keys = set()
        playlists: Dict[str, set] = {}
        for row in rows:
            name = str(row.get("name") or "")
            if not name:
                continue
            singer = str(row.get("singer") or "")
            key = normalize_key(name) + "|" + normalize_key(singer)
            entry = row.get("entry") or {}
            for lid in entry.get("list_ids") or ():
                lid_s = str(lid)
                if lid_s == "love":
                    love_keys.add(key)
                elif lid_s not in ("default", "temp", ""):
                    playlists.setdefault(lid_s, set()).add(key)
        return love_keys, playlists

    def _recent_explicit_event(self, track_id: str, event_type: str, now: float, window: float = 180.0) -> bool:
        """避免与 SSE 通道 1 刚记过的同一次红心/取消收藏重复计分。"""
        for ev in reversed(self.processor.pref.events):
            ts = float(ev.get("ts") or 0.0)
            if now - ts > window:
                break
            if ev.get("type") == event_type and ev.get("track_id") == track_id:
                return True
        return False

    def _init_list_membership_baseline(self) -> None:
        """首次启动同步监听前静默记录存量收藏/自建歌单基线，不把历史曲库刷成新事件。"""
        if self._list_membership is not None or self.demo:
            return
        lx_db = find_lx_db()
        if lx_db is None:
            return
        try:
            inc_temp = bool(self.cfg.get("lx.import_include_temp", False))
            rows, _src = load_rows(lx_db, None, include_temp=inc_temp)
            love_keys, playlists = self._extract_list_membership(rows)
            baseline = {
                "love": sorted(love_keys),
                "playlists": {lid: sorted(ks) for lid, ks in sorted(playlists.items())},
                "epochs": {},
            }
            with self.lock:
                self._list_membership = baseline
                if self.store is not None:
                    self.store.save_state("lx_list_membership", baseline)
        except Exception:                                 # noqa: BLE001
            pass

    def _sync_collection_signals(self, rows: Sequence[Dict[str, Any]], is_full_sync: bool = True) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """通道 2（歌单增量同步）：检测洛雪「我的收藏（love）」与自建歌单的新增条目，生成幂等正向/取消信号。"""
        love_now, playlists_now = self._extract_list_membership(rows)
        counts = {"like": 0, "unlike": 0, "playlist_add": 0}
        now = time.time()
        new_events: List[Dict[str, Any]] = []

        if self._list_membership is None:
            # 首次建立基线：仅记录存量，绝不把历史收藏刷成新事件
            baseline = {
                "love": sorted(love_now),
                "playlists": {lid: sorted(ks) for lid, ks in sorted(playlists_now.items())},
                "epochs": {},
            }
            self._list_membership = baseline
            if self.store is not None:
                self.store.save_state("lx_list_membership", baseline)
            return new_events, counts

        prev_love = set(self._list_membership.get("love") or [])
        prev_playlists = {str(lid): set(ks or []) for lid, ks in (self._list_membership.get("playlists") or {}).items()}
        epochs = dict(self._list_membership.get("epochs") or {})
        by_key = {t.key: t for t in self.catalog.tracks.values()}
        attrib_ttl = float(self.cfg.get("lx.attrib_ttl_days", 7))

        # 1) 新增「我的收藏（love）」
        for key in sorted(love_now - prev_love):
            track = by_key.get(key)
            if track is None:
                continue
            if self._recent_explicit_event(track.id, EV_LIKE, now):
                continue
            ep = int(epochs.get(f"love:{key}", 0)) + 1
            epochs[f"love:{key}"] = ep
            push = self.store.find_push(track.key, attrib_ttl, now) if self.store is not None else None
            new_events.append({
                "event_id": f"sync_like:{key}:{ep}",
                "type": EV_LIKE,
                "ts": now,
                "user_id": self.user_id,
                "track_id": track.id,
                "play_id": None,
                "recommend_source": (push or {}).get("recommend_source", "manual"),
                "strategy_id": (push or {}).get("strategy_id", "lx_love_sync"),
                "rank_position": (push or {}).get("rank_position"),
            })
            counts["like"] += 1

        # 2) 从「我的收藏（love）」移除（仅全量库同步且非空读取时触发，防瞬时读取失败误删）
        if is_full_sync and rows:
            for key in sorted(prev_love - love_now):
                track = by_key.get(key)
                if track is None:
                    continue
                if self._recent_explicit_event(track.id, EV_UNLIKE, now):
                    continue
                ep = int(epochs.get(f"unlove:{key}", 0)) + 1
                epochs[f"unlove:{key}"] = ep
                new_events.append({
                    "event_id": f"sync_unlike:{key}:{ep}",
                    "type": EV_UNLIKE,
                    "ts": now,
                    "user_id": self.user_id,
                    "track_id": track.id,
                    "play_id": None,
                    "recommend_source": "manual",
                    "strategy_id": "lx_love_sync",
                    "rank_position": None,
                })
                counts["unlike"] += 1

        # 3) 新增到自建歌单（排除 default 试听列表、love 与 temp）
        for lid, ks in sorted(playlists_now.items()):
            prev_ks = prev_playlists.get(lid, set())
            for key in sorted(ks - prev_ks):
                track = by_key.get(key)
                if track is None:
                    continue
                if self._recent_explicit_event(track.id, EV_PLAYLIST_ADD, now):
                    continue
                ep = int(epochs.get(f"pl:{lid}:{key}", 0)) + 1
                epochs[f"pl:{lid}:{key}"] = ep
                push = self.store.find_push(track.key, attrib_ttl, now) if self.store is not None else None
                new_events.append({
                    "event_id": f"sync_pl:{lid}:{key}:{ep}",
                    "type": EV_PLAYLIST_ADD,
                    "ts": now,
                    "user_id": self.user_id,
                    "track_id": track.id,
                    "play_id": None,
                    "recommend_source": (push or {}).get("recommend_source", "manual"),
                    "strategy_id": (push or {}).get("strategy_id", "lx_playlist_sync"),
                    "rank_position": (push or {}).get("rank_position"),
                })
                counts["playlist_add"] += 1

        # 保存最新基线
        if is_full_sync and rows:
            merged_playlists = {lid: sorted(ks) for lid, ks in sorted(playlists_now.items())}
            merged_love = sorted(love_now)
        else:
            merged_love = sorted(prev_love | love_now)
            merged_playlists = {lid: sorted(prev_playlists.get(lid, set()) | playlists_now.get(lid, set()))
                                for lid in sorted(set(prev_playlists) | set(playlists_now))}
        updated = {"love": merged_love, "playlists": merged_playlists, "epochs": epochs}
        self._list_membership = updated
        if self.store is not None:
            self.store.save_state("lx_list_membership", updated)
        return new_events, counts

    def load_lx_rows_for_lists(self) -> Tuple[List[Dict[str, Any]], str]:
        """返回洛雪各列表的条目顺序快照（WAL 安全只读），供 Auto-DJ 判定「用户点下一首」时新歌是否为列表顺序下一首。"""
        if self.demo:
            return [], ""
        if not hasattr(self, "_lx_list_rows"):
            self._lx_list_rows: List[Dict[str, Any]] = []
        if self._lx_list_rows and (time.time() - getattr(self, "_lx_list_rows_ts", 0.0)) <= 20.0:
            return list(self._lx_list_rows), "cache"
        try:
            rows, src = load_rows(include_temp=False)
        except Exception as exc:                      # noqa: BLE001
            self.last_error = f"读取洛雪列表顺序失败：{exc}"
            return list(self._lx_list_rows), ""
        self._lx_list_rows = [dict(r) for r in rows]
        self._lx_list_rows_ts = time.time()
        return list(self._lx_list_rows), src

    def import_library(self, db: Optional[str] = None, backup: Optional[str] = None,
                       include_temp: Optional[bool] = None) -> Dict[str, Any]:
        """导入洛雪曲库（WAL 安全只读快照），补全风格分类、热更新索引并触发增量收藏/歌单反馈。"""
        from .lx.discover import backfill_catalog_taxonomy

        inc_temp = bool(self.cfg.get("lx.import_include_temp", False)) if include_temp is None else bool(include_temp)
        rows, source = load_rows(Path(db) if db else None, Path(backup) if backup else None, include_temp=inc_temp)
        with self.lock:
            self._lx_list_rows = [dict(r) for r in rows]
            stats = import_library(self.catalog, rows)
            backfill_catalog_taxonomy(self.catalog)
            self._rebuild_indices()
            sync_events, sync_counts = self._sync_collection_signals(rows, is_full_sync=(backup is None))
            if not self.demo:
                self.catalog.save(self.runtime_path)
        if sync_events:
            self.ingest(sync_events)
        self.autodj.on_catalog_updated()
        self.notify_stream()
        return {**stats, "source": source, "sync_signals": sync_counts}

    def revoke_exclusion(self, track_id: str) -> None:
        """持久化撤销某首歌的软/硬排除：写入 revoke_exclusion 事件，跨 rebuild() 与重启永久生效。"""
        tid = str(track_id or "")
        if not tid:
            raise ValueError("缺少 track_id")
        ev = explicit_event(EV_REVOKE_EXCLUSION, tid, time.time(), self.user_id, "manual", "dashboard_revoke", None)
        self.ingest([ev])

    def revoke_soft_exclusions(self) -> int:
        """持久化一键清空所有软排除（仅清除多次跳过产生的软排除，保留明确「不喜欢」硬排除）。"""
        now = time.time()
        with self.lock:
            ref_now = max(now, float(self.processor.pref.last_ts or 0.0))
            cleared = sum(1 for row in self.processor.pref.active_exclusions(ref_now) if not row["hard"])
        ev = explicit_event(EV_REVOKE_EXCLUSION, "", ref_now, self.user_id, "manual", "dashboard_revoke_soft", None)
        ev["scope"] = "soft"
        self.ingest([ev])
        return cleared

    def ingest(self, events: List[Dict[str, Any]]) -> Dict[str, int]:
        # 多用户隔离：无论调用方是否在事件里带了 user_id，都强制归属当前用户，避免跨用户写偏好
        events = [{**ev, "user_id": self.user_id} if isinstance(ev, dict) else ev for ev in events]
        with self.lock:
            self._backfill_metadata(events)
            result = self.processor.ingest(events)
            if result.get("accepted", 0) > 0 and any(ev.get("type") != EV_IMPRESSION for ev in events):
                self.taste_version += 1
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(events)
            except Exception as exc:                  # noqa: BLE001 - 监听器出错不能影响采集
                self.last_error = f"{type(listener).__name__}: {exc}"
        return result

    # ---------- 音源健康感知 / 按 ID 精确播放 / 换源重试 ----------
    def _load_entry_failures(self) -> None:
        try:
            saved = self.store.load_state("entry_failures") if self.store is not None else None
        except Exception:                              # noqa: BLE001
            saved = None
        now = time.time()
        window = float(self.cfg.get("lx.source_retry_minutes", 30)) * 60
        for key, ts in (saved or {}).items():
            parts = key.split("|", 2)
            if len(parts) == 3 and now - float(ts) <= window:
                self.entry_failures[(parts[0], parts[1], parts[2])] = float(ts)

    def _load_source_health(self) -> None:
        try:
            saved = self.store.load_state("source_health") if self.store is not None else None
        except Exception:                              # noqa: BLE001
            saved = None
        if isinstance(saved, dict):
            self.source_health = {str(k): dict(v) for k, v in saved.items() if isinstance(v, dict)}

    def _save_source_health(self) -> None:
        if self.store is not None:
            try:
                self.store.save_state("source_health", self.source_health)
            except Exception as exc:                   # noqa: BLE001
                self.last_error = f"保存音源健康记录出错：{exc}"

    def _note_source_result(self, source: str, ok: bool, title: str = "", *, track_id: str = "") -> None:
        if not source:
            return
        now = time.time()
        with self.lock:
            if not ok and track_id:
                # 防重复计次：同一次失败既经 _health_watch 又经 _note_entry_failure 时只计 1 次
                dedup_key = (str(track_id), str(source))
                prev_ts = self._recent_health_fail.get(dedup_key, 0.0)
                if now - prev_ts <= 15.0:
                    return
                self._recent_health_fail[dedup_key] = now
            rec = self.source_health.setdefault(source, {"ok": 0, "fail": 0, "last_ok_ts": 0.0,
                                                         "last_error_ts": 0.0, "last_error_title": ""})
            if ok:
                rec["ok"] = int(rec.get("ok", 0)) + 1
                rec["last_ok_ts"] = now
            else:
                rec["fail"] = int(rec.get("fail", 0)) + 1
                rec["last_error_ts"] = now
                if title:
                    rec["last_error_title"] = title
            self._save_source_health()

    def _health_watch(self, events: List[Dict[str, Any]]) -> None:
        """从真实播放/报错事件更新各音源健康状态。"""
        for ev in events:
            tid = str(ev.get("track_id") or "")
            if not tid:
                continue
            pushed = self._exact_pushed.get(tid)
            src = pushed[1].get("source") if pushed else None
            if not src:
                track = self.catalog.get(tid)
                if track and len(track.playable_entries) == 1:
                    src = track.playable_entries[0].get("source")
            if not src:
                continue
            etype = ev.get("type")
            if etype == EV_SOURCE_ERROR or (etype == EV_PLAY_END and ev.get("end_reason") == END_ERROR):
                track = self.catalog.get(tid)
                self._note_source_result(str(src), False, track.title if track else tid, track_id=tid)
            elif etype == EV_PLAY_END and (float(ev.get("duration") or 0) > 0) and (float(ev.get("wall") or 0) >= 3.0):
                self._note_source_result(str(src), True, track_id=tid)
                self._exact_pushed.pop(tid, None)

    def source_health_summary(self, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """返回各音源健康快照：{source: {ok, fail, rate, status(ok/warn/bad/unknown), last_error_title}}。"""
        now = time.time() if now is None else now
        out: Dict[str, Dict[str, Any]] = {}
        with self.lock:
            sources = list(dict.fromkeys(list(KNOWN_SOURCES) + list(self.source_health.keys())))
            for src in sources:
                rec = self.source_health.get(src) or {}
                ok, fail = int(rec.get("ok", 0)), int(rec.get("fail", 0))
                total = ok + fail
                rate = round(ok / total, 3) if total else None
                recent_err = (now - float(rec.get("last_error_ts") or 0)) <= 7200
                recent_ok = (now - float(rec.get("last_ok_ts") or 0)) <= 7200
                if total == 0:
                    st = "unknown"
                elif fail >= 3 and (rate is not None and rate < 0.35) and recent_err:
                    st = "bad"
                elif fail > 0 and ((rate is not None and rate < 0.7) or (recent_err and not recent_ok)):
                    st = "warn"
                else:
                    st = "ok"
                out[src] = {
                    "ok": ok, "fail": fail, "rate": rate, "status": st,
                    "last_ok_ts": rec.get("last_ok_ts") or None,
                    "last_error_ts": rec.get("last_error_ts") or None,
                    "last_error_title": rec.get("last_error_title") or "",
                }
        return out

    def _note_entry_failure(self, track_id: str, entry: Dict[str, Any]) -> None:
        """记一个条目失败了（内存 + 事件库 + 音源健康统计）。"""
        if not entry or not entry.get("source"):
            return
        key = (track_id, str(entry["source"]), str(entry.get("songmid")))
        with self.lock:
            self.entry_failures[key] = time.time()
            if self.store is not None:
                try:
                    self.store.save_state("entry_failures", {"|".join(k): ts for k, ts in self.entry_failures.items()})
                except Exception as exc:               # noqa: BLE001
                    self.last_error = f"保存失败记录出错：{exc}"
        track = self.catalog.get(track_id)
        self._note_source_result(str(entry["source"]), False, track.title if track else track_id, track_id=track_id)

    def _entry_failed_recently(self, track_id: str, entry: Dict[str, Any], now: float) -> bool:
        ts = self.entry_failures.get((track_id, str(entry["source"]), str(entry.get("songmid"))))
        return ts is not None and now - ts <= float(self.cfg.get("lx.source_retry_minutes", 30)) * 60

    def choose_entry(self, track, prefer_source: Optional[str] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """挑一个用来精确播放的条目：指定音源优先；避开刚失败条目，并按各音源健康度排序。"""
        now = time.time() if now is None else now
        entries = list(track.playable_entries)
        if not entries:
            return None
        if prefer_source:
            matched = [e for e in entries if e["source"] == prefer_source]
            if matched:
                entries = matched
        fresh = [e for e in entries if not self._entry_failed_recently(track.id, e, now)]
        pool = fresh or entries
        if len(pool) <= 1 or prefer_source:
            return pool[0]
        health = self.source_health_summary(now)
        priority = list(self.cfg.get("discover.source_priority", list(KNOWN_SOURCES)))
        status_rank = {"ok": 0, "unknown": 1, "warn": 2, "bad": 3}

        def sort_key(entry: Dict[str, Any]) -> Tuple[int, float, int]:
            src = str(entry.get("source") or "")
            h = health.get(src) or {}
            st = status_rank.get(h.get("status", "unknown"), 1)
            rate = h.get("rate")
            prio = priority.index(src) if src in priority else len(priority)
            return (st, -(rate if rate is not None else 0.5), prio)

        pool.sort(key=sort_key)
        return pool[0]

    def wait_lx_recovery(self, track: Optional[Track], grace_seconds: float,
                         poll_interval: float = 0.35) -> str:
        """等待洛雪自行完成内部换源恢复（handleError -> setMusicUrl(isRefresh=true) -> getOtherSource）。

        返回：
        - "recovered"：同一首歌已恢复 playing（duration > 0），绝不误判失败、绝不切歌；
        - "paused"：用户暂停或进入空闲噪音；
        - "failed"：宽限窗结束仍未恢复播放。
        """
        if track is None:
            return "failed"
        mine = normalize_key(track.title)
        deadline = time.time() + max(0.0, float(grace_seconds))
        while True:
            now = time.time()
            if self.tracker.active_external_noise(now):
                return "paused"
            snap: Dict[str, Any] = {}
            col = self.collector
            if col is not None:
                lock = getattr(col, "lock", None)
                if lock is not None:
                    with lock:
                        snap = dict(getattr(col, "latest", {}) or {})
                else:
                    snap = dict(getattr(col, "latest", {}) or {})
            st = str(snap.get("status") or "")
            name = normalize_key(str(snap.get("name") or ""))
            dur = float(snap.get("duration") or 0.0)
            if name == mine and st == "playing" and dur > 0.0:
                return "recovered"
            if name == mine and st == "paused" and dur > 0.0:
                return "paused"
            # 洛雪已经放弃当前歌并跳到别的歌（常见于后台 document.hidden 自动跳过滑进试听列表）：立刻结束等待！
            if name and name != mine and st == "playing" and dur > 0.0:
                return "failed"
            if now >= deadline:
                return "failed"
            time.sleep(min(poll_interval, max(0.05, deadline - now)))

    def _retry_watch(self, events: List[Dict[str, Any]]) -> None:
        """精确推送出去的歌若音源解析失败：先等洛雪自行换源恢复；确认失败后优先同首歌换别的音源，最后再试一次跨源 searchPlay。"""
        if not self._exact_pushed or not self.cfg.get("lx.source_retry", True):
            return
        for ev in events:
            failed = ev.get("type") == EV_SOURCE_ERROR or (ev.get("type") == EV_PLAY_END and ev.get("end_reason") == END_ERROR)
            if not failed:
                continue
            tid = str(ev.get("track_id") or "")
            if self.radio.get("on") and tid == self.radio.get("current"):
                continue                         # 连续播放里的歌由电台自己换源重试
            if self.autodj.handles_track(tid):
                continue                         # Auto-DJ 管控的歌由 Auto-DJ 统一走同歌换源阶梯
            pushed = self._exact_pushed.pop(tid, None)
            if pushed is None:
                continue
            ts, entry, item = pushed
            if time.time() - ts > float(self.cfg.get("lx.source_retry_window_seconds", 120)):
                continue
            grace = float(self.cfg.get("lx.error_recovery_grace_seconds", 6.0))
            threading.Thread(
                target=self._retry_later,
                args=(tid, dict(entry), dict(item), grace),
                daemon=True,
                name="lxrec-source-retry",
            ).start()

    def _retry_later(self, track_id: str, failed_entry: Dict[str, Any], item: Dict[str, Any], grace: float) -> None:
        track = self.catalog.get(track_id)
        outcome = self.wait_lx_recovery(track, grace)
        if outcome != "failed":
            return                               # 洛雪已自行换源恢复或用户已暂停：不扣分、不打断
        self._note_entry_failure(track_id, failed_entry)
        now = time.time()
        nxt = self.choose_entry(track, now=now) if track is not None else None
        try:
            if nxt is not None and not self._entry_failed_recently(track_id, nxt, now):
                self.retry_stats["retried"] += 1
                if nxt["source"] != failed_entry.get("source"):
                    self.retry_stats["switched_source"] += 1
                self.push([dict(item, track_id=track_id, source=nxt["source"],
                                strategy_id=f"{item.get('strategy_id', 'push')}+retry")], play_later=False)
                return
            # 所有精确音源均已耗尽：对同一首歌再用 searchPlay 跨源检索抢救一次（冷却期内不循环）
            last_sr = self._search_rescued.get(track_id, 0.0)
            cooldown = float(self.cfg.get("lx.source_retry_minutes", 30)) * 60
            if track is not None and now - last_sr > cooldown:
                self._search_rescued[track_id] = now
                self.retry_stats["retried"] += 1
                self.retry_stats["search_rescued"] = self.retry_stats.get("search_rescued", 0) + 1
                self.push([dict(item, track_id=track_id,
                                strategy_id=f"{item.get('strategy_id', 'push')}+search_rescue")],
                          play_later=False, force_search=True, relaxed_search=True)
        except Exception as exc:                  # noqa: BLE001
            self.last_error = f"换源重试失败：{type(exc).__name__}: {exc}"

    def _backfill_metadata(self, events: List[Dict[str, Any]]) -> None:
        """真实模式的曲库“边播边长”：登记时只有歌名和歌手，专辑与时长在播放结束时补上。"""
        if self.demo:
            return
        changed = False
        for ev in events:
            if ev.get("type") != EV_PLAY_END:
                continue
            track = self.catalog.get(str(ev.get("track_id") or ""))
            if track is None:
                continue
            if not track.album and ev.get("album"):
                track.album = str(ev["album"])
                changed = True
            if not track.duration and float(ev.get("duration") or 0) > 0:
                track.duration = int(float(ev["duration"]))
                changed = True
        if changed:
            self.catalog.save(self.runtime_path)

    # ---------- 推荐 ----------
    def _scope_exclude(self, scope: str) -> Tuple[List[str], str]:
        """按 scope 返回要排除的 track_id 列表及补充说明。"""
        if scope == "discover":
            disc_count = sum(1 for t in self.catalog.tracks.values() if t.origin == "discover")
            if disc_count == 0:
                return [], "发现候选池为空：请先运行 `./lxrec discover` 或点击“扩展中文发现池”；当前暂回退到全部曲库。"
            return [tid for tid, t in self.catalog.tracks.items() if t.origin != "discover"], ""
        if scope == "library":
            return [tid for tid, t in self.catalog.tracks.items() if t.origin == "discover" and not t.playable_entries], ""
        return [], ""

    def _queue_exclusions(self, scope: str) -> List[str]:
        """统一队列要剔除的 track_id：scope 排除 + 全部音源均已失效/拉黑的歌（队列与 Auto-DJ 共用同一份）。"""
        scope_excl, _scope_note = self._scope_exclude(scope)
        now = time.time()
        health = self.source_health_summary(now)
        bad: List[str] = []
        for tid, tr in self.catalog.tracks.items():
            if tid in scope_excl or not tr.playable_entries:
                continue
            if all(self._entry_failed_recently(tid, e, now)
                   or health.get(str(e.get("source") or ""), {}).get("status") == "bad" for e in tr.playable_entries):
                bad.append(tid)
        return scope_excl + bad

    def _artist_window_of(self, window_track_ids: Sequence[str], cooldown_track_ids: Sequence[str],
                          skip_ids: Sequence[str] = ()) -> Optional[ArtistWindow]:
        """把 Auto-DJ 维护的滚动窗口（已播 + 已预排曲目 id）与队首冷却名单翻译成重排约束（调用方须持有 self.lock）。

        skip_ids：已在当前队列里的曲目（如锁定的已预排队首）——它们的歌手已由单批计数占位，这里跳过以免重复计。
        """
        if not window_track_ids and not cooldown_track_ids:
            return None
        skip = {str(t) for t in skip_ids if t}
        seed: Dict[str, int] = {}
        for tid in window_track_ids:
            tid = str(tid or "")
            if not tid or tid in skip:
                continue
            tr = self.catalog.get(tid)
            if tr is None:
                continue
            for key in track_artist_keys(tr):
                seed[key] = seed.get(key, 0) + 1
        banned: Set[str] = set()
        for tid in cooldown_track_ids:
            tr = self.catalog.get(str(tid or ""))
            if tr is not None:
                banned.update(track_artist_keys(tr))
        return ArtistWindow(seed_counts=seed, head_banned=banned)

    def compute_queue(self, view: Dict[str, Any], extra_exclude: Sequence[str], limit: Optional[int] = None,
                      rng_seed: int = 0, current_track_id: Optional[str] = None,
                      window_track_ids: Sequence[str] = (), cooldown_track_ids: Sequence[str] = ()
                      ) -> Tuple[List[Dict[str, Any]], str, List[str]]:
        """按统一视图算一批有序候选（RecQueue 的计算回调；须由调用方在 self.lock 下执行）。

        rng_seed 固定时探索位可重现：同一份 view 反复读取不会“变脸”，只有新行为 / 刷新 / 改条件才换一批。
        window_track_ids / cooldown_track_ids：Auto-DJ 的「已播 + 已预排」滚动窗口与队首冷却名单，
        使同歌手上限与冷却跨刷新生效（不传则退回仅单批内生效）。
        """
        mode = str(view.get("mode") or "personalized")
        scope = str(view.get("scope") or "mixed")
        n = max(1, min(int(limit or view.get("limit") or 12), MAX_N))
        seeds = [s for s in (view.get("seed_ids") or []) if s]
        valid_seeds = [s for s in seeds if self.catalog.get(s) is not None]
        if mode == "similar" and not valid_seeds:
            mode = "personalized"
        excl = self._queue_exclusions(scope)
        scope_note = ""
        if scope == "discover" and not any(t.origin == "discover" for t in self.catalog.tracks.values()):
            scope_note = "发现候选池为空：请先运行 `./lxrec discover` 或点击“扩展中文发现池”；当前暂回退到全部曲库。"
        exclude = list(dict.fromkeys(excl + [str(t) for t in extra_exclude if t]))
        if current_track_id:
            exclude.append(str(current_track_id))
        exclude = list(dict.fromkeys(exclude))
        now = time.time()
        note = scope_note
        pref = self.processor.pref
        ctx = RecContext.from_pref(pref, self.cfg, now)
        rng = random.Random(rng_seed)
        eff_scope = "mixed" if scope_note else scope
        mix_kw = {
            "mix": self.mix,
            "familiar_artists": familiar_artists_from(self.catalog, pref),
            "scope": eff_scope,
            "existing_ids": list(view.get("existing_ids") or ()),
            "artist_window": self._artist_window_of(
                window_track_ids, cooldown_track_ids, skip_ids=list(view.get("existing_ids") or ()),
            ),
        }
        if mode == "similar":
            query = self.engine.query_from_tracks(valid_seeds)
            recs = self.engine.similar_multi(valid_seeds, n=n, ctx=ctx, now=now, rng=rng, exclude=exclude, **mix_kw)
        elif not self._has_taste(pref):
            # 尚无真实听歌偏好：发现池模式优先用用户曲库风格画像作冷启动种子；其次承接当前播放曲目；最后热度兜底
            lib_seeds = [t.id for t in self.catalog.tracks.values() if t.origin != "discover" and t.tags][:12]
            cur_track = self.catalog.get(current_track_id) if current_track_id else None
            if scope == "discover" and lib_seeds and not scope_note:
                query = self.engine.query_from_tracks(lib_seeds)
                recs = self.engine.recommend(query, n=n, ctx=ctx, now=now, rng=rng, exclude=exclude, **mix_kw)
                note = "还没有任何播放行为：先按你的洛雪曲库风格推荐发现新歌，听几首后会自动切换为实时个性化。"
            elif cur_track is not None and (cur_track.tags or cur_track.artist_name):
                query = self.engine.query_from_track(cur_track.id)
                recs = self.engine.similar(cur_track.id, n=n, ctx=ctx, now=now, rng=rng, exclude=exclude, **mix_kw)
                note = f"还没有任何播放行为：先承接当前播放《{cur_track.title}》推荐，听几首后会自动切换为实时个性化。"
            else:
                recs = self.engine.popularity_only(n, ctx=ctx, rng=rng, exclude=exclude, now=now, **mix_kw)
                query = self.engine.query_from_pref(pref)
                note = ("还没有任何播放行为：导入的曲库没有热度数据，先按曲库顺序给出；听几首后会自动切换为个性化。"
                        if not self.engine.popularity else "还没有任何播放行为：先按热度给出，听几首后会自动切换为个性化。")
        else:
            recs = self.engine.personalized(pref, n=n, now=now, rng=rng, exclude=exclude, **mix_kw)
            query = self.engine.query_from_pref(pref)
        rows = self.engine.explain(query, recs)
        if scope_note:
            note = f"{scope_note} {note}".strip()
        return rows, note, excl

    @staticmethod
    def _search_interval_for_track(track: Optional[Track]) -> str:
        """仅在曲目时长可信且非占位默认（discover 的 240s / <45s 试听片段）时传 interval，避免触发洛雪 <=5s 硬过滤误杀。"""
        if track is None:
            return ""
        dur = int(track.duration or 0)
        if dur < 45:
            return ""
        if track.origin == "discover" and dur == 240:
            return ""
        return pusher.format_interval(dur)

    def _decorate_rows(self, rows: List[Dict[str, Any]]) -> None:
        health = self.source_health_summary()
        fam = familiar_artists_from(self.catalog, self.processor.pref)
        for row in rows:
            track = self.catalog.get(row["track_id"])
            row["push_url"] = pusher.search_play_url(
                row["title"] or "",
                row["singer"] or "",
                row["album"] or "",
                interval=self._search_interval_for_track(track),
            )
            sources = [e["source"] for e in track.playable_entries] if track else []
            row["playable_sources"] = sources
            row["source_warning"] = (f"音源 {'/'.join(sources)} 近期异常"
                                     if sources and all(health.get(s, {}).get("status") == "bad" for s in sources) else "")
            row["is_new_artist"] = is_new_artist_track(track, fam)

    def build_track_row(self, track_id: str, *, reasons: Optional[List[str]] = None) -> Dict[str, Any]:
        """把任意一首目录歌曲包装成与推荐列表同结构的行（用户「设为下一首」列表外歌曲时用）。"""
        with self.lock:
            track = self.catalog.get(track_id)
            if track is None:
                raise ValueError(f"目录中找不到曲目：{track_id}")
            rec = Recommendation(track_id=track.id, score=0.0, rank=1, recommend_source="manual",
                                 strategy_id="manual_pin", reasons=list(reasons or []))
            row = rec.to_dict(self.catalog)
            self._decorate_rows([row])
            return row

    def recommend(self, mode: str, seed_id: Optional[str], n: int, *,
                  seed_ids: Optional[Sequence[str]] = None, scope: str = "mixed",
                  sync_queue: bool = True, refresh: bool = False, persist: bool = True) -> Tuple[List[Dict[str, Any]], str]:
        """生成或读取推荐列表。默认联动统一推荐队列（与 Auto-DJ 共享单一真相源）；CLI 单次查询可设 sync_queue=False。"""
        if mode not in ("similar", "personalized"):
            raise ValueError("mode 只能是 similar 或 personalized")
        if scope not in SCOPES:
            raise ValueError(f"scope 只能是 {SCOPES}")
        n = max(1, min(int(n), MAX_N))
        seeds = list(dict.fromkeys([s for s in (seed_ids or []) if s] + ([seed_id] if seed_id else [])))
        if sync_queue:
            rows, note, _meta = self.autodj.get_queue_view(
                mode=mode,
                scope=scope,
                seed_ids=seeds if mode == "similar" else None,
                limit=n,
                refresh=refresh,
                record_impressions=True,
                persist=persist,
            )
            return rows, note
        with self.lock:
            if mode == "similar" and not [s for s in seeds if self.catalog.get(s) is not None]:
                raise ValueError(f"目录里没有这首歌：{seed_id or seeds}（先在上方搜索并选择种子歌）")
            rows, note, _ = self.compute_queue({"mode": mode, "scope": scope, "seed_ids": seeds, "limit": n}, (), n)
            self._decorate_rows(rows)
        if self.cfg.get("rec.record_impressions", True) and rows:
            self._record_impressions(rows)
        return rows, note

    @staticmethod
    def _has_taste(pref) -> bool:
        """偏好里有没有可用的信号（正向或负向的收听 / 显式反馈）。"""
        return any(sc.get("pos", 0) > 0 or sc.get("neg", 0) > 0 for sc in pref.track_scores.values())

    def _record_impressions(self, rows: List[Dict[str, Any]]) -> None:
        """每次下发列表都是一次曝光；带来源 / 策略 / 排位，之后这首歌被播放时可以和曝光对上。"""
        now = time.time()
        self.ingest([explicit_event(EV_IMPRESSION, row["track_id"], now, self.user_id, row["recommend_source"],
                                    row["strategy_id"], row["rank"]) for row in rows])

    def push(self, items: List[Dict[str, Any]], dry_run: bool = False, play_later: bool = True,
             force_search: bool = False, relaxed_search: bool = False) -> List[Dict[str, Any]]:
        """推送并登记归因：曲库条目立刻播放走按 ID 精确播放（健康源优先），其余（或 force_search=True）走清洗后的 searchPlay。"""
        ttl = (float(self.cfg.get("lx.attrib_ttl_days", 7)) if play_later
               else float(self.cfg.get("lx.immediate_play_ttl_minutes", 10)) / 1440.0)
        rows: List[Dict[str, Any]] = []
        chosen_entries: List[Optional[Dict[str, Any]]] = []
        for item in items:
            track = self.catalog.get(str(item.get("track_id") or ""))
            if track is None:
                raise ValueError(f"track_id 在目录中找不到：{item.get('track_id')}")
            relaxed = bool(relaxed_search or item.get("relaxed"))
            interval = "" if relaxed else self._search_interval_for_track(track)
            row = {"key": track.key, "track_id": track.id, "title": track.title, "singer": track.artist_name,
                   "album": "" if relaxed else track.album, "interval": interval,
                   "recommend_source": str(item.get("recommend_source") or "similar"),
                   "strategy_id": str(item.get("strategy_id") or "manual_push"),
                   "rank_position": item.get("rank_position"), "ttl_days": ttl, "mode": "search",
                   "relaxed": relaxed}
            entry = None
            if not play_later and not force_search and track.playable_entries:
                entry = self.choose_entry(track, item.get("source"))
                if entry is not None:
                    row.update(mode="exact", entry_source=entry["source"], entry_songmid=entry.get("songmid"),
                               url=pusher.play_url(track.title, track.artist_name, entry))
            if row["mode"] == "search":
                row["url"] = pusher.search_play_url(
                    track.title,
                    track.artist_name,
                    "" if relaxed else track.album,
                    interval=interval,
                    play_later=play_later,
                    relaxed=relaxed,
                )
            rows.append(row)
            chosen_entries.append(entry)
        if not dry_run:
            self.store.record_push(rows)
            if not play_later:
                now = time.time()
                for row, item, entry in zip(rows, items, chosen_entries):
                    if row["mode"] == "exact" and entry is not None:
                        self._exact_pushed[row["track_id"]] = (now, entry, dict(item))
        if self.mode == "server":
            return self.adapter.push_rows(rows, play_later=play_later, dry_run=dry_run,
                                          force_search=force_search, relaxed_search=relaxed_search)
        return pusher.push(rows, limit=int(self.cfg.get("lx.push_limit", 10)), dry_run=dry_run,
                           play_later=play_later)

    # ---------- 连续播放（推荐电台）----------
    def radio_start(self, n: int = 10, mode: str = "personalized", seed_id: Optional[str] = None,
                    seed_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """连续播放 n 首推荐：曲目来自统一推荐队列（与看板列表 / Auto-DJ 同一份），按 ID 精确播放，
        一首放完（或失败）再推下一首。mode / seed_ids 会写进统一视图，看板列表同步切换。"""
        with self.lock:
            if self.radio["on"]:
                return dict(self.radio)
            if mode not in ("personalized", "similar"):
                raise ValueError("mode 只能是 personalized 或 similar")
            seeds = list(dict.fromkeys([s for s in (seed_ids or []) if s] + ([seed_id] if seed_id else [])))
            self.radio = {"on": True, "n": max(1, min(int(n), 50)),
                          "played": 0, "failed": 0, "current": None, "history": [], "note": "启动中"}
            self._radio_outcome.clear()
        self.autodj.set_view(mode=mode, seed_ids=seeds)      # 同一份 view：看板列表与 Auto-DJ 跟着一起切
        if self.collector is None:                # 靠采集器才知道一首歌什么时候结束
            self.set_collecting(True)
        self._radio_thread = threading.Thread(target=self._radio_loop, daemon=True, name="lxrec-radio")
        self._radio_thread.start()
        self.notify_stream()
        return {k: v for k, v in self.radio.items() if not k.startswith("_")}

    def radio_stop(self, note: str = "已手动停止") -> Dict[str, Any]:
        with self._radio_cond:
            self.radio.update(on=False, note=note, current=None)
            self._radio_cond.notify_all()
        self.notify_stream()
        return {k: v for k, v in self.radio.items() if not k.startswith("_")}

    def _radio_pick(self) -> Optional[Tuple[Track, Recommendation]]:
        """挑下一首：优先直接从统一推荐队列按顺序取可精确播放曲目；若当前视图队列中没有可精确播放条目，
        复用同一 `compute_queue`（按可播放曲库过滤）补取，绝不另起第三套推荐逻辑。"""
        history = {str(x) for x in self.radio["history"] if x}
        if self.radio.get("current"):
            history.add(str(self.radio["current"]))
        now = time.time()

        def _pick_from_rows(rows: Sequence[Dict[str, Any]]) -> Optional[Tuple[Track, Recommendation]]:
            for row in rows:
                tid = str(row.get("track_id") or "")
                if not tid or tid in history:
                    continue
                with self.lock:
                    track = self.catalog.get(tid)
                    if track is None or not track.playable_entries:
                        continue
                    if all(self._entry_failed_recently(track.id, e, now) for e in track.playable_entries):
                        continue
                    rec = Recommendation(
                        track_id=track.id,
                        score=float(row.get("score") or 0.0),
                        rank=int(row.get("rank") or 1),
                        recommend_source=str(row.get("recommend_source") or "similar"),
                        strategy_id=str(row.get("strategy_id") or "fusion"),
                    )
                return track, rec
            return None

        rows, _note, _meta = self.autodj.get_queue_view(record_impressions=False, persist=False)
        picked = _pick_from_rows(rows)
        if picked is not None:
            return picked
        # 当前队列无可用精确条目（如仅选了 discover 池，或可播放条目不在前 N）时，复用同一 compute_queue 在可播放集内补选
        with self.lock:
            non_playable = [tid for tid, t in self.catalog.tracks.items() if not t.playable_entries]
            view = self.autodj.queue.view()
            fallback_rows, _note2, _excl = self.compute_queue(
                {**view, "scope": "library", "limit": 40},
                list(history) + non_playable,
                limit=40,
                rng_seed=self.autodj.queue_version,
            )
        return _pick_from_rows(fallback_rows)

    def _radio_watch(self, events: List[Dict[str, Any]]) -> None:
        """电台正在等的那首歌：结束 / 失败都记一笔，唤醒电台线程。"""
        tid = self.radio.get("current")
        if not self.radio.get("on") or tid is None:
            return
        for ev in events:
            if str(ev.get("track_id") or "") != tid:
                continue
            if ev.get("type") == EV_SOURCE_ERROR or (ev.get("type") == EV_PLAY_END and ev.get("end_reason") == END_ERROR):
                outcome = "failed"
            elif ev.get("type") == EV_PLAY_END:
                outcome = "done"
            else:
                continue
            with self._radio_cond:
                self._radio_outcome[tid] = outcome
                self.radio["ended_at"] = time.time()
                self._radio_cond.notify_all()

    def _radio_wait(self, track: Track) -> str:
        """等这首歌结束（done）/ 失败（failed）/ 被停止（stop）/ 超时（timeout）。用户暂停时不催。

        修复原 1s 轮询 vs 3s 采样竞态：一首歌自然播完切到洛雪列表下一首时，先给 Collector
        一个确认窗口（sample_seconds + 1.5s）送达 play_end 事件，不再立刻误判成 "replaced" 停机。
        """
        pushed_at = time.time()
        started_seen = False
        mismatch_since: Optional[float] = None
        deadline = pushed_at + float(track.duration or 240) + 60
        mine = normalize_key(track.title)
        grace = float(self.cfg.get("lx.radio_switch_grace_seconds", 5))
        confirm_wait = float(self.cfg.get("lx.sample_seconds", 3.0)) + 1.5
        with self._radio_cond:
            while True:
                if not self.radio["on"]:
                    return "stop"
                if track.id in self._radio_outcome:
                    return self._radio_outcome.pop(track.id)
                state = self.collector.latest if self.collector is not None else {}
                name = normalize_key(str(state.get("name") or ""))
                now = time.time()
                if name == mine and str(state.get("status")) in ("playing", "paused"):
                    started_seen = True
                    mismatch_since = None
                elif name and name != mine:
                    if not started_seen and grace <= now - pushed_at <= 20:
                        self._note_entry_failure(track.id, self.radio.get("_entry") or {})
                        return "failed"
                    if started_seen and now - pushed_at > 20:
                        if mismatch_since is None:
                            mismatch_since = now
                        elif now - mismatch_since >= confirm_wait:
                            return "replaced"        # 等完确认窗口仍无 play_end 事件，才按被顶替处理
                remaining = deadline - now
                if remaining <= 0:
                    if str(state.get("status")) == "paused":
                        deadline = now + 30
                        continue
                    return "timeout"
                self._radio_cond.wait(min(remaining, 0.5))

    def _successor(self, window: float = 2.5) -> Optional[Tuple[str, float]]:
        """一首放完之后盯着播放器 window 秒：换了几秒后出现的是哪首歌（没换返回 None）。"""
        state = self.collector.latest if self.collector is not None else {}
        before = normalize_key(str(state.get("name") or ""))
        t_end = time.time()
        while time.time() - t_end < window:
            state = self.collector.latest if self.collector is not None else {}
            name = str(state.get("name") or "")
            if name and normalize_key(name) != before:
                return name, time.time() - t_end
            time.sleep(0.2)
        return None

    def _radio_loop(self) -> None:
        consecutive_failures = 0
        while self.radio["on"]:
            if self.radio["played"] >= self.radio["n"]:
                self.radio.update(on=False, note=f"已连续播放 {self.radio['played']} 首"
                                  + (f"（{self.radio['failed']} 首解析失败被跳过）" if self.radio["failed"] else ""))
                self.notify_stream()
                return
            if consecutive_failures >= int(self.cfg.get("lx.radio_max_consecutive_failures", 5)):
                self.radio.update(on=False, note=f"连续 {consecutive_failures} 首解析失败，已停止：请检查洛雪的音源")
                self.notify_stream()
                return
            pick = self._radio_pick()
            if pick is None:
                self.radio.update(on=False, note="没有可精确播放的候选：先同步洛雪曲库，或多听几首歌")
                self.notify_stream()
                return
            track, rec = pick
            self.autodj.consume_track(track.id)
            entry = self.choose_entry(track)
            tried: List[Tuple[str, str]] = []
            outcome = "failed"
            while entry is not None and self.radio["on"]:
                self.radio.update(current=track.id, note=f"正在播放：{track.title}（{entry['source']}）", _entry=entry)
                self.notify_stream()
                self._radio_outcome.pop(track.id, None)
                self.push([{"track_id": track.id, "recommend_source": rec.recommend_source,
                            "strategy_id": f"radio+{rec.strategy_id}", "rank_position": rec.rank,
                            "source": entry["source"]}], play_later=False)
                outcome = self._radio_wait(track)
                if outcome != "failed":
                    break
                tried.append((entry["source"], str(entry.get("songmid"))))
                self._note_entry_failure(track.id, entry)
                entry = next((e for e in track.playable_entries if (e["source"], str(e.get("songmid"))) not in tried), None)
                if entry is not None:
                    time.sleep(1.5)
            if not self.radio["on"]:
                self.notify_stream()
                return
            self.radio["history"].append(track.id)
            self.radio.update(current=None, _entry=None)
            if outcome == "failed":
                self.radio["failed"] += 1
                consecutive_failures += 1
                self.radio["note"] = f"《{track.title}》各音源都解析失败，已跳过"
                self.notify_stream()
                time.sleep(1.0)
                continue
            consecutive_failures = 0
            self.radio["played"] += 1
            if outcome == "replaced":
                self.radio.update(on=False,
                                  note=f"播放器里换成了《{(self.collector.latest or {}).get('name', '')}》，连续播放已暂停")
                self.notify_stream()
                return
            successor = self._successor()
            if successor is not None and successor[1] > 1.0:
                self.radio.update(on=False, note=f"你在洛雪里播放了《{successor[0]}》，连续播放已暂停")
                self.notify_stream()
                return

    # ---------- 采集与后台监听器 ----------
    def _on_collector_state(self, snapshot: Dict[str, Any]) -> None:
        self.notify_stream()
        self.autodj.on_player_state(snapshot)

    def set_collecting(self, on: bool) -> bool:
        with self.lock:
            if on and self.collector is None:
                self.collector = self.adapter.create_collector(
                    self.cfg, self.tracker, self.ingest, self.host, self.port,
                    on_state_change=self._on_collector_state)
                self.adapter.attach_collector(self.collector)
                if hasattr(self.collector, "start"):
                    self.collector.start()
            elif not on and self.collector is not None:
                col = self.collector
                self.collector = None
                self.adapter.attach_collector(None)
                col.stop()
            active = self.collector is not None
        self.notify_stream()
        return active

    def start_watchers(self) -> None:
        """启动内置 macOS 空闲监听、洛雪曲库 WAL 增量同步监听与 Auto-DJ 后台循环（仅真实模式）。"""
        if self.demo:
            return
        if self.cfg.get("lx.idle_watch", True) and self.idle_watcher is None:
            def on_idle(active: bool, ttl: float) -> None:
                self.tracker.set_noise("unfocused", active, ttl_seconds=ttl if active else None)
                self.autodj.wake()
                self.notify_stream()

            watcher = IdleWatcher(
                on_idle,
                threshold_seconds=float(self.cfg.get("lx.idle_threshold_seconds", 600)),
                interval_seconds=float(self.cfg.get("lx.idle_check_seconds", 30)),
            )
            if watcher.start():
                self.idle_watcher = watcher
        if self.cfg.get("lx.auto_sync_library", True) and self.sync_watcher is None and find_lx_db() is not None:
            self._init_list_membership_baseline()
            sync = LibrarySyncWatcher(
                on_sync=lambda: self.import_library(),
                interval_seconds=float(self.cfg.get("lx.auto_sync_interval_seconds", 15)),
            )
            sync.start()
            self.sync_watcher = sync
        self.autodj.ensure_queue()
        if self.autodj.enabled:
            self.autodj.start()

    def stop_watchers(self) -> None:
        self.autodj.stop()
        if self.idle_watcher is not None:
            self.idle_watcher.stop()
            self.idle_watcher = None
        if self.sync_watcher is not None:
            self.sync_watcher.stop()
            self.sync_watcher = None

    def _now_playing_snapshot(self, lx_reachable: bool) -> Optional[Dict[str, Any]]:
        raw: Optional[Dict[str, Any]] = None
        if self.collector is not None and self.collector.latest:
            with self.collector.lock:
                raw = dict(self.collector.latest)
        elif self.mode == "server":
            raw = self.adapter.player.snapshot()
            if not raw.get("name"):
                raw = None
        elif lx_reachable and not self.demo:
            try:
                raw = openapi.get_status(self.host, self.port, timeout=1.5)
            except Exception:                         # noqa: BLE001
                raw = None
        if not raw or not raw.get("name"):
            return None
        name, singer = str(raw.get("name") or ""), str(raw.get("singer") or "")
        with self.lock:
            track = self.catalog.lookup_key(name, singer)
        return {
            "status": raw.get("status"),
            "name": name,
            "singer": singer,
            "albumName": raw.get("albumName") or "",
            "progress": float(raw.get("progress") or 0.0),
            "duration": float(raw.get("duration") or 0.0),
            "collect": bool(raw.get("collect")),
            "mute": bool(raw.get("mute")),
            "volume": raw.get("volume"),
            "playbackRate": raw.get("playbackRate"),
            "play_id": raw.get("play_id"),
            "track_id": track.id if track else None,
        }

    def preferences(self) -> Dict[str, Any]:
        with self.lock:
            pref = self.processor.pref
            now = max(time.time(), float(pref.last_ts or 0.0))
            summary = pref.summary(now=now)
            summary["sessions"] = self.processor.sessions()
            active = pref.active_exclusions(now)
            summary["excluded"] = [
                {
                    "track_id": row["track_id"],
                    "name": (self.catalog.get(row["track_id"]).label if self.catalog.get(row["track_id"]) else row["track_id"]),
                    "skip_count": row["skip_count"],
                    "disliked": row["disliked"],
                    "hard": row["hard"],
                    "level": row["level"],
                    "reason": row["reason"],
                }
                for row in active
            ]
            summary["hard_excluded_count"] = sum(1 for row in summary["excluded"] if row["hard"])
            summary["soft_excluded_count"] = sum(1 for row in summary["excluded"] if not row["hard"])
            summary.pop("soft_excluded", None)
            return summary

    def status(self, probe_lx: bool = True) -> Dict[str, Any]:
        if self.mode == "server":
            ok, message = self.adapter.probe()
        elif probe_lx:
            ok, message = self.adapter.probe()
        elif self.collector is not None and self.collector.last_read > 0:
            ok, message = True, "已通过 SSE 连接洛雪开放 API"
        else:
            ok, message = self.adapter.probe()
        with self.lock:
            history = self.processor.pref.events
            events = len(history)
            sessions = self.processor.sessions()
            source_errors = sum(1 for e in history if e.get("type") == EV_SOURCE_ERROR)
            n_tracks = len(self.catalog)
            tracks_with_entries = sum(1 for t in self.catalog.tracks.values() if t.playable_entries)
            discover_tracks = sum(1 for t in self.catalog.tracks.values() if t.origin == "discover")
            library_tracks = n_tracks - discover_tracks
            cat_ver = self.catalog_version
            layers = self.engine.describe()
        with self._job_lock:
            jobs = {k: {jk: jv for jk, jv in v.items() if jk != "result"} for k, v in self.jobs.items()}
        return {
            "mode": "demo" if self.demo else "real",
            "server_mode": self.mode,
            "player_mode": self.mode,
            "user_id": self.user_id,
            "n_tracks": n_tracks,
            "n_events": events,
            "source_errors": source_errors,
            "sessions": sessions,
            "collecting": self.collector is not None,
            "autodj": self.autodj.status(),
            "mix": self.mix_status(),
            "radio": {k: v for k, v in self.radio.items() if not k.startswith("_")},
            "retry_stats": dict(self.retry_stats),
            "last_error": self.last_error,
            "library": {
                "tracks_with_entries": tracks_with_entries,
                "library_tracks": library_tracks,
                "discover_tracks": discover_tracks,
            },
            "collector": self.collector.describe() if self.collector is not None else None,
            "lx_open_api": {"reachable": ok, "message": message},
            "now_playing": self._now_playing_snapshot(ok),
            "layers": layers,
            "cf_note": self.cf_note,
            "source_health": self.source_health_summary(),
            "jobs": jobs,
            "idle_watch": self.idle_watcher is not None,
            "auto_sync": {
                "enabled": self.sync_watcher is not None,
                "sync_count": self.sync_watcher.sync_count if self.sync_watcher else 0,
                "last_sync_at": self.sync_watcher.last_sync_at if self.sync_watcher else None,
                "last_error": self.sync_watcher.last_error if self.sync_watcher else None,
            },
            "startup_seconds": self.startup_seconds,
            "catalog_version": cat_ver,
            "external_noise": sorted(self.tracker.active_external_noise(time.time())),
        }


class _AppDispatch:
    """让现有 Handler 闭包里的 `app.xxx` 自动路由到当前请求所属用户的 App。"""

    def __init__(self, root: App):
        self._root = root
        self._local = threading.local()

    def set(self, target: App) -> None:
        self._local.app = target

    def current(self) -> App:
        return getattr(self._local, "app", self._root)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.current(), name)


def make_handler(app: App):
    root_app = app
    dispatch = _AppDispatch(root_app)
    app = dispatch

    class Handler(BaseHTTPRequestHandler):
        server_version = "lxrec/0.4"

        def log_message(self, fmt, *args):           # 精简访问日志
            pass

        def _send(self, code: int, body: Any, content_type: str = "application/json; charset=utf-8",
                  download: Optional[str] = None) -> None:
            if isinstance(body, bytes):
                raw = body
            elif isinstance(body, str):
                raw = body.encode("utf-8")
            else:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            if getattr(self, "_auth_cookie", None):
                self.send_header("Set-Cookie", self._auth_cookie)
            self.end_headers()
            self.wfile.write(raw)

        def _unauthorized(self, url) -> None:
            msg = "需要访问令牌：非回环访问必须携带 ?token=... 或 Authorization: Bearer <token>（本机回环免鉴权）"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer realm="lxrec"')
            if url.path.startswith("/api/"):
                raw = json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8")
                self.send_header("Content-Type", "application/json; charset=utf-8")
            else:
                raw = ("401 " + msg).encode("utf-8")
                self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorize(self, url) -> Optional[Dict[str, str]]:
            """解析当前请求的用户并设置 app dispatch；非回环无有效令牌返回 None 并已回 401。"""
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            token = query.get("token") or ""
            via_query = bool(token)
            if not token:
                auth = self.headers.get("Authorization", "")
                if auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
            if not token:
                for part in self.headers.get("Cookie", "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == remote.TOKEN_COOKIE and v:
                        token = v.strip()
                        break
            peer = self.client_address[0]
            loopback = remote.is_loopback(peer)
            user = root_app.accounts.resolve_token(token) if token else None
            if not loopback and user is None:
                self._unauthorized(url)
                return None
            target = root_app.app_for_user(user["user_id"] if user else root_app.user_id)
            dispatch.set(target)
            self._auth_cookie = None
            self._via_query = False
            if via_query and user is not None:
                self._via_query = True
                self._auth_cookie = (f"{remote.TOKEN_COOKIE}={token}; Path=/; HttpOnly; "
                                     "SameSite=Lax; Max-Age=2592000")
            return query

        def _body(self) -> Dict[str, Any]:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def _handle_stream(self) -> None:
            """SSE 实时推送：状态变更即刻推送，空闲时每 2.5s 心跳/进度刷新。"""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            seq = -1
            try:
                while True:
                    payload = json.dumps(app.status(probe_lx=False), ensure_ascii=False)
                    chunk = f"event: status\ndata: {payload}\n\n".encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    with app._stream_cond:
                        if app._stream_seq == seq:
                            app._stream_cond.wait(timeout=2.5)
                        seq = app._stream_seq
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_GET(self) -> None:
            url = urlparse(self.path)
            query = self._authorize(url)
            if query is None:
                return
            try:
                if url.path in ("/", "/index.html"):
                    return self._send(200, load_dashboard_html(), "text/html; charset=utf-8")
                if url.path == "/api/stream":
                    return self._handle_stream()
                if url.path == "/api/status":
                    return self._send(200, app.status())
                if url.path == "/api/player":
                    return self._send(200, app.player_state())
                if url.path == "/api/player/search":
                    if app.mode != "server":
                        raise ValueError("搜歌点播仅 server 模式支持（当前是 lx 桌面模式）")
                    qtext = str(query.get("q") or "").strip()
                    if not qtext:
                        raise ValueError("缺少搜索关键词 q")
                    src = str(query.get("source") or "").strip() or None
                    limit = max(1, min(int(query.get("limit", 20) or 20), 30))
                    try:
                        res = source_host.search(app.cfg, qtext, source=src, limit=limit)
                    except source_host.SourceHostError:
                        ok_src, _msg = app.adapter.ensure_source()
                        if not ok_src:
                            raise
                        res = source_host.search(app.cfg, qtext, source=src, limit=limit)
                    items = [{
                        "name": it.get("name"), "singer": it.get("singer"), "albumName": it.get("albumName"),
                        "id": it.get("id"), "songmid": it.get("songmid"), "source": it.get("source"),
                        "interval": it.get("interval"), "img": it.get("img"), "meta": it.get("meta") or {},
                    } for it in (res.get("items") or [])]
                    return self._send(200, {
                        "ok": True, "source": res.get("source"), "requested_source": res.get("requested_source") or "",
                        "fallback": bool(res.get("fallback", False)), "errors": res.get("errors") or [],
                        "items": items,
                    })
                if url.path == "/api/player/audio":
                    if app.mode != "server" or not hasattr(app.adapter, "player"):
                        return self._send(404, {"error": "当前不是 server 网页播放器模式"})
                    cur = app.adapter.player.current or {}
                    from .audio_proxy import proxy_audio
                    return proxy_audio(self, str(cur.get("url") or ""), self.headers.get("Range"),
                                       str(cur.get("source") or ""))
                if url.path == "/api/remote":
                    if not remote.is_loopback(self.client_address[0]):
                        return self._send(403, {"error": "访问链接/令牌只允许在本机回环查询"})
                    uid = str(query.get("user") or app.user_id)
                    if root_app.accounts.get_user(uid) is None:
                        raise ValueError(f"用户不存在：{uid}")
                    toks = root_app.accounts.list_tokens(uid)
                    if toks:
                        tok = str(toks[0]["token"])
                    elif uid == root_app.user_id:
                        tok = remote.ensure_token(root_app.cfg)
                        root_app.accounts.ensure_token_for(uid, tok)
                    else:
                        tok = root_app.accounts.issue_token(uid, label="remote")
                    info = remote.access_urls(root_app.cfg, token=tok, port=int(root_app.cfg.get("server.port", 23340)))
                    info["user"] = uid
                    info["users"] = root_app.accounts.list_users()
                    return self._send(200, info)
                if url.path == "/api/users":
                    if not remote.is_loopback(self.client_address[0]):
                        return self._send(403, {"error": "用户管理只允许本机回环访问"})
                    return self._send(200, {"users": root_app.accounts.list_users()})
                if url.path == "/api/autodj":
                    return self._send(200, app.autodj.status())
                if url.path == "/api/mix":
                    return self._send(200, app.mix_status())
                if url.path == "/api/catalog":
                    q = normalize_key(query.get("q", ""))
                    q_raw = query.get("q", "").strip().lower()
                    origin = query.get("origin", "").strip()
                    with app.lock:
                        tracks = list(app.catalog.tracks.values())
                    items = []
                    for t in tracks:
                        if origin == "library" and t.origin == "discover":
                            continue
                        if origin == "discover" and t.origin != "discover":
                            continue
                        if q or q_raw:
                            hit = (
                                (q and (q in normalize_key(t.title) or q in normalize_key(t.artist_name)))
                                or (q_raw and (
                                    q_raw in t.album.lower()
                                    or q_raw in t.genre.lower()
                                    or q_raw in t.subgenre.lower()
                                    or any(q_raw in tag.lower() for tag in t.tags)
                                ))
                            )
                            if not hit:
                                continue
                        items.append(t)
                    limit = max(1, min(int(query.get("limit", 40)), 200))
                    return self._send(200, {
                        "total": len(items),
                        "items": [{
                            "id": t.id, "title": t.title, "singer": t.artist_name, "album": t.album,
                            "genre": t.genre, "subgenre": t.subgenre, "origin": t.origin,
                            "tags": list(t.tags[:8]),
                            "playable_sources": [e["source"] for e in t.playable_entries],
                        } for t in items[:limit]],
                    })
                if url.path == "/api/recommendations":
                    has_mode = "mode" in query
                    has_scope = "scope" in query
                    has_seeds = ("seed_ids" in query) or ("seed_id" in query)
                    has_n = "n" in query
                    refresh = str(query.get("refresh", "")).lower() in ("1", "true", "yes")
                    mode = query.get("mode") if has_mode else None
                    if mode is not None and mode not in ("similar", "personalized"):
                        raise ValueError("mode 只能是 similar 或 personalized")
                    scope = query.get("scope") if has_scope else None
                    if scope is not None and scope not in SCOPES:
                        raise ValueError(f"scope 只能是 {SCOPES}")
                    seeds: Optional[List[str]] = None
                    if has_seeds:
                        raw_seeds = query.get("seed_ids", "")
                        parsed = [s for s in raw_seeds.split(",") if s] if raw_seeds else []
                        if query.get("seed_id"):
                            parsed.append(query["seed_id"])
                        seeds = list(dict.fromkeys(parsed))
                    limit = int(query["n"]) if has_n else None
                    rows, note, meta = app.autodj.get_queue_view(
                        mode=mode,
                        scope=scope,
                        seed_ids=seeds,
                        limit=limit,
                        refresh=refresh,
                        record_impressions=True,
                        persist=True,
                    )
                    artist_window = app.autodj.artist_window_status()
                    return self._send(200, {
                        "items": rows,
                        "note": note,
                        "mode": meta["mode"],
                        "scope": meta["scope"],
                        "seed_ids": meta["seed_ids"],
                        "seed_labels": meta["seed_labels"],
                        "limit": meta["limit"],
                        "queue_version": meta["queue_version"],
                        "next_up_track_id": meta["next_up_track_id"],
                        "prequeued_track_id": meta["prequeued_track_id"],
                        "pinned_track_id": meta["pinned_track_id"],
                        "mix": app.mix_status(),
                        "mix_stats": app.mix_stats(rows),
                        "recent_artists": artist_window["recent_artists"],
                        "artist_window": artist_window["artist_window"],
                        "degraded": app.engine.audio.reason if app.engine.audio.degraded else "",
                    })
                if url.path == "/api/preferences":
                    return self._send(200, app.preferences())
                if url.path == "/api/jobs":
                    with app._job_lock:
                        return self._send(200, {"jobs": dict(app.jobs)})
                if url.path == "/api/export":
                    with app.lock:
                        app.processor.export()      # 先落盘，保证导出的是当前完整快照
                        data = app.cfg.path("paths.events_export_file").read_bytes()
                    return self._send(200, data, "application/x-ndjson; charset=utf-8", "events_export.jsonl")
                if url.path == "/api/lx-probe":
                    return self._send(200, dict(zip(("reachable", "message"), app.adapter.probe())))
                return self._send(404, {"error": f"未知路径 {url.path}"})
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            except Exception as exc:
                return self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self) -> None:
            url = urlparse(self.path)
            path = url.path
            if self._authorize(url) is None:
                return
            try:
                body = self._body()
                if path == "/api/player/action":
                    try:
                        res = app.player_control(str(body.get("action") or ""), body.get("value"))
                        return self._send(200, res)
                    except openapi.LXUnavailableError as exc:
                        return self._send(503, {"error": str(exc), "lx_running": False, "player": app.player_state()})
                    except openapi.LXCommandError as exc:
                        return self._send(502, {"error": str(exc), "lx_running": True, "player": app.player_state()})
                    except source_host.SourceHostError as exc:
                        return self._send(503, {"error": str(exc), "player": app.player_state()})
                if path == "/api/player/state":
                    if app.mode != "server":
                        raise ValueError("状态上报只用于 server 网页播放器模式")
                    res = app.adapter.report_client_state(body)
                    return self._send(200, {"ok": True, "player": res})
                if path == "/api/player/play":
                    if app.mode != "server":
                        raise ValueError("外部搜歌播放仅 server 模式支持")
                    item = body.get("item") if isinstance(body.get("item"), dict) else body
                    play_later = bool(body.get("play_later", False))
                    try:
                        st = app.adapter.play_external(item, play_later)
                    except source_host.SourceHostError as exc:
                        return self._send(503, {"error": str(exc)})
                    if not play_later:
                        # 用户主动搜歌点播：按实际播放的歌曲登记为主动点播，避免 Auto-DJ 误判为滑歌接管
                        state_obj = st.get("state") if isinstance(st, dict) and isinstance(st.get("state"), dict) else (st or {})
                        tr = app.catalog.lookup_key(str(state_obj.get("name") or item.get("name") or ""),
                                                    str(state_obj.get("singer") or item.get("singer") or ""))
                        if tr is not None:
                            app.autodj.on_track_played_now(tr.id)
                    return self._send(200, {"ok": True, "player": app.player_state(), "state": st})
                if path == "/api/player/launch":
                    if app.mode == "server":
                        ok_src, msg = app.adapter.ensure_source()
                        return self._send(200 if ok_src else 503, {"ok": ok_src, "message": msg})
                    if app.mode == "lx":
                        note = app.maybe_launch_lx(background=True, force=True)
                        return self._send(200, {"ok": True, "message": note or "已尝试后台启动洛雪"})
                    return self._send(400, {"error": "不支持该模式"})
                if path == "/api/users":
                    if not remote.is_loopback(self.client_address[0]):
                        return self._send(403, {"error": "用户管理只允许本机回环访问"})
                    action = str(body.get("action") or "list")
                    if action == "list":
                        return self._send(200, {"users": root_app.accounts.list_users()})
                    if action == "create":
                        u = root_app.accounts.create_user(str(body.get("user_id") or ""),
                                                          str(body.get("display_name") or ""))
                        return self._send(200, {"ok": True, "user": u})
                    if action in ("disable", "enable"):
                        u = root_app.accounts.set_disabled(str(body.get("user_id") or ""), action == "disable")
                        return self._send(200, {"ok": True, "user": u})
                    if action == "token":
                        tok = root_app.accounts.issue_token(str(body.get("user_id") or ""),
                                                            label=str(body.get("label") or ""))
                        return self._send(200, {"ok": True, "token": tok, "user_id": str(body.get("user_id") or "")})
                    if action == "revoke":
                        removed = root_app.accounts.revoke_token(str(body.get("token") or ""))
                        return self._send(200, {"ok": True, "revoked": removed})
                    if action == "tokens":
                        return self._send(200, {"tokens": root_app.accounts.list_tokens(body.get("user_id") or None)})
                    raise ValueError(f"未知用户管理动作：{action}")
                if path == "/api/events":
                    events = [body] if isinstance(body.get("type"), str) else body.get("events")
                    if not isinstance(events, list):
                        raise ValueError("需要 events 列表，或直接提交单个事件对象")
                    return self._send(200, app.ingest(events))
                if path == "/api/feedback":
                    etype = FEEDBACK_TYPES.get(str(body.get("type")))
                    track_id = str(body.get("track_id") or "")
                    if etype is None or not app.catalog.get(track_id):
                        raise ValueError("type 须为 like/unlike/dislike/playlist_add，且 track_id 在目录中")
                    app.ingest([explicit_event(etype, track_id, time.time(), app.user_id, "manual", "dashboard", None)])
                    return self._send(200, {"ok": True})
                if path == "/api/revoke":
                    if str(body.get("scope") or "").strip().lower() == "soft":
                        cleared = app.revoke_soft_exclusions()
                        return self._send(200, {"ok": True, "cleared": cleared})
                    app.revoke_exclusion(str(body.get("track_id") or ""))
                    return self._send(200, {"ok": True})
                if path == "/api/revoke-soft":
                    cleared = app.revoke_soft_exclusions()
                    return self._send(200, {"ok": True, "cleared": cleared})
                if path == "/api/noise":
                    kind = str(body.get("kind") or "")
                    if kind not in NOISE_KINDS:
                        raise ValueError(f"kind 只能是 {NOISE_KINDS}")
                    app.tracker.set_noise(kind, bool(body.get("active", True)), body.get("ttl_seconds"))
                    app.notify_stream()
                    return self._send(200, {"external_noise": sorted(app.tracker.external_noise)})
                if path == "/api/collect":
                    collecting = app.set_collecting(bool(body.get("on", True)))
                    message = (app.adapter.probe()[1] if collecting
                               else "采集已停止；当前播放按“用户停止”结算，不计负向。")
                    return self._send(200, {"collecting": collecting, "message": message})
                if path == "/api/import":
                    if app.demo:
                        raise ValueError("演示模式用的是合成曲库；导入洛雪曲库请在真实模式下执行 `./lxrec import-lx`")
                    return self._send(200, app.import_library(body.get("db"), body.get("backup"),
                                                              body.get("include_temp")))
                if path == "/api/enrich":
                    offline = bool(body.get("offline", False))
                    if body.get("async"):
                        return self._send(200, app.start_job("enrich", lambda cb: app.enrich_tags(offline=offline, on_progress=cb)))
                    return self._send(200, app.enrich_tags(offline=offline))
                if path == "/api/discover":
                    if app.demo:
                        raise ValueError("演示模式用的是合成曲库；请在真实模式下扩展发现候选池")
                    offline = bool(body.get("offline", False))
                    max_tracks = body.get("max_tracks")
                    if body.get("async"):
                        return self._send(200, app.start_job(
                            "discover",
                            lambda cb: app.discover_tracks(offline=offline, max_tracks=max_tracks, on_progress=cb),
                        ))
                    return self._send(200, app.discover_tracks(offline=offline, max_tracks=max_tracks))
                if path == "/api/autodj":
                    return self._send(200, app.autodj.configure(
                        enabled=body.get("enabled") if "enabled" in body else None,
                        mode=body.get("mode") if "mode" in body else None,
                        scope=body.get("scope") if "scope" in body else None,
                        limit=body.get("limit") if "limit" in body else None,
                        prequeue_seconds=body.get("prequeue_seconds") if "prequeue_seconds" in body else None,
                        prequeue_ratio=body.get("prequeue_ratio") if "prequeue_ratio" in body else None,
                        min_played_seconds=body.get("min_played_seconds") if "min_played_seconds" in body else None,
                        seed_ids=body.get("seed_ids") if "seed_ids" in body else None,
                        refresh=bool(body.get("refresh", False)),
                    ))
                if path == "/api/autodj/action":
                    return self._send(200, app.autodj.action(
                        str(body.get("action") or ""),
                        track_id=body.get("track_id"),
                    ))
                if path == "/api/mix":
                    return self._send(200, app.update_mix(body))
                if path == "/api/radio":
                    if not body.get("on", True):
                        return self._send(200, app.radio_stop())
                    return self._send(200, app.radio_start(
                        int(body.get("n", 10)),
                        str(body.get("mode", "personalized")),
                        body.get("seed_id") or None,
                        body.get("seed_ids") or None,
                    ))
                if path == "/api/push":
                    items = body.get("items")
                    if not isinstance(items, list) or not items:
                        raise ValueError("需要 items 列表：[{track_id, recommend_source, strategy_id, rank_position}]")
                    dry_run = bool(body.get("dry_run", False))
                    play_later = bool(body.get("play_later", True))
                    results = app.push(items, dry_run=dry_run, play_later=play_later)
                    if not dry_run and not play_later:
                        for item, res in zip(items, results):
                            if res.get("opened"):
                                app.autodj.on_track_played_now(str(item.get("track_id") or ""))
                    return self._send(200, {"results": results})
                return self._send(404, {"error": f"未知路径 {path}"})
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            except Exception as exc:
                return self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    return Handler


def serve(cfg: Config, demo: bool = False, collect: Optional[bool] = None) -> None:
    app = App(cfg, demo)
    if not demo:
        app.ensure_default_token()
    auto_collect = (not demo and bool(cfg.get("server.auto_collect", True))) if collect is None else bool(collect)
    if app.mode == "server":
        ok_src, src_msg = app.adapter.ensure_source()
        _log(f"无头音源解析服务{'已就绪' if ok_src else '未就绪'}：{src_msg}")
    if auto_collect:
        if app.mode == "lx":
            ok_lx, lx_msg = openapi.probe(app.host, app.port)
            if not ok_lx and app.auto_launch_lx:
                note = app.maybe_launch_lx(background=True, force=True)
                _log(f"洛雪未运行：{lx_msg}{note}")
        started = app.set_collecting(True)
        _log(f"采集{'已启动' if started else '未启动'}：{app.adapter.probe()[1]}")
    app.start_watchers()
    host, port = str(cfg.get("server.host", "127.0.0.1")), int(cfg.get("server.port", 23340))
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    show_host = remote.connect_host(host)
    _log(f"看板：http://{show_host}:{port} （模式：{'演示' if demo else '真实'} / {app.mode}；"
         f"曲库 {len(app.catalog)} 首；Auto-DJ={'开(' + app.autodj.scope + ')' if app.autodj.enabled else '关'}；"
         f"启动 {app.startup_seconds:.2f}s；Ctrl-C 退出）")
    if not remote.is_loopback(host):
        _log(f"已监听非回环地址 {host}:{port}：非回环访问强制令牌鉴权（`./lxrec remote` 打印带令牌链接/二维码）")

    def _handle_term(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_term)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop_watchers()
        if app.collector is not None:
            try:
                app.collector.stop()
            except Exception:                         # noqa: BLE001
                pass
        httpd.server_close()
        app.close()
        _log("服务已优雅退出")
