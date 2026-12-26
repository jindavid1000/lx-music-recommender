"""命令行入口：lxrec <init|fetch-hetrec|eval|report|serve|collect|recommend|export|probe|livecheck|import-lx|enrich-tags|discover|embed-audio|autodj|mix|service>

不安装也能用：项目根目录下的 ./lxrec 会把 src 加入 PYTHONPATH 后调用本模块。
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from typing import Any, Dict, List, Optional

from .config import Config, PROJECT_ROOT
from .lx.livecheck import SONG_A, SONG_B
from . import remote


def _cfg(args: argparse.Namespace) -> Config:
    return Config.load(getattr(args, "config", None))


def cmd_init(args: argparse.Namespace) -> int:
    from .data import generator as G

    cfg = _cfg(args)
    bundle = G.ensure_bundle(cfg, force=args.force)
    catalog = bundle["catalog"]
    train, test, counts = G.split_interactions(bundle["interactions"], float(cfg.get("dataset.test_ratio", 0.2)))
    print(f"受控基准已就绪（种子 {cfg.get('dataset.seed')}）：{len(catalog)} 首歌，"
          f"{catalog.meta.get('n_genres')} 个流派，{catalog.meta.get('n_subgenres')} 个子流派；"
          f"音频 embedding {len(catalog.audio)} 首；"
          f"有标签 {sum(1 for t in catalog.tracks.values() if t.tags)} 首；"
          f"交互 {len(bundle['interactions'])} 次（训练 {len(train)} / 留出用户 {len(test)}）。")
    print("提示：这是程序生成的虚构曲库，用于验证流水线与做消融；真实数据对照用 lxrec fetch-hetrec。")
    return 0


def cmd_fetch_hetrec(args: argparse.Namespace) -> int:
    from .data import lastfm_adapter

    cfg = _cfg(args)
    try:
        target = lastfm_adapter.download(cfg.path("paths.data_dir"), timeout=args.timeout)
    except Exception as exc:
        print(f"下载失败：{type(exc).__name__}: {exc}\n可手动下载 {lastfm_adapter.HETREC_URL} "
              f"并解压到 {cfg.path('paths.data_dir') / 'hetrec2011-lastfm-2k'}")
        return 1
    print(f"Last.fm HetRec 2011 已下载并解压到 {target}")
    return 0


def sync_docs(results: Dict[str, Any], cfg: Config) -> None:
    """把实测结果回填到 docs/ 里带标记的章节：文档里的数字与 results.json 由同一段代码生成。"""
    from .eval import report as R

    docs = PROJECT_ROOT / "docs"
    R.update_marked_section(docs / "02_评测方案与结果.md", "RESULTS", R.render_results(results, cfg))
    R.update_marked_section(docs / "03_行为信号与权重配置.md", "SIGNAL_RESULTS",
                            R.e2_table(results["e2_personalized"], ("explicit_strict", "all_signals")) + "\n"
                            + R.e3_tables(results["e3_convergence"], results["meta"]["steps"]))
    steps = results["meta"]["steps"]
    drift = results.get("e5b_taste_drift") or {}
    for r in drift.values():                          # 与 render_results 相同：补上“漂移后第一步”的值
        ps = r["per_step"]["cos_pref_taste"]
        r["summary"]["per_drift_cos"] = ps[r["drift_step"]]
    weight_text = (f"#### E5 信号权重方案（同一批用户、同样 {steps} 步）\n"
                   + R.profile_table(results["e5_weight_profiles"]) + "\n"
                   + f"#### E5b 口味漂移场景（中途换口味；前四行常听用户、每 12 小时一次，后两行低频用户、每 3 天一次）\n"
                   + (R.drift_table(drift, steps) if drift else "（未运行）\n") + "\n"
                   + "#### E6 探索因子 ε（口味不变）\n"
                   + R.profile_table(results["e6_exploration"]) + "\n"
                   + "E5 / E5b / E6 的各方案使用同一批用户、同样的随机种子，差别只来自权重 / 饱和 / 衰减 / 探索的设置。\n")
    R.update_marked_section(docs / "03_行为信号与权重配置.md", "WEIGHT_RESULTS", weight_text)


def cmd_eval(args: argparse.Namespace) -> int:
    from .eval import benchmark as B
    from .eval import report as R

    cfg = _cfg(args)
    if args.quick:
        print("quick 冒烟模式：样本被大幅缩小，结果不能用于验收。")
    results = B.run_all(cfg, quick=args.quick, force=args.force)
    paths = R.write_outputs(results, cfg, PROJECT_ROOT)
    sync_docs(results, cfg)
    print(f"评测完成，用时 {results['meta']['total_seconds']} 秒。")
    for row in results["verdict"]:
        print(f"  [{'通过' if row['pass'] else '未达标'}] {row['id']} {row['metric']} = {row['value']}   达标线：{row['line']}")
    print(f"总结论：{'全部达标' if results['all_pass'] else '存在未达标项'}")
    print(f"报告：{paths['report']}")
    print(f"数据：{paths['json']}")
    if not results.get("e8_hetrec", {}).get("available"):
        print(f"真实数据对照未运行：{results.get('e8_hetrec', {}).get('reason')}")
    return 0 if results["all_pass"] else 2


def cmd_report(args: argparse.Namespace) -> int:
    """不重跑评测：用已有的 outputs/results.json 重新生成报告，并回填 docs 里的结果章节。"""
    from .eval import report as R

    cfg = _cfg(args)
    path = cfg.path("paths.output_dir") / "results.json"
    if not path.exists():
        print(f"找不到 {path}：请先运行 lxrec eval。")
        return 1
    results = json.loads(path.read_text("utf-8"))
    paths = R.write_outputs(results, cfg, PROJECT_ROOT)
    sync_docs(results, cfg)
    print(f"已重新生成：{paths['report']}")
    if results.get("e8_hetrec", {}).get("available"):
        print(f"真实数据对照：{results['e8_hetrec']['results']}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import serve

    cfg = _cfg(args).override("server.port", args.port)
    if getattr(args, "mode", None):
        cfg = cfg.override("server.mode", args.mode)
    if getattr(args, "host", None):
        cfg = cfg.override("server.host", args.host)
    cfg = _apply_source_overrides(cfg, args)
    collect = False if args.no_collect else (True if args.collect else None)
    serve(cfg, demo=args.demo, collect=collect)
    return 0


def _apply_source_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    """`--script-url` / `--script` / `--refresh-script` 覆盖音源脚本来源（web / serve 共用）。"""
    surl = getattr(args, "script_url", None)
    spath = getattr(args, "script", None)
    if spath:
        cfg = cfg.override("source.script", spath).override("source.script_url", "")
    elif surl is not None:
        cfg = cfg.override("source.script_url", surl).override("source.script", "")
    if getattr(args, "refresh_script", False) and str(cfg.get("source.script_url", "") or "").strip():
        from .lx import source_host
        try:
            got = source_host.fetch_script(cfg, force=True)
            print(f"✓ 已下载并刷新音源脚本缓存：{got}")
        except source_host.SourceHostError as exc:
            print(f"⚠ 刷新音源脚本失败（将尝试使用旧缓存/回退）：{exc}")
    return cfg


def cmd_standalone(args: argparse.Namespace) -> int:
    """一体化网页音乐服务（server 模式）：拉起无头音源解析服务 + 网页播放器 + Auto-DJ，不依赖洛雪桌面。"""
    import shutil
    from pathlib import Path
    from .server import serve

    base_cfg = _cfg(args)
    s = base_cfg.get("standalone", {}) or {}
    orig_data_dir = base_cfg.path("paths.data_dir")
    data_dir = args.data_dir or str(s.get("data_dir", "data/server"))
    port = int(args.port or s.get("port", 23341))
    host = str(args.host or s.get("host", "0.0.0.0"))
    cfg = (base_cfg.override("server.mode", "server").override("server.host", host)
           .override("server.port", port).override("paths.data_dir", data_dir))
    if not args.no_autodj:
        cfg = cfg.override("autodj.enabled", True)
    cfg = _apply_source_overrides(cfg, args)
    data_path = cfg.path("paths.data_dir")
    data_path.mkdir(parents=True, exist_ok=True)
    if not (data_path / "runtime_catalog.json").exists():
        candidates = []
        if s.get("seed_from"):
            candidates.append(Path(str(s.get("seed_from"))).expanduser())
        candidates += [orig_data_dir, PROJECT_ROOT / "data"]
        seeded = None
        for cand in candidates:
            if (cand / "runtime_catalog.json").exists():
                seeded = cand
                break
        if seeded is not None:
            for name in ("runtime_catalog.json", "runtime_embeddings.json", "artist_meta_cache.json",
                         "discover_cache.json", "catalog.json", "embeddings.json"):
                src = seeded / name
                if src.exists() and not (data_path / name).exists():
                    shutil.copy2(src, data_path / name)
            print(f"已从 {seeded} 复制只读曲库快照到独立数据目录 {data_path}（事件库/偏好/队列全新隔离）")
        else:
            print(f"提示：独立数据目录 {data_path} 暂无曲库快照；可先运行 ./lxrec import-lx 或用 --data-dir 指向已有数据")
    token = remote.ensure_token(cfg)
    info = remote.access_urls(cfg, token=token, port=port)
    print(f"一体化网页音乐服务（server 模式，独立端口 {port}，数据目录 {data_path}）")
    print(f"  本机（免令牌）：{info['local']}")
    for url in info["lan"]:
        print(f"  局域网（需令牌）：{url}")
    print(f"  令牌文件：{info['token_file']}；二维码：./lxrec remote --port {port} --qr")
    print(f"  Auto-DJ：{'开（可在看板关闭）' if not args.no_autodj else '关'}")
    serve(cfg, demo=False, collect=True)
    return 0


def _local_http_base(cfg: Config, port: Optional[int] = None) -> str:
    host = remote.connect_host(str(cfg.get("server.host", "127.0.0.1")))
    return f"http://{host}:{int(port or cfg.get('server.port', 23340))}"


def cmd_remote(args: argparse.Namespace) -> int:
    """打印本机 / 局域网 / Tailscale 访问链接（局域网/Tailscale 带持久化令牌）与终端二维码。"""
    import urllib.parse
    import urllib.request
    from pathlib import Path
    from . import qr as qr_mod

    cfg = _cfg(args)
    port = int(args.port or cfg.get("server.port", 23340))
    user_id = str(args.user or "default")
    info: Optional[Dict[str, Any]] = None
    cfg_eff = cfg.override("server.port", port)
    try:
        url = f"{_local_http_base(cfg, port)}/api/remote?user={urllib.parse.quote(user_id)}"
        with urllib.request.urlopen(url, timeout=2.5) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except Exception:                                 # noqa: BLE001
        info = None
    if info is None:
        # 服务未运行：只做只读查询，绝不为了打印链接去改动/迁移本地数据库（避免碰线上库造成 mtime 变化）
        from .accounts import AccountStore
        tok = None
        if not args.no_db and Path(cfg_eff.path("paths.db_file")).exists():
            acct = AccountStore(cfg_eff.path("paths.db_file"))
            try:
                if acct.get_user(user_id) is None:
                    print(f"用户不存在：{user_id}", file=sys.stderr)
                    return 2
                toks = acct.list_tokens(user_id)
                if toks:
                    tok = str(toks[0]["token"])
                elif user_id == "default":
                    tok = remote.ensure_token(cfg_eff)
                    acct.ensure_token_for(user_id, tok)
                else:
                    tok = acct.issue_token(user_id, label="remote")
            finally:
                acct.close()
        if tok is None:
            tok = remote.ensure_token(cfg_eff)
        info = remote.access_urls(cfg_eff, token=tok, port=port)
        info["user"] = user_id
        info["from_db"] = True
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    print(f"用户：{info.get('user') or user_id}")
    print(f"本机（免令牌）：{info.get('local')}")
    lan = info.get("lan") or []
    if lan:
        for u in lan:
            print(f"局域网（需令牌）：{u}")
    else:
        print("局域网：当前配置未对局域网开放（server.host 需为 0.0.0.0 或具体局域网地址）")
    ts = info.get("tailscale") or []
    if ts:
        for u in ts:
            print(f"Tailscale（需令牌）：{u}")
    else:
        print(f"Tailscale：当前未启用；先 tailscale up，再运行 ./lxrec remote --port {port} 会打印 http://<tailscale-ip>:{port}/?token=...")
    print(f"令牌：{info.get('token') or ''}")
    print(f"令牌文件：{info.get('token_file') or ''}")
    target = (lan[0] if lan else None)
    if target and (args.qr or (sys.stdout.isatty() and not args.no_qr)):
        print()
        print(qr_mod.terminal_qr(target))
    elif target and args.qr is False and not args.no_qr:
        print("（加 --qr 可打印终端二维码；手机扫码即可打开带令牌链接）")
    return 0


def cmd_users(args: argparse.Namespace) -> int:
    """简单账号管理：创建/列出/禁用用户，签发/吊销令牌（可多设备，一用户多令牌）。"""
    import urllib.error
    import urllib.request
    from .accounts import AccountStore

    cfg = _cfg(args)
    port = int(getattr(args, "port", None) or cfg.get("server.port", 23340))
    action = args.action
    body: Dict[str, Any] = {"action": {"add": "create", "list": "list"}.get(action, action)}
    if action in ("add", "disable", "enable", "token", "tokens"):
        body["user_id"] = args.user_id or ""
    if action == "add":
        body["display_name"] = args.display or ""
    if action == "token":
        body["label"] = args.label or ""
    if action == "revoke":
        body["token"] = args.token or args.user_id or ""
    online = False
    data: Optional[Dict[str, Any]] = None
    try:
        base = _local_http_base(cfg, port)
        if action == "list":
            with urllib.request.urlopen(base + "/api/users", timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        else:
            req = urllib.request.Request(base + "/api/users", method="POST",
                                         data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        online = True
    except urllib.error.HTTPError as exc:
        print(f"用户管理失败（HTTP {exc.code}）：{exc.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    except Exception:                                 # noqa: BLE001
        data = None
    if data is None:
        cfg_eff = cfg.override("server.port", port)
        acct = AccountStore(cfg_eff.path("paths.db_file"))
        try:
            if action == "list":
                data = {"users": acct.list_users()}
            elif action == "add":
                data = {"ok": True, "user": acct.create_user(args.user_id or "", args.display or "")}
            elif action in ("disable", "enable"):
                data = {"ok": True, "user": acct.set_disabled(args.user_id or "", action == "disable")}
            elif action == "token":
                data = {"ok": True, "token": acct.issue_token(args.user_id or "", label=args.label or ""),
                        "user_id": args.user_id or ""}
            elif action == "revoke":
                data = {"ok": True, "revoked": acct.revoke_token(args.token or args.user_id or "")}
            elif action == "tokens":
                data = {"tokens": acct.list_tokens(args.user_id or None)}
        except ValueError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return 2
        finally:
            acct.close()
    if args.json:
        print(json.dumps({**data, "online": online}, ensure_ascii=False, indent=2))
        return 0
    if action == "list":
        for u in data.get("users") or []:
            print(f"{u.get('user_id')}\t{u.get('display_name') or ''}\t角色={u.get('role') or 'user'}\t"
                  f"{'已禁用' if u.get('disabled') else '启用'}\t有效令牌={u.get('active_tokens', 0)}")
        return 0
    if action == "token":
        tok = data.get("token") or ""
        uid = data.get("user_id") or args.user_id or ""
        print(f"已为用户 {uid} 签发令牌：{tok}")
        print(f"查看链接：./lxrec remote --user {uid} --port {port}")
        return 0
    if action == "revoke":
        print("✓ 令牌已吊销" if data.get("revoked") else "未找到该令牌（可能已吊销）")
        return 0
    if action == "tokens":
        for tk in data.get("tokens") or []:
            print(f"{tk.get('token')}\t用户={tk.get('user_id')}\t标签={tk.get('label') or ''}\t"
                  f"{'已吊销' if tk.get('revoked') else '有效'}")
        return 0
    if action == "add":
        u = data.get("user") or {}
        print(f"✓ 已创建用户 {u.get('user_id')}（{u.get('display_name') or ''}）")
        return 0
    if action in ("disable", "enable"):
        u = data.get("user") or {}
        print(f"✓ 用户 {u.get('user_id')} 已{'禁用' if u.get('disabled') else '启用'}")
        return 0
    print(json.dumps(data, ensure_ascii=False))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    """只跑采集（不看板）：把洛雪的播放行为写进本地 SQLite。"""
    from .catalog import Catalog
    from .lx import openapi
    from .signals.collector import Collector, PlayTracker
    from .signals.pipeline import SignalProcessor
    from .signals.store import EventStore

    cfg = _cfg(args)
    ok, message = openapi.probe(args.host or cfg.get("lx.openapi_host"), args.port or cfg.get("lx.openapi_port"))
    print(message)
    if not ok and not args.wait:
        print("（洛雪未就绪。加 --wait 可等待它启动，或先按 docs/04 的排错指引检查开放 API。）")
        return 1
    store = EventStore(cfg.path("paths.db_file"))
    runtime = cfg.path("paths.data_dir") / "runtime_catalog.json"
    catalog = Catalog.load(runtime) if runtime.exists() else Catalog({})
    processor = SignalProcessor(catalog, cfg, None, store)
    stats = {"plays": 0}

    def on_events(events: List[Dict[str, Any]]) -> None:
        result = processor.ingest(events)
        stats["plays"] += result["accepted"]
        for ev in events:
            if ev.get("type") == "play_end":
                print(f"  [{time.strftime('%H:%M:%S', time.localtime(ev['ts']))}] {ev.get('track_id')} "
                      f"听了 {ev.get('listened', 0):.0f}s / {ev.get('duration', 0):.0f}s "
                      f"结束={ev.get('end_reason')} 来源={ev.get('recommend_source')} 噪音={ev.get('noise')}")

    def resolver(title, singer):
        track = catalog.get_or_create(title, singer)
        return track.id, store.find_push(track.key, float(cfg.get("lx.attrib_ttl_days", 7)))

    tracker = PlayTracker(cfg, resolver)
    collector = Collector(cfg, tracker, on_events, args.host or cfg.get("lx.openapi_host"),
                          args.port or cfg.get("lx.openapi_port"))
    print(f"采集中（每 {cfg.get('lx.sample_seconds')} 秒采样一次；Ctrl-C 结束）。事件库：{cfg.path('paths.db_file')}")
    try:
        collector.run()
    except KeyboardInterrupt:
        pass
    finally:
        catalog.save(runtime)
        n = store.export_jsonl(cfg.path("paths.events_export_file"))
        print(f"已停止；本次吸收 {stats['plays']} 条事件，导出 {n} 条到 {cfg.path('paths.events_export_file')}")
    return 0


def cmd_recommend(args: argparse.Namespace) -> int:
    from .server import App

    cfg = _cfg(args)
    app = App(cfg, demo=args.demo)
    if args.mode == "similar":
        seed = app.catalog.get_or_create(args.seed, args.singer or "").id
    else:
        seed = None
    rows, note = app.recommend(args.mode, seed, args.n, scope=getattr(args, "scope", "mixed"), sync_queue=False)
    if args.json:
        print(json.dumps({"note": note, "items": rows}, ensure_ascii=False, indent=2))
    else:
        if note:
            print(note)
        if not rows:
            print("没有可推荐的候选。真实模式下目录是“边播边长”的：请先执行 `./lxrec collect`（或看板里的“开始采集”）"
                  "让洛雪播放过的歌进入目录，再来推荐；想立刻看到完整效果可用 --demo。")
            return 1
        print(f"{'#':>2}  {'分数':<6} {'来源':<8} {'歌曲':<24} {'艺人':<18} {'子流派':<18} 各层贡献 / 理由")
        for r in rows:
            parts = " ".join(f"{k}={v:.2f}" for k, v in r["parts"].items() if k != "popularity")
            print(f"{r['rank']:>2}  {r['score']:<6.3f} {r['recommend_source']:<8} {str(r['title'])[:24]:<24} "
                  f"{str(r['singer'])[:18]:<18} {str(r['subgenre'])[:18]:<18} {parts} | {'；'.join(r['reasons'])}")
        if app.engine.audio.degraded:
            print(f"注意：{app.engine.audio.reason}")
    if args.push:
        items = [{"track_id": r["track_id"], "recommend_source": r["recommend_source"],
                  "strategy_id": r["strategy_id"], "rank_position": r["rank"]} for r in rows]
        if args.now:      # 第一首立刻切过去（短时效归因），其余照常进“稍后播放”
            results = app.push(items[:1], dry_run=args.dry_run, play_later=False) \
                + app.push(items[1:], dry_run=args.dry_run, play_later=True)
        else:
            results = app.push(items, dry_run=args.dry_run)
        for i, res in enumerate(results):
            state = "演练（未拉起洛雪） " if args.dry_run else ("已发送 " if res["opened"] else "未打开 ")
            state += "立刻播放 " if args.now and i == 0 else "推送 "
            print(state + res["url"] + (f"  {res['error']}" if res.get("error") else ""))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from .signals.store import EventStore

    cfg = _cfg(args)
    since = time.time() - args.days * 86400 if args.days else None
    out = args.out or cfg.path("paths.events_export_file")
    n = EventStore(cfg.path("paths.db_file")).export_jsonl(out, since)
    print(f"已导出 {n} 条事件到 {out}")
    return 0


def cmd_enrich_tags(args: argparse.Namespace) -> int:
    """用公开元数据（MusicBrainz + Wikidata，免密钥）给曲库补流派 / 专辑类型 / 年代标签。"""
    from .server import App

    cfg = _cfg(args)
    app = App(cfg, demo=False)
    try:
        stats = app.enrich_tags(offline=args.offline)
    finally:
        app.store.close()
    src = "、".join(f"{k} {v}" for k, v in stats.get("cache", {}).items())
    print(f"艺人 {stats['artists']} 位：找到 {stats['found']}（缓存 {src}）；{stats['tracks_tagged']} 首歌新增 {stats['tags_added']} 个标签。")
    if stats["unfound"]:
        print("没找到（名字对不上公开库）：", "、".join(stats["unfound"]))
    for err in stats["errors"]:
        print("  ", err)
    print(f"已写入运行时目录：{app.runtime_path}")
    return 0 if not stats["errors"] else 1


def cmd_embed_audio(args: argparse.Namespace) -> int:
    """给曲库里的歌算真实音频向量（CLAP）：洛雪播、我们流式听、算完即丢。需要 .venv-audio。"""
    import numpy  # noqa: F401 - 只为给出清楚的报错：这个命令必须在音频环境里跑
    from .lx.embed_audio import run

    cfg = _cfg(args)
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(143))
    print("洛雪需要带远程调试端口启动（--relaunch 代劳）。全程静音；音频只在内存里流一遍，不落盘。")
    stats = run(cfg, port=args.port, limit=args.limit, relaunch=args.relaunch, seconds=args.seconds,
                dry_run=args.dry_run, force=args.force)
    print(f"\n完成：{stats['embedded']} 首得到向量；没播出来 {stats['unplayable']}，读不到音频地址 {stats['no_url']}，"
          f"失败 {stats['failed']}；用时 {stats['seconds']} 秒。")
    print("接下来：./lxrec serve → 推荐会同时用上音频、标签与协同三层。")
    return 0 if stats["embedded"] or not stats["candidates"] else 1


def cmd_discover(args: argparse.Namespace) -> int:
    """基于用户曲库与偏好，用公开元数据扩展中文「发现新歌」候选池（不碰平台推荐接口）。"""
    from .server import App

    cfg = _cfg(args)
    app = App(cfg, demo=False)
    try:
        def show_progress(done: int, total: int, msg: str) -> None:
            print(f"  [{done}/{total}] {msg}", flush=True)

        stats = app.discover_tracks(offline=args.offline, max_tracks=args.max_tracks, on_progress=show_progress)
    finally:
        app.store.close()
    cache_s = stats.get("cache") or {}
    print(f"发现池完成：查询 {stats['artists_hit']}/{stats['artists_queried']} 位艺人（缓存命中 {cache_s.get('hits', 0)} / 新增 {cache_s.get('misses', 0)}），"
          f"新增 {stats['added_tracks']} 首发现曲目，回填 {stats['updated_library']} 首曲库分类；"
          f"当前共 曲库 {stats['total_library']} 首 + 发现池 {stats['total_discover']} 首。")
    for err in stats.get("errors") or []:
        print("  错误：", err)
    print(f"已写入运行时目录：{app.runtime_path}")
    return 0


def cmd_autodj(args: argparse.Namespace) -> int:
    """开关或查看「无感自动续播（Auto-DJ）」状态；优先直连运行中的服务，未运行时读写本地 SQLite 持久化状态。"""
    import urllib.error
    import urllib.request
    from .lx.autodj import STATE_KEY
    from .signals.store import EventStore

    cfg = _cfg(args)
    host = remote.connect_host(str(cfg.get("server.host", "127.0.0.1")))
    port = int(args.port or cfg.get("server.port", 23340))
    base_url = f"http://{host}:{port}/api/autodj"
    action = args.action

    payload: Optional[Dict[str, Any]] = None
    if action == "on":
        payload = {"enabled": True}
        if args.scope:
            payload["scope"] = args.scope
        if getattr(args, "mode", None):
            payload["mode"] = args.mode
        if args.prequeue_seconds is not None:
            payload["prequeue_seconds"] = float(args.prequeue_seconds)
    elif action == "off":
        payload = {"enabled": False}

    data: Optional[Dict[str, Any]] = None
    online = False
    try:
        if payload is None:
            req = urllib.request.Request(base_url, method="GET")
        else:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(base_url, data=raw, method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                online = True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        data = None

    if data is None:
        # 离线回退：直接读写 SQLite state["autodj"]
        store = EventStore(cfg.path("paths.db_file"))
        try:
            acfg = cfg.get("autodj", {}) or {}
            saved = store.load_state(STATE_KEY) or {}
            state = {
                "enabled": bool(saved.get("enabled", acfg.get("enabled", False))),
                "mode": str(saved.get("mode", acfg.get("mode", "personalized"))),
                "scope": str(saved.get("scope", acfg.get("scope", "mixed"))),
                "limit": int(saved.get("limit", acfg.get("queue_size", 12))),
                "prequeue_seconds": float(saved.get("prequeue_seconds", acfg.get("prequeue_seconds", 35.0))),
                "prequeue_ratio": float(saved.get("prequeue_ratio", acfg.get("prequeue_ratio", 0.75))),
                "min_played_seconds": float(saved.get("min_played_seconds", acfg.get("min_played_seconds", 15.0))),
                "seed_ids": list(saved.get("seed_ids") or []),
            }
            if payload is not None:
                state.update(payload)
                store.save_state(STATE_KEY, state)
            data = {
                **state,
                "phase": "waiting_playback" if state["enabled"] else "off",
                "phase_label": "已保存（服务启动后自动生效）" if state["enabled"] else "已关闭",
                "next_up": None,
                "queued_count": 0,
            }
        finally:
            store.close()

    if args.json:
        print(json.dumps({**data, "online": online}, ensure_ascii=False, indent=2))
        return 0

    scope_names = {"discover": "发现新歌", "mixed": "智能混合", "library": "曲库重温"}
    mode_names = {"personalized": "按偏好推荐", "similar": "种子相似推荐"}
    mode_txt = "在线服务已生效" if online else "离线配置已持久化（启动服务后生效）"
    print(f"Auto-DJ 无感自动续播：{'已开启' if data.get('enabled') else '已关闭'}（{mode_txt}）")
    print(f"  统一队列：{mode_names.get(data.get('mode'), data.get('mode') or '按偏好推荐')} · "
          f"{scope_names.get(data.get('scope'), data.get('scope'))}"
          + (f"（待播 {data.get('queue_size')} 首）" if data.get("queue_size") is not None else "")
          + f"  尾声预排：剩余 ≤ {data.get('prequeue_seconds')}s 或进度 ≥ {int(float(data.get('prequeue_ratio', 0.75))*100)}%")
    print(f"  当前阶段：{data.get('phase_label') or data.get('phase')}")
    nxt = data.get("next_up")
    if nxt:
        tag = "已预排待接播" if nxt.get("prequeued") else "待播预告"
        reasons = "；".join(nxt.get("reasons") or [])
        print(f"  下一首（{tag}）：{nxt.get('title')} - {nxt.get('singer')}" + (f"  [{reasons}]" if reasons else ""))
    if data.get("takeover_count") or data.get("prequeue_miss_count"):
        print(f"  兜底统计：预排未命中 {data.get('prequeue_miss_count', 0)} 次 · 自动接管 {data.get('takeover_count', 0)} 次")
    recent_artists = data.get("recent_artists") or []
    win = data.get("artist_window") or {}
    if recent_artists:
        chips = " · ".join(f"{a.get('artist')}" + (f"×{a.get('count')}" if int(a.get("count") or 0) > 1 else "") for a in recent_artists)
        print(f"  最近已播歌手：{chips}")
        if win.get("enabled"):
            print(f"  同歌手滚动窗口：最近 {win.get('window_tracks')} 首已播 / 已预排 + 当前队列内同一歌手 ≤ {win.get('max_per_artist')}"
                  + (f"；刚播完 / 刚预排的歌手 {win.get('cooldown_slots')} 首内不再出现在队首" if int(win.get("cooldown_slots") or 0) > 0 else ""))
            capped = win.get("capped") or []
            if capped:
                print(f"  已达上限（暂不进队列）：{'、'.join(capped)}")
    if data.get("last_action"):
        print(f"  最近动作：{data.get('last_action')}")
    return 0


def cmd_mix(args: argparse.Namespace) -> int:
    """查看或调整推荐配方（MixProfile）：在线优先调用 /api/mix，服务未启动时自动持久化到本地 SQLite。"""
    import urllib.error
    import urllib.request
    from .lx.autodj import STATE_KEY as AUTODJ_KEY
    from .rec.rerank import MIX_PRESETS, MixProfile
    from .signals.store import EventStore

    cfg = _cfg(args)
    host = remote.connect_host(str(cfg.get("server.host", "127.0.0.1")))
    port = int(args.port or cfg.get("server.port", 23340))
    base_url = f"http://{host}:{port}/api/mix"

    payload: Optional[Dict[str, Any]] = None
    if args.action == "preset":
        if not args.preset_name:
            print(f"需要指定预设名称：{', '.join(MIX_PRESETS.keys())}", file=sys.stderr)
            return 2
        if args.preset_name not in MIX_PRESETS:
            print(f"未知预设：{args.preset_name!r}，可选：{', '.join(MIX_PRESETS.keys())}", file=sys.stderr)
            return 2
        payload = {"preset": args.preset_name}
    elif args.action == "set":
        payload = {}
        if args.reset:
            payload["reset"] = True
        if args.discover is not None:
            payload["discover_ratio"] = float(args.discover)
        if args.max_artist is not None:
            payload["max_per_artist"] = int(args.max_artist)
        if args.new_artist is not None:
            payload["new_artist_ratio"] = float(args.new_artist)
        if args.explore is not None:
            payload["explore_ratio"] = float(args.explore)
        if not payload:
            print("请至少传入一个参数（--discover / --max-artist / --new-artist / --explore / --reset）", file=sys.stderr)
            return 2

    online = False
    data: Optional[Dict[str, Any]] = None
    try:
        if payload is None:
            with urllib.request.urlopen(base_url, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                online = True
        else:
            req = urllib.request.Request(
                base_url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                online = True
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"修改推荐配方失败（HTTP {exc.code}）：{body}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        data = None

    if data is None:
        # 离线回退：直接读写 SQLite state["mix"] 并同步 state["autodj"].scope
        store = EventStore(cfg.path("paths.db_file"))
        try:
            mcfg = cfg.get("mix", {}) or {}
            saved = store.load_state("mix") or {}
            cur = MixProfile.from_dict(saved, base=MixProfile.from_dict(mcfg))
            last_mixed = float(saved.get("last_mixed_discover_ratio") or (cur.discover_ratio if 0 < cur.discover_ratio < 1 else 0.70))
            if payload is not None:
                cur = MixProfile.from_dict(payload, base=cur)
                if 0.0 < cur.discover_ratio < 1.0:
                    last_mixed = cur.discover_ratio
                store.save_state("mix", {
                    "discover_ratio": cur.discover_ratio,
                    "max_per_artist": cur.max_per_artist,
                    "new_artist_ratio": cur.new_artist_ratio,
                    "explore_ratio": cur.explore_ratio,
                    "last_mixed_discover_ratio": last_mixed,
                })
                target_scope = "discover" if cur.discover_ratio >= 0.999 else ("library" if cur.discover_ratio <= 0.001 else "mixed")
                adj = store.load_state(AUTODJ_KEY) or {}
                if adj.get("scope") != target_scope:
                    adj["scope"] = target_scope
                    store.save_state(AUTODJ_KEY, adj)
            else:
                adj = store.load_state(AUTODJ_KEY) or {}
                target_scope = str(adj.get("scope") or ("discover" if cur.discover_ratio >= 0.999 else ("library" if cur.discover_ratio <= 0.001 else "mixed")))
            data = {**cur.to_dict(), "scope": target_scope, "presets": {k: dict(v) for k, v in MIX_PRESETS.items()}}
        finally:
            store.close()

    if args.json:
        print(json.dumps({**data, "online": online}, ensure_ascii=False, indent=2))
        return 0

    mode_txt = "在线服务已生效" if online else "离线配置已持久化（启动服务后生效）"
    print(f"推荐配方（Mix）：{data.get('preset_label') or data.get('preset')} [{data.get('preset')}]（{mode_txt}）")
    print(
        f"  新歌占比：{int(round(float(data.get('discover_ratio', 0.7)) * 100))}%（曲库老歌 {int(round((1.0 - float(data.get('discover_ratio', 0.7))) * 100))}%）"
        f" · 同歌手上限：≤ {data.get('max_per_artist')} 首"
        f" · 陌生歌手：{int(round(float(data.get('new_artist_ratio', 0.4)) * 100))}%"
        f" · 跨风格探索：{int(round(float(data.get('explore_ratio', 0.2)) * 100))}%"
    )
    stats = data.get("mix_stats")
    if isinstance(stats, dict) and stats.get("total"):
        print(
            f"  当前队列实测（{stats['total']} 首）：新歌 {stats['discover']} · 曲库 {stats['library']} · "
            f"陌生歌手 {stats['new_artists']} · {stats['unique_artists']} 位歌手（最高单歌手 {stats['max_artist_count']} 首）"
        )
    return 0


def cmd_service(args: argparse.Namespace) -> int:
    """管理 macOS launchd 常驻用户服务（登录自启、崩溃自拉起、日志写 data/serve.log）。"""
    from .lx import service as S

    cfg = _cfg(args)
    action = args.action
    try:
        if action == "install":
            res = S.install(cfg, port=args.port)
            print(f"✓ 常驻服务已安装并启动：{res['url']}")
            print(f"  plist：{res['plist']}")
            print(f"  日志：{res['log']}")
            print(f"  HTTP 就绪：{'是' if res['running'] else '否（请查看日志）'}")
            return 0 if res["running"] else 1
        if action == "status":
            res = S.status(cfg, port=args.port)
            print(f"服务标签：{res['label']}  plist={'存在' if res['plist_exists'] else '未安装'}  "
                  f"launchd={'已加载' if res['loaded'] else '未加载'}"
                  + (f" (PID {res['pid']})" if res["pid"] else ""))
            print(f"HTTP 看板：{res['url']}（{'可达' if res['http_reachable'] else '不可达'}）  "
                  f"日志：{res['log']}（{res['log_bytes']} 字节）")
            if res.get("http_status"):
                st = res["http_status"]
                lib = st.get("library") or {}
                print(f"运行状态：模式={st.get('mode')}  采集={'开' if st.get('collecting') else '关'}  "
                      f"曲库={lib.get('library_tracks')} 首  发现池={lib.get('discover_tracks')} 首  "
                      f"洛雪 API={'已连' if (st.get('lx_open_api') or {}).get('reachable') else '未连'}")
            return 0 if res["http_reachable"] else 1
        if action == "restart":
            res = S.restart(cfg, port=args.port)
            print(f"✓ 常驻服务已重启：{res['url']}（HTTP {'可达' if res['http_reachable'] else '不可达'}）")
            return 0 if res["http_reachable"] else 1
        if action == "uninstall":
            res = S.uninstall(cfg)
            print(f"✓ 已卸载常驻服务 {res['label']}（plist 已删除={res['plist_removed']}）")
            return 0
    except Exception as exc:
        print(f"✗ 服务操作失败：{type(exc).__name__}: {exc}")
        return 1
    return 1


def cmd_import_lx(args: argparse.Namespace) -> int:
    """导入洛雪曲库（WAL 安全只读快照）：之后这些歌可以按 ID 精确播放，不再经过会失败的跨音源搜索。"""
    from .lx.library import find_lx_db
    from .server import App

    cfg = _cfg(args)
    if not args.backup and not args.db and find_lx_db() is None:
        print("找不到洛雪数据库；用 --db 指定 lx.data.db，或 --backup 指定洛雪导出的备份 JSON")
        return 1
    app = App(cfg, demo=False)
    try:
        stats = app.import_library(args.db, args.backup, include_temp=args.include_temp)
    finally:
        app.store.close()
    src = "、".join(f"{k} {v}" for k, v in sorted(stats["sources"].items()))
    print(f"已从{stats['source']}导入 {stats['tracks']} 首歌、{stats['entries']} 个条目；"
          f"可精确播放 {stats['playable']} 个（{src}）；{stats['multi_source']} 首有两个音源可换。")
    if stats["unplayable"]:
        print("不能精确播放的条目：", stats["unplayable"])
    print(f"已写入运行时目录：{app.runtime_path}")
    print("接下来：./lxrec discover → 扩展中文发现池；./lxrec service install → 安装常驻服务。")
    return 0


def cmd_livecheck(args: argparse.Namespace) -> int:
    """洛雪真机联调：在后台驱动洛雪走一遍采集 → 推送 → 归因，逐项报告。全程静音，结束后恢复现场。"""
    from .lx.livecheck import run

    cfg = _cfg(args)
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(143))   # 被 kill 时也走 finally 恢复现场
    print("洛雪真机联调：会真的播放歌曲，已先静音；结束后恢复静音状态并暂停播放。")
    result = run(cfg, launch=args.launch, keep_app=args.keep_app, force=args.force,
                 songs={"a": (args.song_a, args.singer_a), "b": (args.song_b, args.singer_b)},
                 step_timeout=args.timeout, data_dir=args.data_dir, host=args.host, port=args.port, stream=sys.stdout)
    passed, failed, skipped = result["report"].counts()
    print(f"\n联调结果：通过 {passed}，未通过 {failed}，跳过 {skipped}。")
    if result["replay"]:
        print("把采集到的真实状态序列去掉静音重放一遍，同样的播放会被判成：")
        for line in result["replay"]:
            print("  " + line)
    if args.json:
        print(json.dumps({"events": result["events"], "samples": result["samples"]}, ensure_ascii=False, indent=1))
    return int(result["exit_code"])


def cmd_probe(args: argparse.Namespace) -> int:
    from .lx import openapi, pusher

    cfg = _cfg(args)
    ok, message = openapi.probe(args.host or cfg.get("lx.openapi_host"), args.port or cfg.get("lx.openapi_port"))
    print(("✓ " if ok else "✗ ") + message)
    print("Scheme URL 示例：" + pusher.search_play_url("歌名", "歌手", play_later=True))
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lxrec", description="LX Music 独立推荐推送：行为信号 + 三层融合推荐 + 可复现离线评测")
    parser.add_argument("--config", help="自定义配置文件（覆盖 config/default.json 的同名项）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="生成 / 加载可复现的受控基准数据")
    p.add_argument("--force", action="store_true", help="强制重新生成")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("fetch-hetrec", help="下载 Last.fm HetRec 2011（真实公开数据对照用）")
    p.add_argument("--timeout", type=int, default=60)
    p.set_defaults(func=cmd_fetch_hetrec)

    p = sub.add_parser("eval", help="跑完整离线评测并生成报告")
    p.add_argument("--quick", action="store_true", help="冒烟模式（小样本，不能用于验收）")
    p.add_argument("--force", action="store_true", help="重新生成数据集")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("report", help="用已有的 results.json 重新生成报告（不重跑评测）")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("serve", help="启动本地看板与 API（真实模式默认自动开启行为采集与曲库监听）")
    p.add_argument("--port", type=int, default=23340)
    p.add_argument("--host", help="监听地址（默认读 server.host；0.0.0.0 表示允许局域网，非回环访问强制令牌）")
    p.add_argument("--mode", choices=("lx", "server"), help="播放器模式：lx=洛雪桌面（默认） / server=一体化网页播放器+无头解析")
    p.add_argument("--script-url", help="音源脚本 URL（覆盖 source.script_url；默认 FeiChangDao URL，会缓存到本地）")
    p.add_argument("--script", help="本地音源脚本路径（覆盖 script-url；支持普通 js 与 gz_ 压缩脚本）")
    p.add_argument("--refresh-script", action="store_true", help="启动前强制重新下载音源脚本缓存")
    p.add_argument("--demo", action="store_true", help="用合成曲库演示")
    p.add_argument("--collect", action="store_true", help="显式开启行为采集（真实模式已默认开启）")
    p.add_argument("--no-collect", action="store_true", help="启动时不自动开始采集")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("web", help="一键启动一体化网页音乐服务（server 模式：无头音源解析 + 网页播放器 + Auto-DJ，默认独立端口 23341）")
    p.add_argument("--port", type=int, help="独立服务端口（默认 standalone.port=23341）")
    p.add_argument("--host", help="监听地址（默认 standalone.host=0.0.0.0）")
    p.add_argument("--data-dir", help="独立数据目录（默认 standalone.data_dir=data/server）")
    p.add_argument("--no-autodj", action="store_true", help="启动时不默认开启 Auto-DJ")
    p.add_argument("--script-url", help="音源脚本 URL（覆盖 source.script_url；默认 FeiChangDao URL，会缓存到本地）")
    p.add_argument("--script", help="本地音源脚本路径（支持普通 js 与 gz_ 压缩脚本）")
    p.add_argument("--refresh-script", action="store_true", help="启动前强制重新下载音源脚本缓存")
    p.set_defaults(func=cmd_standalone)
    p_alias = sub.add_parser("standalone", help="同 web：一体化网页音乐服务（upstream 兼容名字）")
    p_alias.add_argument("--port", type=int)
    p_alias.add_argument("--host")
    p_alias.add_argument("--data-dir")
    p_alias.add_argument("--no-autodj", action="store_true")
    p_alias.add_argument("--script-url")
    p_alias.add_argument("--script")
    p_alias.add_argument("--refresh-script", action="store_true")
    p_alias.set_defaults(func=cmd_standalone)

    p = sub.add_parser("remote", help="打印带令牌的访问链接（本机/局域网/Tailscale）与终端二维码")
    p.add_argument("--user", default="default", help="查看哪个用户的访问链接（默认 default）")
    p.add_argument("--port", type=int, help="服务端口（默认 server.port）")
    p.add_argument("--qr", action="store_true", help="强制打印终端二维码")
    p.add_argument("--no-qr", action="store_true", help="不打印二维码")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-db", action="store_true", help="服务未运行时不去读本地数据库")
    p.set_defaults(func=cmd_remote)

    p = sub.add_parser("users", help="多用户管理：创建/列出/禁用用户，签发/吊销令牌（支持一用户多设备令牌）")
    p.add_argument("action", choices=("list", "add", "disable", "enable", "token", "revoke", "tokens"))
    p.add_argument("user_id", nargs="?")
    p.add_argument("--display", default="")
    p.add_argument("--label", default="")
    p.add_argument("--token", help="revoke 时指定令牌")
    p.add_argument("--port", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_users)

    p = sub.add_parser("collect", help="只采集洛雪播放行为（写本地 SQLite）")
    p.add_argument("--host", help="洛雪开放 API 地址（默认 127.0.0.1）")
    p.add_argument("--port", type=int, help="洛雪开放 API 端口（默认 23330）")
    p.add_argument("--wait", action="store_true", help="洛雪未就绪时也进入等待重连")
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("recommend", help="命令行推荐")
    p.add_argument("--mode", choices=("similar", "personalized"), default="similar")
    p.add_argument("--seed", help="种子歌名")
    p.add_argument("--singer", default="", help="种子歌的艺人")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--scope", choices=("mixed", "discover", "library"), default="mixed", help="候选范围：发现新歌/曲库重温/混合")
    p.add_argument("--demo", action="store_true", help="用合成曲库")
    p.add_argument("--json", action="store_true", help="输出 JSON（含归因字段与每首歌的推送链接）")
    p.add_argument("--push", action="store_true", help="通过 Scheme URL 推送到洛雪“稍后播放”")
    p.add_argument("--dry-run", action="store_true", help="与 --push 搭配：只打印链接不拉起洛雪")
    p.add_argument("--now", action="store_true", help="与 --push 搭配：第一首立刻切过去播放，其余进“稍后播放”")
    p.set_defaults(func=cmd_recommend)

    p = sub.add_parser("export", help="导出行为事件")
    p.add_argument("--days", type=float, default=0, help="只导出最近 N 天（0 = 全部）")
    p.add_argument("--out", help="输出文件")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("probe", help="检查洛雪开放 API 是否可达")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("enrich-tags", help="用 MusicBrainz / Wikidata 给曲库补流派、专辑类型、年代标签（需联网一次，之后走缓存）")
    p.add_argument("--offline", action="store_true", help="只用本地缓存，不联网")
    p.set_defaults(func=cmd_enrich_tags)

    p = sub.add_parser("embed-audio", help="给曲库算 CLAP 音频向量（需要 .venv-audio；洛雪需带远程调试端口）")
    p.add_argument("--port", type=int, default=9333, help="洛雪的远程调试端口（默认 9333）")
    p.add_argument("--relaunch", action="store_true", help="洛雪没带调试端口时：退出并重新启动它")
    p.add_argument("--limit", type=int, help="最多处理多少首")
    p.add_argument("--seconds", type=float, default=30.0, help="每首歌取前多少秒算向量（默认 30）")
    p.add_argument("--dry-run", action="store_true", help="只列出待处理的歌")
    p.add_argument("--force", action="store_true", help="已有向量的歌也重算（换了分析方式时用）")
    p.set_defaults(func=cmd_embed_audio)

    p = sub.add_parser("import-lx", help="导入洛雪曲库（WAL 安全只读快照）：让这些歌可以按 ID 精确播放")
    p.add_argument("--db", help="洛雪数据库 lx.data.db 的路径（默认自动查找）")
    p.add_argument("--backup", help="洛雪“设置 → 备份”导出的 JSON")
    p.add_argument("--include-temp", action="store_true", help="同时导入临时列表 temp（默认跳过）")
    p.set_defaults(func=cmd_import_lx)

    p = sub.add_parser("discover", help="基于用户曲库用公开元数据扩展中文「发现新歌」候选池")
    p.add_argument("--offline", action="store_true", help="只用本地缓存，不联网")
    p.add_argument("--max-tracks", type=int, help="发现候选池最大歌曲数（默认 500）")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("autodj", help="控制无感自动续播（Auto-DJ）开关与状态")
    p.add_argument("action", choices=("on", "off", "status"))
    p.add_argument("--mode", choices=("personalized", "similar"), help="统一队列推荐模式")
    p.add_argument("--scope", choices=("discover", "mixed", "library"), help="续播候选范围")
    p.add_argument("--prequeue-seconds", type=float, help="剩余多少秒时静默预排下一首（默认 35）")
    p.add_argument("--port", type=int, help="服务端口（默认 23340）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出")
    p.set_defaults(func=cmd_autodj)

    p = sub.add_parser("mix", help="查看或调整自定义推荐配方（新旧歌/同歌手上限/陌生歌手/探索比例）")
    p.add_argument("action", choices=("status", "preset", "set"))
    p.add_argument("preset_name", nargs="?", help="预设名（balanced / less_familiar / fresh / nostalgia）")
    p.add_argument("--discover", type=float, help="发现新歌比例（0.0–1.0）")
    p.add_argument("--max-artist", type=int, help="单批同一歌手上限（1–5，合作曲合并计数）")
    p.add_argument("--new-artist", type=float, help="陌生歌手占比（0.0–1.0）")
    p.add_argument("--explore", type=float, help="跨风格探索比例（0.0–0.5）")
    p.add_argument("--reset", action="store_true", help="重置为默认日常均衡配方")
    p.add_argument("--port", type=int, help="服务端口（默认 23340）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出")
    p.set_defaults(func=cmd_mix)

    p = sub.add_parser("service", help="管理 macOS launchd 常驻后台服务")
    p.add_argument("action", choices=("install", "status", "restart", "uninstall"))
    p.add_argument("--port", type=int, help="服务端口（默认 23340）")
    p.set_defaults(func=cmd_service)

    p = sub.add_parser("livecheck", help="洛雪真机联调：后台驱动洛雪走一遍采集 → 推送 → 归因（全程静音，结束后恢复现场）")
    p.add_argument("--launch", action="store_true", help="洛雪未运行时在后台启动它（macOS：不抢焦点）")
    p.add_argument("--keep-app", action="store_true", help="结束后不退出由联调启动的洛雪")
    p.add_argument("--force", action="store_true", help="洛雪正在播放也执行（会先静音并打断当前播放）")
    p.add_argument("--song-a", default=SONG_A[0], help="第一首测试歌（默认“晴天”）")
    p.add_argument("--singer-a", default=SONG_A[1])
    p.add_argument("--song-b", default=SONG_B[0], help="第二首测试歌（默认“小幸运”）")
    p.add_argument("--singer-b", default=SONG_B[1])
    p.add_argument("--timeout", type=float, default=30.0, help="每一步最多等多少秒（默认 30）")
    p.add_argument("--data-dir", help="测试数据写到哪个目录（默认临时目录；不会碰仓库的 data/）")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--json", action="store_true", help="末尾打印采集到的事件")
    p.set_defaults(func=cmd_livecheck)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
