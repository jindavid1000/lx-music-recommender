"""给曲库里的歌算真实音频向量（CLAP）与零样本标签：洛雪播、我们流式听、算完即丢。

流程（每首歌）：
1. 按 ID 精确推送（music/play）→ 等洛雪真的开始播放（进度 > 1 秒）；
2. 通过远程调试端口监听洛雪自己的网络请求（Network 事件），拿到这首歌的音频请求 URL；
3. 让洛雪的浏览器内核把这个 URL 读回来（Network.loadNetworkResource：用它自己的缓存、Cookie、请求头，
   所以签名 URL 过期、命中缓存等情况都能读），只在内存里；ffmpeg 解成 48 kHz 单声道 PCM 的前 N 秒；
4. 取两段 30 秒（第 15–45 秒、第 45–75 秒）：CLAP 向量取平均（512 维）写进运行时目录，供“听起来像”的相似度用。
   推断类标签（CLAP 零样本情绪 / 编曲、BPM / 能量档位、歌词情绪）默认**不写**——真机上错得多（见 collect_profile），
   需要时用 lx.tags_from_clap / lx.tags_from_audio_features / lx.tags_from_lyrics 打开。

洛雪需要带 --remote-debugging-port 启动（`--relaunch` 会代劳：退出、重新启动、等它就绪）。全程静音。
音频不写盘、不缓存：和洛雪播放时一样只在内存里流一遍，算完向量就丢。
"""
from __future__ import annotations

import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from ..config import Config
from . import audio_capture, audio_features, lyrics
from .cdp import CDP, CDPError
from .livecheck import Remote, quit_app, start_restore_guard, stop_restore_guard, wait_ready


def is_playing(title: str):
    return lambda s: bool(s.get("name")) and s.get("status") == "playing" and s.get("name") == title


def relaunch_lx(port: int, open_api_port: int) -> None:
    """退出洛雪，再带着远程调试端口启动（不切到前台）。"""
    quit_app()
    time.sleep(1.0)
    subprocess.run(["open", "-g", "-a", "lx-music-desktop", "--args", f"--remote-debugging-port={port}"],
                  capture_output=True, timeout=20)
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            CDP(port).close()
            return
        except (CDPError, OSError):
            time.sleep(1.5)
    raise CDPError("重新启动后远程调试端口仍不可用")


def analysis_windows(seconds: float, start: float, n: int = 2) -> List[float]:
    """每首歌取哪几段的起点（秒）：避开前奏，覆盖歌曲中段。"""
    return [start + i * seconds for i in range(n)]


def collect_profile(cfg: Config, prof: Dict[str, Any], feats: Optional[Dict[str, Any]],
                    lyric_tags: List[str]) -> Dict[str, Any]:
    """按配置决定这次往目录里写什么（纯函数）。

    默认只写 CLAP 向量（给“听起来像”的相似度用）。三类推断标签都默认关闭，原因都是真机上看到的具体错标：
    - lx.tags_from_clap        CLAP 零样本情绪 / 编曲：粗标签（《爱爱爱》被判成“伤感”，《一眼万年》“欢快”）
    - lx.tags_from_audio_features  BPM / 能量档位：节拍八度歧义没解决，慢歌常被测成两倍（《十年》125）
    - lx.tags_from_lyrics      歌词情绪：词表把情歌词汇当成“甜蜜”（《十年》被判成“歌词情绪:甜蜜”）
    """
    tags: List[str] = []
    out: Dict[str, Any] = {"tags": tags, "bpm": None, "energy_db": None}
    if cfg.get("lx.tags_from_audio_features") and feats is not None:
        tags += feats["tags"]
        out["bpm"], out["energy_db"] = feats["bpm"], feats["energy_db"]
    if cfg.get("lx.tags_from_clap"):
        tags += prof["tags"]
    if cfg.get("lx.tags_from_lyrics"):
        tags += lyric_tags
    out["tags"] = list(dict.fromkeys(tags))
    return out


def profile_tags(feats: Dict[str, Any]) -> List[str]:
    """节奏 / 能量档案里能当标签用的档位（纯函数，便于测试）。"""
    bpm, db = feats.get("bpm"), feats.get("energy_db")
    tags = []
    for tag in (audio_features.band_tag(bpm, audio_features.TEMPO_BANDS) if bpm else None,
                audio_features.band_tag(db, audio_features.ENERGY_BANDS) if db is not None else None):
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def run(cfg: Config, port: int = 9333, limit: Optional[int] = None, relaunch: bool = False,
        seconds: float = 30.0, stream: Any = None, dry_run: bool = False, force: bool = False) -> Dict[str, Any]:
    from ..server import App

    out = lambda *a: print(*a, file=stream or sys.stdout, flush=True)
    try:
        cdp = CDP(port)
    except CDPError as exc:
        if not relaunch:
            raise
        out(f"远程调试端口不可用（{exc}），重新启动洛雪…")
        relaunch_lx(port, int(cfg.get("lx.openapi_port", 23330)))
        cdp = CDP(port)
    app = App(cfg, demo=False)
    lx = Remote("127.0.0.1", int(cfg.get("lx.openapi_port", 23330)))
    before = lx.status()
    restore = {"mute": bool(before.get("mute")), "name": str(before.get("name") or ""),
               "singer": str(before.get("singer") or ""), "was_playing": before.get("status") == "playing"}
    stats: Dict[str, Any] = {"candidates": 0, "embedded": 0, "unplayable": 0, "no_url": 0, "failed": 0,
                             "details": [], "seconds": 0.0}
    guard = None
    try:
        cdp_port_ok = wait_ready("127.0.0.1", int(cfg.get("lx.openapi_port", 23330)), 30)
        if not cdp_port_ok[0]:
            raise CDPError("洛雪开放 API 没有就绪：" + cdp_port_ok[1])
        done = set(app.catalog.audio.keys())
        cands = [t for t in app.catalog.tracks.values() if t.playable_entries and (force or t.id not in done)]
        cands.sort(key=lambda t: (t.artist_name, t.title))
        # 洛雪对“当前这首歌”再推一次只会原地续播、不发新的音频请求，读不到 URL：把它排到最后，等别的歌把它顶下去
        current = str(before.get("name") or "")
        cands.sort(key=lambda t: t.title == current)
        if limit:
            cands = cands[:int(limit)]
        stats["candidates"] = len(cands)
        out(f"待处理 {len(cands)} 首（已有 CLAP 向量 {len(done)} 首）。")
        if not cands:
            return stats
        if dry_run:
            return stats
        from .clap_embed import ClapEmbedder

        cdp.enable_network()
        out("加载 CLAP 模型…")
        t0 = time.time()
        embedder = ClapEmbedder()
        out(f"模型就绪（{time.time() - t0:.0f}s）。开始：全程静音，每首歌约 10–20 秒。")
        lx.control("mute", mute="true")
        guard = start_restore_guard("127.0.0.1", int(cfg.get("lx.openapi_port", 23330)), restore["mute"], restore["was_playing"])
        max_bytes = int(cfg.get("lx.embed_stream_bytes", 6 * 1024 * 1024))
        start = float(cfg.get("lx.embed_start_seconds", 15))
        for i, track in enumerate(cands, start=1):
            entry = app.choose_entry(track)
            app.push([{"track_id": track.id, "recommend_source": "similar", "strategy_id": "embed-audio",
                      "rank_position": 1, "source": entry["source"]}], play_later=False)
            # 洛雪发出音频请求比“进度开始走”早得多：一边等它播，一边等媒体请求事件
            pushed_at = time.time()
            media = None
            deadline = time.time() + 25
            while time.time() < deadline and media is None:
                media = cdp.wait_media_url(pushed_at - 0.5, timeout=1.0)
                if media is not None:
                    break
                st = lx.status()
                if st.get("status") == "error" and st.get("name") == track.title:
                    break                                     # 这一首解析失败：洛雪自己进入出错状态
                time.sleep(0.5)
            detail: Dict[str, Any] = {"title": track.title, "singer": track.artist_name, "source": entry["source"]}
            if media is None:
                last = lx.status()
                detail["result"] = "unplayable" if last.get("status") == "error" or last.get("name") != track.title else "no_url"
                stats[detail["result"]] += 1
                stats["details"].append(detail)
                out(f"[{i}/{len(cands)}] ✗ {track.title} - {track.artist_name}：没有播出来（{detail['result']}）")
                continue
            try:
                try:                                         # 首选：洛雪的浏览器内核替我们读（带它的缓存与请求头）
                    data = cdp.load_resource(media["url"], max_bytes)
                except CDPError:                              # 退路：自己直接取流
                    data, _total = audio_capture.stream_audio(media["url"], max_bytes)
                windows = [pcm for pcm in (audio_capture.decode_pcm(data, seconds, start=s) for s in analysis_windows(seconds, start))
                           if len(pcm) >= 4 * 48000 * 5]                 # 不够 5 秒的窗口不算（30 秒试听只有第一段）
                prof = embedder.profile(windows)
                feats = audio_features.profile(windows) if cfg.get("lx.tags_from_audio_features") else None
                if feats is not None:
                    feats["tags"] = profile_tags(feats)
                lyric_tags: List[str] = []
                if cfg.get("lx.tags_from_lyrics"):                # 歌曲正在洛雪里播放：读一次歌词推断情绪，只留标签
                    try:
                        lyric = lx.get("/lyric-all")
                        lyric_tags = lyrics.mood_tags(str(lyric.get("lyric") or lyric.get("lxlyric") or "") if isinstance(lyric, dict) else "")
                    except Exception:                            # noqa: BLE001 - 歌词拿不到不影响向量
                        lyric_tags = []
                profile = collect_profile(cfg, prof, feats, lyric_tags)
                app.set_embedding(track.id, prof["vector"], tags=profile["tags"], bpm=profile["bpm"], energy_db=profile["energy_db"])
                stats["embedded"] += 1
                detail.update(result="ok", windows=len(windows), **profile)
                extra = f"，{profile['bpm']} BPM，{profile['energy_db']} dB" if profile["bpm"] else ""
                out(f"[{i}/{len(cands)}] ✓ {track.title} - {track.artist_name}：{len(windows)} 段 × {seconds:g}s"
                    f"{extra} → {'、'.join(profile['tags']) or '向量已写入'}")
            except Exception as exc:                        # noqa: BLE001 - 单首失败不影响其它
                stats["failed"] += 1
                detail.update(result="failed", error=f"{type(exc).__name__}: {str(exc)[:120]}")
                out(f"[{i}/{len(cands)}] ✗ {track.title}：{detail['error']}")
            stats["details"].append(detail)
        stats["seconds"] = round(time.time() - t0, 1)
        return stats
    finally:
        cdp.close()
        try:
            lx.control("play" if restore["was_playing"] else "pause")
            if restore["name"] and lx.status().get("name") != restore["name"]:
                original = app.catalog.lookup_key(restore["name"], restore["singer"])
                if original is not None and original.playable_entries:
                    app.push([{"track_id": original.id, "recommend_source": "manual", "strategy_id": "embed-audio-restore"}],
                             play_later=False)
                    if lx.wait(lambda s: s.get("name") == restore["name"], 10) and not restore["was_playing"]:
                        lx.control("pause")
            lx.control("mute", mute="true" if restore["mute"] else "false")
        except Exception as exc:                            # noqa: BLE001
            out(f"恢复现场失败：{type(exc).__name__}: {exc}——请手动检查洛雪的静音与播放状态")
        finally:
            stop_restore_guard(guard)
            app.store.close()
