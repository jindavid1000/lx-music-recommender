"""无头音源解析服务的 Python 客户端与本机进程管理。

Node 端 `source_host.mjs` 加载洛雪同款自定义音源脚本（脚本 URL 下载缓存 / 本地 .js 或 gz_ 脚本 /
user_api.json），在独立进程里暴露 /health /search /resolve；仅监听 127.0.0.1，由 lxrec 后端调用。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from ..config import Config

_proc: Optional[subprocess.Popen] = None


class SourceHostError(RuntimeError):
    pass


def _host(cfg: Config) -> str:
    return str(cfg.get("source.host", "127.0.0.1") or "127.0.0.1")


def _port(cfg: Config) -> int:
    return int(cfg.get("source.port", 23350) or 23350)


def _base(cfg: Config) -> str:
    return f"http://{_host(cfg)}:{_port(cfg)}"


def _get(cfg: Config, path: str, params: Optional[Dict[str, Any]] = None, timeout: float = 3.0) -> Dict[str, Any]:
    url = _base(cfg) + path
    if params:
        clean = {k: v for k, v in params.items() if v is not None and v != ""}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
            raise SourceHostError(str(data.get("error") or raw)) from exc
        except ValueError:
            raise SourceHostError(f"解析服务 HTTP {exc.code}: {raw[:200]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise SourceHostError(f"音源解析服务不可用（{_base(cfg)}）：{type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict) or not data.get("ok", False):
        raise SourceHostError(str((data or {}).get("error") or "解析服务返回异常"))
    return data


def health(cfg: Config, timeout: float = 1.0) -> Optional[Dict[str, Any]]:
    try:
        return _get(cfg, "/health", timeout=timeout)
    except SourceHostError:
        return None


def script_json_path(cfg: Config) -> Optional[Path]:
    raw = str(cfg.get("source.script_json", "") or "").strip()
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = cfg.path("paths.data_dir") / p
    return p


def script_file_path(cfg: Config) -> Optional[Path]:
    raw = str(cfg.get("source.script", "") or "").strip()
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = cfg.path("paths.data_dir") / p
    return p


def script_url(cfg: Config) -> str:
    return str(cfg.get("source.script_url", "") or "").strip()


def cache_path(cfg: Config, url: Optional[str] = None) -> Path:
    """脚本 URL 的本地缓存路径：默认 URL 用 source.cache_file；其它 URL 用内容寻址文件名，互不覆盖。"""
    primary = script_url(cfg)
    target = str(url or primary or "").strip()
    configured = str(cfg.get("source.cache_file", "source_cache/lx-source.js") or "source_cache/lx-source.js")
    base = Path(configured).expanduser()
    if not base.is_absolute():
        base = cfg.path("paths.data_dir") / base
    if target and target != primary:
        digest = hashlib.sha1(target.encode("utf-8")).hexdigest()[:10]
        base = base.with_name(f"{base.stem}-{digest}{base.suffix or '.js'}")
    return base


def _download_script(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "lxrec/0.3 (headless lx-music-source fetcher)",
        "Accept": "text/javascript, application/javascript, */*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024 + 1)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise SourceHostError(f"下载音源脚本失败（{url}）：{type(exc).__name__}: {exc}") from exc
    if len(raw) > 2 * 1024 * 1024:
        raise SourceHostError(f"音源脚本过大（>2MB）：{url}")
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        raise SourceHostError(f"音源脚本为空：{url}")
    if not text.startswith("gz_") and text.lstrip().startswith("<"):
        raise SourceHostError(f"下载到的不是音源脚本（看起来是 HTML 错误页）：{url}")
    return text


def fetch_script(cfg: Config, url: Optional[str] = None, *, force: bool = False,
                 timeout: float = 20.0) -> Path:
    """下载并缓存自定义音源脚本（支持普通 .js 与 gz_ 压缩脚本）；过期后刷新，下载失败可用旧缓存。"""
    primary = str(url or script_url(cfg) or "").strip()
    if not primary:
        raise SourceHostError("未配置 source.script_url")
    cache = cache_path(cfg, primary)
    meta_path = cache.with_name(cache.name + ".meta.json")
    ttl = float(cfg.get("source.cache_ttl_seconds", 86400) or 86400)
    now = time.time()
    meta: Dict[str, Any] = {}
    try:
        meta = json.loads(meta_path.read_text("utf-8"))
    except (OSError, ValueError):
        meta = {}
    if cache.exists() and not force:
        fresh = (now - cache.stat().st_mtime) < ttl
        same_url = (not meta) or (meta.get("url") == primary)
        if fresh and same_url:
            return cache
    urls = [primary]
    for extra in (cfg.get("source.script_url_fallbacks", []) or []):
        extra = str(extra or "").strip()
        if extra and extra not in urls:
            urls.append(extra)
    errors = []
    for u in urls:
        try:
            text = _download_script(u, timeout=timeout)
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_name(cache.name + f".tmp.{os.getpid()}")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, cache)
            meta_path.write_text(json.dumps({"url": primary, "fetched_from": u, "fetched_at": now},
                                            ensure_ascii=False), encoding="utf-8")
            return cache
        except SourceHostError as exc:
            errors.append(str(exc))
    if cache.exists() and (meta.get("url") == primary or not meta):
        return cache                                    # 网络失败时回退到旧缓存（同 URL）
    raise SourceHostError("；".join(errors) or f"无法下载音源脚本：{primary}")


def ensure_running(cfg: Config, timeout: Optional[float] = None) -> Dict[str, Any]:
    """确保本机解析服务在跑：已有 /health 直接返回，否则后台拉起 Node 进程并等待就绪。"""
    global _proc
    h = health(cfg)
    if h is not None:
        return h
    node = str(cfg.get("source.node_bin", "node") or "node")
    node_path = shutil.which(node) or node
    script = Path(__file__).with_name("source_host.mjs")
    if not script.exists():
        raise SourceHostError(f"找不到解析服务脚本：{script}")
    args = [node_path, str(script), "--host", _host(cfg), "--port", str(_port(cfg))]
    sf = script_file_path(cfg)
    sj = script_json_path(cfg)
    surl = script_url(cfg)
    if sf is not None:
        if not sf.exists():
            raise SourceHostError(f"找不到自定义音源脚本文件：{sf}")
        args += ["--script", str(sf)]
    elif surl:
        try:
            cache = fetch_script(cfg, surl)
            args += ["--script", str(cache)]
        except SourceHostError as exc:
            if sj is not None and sj.exists():
                args += ["--script-json", str(sj)]      # 下载失败且无缓存：退回本地洛雪 user_api.json
            else:
                raise
    elif sj is not None:
        if not sj.exists():
            raise SourceHostError(f"找不到洛雪自定义音源配置：{sj}（可在 config 里设置 source.script 指向 .js 文件或 source.script_url）")
        args += ["--script-json", str(sj)]
    api_id = str(cfg.get("source.api_id", "") or "")
    if api_id:
        args += ["--api-id", api_id]
    log_path = cfg.path("paths.data_dir") / "source_host.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        log = open(log_path, "ab")
        _proc = subprocess.Popen(args, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=str(cfg.path("paths.data_dir")))
    except OSError as exc:
        raise SourceHostError(f"无法启动解析服务（{node_path}）：{exc}") from exc
    deadline = time.time() + float(timeout if timeout is not None else cfg.get("source.start_timeout_seconds", 12))
    last_err: Optional[str] = None
    while time.time() < deadline:
        if _proc.poll() is not None:
            tail = ""
            try:
                tail = log_path.read_text("utf-8", "replace")[-600:]
            except OSError:
                pass
            raise SourceHostError(f"解析服务启动后立即退出（code={_proc.returncode}）：{tail.strip()}")
        h = health(cfg, timeout=0.8)
        if h is not None:
            return h
        time.sleep(0.35)
    raise SourceHostError(f"解析服务启动超时（{_base(cfg)}）；日志：{log_path}" + (f"；{last_err}" if last_err else ""))


def search(cfg: Config, keyword: str, source: Optional[str] = None, limit: int = 20, timeout: float = 30.0) -> Dict[str, Any]:
    return _get(cfg, "/search", {"q": keyword, "source": source or "", "limit": limit}, timeout=timeout)


def resolve(cfg: Config, *, source: Optional[str] = None, song_id: Optional[str] = None, name: str = "",
            singer: str = "", album: str = "", meta: Optional[Dict[str, Any]] = None,
            item: Optional[Dict[str, Any]] = None, quality: Optional[str] = None,
            timeout: float = 45.0) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "source": source or "", "id": song_id or "", "name": name, "singer": singer,
        "albumName": album, "quality": quality or str(cfg.get("source.quality", "320k") or "320k"),
    }
    if meta:
        params["meta"] = json.dumps(meta, ensure_ascii=False)
    if item:
        params["item"] = json.dumps(item, ensure_ascii=False)
    return _get(cfg, "/resolve", params, timeout=timeout)
