"""macOS launchd 常驻用户守护进程管理（~/Library/LaunchAgents/com.lxrec.daemon.plist）。

目标：登录自启、崩溃自动拉起、默认开启行为采集与曲库监听，无需每次手动打开终端运行 `./lxrec serve`。
macOS TCC 处理：若代码仓库位于 `~/Desktop`、`~/Documents` 或 `~/Downloads`（launchd 进程会被 TCC
拦截返回 EX_CONFIG 78 / EPERM），安装时自动将纯标准库代码、配置与运行时数据同步到无 TCC 限制的
`~/Library/Application Support/lxrec/` 下运行（绝不覆盖已运行守护进程累积的更新数据）。
"""
from __future__ import annotations

import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from ..config import Config, PROJECT_ROOT
from .. import remote

LABEL = "com.lxrec.daemon"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
RUNTIME_HOME = Path.home() / "Library" / "Application Support" / "lxrec"
_RUNTIME_DATA_FILES = (
    "runtime_catalog.json",
    "runtime_embeddings.json",
    "lxrec.db",
    "artist_meta_cache.json",
    "discover_cache.json",
)


def default_python() -> str:
    """选择稳定的系统 Python（避免落入外部磁盘或无关项目的 virtualenv 导致 launchd 无权访问）。"""
    if platform.system() == "Darwin":
        for candidate in ("/usr/bin/python3", "/opt/homebrew/bin/python3"):
            if Path(candidate).exists():
                return candidate
    exe = sys.executable or shutil.which("python3") or "/usr/bin/python3"
    return str(Path(exe).resolve()) if Path(exe).exists() else exe


def is_tcc_protected_path(path: Path) -> bool:
    """判断路径是否位于 macOS launchd 受 TCC 保护的桌面 / 文稿 / 下载目录内。"""
    if platform.system() != "Darwin":
        return False
    resolved = Path(path).resolve()
    home = Path.home().resolve()
    for folder in ("Desktop", "Documents", "Downloads"):
        protected = home / folder
        try:
            resolved.relative_to(protected)
            return True
        except ValueError:
            continue
    return False


def stage_runtime(cfg: Config, project_root: Path = PROJECT_ROOT, target: Path = RUNTIME_HOME) -> Path:
    """将代码、配置与运行时数据同步到无 macOS TCC 限制的目录，不覆盖更新的在线事件库。"""
    src_root = Path(project_root).resolve()
    dst_root = Path(target).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)

    # 同步 src/lxrec 与 config/
    dst_pkg = dst_root / "src" / "lxrec"
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    shutil.copytree(src_root / "src" / "lxrec", dst_pkg,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    dst_cfg_dir = dst_root / "config"
    dst_cfg_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src_root / "config" / "default.json", dst_cfg_dir / "default.json")
    if cfg.source is not None and Path(cfg.source).exists():
        shutil.copyfile(cfg.source, dst_cfg_dir / "local.json")

    # 同步运行时数据：仅当目标缺失或源数据更新时拷贝，绝不覆盖常驻进程已累积的新数据
    src_data = cfg.path("paths.data_dir")
    dst_data = dst_root / "data"
    dst_data.mkdir(parents=True, exist_ok=True)
    (dst_root / "outputs").mkdir(parents=True, exist_ok=True)
    for fname in _RUNTIME_DATA_FILES:
        sfile = src_data / fname
        dfile = dst_data / fname
        if not sfile.exists():
            continue
        # 线上事件库 lxrec.db 以运行目录为准：一旦存在绝不从仓库快照覆盖（否则会把在线事件/偏好/队列冲掉）
        if fname == "lxrec.db" and dfile.exists():
            continue
        if not dfile.exists() or sfile.stat().st_mtime > dfile.stat().st_mtime:
            shutil.copy2(sfile, dfile)
    return dst_root


def render_plist(
    cfg: Config,
    port: Optional[int] = None,
    python_bin: Optional[str] = None,
    project_root: Optional[Path] = None,
    plist_label: str = LABEL,
    log_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """构造 launchd plist 字典（纯函数，便于测试）。"""
    root = Path(project_root or PROJECT_ROOT).resolve()
    srv_port = int(port or cfg.get("server.port", 23340))
    log_file = str(Path(log_path).resolve()) if log_path is not None else str((root / "data" / "serve.log").resolve())
    py = python_bin or default_python()
    args = [py, "-u", "-m", "lxrec.cli"]
    staged_local = root / "config" / "local.json"
    if staged_local.exists():
        args += ["--config", str(staged_local)]
    elif cfg.source is not None and not is_tcc_protected_path(Path(cfg.source)):
        args += ["--config", str(Path(cfg.source).resolve())]
    args += ["serve", "--port", str(srv_port)]
    env = {
        "PYTHONPATH": str((root / "src").resolve()),
        "PYTHONUNBUFFERED": "1",
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    return {
        "Label": plist_label,
        "ProgramArguments": args,
        "WorkingDirectory": str(root),
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 5,
        "StandardOutPath": log_file,
        "StandardErrorPath": log_file,
    }


def _ensure_macos() -> None:
    if platform.system() != "Darwin":
        raise RuntimeError("`lxrec service` 当前仅支持 macOS（launchd）；其它系统请使用 systemd / supervisord 运行 `lxrec serve`。")


def _domain_target(label: str = LABEL) -> str:
    return f"gui/{os.getuid()}/{label}"


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _run_launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=15)


def probe_http(host: str, port: int, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/status", timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def install(cfg: Config, port: Optional[int] = None, plist_path: Path = PLIST_PATH) -> Dict[str, Any]:
    _ensure_macos()
    srv_port = int(port or cfg.get("server.port", 23340))
    host = str(cfg.get("server.host", "127.0.0.1"))

    # 先卸掉旧实例（避免更新文件时旧进程正写数据库）
    _run_launchctl("bootout", _domain_target())
    time.sleep(0.3)

    staged = is_tcc_protected_path(PROJECT_ROOT)
    run_root = stage_runtime(cfg, PROJECT_ROOT, RUNTIME_HOME) if staged else PROJECT_ROOT
    log_file = (run_root / "data" / "serve.log").resolve() if staged else (cfg.path("paths.data_dir") / "serve.log").resolve()

    plist_data = render_plist(cfg, port=srv_port, project_root=run_root, log_path=log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    with plist_path.open("wb") as fh:
        plistlib.dump(plist_data, fh, sort_keys=True)

    res = _run_launchctl("bootstrap", _gui_domain(), str(plist_path))
    if res.returncode != 0:
        kick = _run_launchctl("kickstart", "-k", _domain_target())
        if kick.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap 失败：{res.stderr.strip() or res.stdout.strip()}")
    else:
        _run_launchctl("kickstart", "-k", _domain_target())

    http_status = None
    deadline = time.time() + 10.0
    while time.time() < deadline:
        http_status = probe_http(remote.connect_host(host), srv_port, timeout=1.5)
        if http_status is not None:
            break
        time.sleep(0.35)
    return {
        "installed": True,
        "staged": staged,
        "runtime_root": str(run_root),
        "plist": str(plist_path),
        "log": str(log_file),
        "url": f"http://{remote.connect_host(host)}:{srv_port}",
        "running": http_status is not None,
        "http_status": http_status,
    }


def _active_log_path(cfg: Config, plist_path: Path = PLIST_PATH) -> Path:
    if plist_path.exists():
        try:
            with plist_path.open("rb") as fh:
                data = plistlib.load(fh)
            if data.get("StandardOutPath"):
                return Path(str(data["StandardOutPath"]))
        except Exception:                                 # noqa: BLE001
            pass
    return (cfg.path("paths.data_dir") / "serve.log").resolve()


def status(cfg: Config, port: Optional[int] = None, plist_path: Path = PLIST_PATH) -> Dict[str, Any]:
    _ensure_macos()
    srv_port = int(port or cfg.get("server.port", 23340))
    host = str(cfg.get("server.host", "127.0.0.1"))
    proc = _run_launchctl("print", _domain_target())
    loaded = proc.returncode == 0
    pid = None
    if loaded:
        for line in proc.stdout.splitlines():
            s = line.strip()
            if s.startswith("pid = "):
                try:
                    pid = int(s.split("=", 1)[1].strip())
                except ValueError:
                    pass
                break
    http_status = probe_http(remote.connect_host(host), srv_port, timeout=2.0)
    log_file = _active_log_path(cfg, plist_path)
    return {
        "label": LABEL,
        "plist": str(plist_path),
        "plist_exists": plist_path.exists(),
        "loaded": loaded,
        "pid": pid,
        "url": f"http://{remote.connect_host(host)}:{srv_port}",
        "http_reachable": http_status is not None,
        "http_status": http_status,
        "log": str(log_file),
        "log_bytes": log_file.stat().st_size if log_file.exists() else 0,
    }


def restart(cfg: Config, port: Optional[int] = None, plist_path: Path = PLIST_PATH) -> Dict[str, Any]:
    _ensure_macos()
    if not plist_path.exists():
        return install(cfg, port=port, plist_path=plist_path)
    # 若代码在 TCC 保护目录下，重启前先同步最新代码与配置
    if is_tcc_protected_path(PROJECT_ROOT):
        stage_runtime(cfg, PROJECT_ROOT, RUNTIME_HOME)
    kick = _run_launchctl("kickstart", "-k", _domain_target())
    if kick.returncode != 0:
        return install(cfg, port=port, plist_path=plist_path)
    srv_port = int(port or cfg.get("server.port", 23340))
    host = str(cfg.get("server.host", "127.0.0.1"))
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if probe_http(remote.connect_host(host), srv_port, timeout=1.5) is not None:
            break
        time.sleep(0.35)
    return status(cfg, port=srv_port, plist_path=plist_path)


def uninstall(cfg: Config, plist_path: Path = PLIST_PATH) -> Dict[str, Any]:
    _ensure_macos()
    _run_launchctl("bootout", _domain_target())
    removed = False
    if plist_path.exists():
        plist_path.unlink()
        removed = True
    return {"label": LABEL, "uninstalled": True, "plist_removed": removed, "plist": str(plist_path)}
