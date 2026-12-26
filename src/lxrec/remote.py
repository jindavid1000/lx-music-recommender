"""远程访问辅助：令牌持久化、回环判定、局域网 / Tailscale 地址与访问链接。

安全约定：
- 回环访问（127.0.0.1 / ::1）免鉴权，保持本机看板零打扰；
- 任何非回环访问（即使服务只绑在 127.0.0.1 时出现不了）都必须携带令牌，
  支持 `?token=...`、`Authorization: Bearer ...` 或首次用链接打开后种下的 HttpOnly Cookie；
- 令牌默认保存在数据目录的 remote_token 文件（权限 0600），首次启动自动生成并持久化。
"""
from __future__ import annotations

import ipaddress
import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from .config import Config

TOKEN_COOKIE = "lxrec_token"
_TOKEN_BYTES = 24          # token_urlsafe(24) → 32 字符，够用且二维码不会太长


def token_path(cfg: Config) -> Path:
    """令牌文件路径：server.token_file 可写绝对路径或相对 paths.data_dir 的文件名。"""
    name = str(cfg.get("server.token_file", "remote_token") or "remote_token")
    p = Path(name).expanduser()
    if p.is_absolute():
        return p
    return cfg.path("paths.data_dir") / p


def load_token(cfg: Config) -> Optional[str]:
    p = token_path(cfg)
    try:
        token = p.read_text("utf-8").strip()
    except OSError:
        return None
    return token or None


def ensure_token(cfg: Config) -> str:
    """读取已有令牌；没有就生成并原子写入（0600）。"""
    existing = load_token(cfg)
    if existing:
        return existing
    p = token_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
    finally:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return token


def is_loopback(host: str) -> bool:
    """判断对端地址是否回环（IPv4/IPv6，含 IPv4-mapped IPv6）。解析失败按非回环处理（保守拒绝）。"""
    raw = str(host or "").strip()
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:raw.index("]")]
    if "%" in raw:                       # IPv6 scope id
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return raw == "localhost"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def is_wildcard_host(host: str) -> bool:
    raw = str(host or "").strip()
    return raw in ("", "0.0.0.0", "::", "[::]")


def connect_host(host: str) -> str:
    """本机客户端连自己服务时用：0.0.0.0 / :: 这类通配绑定改成 127.0.0.1。"""
    return "127.0.0.1" if is_wildcard_host(host) else str(host)


def lan_addresses() -> List[str]:
    """本机非回环 IPv4 地址（局域网）；不依赖外网，UDP connect 只查路由不发包。"""
    found: List[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect(("8.8.8.8", 80))
            found.append(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(str(info[4][0]))
    except OSError:
        pass
    out: List[str] = []
    for addr in found:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            continue
        if addr not in out:
            out.append(addr)
    # 常见局域网段放前面，便于二维码优先取 192.168.x / 10.x
    out.sort(key=lambda a: (0 if a.startswith("192.168.") else (1 if a.startswith("10.") else 2), a))
    return out


def tailscale_address() -> Optional[str]:
    """查 Tailscale 本机 IPv4；未安装 / 已停止（BackendState != Running）时返回 None（绝不替用户启动或改网络）。"""
    exe = shutil.which("tailscale") or ("/usr/local/bin/tailscale" if Path("/usr/local/bin/tailscale").exists() else None)
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        import json as _json
        data = _json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    if str(data.get("BackendState") or "") != "Running":
        return None
    for addr in data.get("TailscaleIPs") or []:
        try:
            ip = ipaddress.ip_address(str(addr))
        except ValueError:
            continue
        if ip.version == 4 and not ip.is_loopback:
            return str(addr)
    return None


def access_urls(cfg: Config, token: Optional[str] = None, port: Optional[int] = None,
                include_tailscale: bool = True) -> Dict[str, Any]:
    """生成本机 / 局域网 / Tailscale 三种访问链接（局域网与 Tailscale 带 token）。"""
    token = token if token is not None else load_token(cfg)
    srv_port = int(port or cfg.get("server.port", 23340))
    host_cfg = str(cfg.get("server.host", "127.0.0.1"))
    query = ("?" + urlencode({"token": token})) if token else ""
    local = f"http://127.0.0.1:{srv_port}"
    lan_hosts = lan_addresses() if is_wildcard_host(host_cfg) else (
        [] if is_loopback(host_cfg) else [host_cfg]
    )
    lan = [f"http://{h}:{srv_port}{query}" for h in lan_hosts]
    ts_ip = tailscale_address() if include_tailscale else None
    tailscale = [f"http://{ts_ip}:{srv_port}{query}"] if ts_ip else []
    return {
        "local": local,
        "lan": lan,
        "tailscale": tailscale,
        "tailscale_ip": ts_ip,
        "token": token,
        "host": host_cfg,
        "port": srv_port,
        "token_file": str(token_path(cfg)),
    }
