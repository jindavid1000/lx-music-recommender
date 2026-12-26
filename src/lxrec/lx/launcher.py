"""后台拉起洛雪桌面版（沿用项目 livecheck 的既有约定：`open -g -a lx-music-desktop --args -hidden`）。"""
from __future__ import annotations

import platform
import subprocess

LX_APP = "lx-music-desktop"


def launch_hidden(timeout: float = 20.0) -> bool:
    if platform.system() != "Darwin":
        return False
    try:
        subprocess.run(["open", "-g", "-a", LX_APP, "--args", "-hidden"], capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return False
    return True
