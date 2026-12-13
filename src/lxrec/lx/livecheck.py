"""洛雪真机联调（livecheck）：在后台驱动洛雪桌面版走一遍“采集 → 推送 → 归因”链路，并逐项报告结果。

验证的是 docs/04 第 10 节的清单：开放 API 可达、SSE 字段、searchPlay 的两种模式、播放 / 暂停 / 跳过 / 进度、
收藏变化、回退重听、推荐归因、事件幂等，以及导入曲库后按 ID 精确播放（music/play，每种音源各试一首）。全部通过洛雪公开的开放 API 与 Scheme URL 完成，不读写洛雪的数据文件。

安全约束（不要去掉任何一条）：
- 联调会真的播放歌曲，所以**开始前先把洛雪静音**，记住原状态、结束后恢复；
- 洛雪正在播放时不执行（除非 --force）：不打断你正在听的歌；
- Scheme URL 用 `open -g` 发送，洛雪用 `open -g -j` 启动：不把洛雪窗口拉到前台；
- 退出洛雪给主进程发 SIGTERM，不用 AppleScript（会触发系统的“自动化”授权弹窗）；
- 测试数据写进临时目录（真实模式的曲库“边播边长”），不碰仓库的 data/ 与正式的事件库；
- 结束时暂停播放、恢复静音状态、尽量把“当前歌曲”换回联调前的那首；默认退出由本工具启动的洛雪（--keep-app 保留）；
- 静音之后立刻另起一个独立的“恢复现场”守护进程（restore_guard）：联调进程哪怕被 kill -9，它也会把静音 / 播放状态还原。
"""
from __future__ import annotations

import http.client
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..catalog import normalize_key
from ..config import Config
from ..signals.collector import PlayTracker
from ..signals.rules import LoopState, score_event
from . import pusher
from .openapi import FILTER, SSEClient, probe

LX_APP = "lx-music-desktop"
MAIN_PROCESS_HINT = "lx-music-desktop.app/Contents/MacOS/lx-music-desktop"
# 测试用的两首真实存在的歌：A 兼作“换回原歌”的兜底，B 用来验证“立刻切换 / 收藏 / 归因”
SONG_A = ("晴天", "周杰伦")
SONG_B = ("小幸运", "田馥甄")
HOLD = 10.0          # 每个状态至少停留这么久：采集器 3 秒一个样本，要保证每个播放实例被采样到

Row = Tuple[str, str, Optional[bool], str]


class Report:
    """逐项结果：ok=True 通过，False 未通过，None 跳过（前置条件不满足）。"""

    def __init__(self, stream=None):
        self.rows: List[Row] = []
        self.stream = stream

    def add(self, cid: str, title: str, ok: Optional[bool], detail: str = "") -> None:
        self.rows.append((cid, title, ok, detail))
        if self.stream is not None:
            mark = "通过" if ok else ("跳过" if ok is None else "未通过")
            print(f"  [{mark}] {cid} {title}" + (f"   {detail}" if detail else ""), file=self.stream, flush=True)

    def counts(self) -> Tuple[int, int, int]:
        passed = sum(1 for r in self.rows if r[2] is True)
        failed = sum(1 for r in self.rows if r[2] is False)
        return passed, failed, len(self.rows) - passed - failed


class Remote:
    """洛雪开放 API 的最小封装：/status 与各控制端点。"""

    def __init__(self, host: str, port: int, timeout: float = 5.0):
        self.host, self.port, self.timeout = host, int(port), timeout

    def get(self, path: str) -> Any:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            if resp.status != 200:
                raise RuntimeError(f"{path} → HTTP {resp.status} {raw[:80]}")
            try:
                return json.loads(raw)
            except ValueError:
                return raw
        finally:
            conn.close()

    def status(self) -> Dict[str, Any]:
        return self.get("/status?filter=" + FILTER)

    def control(self, name: str, **params: Any) -> Any:
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return self.get(f"/{name}" + (f"?{query}" if query else ""))

    def wait(self, pred: Callable[[Dict[str, Any]], bool], timeout: float, interval: float = 0.5,
             extend_while: Optional[Callable[[Dict[str, Any]], bool]] = None, cap: float = 0.0
             ) -> Optional[Dict[str, Any]]:
        """轮询到条件满足。extend_while：满足时把截止时间往后推（洛雪出错后会先对同一条目刷新 2 次 URL，
        窗口可见时每次最长等 100 秒，之后才自动跳过——这段时间值得等），但总时长不超过 cap 秒。"""
        start = time.time()
        end = start + timeout
        while True:
            st = self.status()
            if pred(st):
                return st
            now = time.time()
            if extend_while is not None and extend_while(st) and (not cap or now - start < cap):
                end = max(end, now + timeout)
            if now >= end:
                return None
            time.sleep(interval)


def front_app() -> str:
    """当前前台应用的名字（macOS）；用来确认联调没有抢焦点。"""
    if platform.system() != "Darwin":
        return ""
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout.strip()
        info = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True,
                              timeout=5).stdout
        return info.split('"')[3] if info.count('"') >= 4 else asn
    except (OSError, subprocess.SubprocessError, IndexError):
        return ""


def launch_hidden() -> bool:
    """后台启动洛雪：不切到前台（-g），并带上洛雪自己的 -hidden 参数——主照常创建但永不显示，只有托盘图标。

    实测 `open -j` 对 Electron 应用不管用（窗口照常出现，只是不激活）；洛雪的 -hidden 会让 ready-to-show 时不调用 showWindow()。
    """
    if platform.system() != "Darwin":
        return False
    subprocess.run(["open", "-g", "-a", LX_APP, "--args", "-hidden"], capture_output=True, timeout=20)
    return True


def app_pids() -> List[int]:
    if platform.system() != "Darwin":
        return []
    out = subprocess.run(["pgrep", "-f", MAIN_PROCESS_HINT], capture_output=True, text=True).stdout
    return [int(p) for p in out.split()]


def quit_app() -> bool:
    """结束洛雪主进程（SIGTERM）。洛雪的存储都是原子写入，直接退出不会损坏文件。"""
    pids = app_pids()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    end = time.time() + 10
    while time.time() < end and app_pids():
        time.sleep(0.5)
    return not app_pids()


def wait_ready(host: str, port: int, timeout: float) -> Tuple[bool, str]:
    end = time.time() + timeout
    while True:
        ok, message = probe(host, port, timeout=2.0)
        if ok or time.time() >= end:
            return ok, message
        time.sleep(1.5)


def sse_snapshot(host: str, port: int, seconds: float) -> Dict[str, int]:
    """订阅一小段时间，统计各字段到达了多少次（连接后应先收到一次全量状态）。"""
    counts: Dict[str, int] = {}
    client = SSEClient(host, port, timeout=seconds)
    try:
        client.connect()
        for event, _value in client.iter_events():
            counts[event] = counts.get(event, 0) + 1
    except Exception:        # 超时 / 连接关闭：统计窗口结束
        pass
    finally:
        client.close()
    return counts


def hold(seconds: float) -> None:
    time.sleep(seconds)


def analyze_events(events: Sequence[Dict[str, Any]], catalog, cfg: Config, expected: Dict[str, Any]) -> List[Row]:
    """从采集到的事件逐项判定（纯函数）。expected: muted / a_id / b_id / similar_strategy / manual_strategy。"""
    rows: List[Row] = []

    def add(cid: str, title: str, ok: Optional[bool], detail: str = "") -> None:
        rows.append((cid, title, ok, detail))

    def title_of(ev: Dict[str, Any]) -> str:
        track = catalog.get(ev.get("track_id") or "")
        return track.title if track else str(ev.get("track_id"))

    plays = [e for e in events if e.get("type") == "play_end"]
    likes = [e for e in events if e.get("type") == "like"]
    unlikes = [e for e in events if e.get("type") == "unlike"]
    errors = [e for e in events if e.get("type") == "source_error"]
    ids = [e.get("play_id") for e in plays]
    sequence = " → ".join(f"{title_of(e)}[{e.get('end_reason')}]" for e in plays)

    add("I1", "事件幂等：play_id 唯一，event_id = <play_id>:play_end",
        bool(plays) and len(set(ids)) == len(ids)
        and all(e.get("event_id") == f"{e.get('play_id')}:play_end" for e in plays), f"{len(plays)} 条 play_end：{sequence}")
    add("I2", "切歌时上一首以 end_reason=next 结算", any(e.get("end_reason") == "next" for e in plays))
    if expected.get("muted"):
        noisy = [e for e in plays if (e.get("wall") or 0) > 0]
        add("I3", "静音期间不计有效收听，并标记 volume_zero",
            bool(noisy) and all((e.get("listened") or 0) == 0 and "volume_zero" in (e.get("noise") or []) for e in noisy),
            "有效收听 / 墙钟：" + "，".join(f"{(e.get('listened') or 0):.0f}s/{(e.get('wall') or 0):.0f}s" for e in noisy))
    add("I4", "停止采集时，正在播放的那首按 stop 结算（中性）", bool(plays) and plays[-1].get("end_reason") == "stop")
    b_id = expected.get("b_id")
    add("I5", "收藏状态变化 → like / unlike 事件",
        any(e.get("track_id") == b_id for e in likes) and any(e.get("track_id") == b_id for e in unlikes),
        f"like {len(likes)} 条，unlike {len(unlikes)} 条")
    add("I6", "回退重听：进度回退 ≥ 10 秒记一次 seek_back",
        any((e.get("seek_back_count") or 0) >= 1 for e in (expected.get("seek_plays") or plays)),
        "各播放实例的 seek_back_count：" + str([e.get("seek_back_count") for e in (expected.get("seek_plays") or plays)])
        + ("（静音期间按需求不记信号：这一项用去静音的重放判定）" if expected.get("seek_plays") else ""))
    similar = [e for e in plays if e.get("recommend_source") == "similar"]
    if expected.get("similar_matched") is False:
        add("I7", "推荐归因：来源 similar + 策略 + 排位随播放记录带回", None,
            f"推的是《{expected.get('a_title')}》，洛雪搜到并播放的是《{expected.get('played_for_a')}》："
            "不是同一首歌，归因按设计对不上（记 queue），无法验证")
    else:
        add("I7", "推荐归因：来源 similar + 策略 + 排位随播放记录带回",
            any(e.get("track_id") == expected.get("a_id") and e.get("strategy_id") == expected.get("similar_strategy")
                and e.get("rank_position") == 1 for e in similar),
            "实际：" + str([(title_of(e), e.get("strategy_id"), e.get("rank_position")) for e in similar]))
    manual = [e for e in plays if e.get("recommend_source") == "manual"]
    if expected.get("manual_matched") is False:
        add("I8", "主动点播归因：来源 manual", None,
            f"推的是《{expected.get('b_title')}》，洛雪搜到并播放的是《{expected.get('played_for_b')}》："
            "不是同一首歌，归因按设计对不上（记 queue），无法验证")
    else:
        add("I8", "主动点播归因：来源 manual",
            any(e.get("track_id") == expected.get("manual_id", b_id)
                and e.get("strategy_id") == expected.get("manual_strategy") for e in manual),
            "实际：" + str([(title_of(e), e.get("strategy_id")) for e in manual]))
    add("I9", "没有归因的播放记为 queue（不给主动点播加分）", any(e.get("recommend_source") == "queue" for e in plays))
    if expected.get("exact"):
        exact = [e for e in plays if str(e.get("strategy_id") or "").startswith("livecheck-exact")]
        add("I12", "精确播放的归因随播放记录带回（strategy = livecheck-exact）", bool(exact),
            "实际：" + str([(title_of(e), e.get("recommend_source"), e.get("strategy_id")) for e in exact]))
    if errors:
        def neutral(er: Dict[str, Any]) -> bool:
            pid = er.get("play_id")
            if pid is None:                       # 根本没开始播（洛雪报 error 且时长为 0）：没有播放实例，天然中性
                return True
            return any(p.get("play_id") == pid and p.get("end_reason") == "error" for p in plays)
        failed_songs = sorted({str(er.get("track_id") or "").split("|")[0].replace("unknown:", "") for er in errors})
        add("I10", "音源失败：记 source_error，不产生任何信号",
             all(neutral(er) for er in errors)
             and all(not score_event(p, cfg, LoopState()) for p in plays if p.get("end_reason") == "error"),
             f"{len(errors)} 次，涉及 {len(failed_songs)} 首：{'、'.join(failed_songs)}")
    else:
        add("I10", "音源失败：本次未出现（正常）", True)
    scored = [(title_of(e), [s.name for s in score_event(e, cfg, LoopState())]) for e in plays]
    negative = [(t, names) for t, names in scored if any(n in ("quick_skip", "mid_switch") for n in names)]
    if expected.get("muted"):
        add("I11", "静音期间不产生任何负向信号", not negative, "判定结果：" + str(scored))
    return rows


def replay_without_noise(samples: Sequence[Tuple[float, Dict[str, Any]]], cfg: Config) -> List[Dict[str, Any]]:
    """把真实的状态样本重放一遍并去掉静音标记：同样的播放若没有静音，会被判成什么信号（离线核验信号规则）。"""
    tracker = PlayTracker(cfg, resolver=lambda _t, _s: (None, None))
    events: List[Dict[str, Any]] = []
    for now, state in samples:
        clean = {k: v for k, v in state.items() if k != "mute"}
        clean["volume"] = 1.0
        events += tracker.on_sample(clean, now)
    events += tracker.flush(samples[-1][0] + 1 if samples else time.time())
    return events


def describe_replay(events: Sequence[Dict[str, Any]], cfg: Config) -> List[str]:
    out: List[str] = []
    for ev in events:
        if ev.get("type") != "play_end":
            continue
        sigs = score_event(ev, cfg, LoopState())
        name = str(ev.get("track_id") or "").split("|")[0].replace("unknown:", "")
        ratio = (ev.get("listened") or 0) / (ev.get("duration") or 1)
        out.append(f"{name}：听了 {ev.get('listened') or 0:.0f}s / {ev.get('duration') or 0:.0f}s（{ratio:.0%}），"
                   f"结束={ev.get('end_reason')}，回退 {ev.get('seek_back_count')} 次 → "
                   + ("、".join(f"{s.name}({s.weight:+g})" for s in sigs) or "无信号"))
    return out


def lx_data_file() -> Optional[Path]:
    """洛雪的 data.json：记着“上次播放”指向哪个列表的第几首。播放“稍后播放”里的歌会把这个指针挪走。"""
    system = platform.system()
    if system == "Darwin":
        p = Path.home() / "Library" / "Application Support" / "lx-music-desktop" / "LxDatas" / "data.json"
    elif system == "Windows":
        p = Path(os.environ.get("APPDATA", str(Path.home()))) / "lx-music-desktop" / "LxDatas" / "data.json"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        p = Path(base) / "lx-music-desktop" / "LxDatas" / "data.json"
    return p if p.exists() else None


GUARD_TTL = 15 * 60       # 守护进程最多等这么久（正常联调约 4 分钟）


def start_restore_guard(host: str, port: int, original_mute: bool, was_playing: bool) -> "subprocess.Popen":
    """独立进程：主进程没了（正常结束或被强杀）之后，把洛雪的静音 / 播放状态还原。"""
    return subprocess.Popen(
        [sys.executable, "-m", "lxrec.lx.restore_guard", host, str(port), "1" if original_mute else "0",
         "1" if was_playing else "0", str(os.getpid()), str(GUARD_TTL)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def stop_restore_guard(guard: "subprocess.Popen") -> None:
    if guard is None or guard.poll() is not None:
        return
    guard.terminate()
    try:
        guard.wait(timeout=5)
    except subprocess.TimeoutExpired:
        guard.kill()


def snapshot_pointer() -> Optional[bytes]:
    p = lx_data_file()
    try:
        return p.read_bytes() if p else None
    except OSError:
        return None


def restore_pointer(snapshot: Optional[bytes]) -> bool:
    """把 data.json 原样写回。只能在洛雪已退出时调用（运行中它会覆盖回去）。"""
    p = lx_data_file()
    if p is None or snapshot is None:
        return False
    try:
        tmp = p.with_name(p.name + ".lxrec-tmp")
        tmp.write_bytes(snapshot)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def run(cfg: Config, launch: bool = False, keep_app: bool = False, force: bool = False,
        songs: Optional[Dict[str, Tuple[str, str]]] = None, step_timeout: float = 30.0,
        data_dir: Optional[str] = None, host: Optional[str] = None, port: Optional[int] = None, stream=None
        ) -> Dict[str, Any]:
    """执行联调。返回 {report, events, replay, exit_code, launched, restored}。exit_code：0 全部通过，1 有未通过，2 中止。"""
    from ..server import App  # 延迟导入：server 会加载看板页面等，只有真跑联调时才需要

    host = host or str(cfg.get("lx.openapi_host", "127.0.0.1"))
    port = int(port or cfg.get("lx.openapi_port", 23330))
    songs = {"a": SONG_A, "b": SONG_B, **(songs or {})}
    (a_title, a_singer), (b_title, b_singer) = songs["a"], songs["b"]
    rep = Report(stream)
    result: Dict[str, Any] = {"report": rep, "events": [], "replay": [], "exit_code": 2, "launched": False, "restored": {}}

    ok, message = probe(host, port)
    if not ok and launch:
        before = front_app()
        result["pointer_before"] = snapshot_pointer()      # 联调会挪动洛雪的“上次播放”指针：先把文件原样存下来
        result["launched"] = launch_hidden()
        ok, message = wait_ready(host, port, 60) if result["launched"] else (False, "这个系统上无法后台启动，请手动打开洛雪")
        rep.add("L0", "后台启动洛雪（不抢焦点）", ok, f"前台应用：{before} → {front_app()}" if ok else message)
    if not ok:
        rep.add("L0", "开放 API 可达", False, message.rstrip("。") + "。在洛雪 设置 → 开放 API 里勾选“启用开放 API 服务”")
        if result["launched"] and not keep_app:                 # 启动了却连不上：不能把一个隐藏的洛雪留在后台
            quit_app()
            restore_pointer(result.get("pointer_before"))
        return result
    rep.add("L0", "开放 API 可达", True, message)

    lx = Remote(host, port)
    st0 = lx.status()
    if st0.get("status") == "playing" and not force:
        rep.add("L1", "洛雪当前没有在播放（不打断你）", False,
                f"正在播放《{st0.get('name')}》；加 --force 才会在播放中联调")
        return result
    rep.add("L1", "洛雪当前没有在播放（不打断你）", True,
            f"初始：status={st0.get('status')} 歌={st0.get('name')!r} 静音={st0.get('mute')} 音量={st0.get('volume')}")

    restore = {"mute": bool(st0.get("mute")), "name": st0.get("name") or "", "singer": st0.get("singer") or "",
               "was_playing": st0.get("status") == "playing"}
    result["restored"] = restore
    app = None
    guard: Optional["subprocess.Popen"] = None
    tmp = Path(data_dir) if data_dir else Path(tempfile.mkdtemp(prefix="lxrec-livecheck-"))
    local = (cfg.override("paths.data_dir", str(tmp)).override("paths.output_dir", str(tmp / "out"))
             .override("lx.openapi_host", host).override("lx.openapi_port", port))
    samples: List[Tuple[float, Dict[str, Any]]] = []
    expected: Dict[str, Any] = {"muted": True}
    try:
        lx.control("mute", mute="true")
        st = lx.wait(lambda s: s.get("mute") is True, 5)
        guard = start_restore_guard(host, port, restore["mute"], restore["was_playing"])
        rep.add("L2", "联调前先静音（结束后恢复；另起守护进程，联调被强杀也会还原）",
                st is not None and st.get("mute") is True)

        app = App(local, demo=False)                       # 真实模式：曲库边播边长，数据都在临时目录
        try:                                                # 导入洛雪曲库（只读）：有精确条目的歌才能按 ID 直接播放
            stats = app.import_library()
            rep.add("L0b", "导入洛雪曲库（只读）", stats["playable"] > 0,
                    f"{stats['tracks']} 首歌、{stats['playable']} 个可精确播放的条目（{stats['source']}）")
        except Exception as exc:                           # noqa: BLE001
            rep.add("L0b", "导入洛雪曲库（只读）", None, f"{type(exc).__name__}: {exc}")
        original = app.tracker.on_sample

        def recording(state: Dict[str, Any], now: float) -> List[Dict[str, Any]]:
            samples.append((now, dict(state)))
            return original(state, now)

        app.tracker.on_sample = recording                  # type: ignore[assignment]
        app.set_collecting(True)
        counts = sse_snapshot(host, port, 4.0)
        rep.add("L3", "SSE 订阅：连接后先收到一次全量状态，之后只推变化字段", sum(counts.values()) >= 8,
                "字段事件数：" + json.dumps(counts, ensure_ascii=False))

        def started(s: Dict[str, Any]) -> bool:
            return bool(s.get("name")) and s.get("status") == "playing" and float(s.get("duration") or 0) > 0

        def switch_from(title: str) -> Callable[[Dict[str, Any]], bool]:
            return lambda s: started(s) and (s.get("name") != title or float(s.get("progress") or 0) < 6)

        def exact_play_any(candidates: List[Any], strategy: str) -> Tuple[Any, Optional[Dict[str, Any]]]:
            """按 ID 精确播放，最多试 3 首，直到有一首真的播出来。返回 (那首歌, 状态)。"""
            for target in candidates[:3]:
                app.push([{"track_id": target.id, "recommend_source": "similar", "strategy_id": strategy,
                           "rank_position": 1}], play_later=False)
                got = lx.wait(lambda s, title=target.title: started(s) and s.get("name") == title, step_timeout)
                if got is not None:
                    return target, got
            return None, None

        def switch_note(requested: str, t_push: float, played: str) -> str:
            """播出来的和点的不一样时，从采样记录里找原因（真机上最常见的是音源解析失败 + 洛雪自动跳过）。"""
            if played == requested:
                return ""
            failed = list(dict.fromkeys(str(s_.get("name") or "") for t, s_ in samples
                                        if t >= t_push and s_.get("status") == "error"))
            if requested in failed:
                return (f"洛雪搜到了《{requested}》，但音源解析不出它（status=error），"
                        "按洛雪的“出错自动跳过”切到了下一首能播的")
            if failed:
                return f"中间有 {len(failed)} 首音源解析失败被洛雪跳过（{'、'.join(failed[:3])}）"
            return "洛雪跨音源搜索取的是第一个结果，和点的不一样"

        # 1) 按 ID 精确播放（主路径）：曲库里每种音源各试一首。music/play 不经搜索，字段格式必须完全对。
        sources = sorted({e["source"] for t in app.catalog.tracks.values() for e in t.playable_entries})
        if not sources:
            rep.add("L3b", "按 ID 精确播放（music/play，不经搜索）", None, "曲库里没有可精确播放的条目")
        else:
            results = []
            for source in sources:
                # 每种音源最多试 3 首：单首歌在某个音源不可用是常事（版权 / 下架），不代表载荷格式不对
                cands = [t for t in app.catalog.tracks.values() if any(e["source"] == source for e in t.playable_entries)]
                attempts: List[str] = []
                ok = False
                for target in cands[:3]:                  # 每种音源最多试 3 首：单曲不可用是常事，不代表载荷格式不对
                    if normalize_key(target.title) == normalize_key(str(lx.status().get("name") or "")):
                        continue
                    t0 = time.time()
                    app.push([{"track_id": target.id, "recommend_source": "similar", "strategy_id": "livecheck-exact",
                               "rank_position": 1, "source": source}], play_later=False)
                    st = lx.wait(lambda s, title=target.title: started(s) and s.get("name") == title, step_timeout)
                    failed = any(t >= t0 and s_.get("status") == "error" and s_.get("name") == target.title
                                 for t, s_ in samples)
                    hold(6)
                    if st is not None:
                        attempts.append(f"✓《{target.title}》")
                        ok = True
                        break
                    attempts.append(f"✗《{target.title}》{'音源解析失败' if failed else '没有播放（多半失败后被洛雪跳过）'}")
                results.append(f"{source} {' '.join(attempts) if attempts else '无候选'}")
                expected.setdefault("exact_sources", {})[source] = ok
            expected["exact"] = any(v for v in expected["exact_sources"].values())
            rep.add("L3b", "按 ID 精确播放（music/play，不经搜索）：每种音源试到成功为止（最多 3 首）",
                    bool(results) and all(expected["exact_sources"].values()), "；".join(results))

        # 2) searchPlay 两种模式（经洛雪的跨音源搜索；搜到的条目不一定能播）。后面一律以洛雪实际上报的歌名为准。
        pusher.open_url(pusher.search_play_url(a_title, a_singer, play_later=True))
        # 源码（addTempPlayList）：只有“没有加载任何歌曲”时才会自动开始播放；已加载（暂停 / 出错）时只入队
        expected_auto = st0.get("status") not in ("paused", "playing", "error")
        st = lx.wait(switch_from(restore["name"]), min(step_timeout, 15)) if expected_auto else None
        auto_started = st is not None
        rep.add("L4", "searchPlay playLater=true：只入队，不打断当前状态", auto_started == expected_auto,
                ("播放器里没有歌曲 → 自动开始播放" if auto_started else "已入队，没有打断当前状态"))
        before_push = str(lx.status().get("name") or "")
        if not auto_started:
            t_push = time.time()
            pusher.open_url(pusher.search_play_url(a_title, a_singer, play_later=False))
            # 洛雪出错后会对同一条目反复刷新链接（窗口可见时每次最长等 100 秒），不干等：最多等 75 秒
            st = lx.wait(switch_from(restore["name"]), step_timeout, extend_while=lambda s: s.get("status") == "error",
                         cap=75)
        else:
            t_push = time.time()
        a_real: Tuple[str, str] = ("", "")
        if st is not None:
            a_real = (str(st.get("name") or ""), str(st.get("singer") or ""))
            note = switch_note(a_title, t_push, a_real[0]) if a_real[0] != before_push or not auto_started else ""
            hold(HOLD)
            rep.add("L5", "searchPlay playLater=false：立刻开始播放", True, f"《{a_real[0]} - {a_real[1]}》"
                    + (f"（点的是《{a_title} - {a_singer}》：{note}）" if note else ""))
        else:
            last = lx.status()
            stuck = last.get("status") == "error"
            rep.add("L5", "searchPlay playLater=false：立刻开始播放", False,
                    (f"洛雪搜到了《{last.get('name')}》但音源解析失败，且在出错状态下反复刷新链接（洛雪自己的行为，"
                     "窗口可见时每次最长等 100 秒）") if stuck else f"没有开始播放（status={last.get('status')}）")
            # 用精确播放把后面的流程续上（暂停 / 进度 / 收藏 / 归因 / 跳过）
            stuck_name = normalize_key(str(last.get("name") or ""))
            recovery, got = exact_play_any([t for t in app.catalog.tracks.values()
                                            if t.playable_entries and normalize_key(t.title) != stuck_name],
                                           "livecheck-exact")
            if got is not None:
                a_real = (recovery.title, recovery.artist_name)
                st = got
                hold(HOLD)
                rep.add("L5r", "searchPlay 失败后改用按 ID 精确播放续上流程", True, f"《{recovery.title}》")

        b_real: Tuple[str, str] = ("", "")
        if st is not None:
            t0 = time.time()
            pusher.open_url(pusher.search_play_url(b_title, b_singer, play_later=False))
            st = lx.wait(switch_from(a_real[0]), step_timeout, extend_while=lambda s: s.get("status") == "error", cap=75)
            if st is not None:
                b_real = (str(st.get("name") or ""), str(st.get("singer") or ""))
            note = switch_note(b_title, t0, b_real[0]) if st is not None else ""
            rep.add("L6", "searchPlay playLater=false：立刻切到另一首", st is not None,
                    f"{time.time() - t0:.1f}s 内切到《{b_real[0]} - {b_real[1]}》" + (f"（点的是《{b_title} - {b_singer}》：{note}）" if note else "")
                    if st else f"没有切换：{switch_note(b_title, t0, str(lx.status().get('name') or ''))}")
            if st is None:
                # 用曲库里的条目把后面的流程续上（暂停 / 进度 / 收藏 / 归因 / 跳过）
                wanted = app.catalog.lookup_key(b_title, b_singer)
                cands = ([wanted] if wanted is not None and wanted.playable_entries else []) + [
                    t for t in app.catalog.tracks.values() if t.playable_entries and normalize_key(t.title) != normalize_key(a_real[0])]
                fallback, got = exact_play_any(cands, "livecheck-exact")
                if got is not None:
                    b_real = (fallback.title, fallback.artist_name)
                    st = got
                    rep.add("L6r", "searchPlay 失败后改用按 ID 精确播放续上流程", True, f"《{fallback.title}》")
        if st is not None:
            hold(HOLD)
            b_collected_before = bool(lx.status().get("collect"))
            lx.control("pause")
            paused = lx.wait(lambda s: s.get("status") == "paused", 5)
            hold(7)
            lx.control("play")
            resumed = lx.wait(lambda s: s.get("status") == "playing", 5)
            hold(7)
            rep.add("L7", "暂停 / 继续（status 在 paused / playing 间变化）", paused is not None and resumed is not None)

            cur = lx.status()
            duration = float(cur.get("duration") or 0.0)
            start = float(cur.get("progress") or 0.0)
            forward = min(start + 60.0, max(25.0, duration - 5.0))
            t_seek = time.time()
            lx.control("seek", offset=f"{forward:.1f}")
            jumped = lx.wait(lambda s: abs(float(s.get("progress") or 0) - forward) < 8, 5)
            observed = lambda: sum(1 for t, s in samples if t >= t_seek and float(s.get("progress") or 0) >= forward - 8)
            deadline = time.time() + 12
            while time.time() < deadline and observed() < 2:      # 至少两个采样点看到跳转后的位置，回退才一定能被分辨
                time.sleep(0.5)
            back = max(0.0, forward - 20.0)
            lx.control("seek", offset=f"{back:.1f}")
            back_ok = lx.wait(lambda s: float(s.get("progress") or 0) <= back + 4, 5)
            hold(7)
            jumped = jumped if observed() >= 2 else None
            rep.add("L8", "进度跳转：向前拖动 / 回退 ≥ 10 秒", jumped is not None and back_ok is not None,
                    f"{start:.0f}s → {forward:.0f}s → {back:.0f}s")

            # 收藏：如果这首歌本来就在你的收藏里，就反过来做（先取消再收藏），保证结束时状态不变
            first, second = ("uncollect", "collect") if b_collected_before else ("collect", "uncollect")
            lx.control(first)
            flipped = lx.wait(lambda s: s.get("collect") is (not b_collected_before), 6)
            hold(7)                                                     # 至少跨两个采样点，采集器才看得到中间状态
            lx.control(second)
            restored_collect = lx.wait(lambda s: s.get("collect") is b_collected_before, 6)
            rep.add("L9", "收藏状态变化（collect 字段）", flipped is not None and restored_collect is not None,
                    f"《{b_real[0]}》原本{'已' if b_collected_before else '未'}收藏，结束时已还原")

            a = app.catalog.lookup_key(*a_real)
            b = app.catalog.lookup_key(*b_real)
            if a is None or b is None:
                rep.add("L10", "看板“立刻播放”一条推荐 → 洛雪切歌", None, "采集器还没把这两首歌登记进目录")
            else:
                expected.update(b_id=b.id, b_title=b.title, manual_strategy="dashboard_search_play")

                def push_and_see(track, source: str, strategy: str, rank: Optional[int] = None) -> Tuple[bool, bool, str, float]:
                    """看板推送一首（立刻播放）。返回（是否切歌, 洛雪播的是否就是推的这首, 洛雪实际播放的“歌 - 歌手”, 用时）。"""
                    item: Dict[str, Any] = {"track_id": track.id, "recommend_source": source, "strategy_id": strategy}
                    if rank is not None:
                        item["rank_position"] = rank
                    app.push([item], play_later=False)
                    playing_now = str(lx.status().get("name") or "")
                    t0 = time.time()
                    st = lx.wait(switch_from(playing_now), step_timeout)
                    if st is None:
                        return False, False, "", time.time() - t0
                    played = f"{st.get('name')} - {st.get('singer')}"
                    return True, (st.get("name") or "", st.get("singer") or "") == (track.title, track.artist_name), played, \
                        time.time() - t0

                # 洛雪的跨音源搜索不保证命中（searchPlay 取第一个结果）：两首歌各试一次，命中哪首就用哪首验证归因
                similar_track: Optional[Any] = None
                played_for_a = ""
                t_attr = time.time()
                for i, track in enumerate((a, b)):
                    switched, matched, played, dt = push_and_see(track, "similar", "livecheck", 1)
                    if i == 0:
                        rep.add("L10", "看板“立刻播放”一条推荐 → 洛雪切歌", switched, f"{dt:.1f}s 内切歌" if switched else "没有切换")
                    if not switched:
                        break
                    hold(HOLD)
                    if matched:
                        similar_track = track
                        break
                    played_for_a = played
                rep.add("L10b", "洛雪播的就是推过去的那首（归因能对上的前提）", similar_track is not None,
                        "" if similar_track is not None else
                        f"推的是《{a.title} - {a.artist_name}》《{b.title} - {b.artist_name}》，洛雪播的是《{played_for_a}》；"
                        + switch_note(a.title, t_attr, played_for_a.split(" - ")[0]))
                expected["similar_matched"] = similar_track is not None
                if similar_track is not None:
                    expected.update(a_id=similar_track.id, a_title=similar_track.title, similar_strategy="livecheck")
                else:
                    expected.update(a_title=a.title, played_for_a=played_for_a)

                manual_track: Optional[Any] = None
                played_for_b = ""
                t_attr_b = time.time()
                order = [b, a] if similar_track is not b else [a, b]
                for i, track in enumerate(order):
                    switched, matched, played, dt = push_and_see(track, "manual", "dashboard_search_play")
                    if i == 0:
                        rep.add("L11", "看板“在洛雪播放种子歌”（主动点播）→ 洛雪切歌", switched,
                                f"{dt:.1f}s 内切歌" if switched else "没有切换")
                    if not switched:
                        break
                    hold(HOLD)
                    if matched:
                        manual_track = track
                        break
                    played_for_b = played
                rep.add("L11b", "洛雪播的就是推过去的那首（归因能对上的前提）", manual_track is not None,
                        "" if manual_track is not None else
                        f"洛雪播的是《{played_for_b}》" + switch_note(b.title, t_attr_b, played_for_b.split(" - ")[0]))
                expected["manual_matched"] = manual_track is not None
                if manual_track is not None:
                    expected.update(manual_id=manual_track.id, b_title=manual_track.title)   # I5 仍看 L9 里那首（b_id）
                else:
                    expected.update(played_for_b=played_for_b)

                if manual_track is not None or played_for_b:
                    lx.control("skip-next")
                    st = lx.wait(switch_from(str(lx.status().get("name") or "")), step_timeout)
                    rep.add("L12", "skip-next：切到下一首", st is not None, f"现在播放《{st.get('name')}》" if st else "")
                    hold(HOLD)
    except Exception as exc:                              # 任何一步出错都要走到 finally 去恢复现场
        rep.add("L99", "联调过程没有抛异常", False, f"{type(exc).__name__}: {exc}")
    finally:
        if app is not None:
            try:
                app.set_collecting(False)                 # 停止采集：正在播放的那首按 stop 结算
                result["events"] = app.store.load_events()
            except Exception as exc:                      # noqa: BLE001
                rep.add("L98", "停止采集", False, f"{type(exc).__name__}: {exc}")
        try:
            lx.control("play" if restore["was_playing"] else "pause")
            if not result["launched"] and restore["name"] and lx.status().get("name") != restore["name"]:
                # 用的是你自己开着的洛雪：不能像“自己启动”那样在退出后整体还原指针文件，
                # 退而求其次把“当前歌曲”切回联调前那首（洛雪记住的“上次播放”跟着回到它）
                original = app.catalog.lookup_key(restore["name"], restore["singer"]) if app is not None else None
                if original is not None and original.playable_entries:      # 曲库里有：按 ID 精确切回
                    app.push([{"track_id": original.id, "recommend_source": "manual", "strategy_id": "livecheck-restore"}],
                             play_later=False)
                else:
                    pusher.open_url(pusher.search_play_url(restore["name"], restore["singer"], play_later=False))
                if lx.wait(lambda s: s.get("name") == restore["name"], 10) and not restore["was_playing"]:
                    lx.control("pause")
            lx.control("mute", mute="true" if restore["mute"] else "false")
            final = lx.status()
            rep.add("L100", "恢复现场：静音状态还原、播放暂停、当前歌曲换回联调前那首",
                    final.get("mute") is restore["mute"]
                    and (final.get("status") != "playing" or restore["was_playing"])
                    and (not restore["name"] or final.get("name") == restore["name"]),
                    f"现在：静音={final.get('mute')} 歌={final.get('name')!r} status={final.get('status')}"
                    f"（联调前：歌={restore['name']!r}）")
        except Exception as exc:                          # noqa: BLE001
            rep.add("L100", "恢复现场", False, f"{type(exc).__name__}: {exc}——请手动检查洛雪的静音与播放状态")
        finally:
            stop_restore_guard(guard)                     # 现场已由主进程恢复，守护进程可以退了
        if result["launched"] and not keep_app:
            rep.add("L101", "退出由联调启动的洛雪", quit_app())
        if result["launched"] and not keep_app:
            rep.add("L102", "还原洛雪的“上次播放”指针（联调不改你的列表，但播放会挪动这个指针）",
                    restore_pointer(result.get("pointer_before")))

    replay_events = replay_without_noise(samples, cfg)
    if expected.get("muted"):
        expected["seek_plays"] = [e for e in replay_events if e.get("type") == "play_end"]
    for row in analyze_events(result["events"], app.catalog if app else _EmptyCatalog(), cfg, expected):
        rep.add(*row)
    result["replay"] = describe_replay(replay_events, cfg)
    result["samples"] = [{"t": round(now, 1), "name": st.get("name"), "status": st.get("status"),
                         "progress": round(float(st.get("progress") or 0), 1), "mute": st.get("mute")}
                        for now, st in samples]
    passed, failed, _skipped = rep.counts()
    result["exit_code"] = 1 if failed else 0
    return result


class _EmptyCatalog:
    def get(self, _track_id: str) -> None:
        return None
