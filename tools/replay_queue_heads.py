#!/usr/bin/env python3
"""用真实事件库回放「推荐连播队列」的连续队首（只读、零推送、纯标准库）。

用途：复现并验证「每次实时刷新后队首总是同一位歌手」这类多样性问题。

做法：
1. 把 --data-dir 下的 lxrec.db / runtime_catalog.json / runtime_embeddings.json 复制到临时沙盒
   （源目录只读：事件库经 SQLite backup API 取一致性快照），并把沙盒事件库裁剪到回放起点
   T0 = 最新事件之前 --hours 小时，得到「T0 时刻的系统状态」；
2. 用真实的 App + AutoDJController 在沙盒里回放 T0 之后的真实播放序列（来自 play_end 事件与
   Auto-DJ 预排记录）：每首歌开播 → 评估（切歌结算）→ 稳定 3s 后预排队首（app.push 已替换为
   记录器，绝不触碰洛雪）→ 按真实时间回灌该曲目期间的真实事件（like / playlist_add / play_end …）；
3. 输出每次刷新后 Auto-DJ 预排的队首（= 用户接下来会听到的那一首）、是否与上一首队首同歌手、
   歌手分布；
4. --lookahead N：从回放结束时的状态出发做闭环推演（假设每首都听完），给出后续 N 首的队首序列。

用法：
  python3 tools/replay_queue_heads.py --data-dir "~/Library/Application Support/lxrec/data" --hours 1
  python3 tools/replay_queue_heads.py --no-window     # 关闭同歌手滚动窗口，对照旧行为
"""
from __future__ import annotations

import argparse
import collections
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lxrec import server  # noqa: E402
from lxrec.catalog import normalize_key  # noqa: E402
from lxrec.config import Config  # noqa: E402
from lxrec.signals import rules as R  # noqa: E402

_RUNTIME_FILES = ("runtime_catalog.json", "runtime_embeddings.json")


class FakeCollector:
    """回放用的播放器快照（与单测一致）：只提供 latest 状态，不连洛雪。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.latest: Dict[str, Any] = {}
        self.running = True
        self.sample_seconds = 3.0
        self.last_read = time.time()
        self.last_error = None

    def describe(self) -> Dict[str, Any]:
        return {"running": True, "sample_seconds": 3.0, "stats": {"samples": 1, "plays": 1, "reconnects": 0},
                "last_error": None, "sse_last_event_age": 0.1}

    def stop(self) -> None:
        self.running = False


def snapshot_db(src: Path, dst: Path) -> None:
    """经 SQLite backup API 取一致性快照（源库只读打开，可与其正在写入的进程共存）。"""
    uri = f"file:{src.as_posix()}?mode=ro"
    for attempt in range(20):
        try:
            s = sqlite3.connect(uri, uri=True, timeout=2.0)
            d = sqlite3.connect(str(dst))
            with d:
                s.backup(d)
            d.close()
            s.close()
            return
        except sqlite3.Error:
            if attempt == 19:
                raise
            time.sleep(0.25)


def read_source(data_dir: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
    """只读读取源事件库的全部事件与推送记录（回放脚本），返回 (events, pushes, 最新事件时间)。"""
    conn = sqlite3.connect(f"file:{(data_dir / 'lxrec.db').as_posix()}?mode=ro", uri=True, timeout=2.0)
    try:
        events = []
        for event_id, ts, etype, tid, pid, payload in conn.execute(
                "SELECT event_id, ts, type, track_id, play_id, payload FROM events ORDER BY ts"):
            row = json.loads(payload)
            row.update({"event_id": event_id, "ts": ts, "type": etype, "track_id": tid, "play_id": pid})
            events.append(row)
        pushes = []
        for key, track_id, ts, payload in conn.execute("SELECT key, track_id, ts, payload FROM pushes ORDER BY ts"):
            row = json.loads(payload)
            row.update({"key": key, "track_id": track_id, "ts": ts})
            pushes.append(row)
        t_end = float(conn.execute("SELECT MAX(ts) FROM events").fetchone()[0] or 0)
    finally:
        conn.close()
    return events, pushes, t_end


def build_sandbox(data_dir: Path, t0: float) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="lxrec-replay-"))
    (tmp / "data").mkdir()
    (tmp / "out").mkdir()
    snapshot_db(data_dir / "lxrec.db", tmp / "data" / "lxrec.db")
    for fname in _RUNTIME_FILES:
        if (data_dir / fname).exists():
            shutil.copyfile(data_dir / fname, tmp / "data" / fname)
    conn = sqlite3.connect(str(tmp / "data" / "lxrec.db"))
    with conn:
        conn.execute("DELETE FROM events WHERE ts > ?", (t0,))
        conn.execute("DELETE FROM settled_plays WHERE event_id NOT IN (SELECT event_id FROM events)")
        conn.execute("DELETE FROM pushes WHERE ts > ?", (t0,))
    conn.close()
    return tmp


def build_app(sandbox: Path, *, no_window: bool):
    cfg = (Config.load()
           .override("paths.data_dir", str(sandbox / "data"))
           .override("paths.output_dir", str(sandbox / "out")))
    app = server.App(cfg, demo=False)
    dj = app.autodj
    dj.stop()
    dj.enabled = True
    if no_window:
        dj.artist_window_tracks = 0
        dj.artist_cooldown_slots = 0
    return cfg, app, dj


def _track(app, tid: str):
    with app.lock:
        return app.catalog.get(str(tid))


def derive_steps(events: Sequence[Dict[str, Any]], pushes: Sequence[Dict[str, Any]], t0: float, t_end: float) -> List[Dict[str, Any]]:
    """真实播放序列：play_end 事件给出每首歌的起止；最后一首仍在播的曲目由「最后一次结算之后仍未结算的预排」推出。"""
    ends = sorted((e for e in events if e.get("type") == R.EV_PLAY_END and t0 < float(e.get("ts") or 0) <= t_end),
                  key=lambda e: float(e.get("ts") or 0))
    steps: List[Dict[str, Any]] = []
    for ev in ends:
        ts = float(ev.get("ts") or 0)
        wall = float(ev.get("wall") or 0)
        start = max(t0, ts - wall) if wall > 0 else ts
        steps.append({"tid": str(ev.get("track_id") or ""), "start": start, "end": ts, "reason": ev.get("end_reason") or ""})
    last_end = ends[-1] if ends else None
    last_end_ts = float(last_end.get("ts") or 0) if last_end else t0
    finished_after = {str(e.get("track_id") or ""): float(e.get("ts") or 0)
                      for e in events if e.get("type") == R.EV_PLAY_END}
    pending: List[Dict[str, Any]] = []
    for p in sorted(pushes, key=lambda p: float(p.get("ts") or 0)):
        pts = float(p.get("ts") or 0)
        if not (t0 <= pts <= t_end):
            continue
        if not str(p.get("strategy_id") or "").startswith("autodj"):
            continue
        tid = str(p.get("track_id") or "")
        if finished_after.get(tid, 0.0) > pts:          # 推送之后已结算 → 不再待播
            continue
        pending.append({"tid": tid, "ts": pts, "strategy_id": p.get("strategy_id")})
    # 最后一首仍在播：最后一次结算之前推出、且其后没有再结算的预排里最新的一条
    playing = [p for p in pending if p["ts"] <= last_end_ts]
    if playing:
        steps.append({"tid": playing[-1]["tid"], "start": last_end_ts, "end": t_end, "reason": "playing"})
    dedup: List[Dict[str, Any]] = []
    for st in steps:
        if dedup and dedup[-1]["tid"] == st["tid"] and abs(dedup[-1]["end"] - st["start"]) < 1.0:
            continue
        dedup.append(st)
    return dedup


def replay_open_loop(app, dj, events: Sequence[Dict[str, Any]], steps: Sequence[Dict[str, Any]], pushes_out: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    col = FakeCollector()
    app.collector = col
    app.load_lx_rows_for_lists = lambda: ([], "")      # 回放不读洛雪列表
    rows: List[Dict[str, Any]] = []
    for idx, st in enumerate(steps, start=1):
        tr = _track(app, st["tid"])
        if tr is None:
            continue
        col.latest = {
            "status": "playing", "name": tr.title, "singer": tr.artist_name,
            "duration": float(tr.duration or 240), "progress": 1.0, "mute": False, "volume": 100,
        }
        now = float(st["start"]) + 1.0
        preq = dj.status().get("prequeued_track_id")
        if preq and preq != st["tid"]:
            # 洛雪实际播的是真实日志里的曲目，而不是本回放准备预排的队首 → 标记为用户点播，绝不触发接管
            dj._recent_manual_play = (st["tid"], (normalize_key(tr.title), normalize_key(tr.artist_name)), tr.artist_name, now)
        before = len(pushes_out)
        dj.evaluate_once(now=now)
        dj.evaluate_once(now=float(st["start"]) + 4.0)
        takeover = [p for p in pushes_out[before:] if p["kw"].get("play_later") is False]
        st_ev = [e for e in events if float(st["start"]) < float(e.get("ts") or 0) <= float(st["end"])
                 and e.get("type") != R.EV_IMPRESSION]
        if st_ev:
            app.ingest(st_ev)
        snap = dj.status()
        head = snap.get("next_up") or {}
        rows.append({
            "step": idx,
            "played_track_id": st["tid"],
            "played_artist": tr.artist_name,
            "played_title": tr.title,
            "end_reason": st["reason"],
            "head_track_id": head.get("track_id"),
            "head_artist": head.get("singer"),
            "head_title": head.get("title"),
            "head_score": head.get("score"),
            "head_origin": head.get("origin"),
            "prequeued": bool(snap.get("prequeued_track_id")),
            "phase": snap.get("phase"),
            "takeover_pushes": len(takeover),
            "events": len(st_ev),
        })
    return rows


def _synthetic_play_end(app, tid: str, play_id: str, ts: float) -> Dict[str, Any]:
    tr = _track(app, tid)
    duration = float(tr.duration or 240) if tr is not None else 240.0
    return {
        "event_id": f"{play_id}:{R.EV_PLAY_END}", "type": R.EV_PLAY_END, "ts": ts, "user_id": "default",
        "track_id": tid, "play_id": play_id, "recommend_source": "queue", "strategy_id": "none", "rank_position": None,
        "album": tr.album if tr is not None else "", "duration": duration, "listened": duration, "wall": duration,
        "end_reason": R.END_ENDED, "loop_mode": False, "replay_count": 0, "seek_back_count": 0, "noise": [],
    }


def replay_closed_loop(app, dj, n: int, start_now: float, pushes_out: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """闭环推演：队首开播 → 稳定后预排新队首 → 该曲听完（完播正向信号）→ 下一首。"""
    col = app.collector
    out: List[Dict[str, Any]] = []
    now = start_now
    for i in range(n):
        snap = dj.status()
        head = snap.get("next_up") or {}
        tid = str(head.get("track_id") or "")
        tr = _track(app, tid)
        if tr is None:
            break
        was_prequeued = bool(snap.get("prequeued_track_id"))
        now += 30.0                                       # 上一首播完、队首接播
        col.latest = {
            "status": "playing", "name": tr.title, "singer": tr.artist_name,
            "duration": float(tr.duration or 240), "progress": 1.0, "mute": False, "volume": 100,
        }
        before = len(pushes_out)
        dj.evaluate_once(now=now + 1.0)
        dj.evaluate_once(now=now + 4.0)
        snap2 = dj.status()
        nxt = snap2.get("next_up") or {}
        out.append({
            "n": i + 1, "track_id": tid, "artist": tr.artist_name, "title": tr.title, "origin": tr.origin,
            "score": head.get("score"), "was_prequeued": was_prequeued,
            "next_artist": nxt.get("singer"), "next_title": nxt.get("title"),
            "takeover_pushes": sum(1 for p in pushes_out[before:] if p["kw"].get("play_later") is False),
        })
        end_ts = now + float(tr.duration or 240)
        app.ingest([_synthetic_play_end(app, tid, f"replay-{i}-{tid}", end_ts)])
        now = end_ts
    return out


def distribution(artists: Sequence[str]) -> Dict[str, Any]:
    counts = collections.Counter(artists)
    longest = 0
    cur = 0
    prev = None
    for a in artists:
        cur = cur + 1 if a == prev else 1
        prev = a
        longest = max(longest, cur)
    return {"counts": dict(counts.most_common()), "total": len(artists), "unique": len(counts),
            "longest_same_artist_streak": longest}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="用真实事件库回放推荐连播队列的连续队首（只读、零推送）")
    ap.add_argument("--data-dir", default="", help="在线数据目录（含 lxrec.db / runtime_catalog.json）；默认自动探测")
    ap.add_argument("--hours", type=float, default=1.0, help="回放最近多少小时（默认 1）")
    ap.add_argument("--lookahead", type=int, default=12, help="闭环推演后续多少首（默认 12，0 关闭）")
    ap.add_argument("--no-window", action="store_true", help="关闭同歌手滚动窗口 / 队首冷却（对照旧行为）")
    ap.add_argument("--json", default="", help="把完整回放结果写入该 JSON 文件")
    args = ap.parse_args(argv)

    candidates = [Path(args.data_dir)] if args.data_dir else []
    candidates += [Path.home() / "Library" / "Application Support" / "lxrec" / "data", ROOT / "data"]
    data_dir = next((c for c in candidates if (c / "lxrec.db").exists()), None)
    if data_dir is None:
        print("找不到 lxrec.db：请用 --data-dir 指定在线数据目录", file=sys.stderr)
        return 2

    all_events, all_pushes, t_end = read_source(data_dir)
    if t_end <= 0:
        print("事件库为空，无法回放", file=sys.stderr)
        return 2
    t0 = t_end - float(args.hours) * 3600.0

    sandbox = build_sandbox(data_dir, t0)
    _cfg, app, dj = build_app(sandbox, no_window=args.no_window)
    try:
        events = [e for e in all_events if float(e.get("ts") or 0) > t0]
        pushes = all_pushes
        steps = derive_steps(all_events, all_pushes, t0, t_end)
        result: Dict[str, Any] = {
            "data_dir": str(data_dir),
            "window": {"t0": t0, "t_end": t_end, "hours": args.hours},
            "no_window": bool(args.no_window),
            "mix": app.mix_status() if hasattr(app, "mix_status") else {},
            "queue_limit": dj.limit,
        }
        pushes_out: List[Dict[str, Any]] = []

        def fake_push(items, dry_run=False, **kw):
            pushes_out.append({"items": [dict(i) for i in items], "kw": dict(kw)})
            return [{"url": "replay://mock", "opened": True} for _ in items]

        app.push = fake_push
        rows = replay_open_loop(app, dj, events, steps, pushes_out)
        heads = [r["head_artist"] for r in rows]
        print(f"数据目录：{data_dir}")
        print(f"回放区间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t0))} → "
              f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t_end))}（{args.hours:g} 小时，{len(rows)} 首真实播放）"
              f"{'  [同歌手滚动窗口：关闭]' if args.no_window else ''}")
        print("真实播放 → 刷新后 Auto-DJ 预排的队首：")
        prev_head = None
        for r in rows:
            same = "  ← 与上一首队首同歌手" if prev_head and r["head_artist"] == prev_head else ""
            print(f"  {r['step']:2d}. 正在播 {r['played_artist']}《{r['played_title']}》({r['end_reason']}) → "
                  f"队首 {r['head_artist']}《{r['head_title']}》 {float(r['head_score'] or 0):.4f} "
                  f"[{'已预排' if r['prequeued'] else r['phase']}]{same}")
            prev_head = r["head_artist"]
        dist = distribution(heads)
        print(f"队首歌手分布：{dist['counts']}  共 {dist['total']} 首 / {dist['unique']} 位歌手 / 最长同歌手连续 {dist['longest_same_artist_streak']} 首")
        played_dist = distribution([r["played_artist"] for r in rows])
        print(f"（对照）真实已播歌手分布：{played_dist['counts']}")
        result["open_loop"] = {"rows": rows, "head_distribution": dist, "played_distribution": played_dist}

        if args.lookahead > 0:
            look = replay_closed_loop(app, dj, args.lookahead, t_end, pushes_out)
            ldist = distribution([x["artist"] for x in look])
            print(f"闭环推演后续 {len(look)} 首（假设每首听完）：")
            for x in look:
                print(f"  {x['n']:2d}. {x['artist']}《{x['title']}》 {float(x['score'] or 0):.4f} [{x['origin']}]")
            print(f"推演歌手分布：{ldist['counts']}  共 {ldist['total']} 首 / {ldist['unique']} 位歌手 / 最长同歌手连续 {ldist['longest_same_artist_streak']} 首")
            result["closed_loop"] = {"rows": look, "distribution": ldist}
        result["pushes_mocked"] = len(pushes_out)
        result["takeover_pushes"] = sum(1 for p in pushes_out if p["kw"].get("play_later") is False)

        if args.json:
            Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"完整结果已写入 {args.json}")
        return 0
    finally:
        try:
            dj.stop()
        except Exception:                                 # noqa: BLE001
            pass
        app.store.close()
        shutil.rmtree(sandbox, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
