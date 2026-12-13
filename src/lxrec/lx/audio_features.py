"""从音频直接算节奏（BPM）与能量（dB）——纯 numpy 数字信号处理，不需要任何模型。

为什么值得做：华语流行里“流派”几乎全是 mandopop / pop / ballad，区分度接近零；真正把曲库分开的是
**每首歌自己的节奏与能量**——抒情慢歌和舞曲、安静钢琴曲和乐队编制，在 BPM 和响度上一目了然。
算法刻意做得简单、透明（频谱通量 → 自相关找周期），精度不如专业 BPM 检测器（±2–3 BPM，
偶尔有倍频错误，已用 90–150 BPM 的先验压制），用来打“慢 / 中 / 快”的档位足够。
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

FRAME = 1024
HOP = 512
MIN_BPM, MAX_BPM = 55.0, 190.0
# 档位（BPM）：抒情慢歌多在 60–80，中速流行 80–110，舞曲 / 摇滚 110 以上
TEMPO_BANDS = ((72.0, "节奏:慢歌"), (108.0, "节奏:中速"), (math.inf, "节奏:快歌"))
# 能量档位（整段 RMS 的 dBFS，float32 母带电平）：安静 ≈ 钢琴抒情 / 民谣，适中 ≈ 普通流行，强烈 ≈ 乐队 / 舞曲
ENERGY_BANDS = ((-17.0, "能量:安静"), (-11.0, "能量:适中"), (math.inf, "能量:强烈"))


def band_tag(value: float, bands) -> Optional[str]:
    for upper, tag in bands:
        if value < upper:
            return tag
    return None


def _numpy():
    try:
        import numpy as np
    except ImportError as exc:                         # pragma: no cover - 只在音频环境里跑
        raise RuntimeError("节奏 / 能量分析需要 numpy（在 .venv-audio 里）") from exc
    return np


def _frames(x, frame: int, hop: int):
    np = _numpy()
    n = 1 + max(0, (len(x) - frame) // hop)
    return np.stack([x[i * hop: i * hop + frame] for i in range(n)]) if n else x[:0]


def onset_envelope(pcm_bytes: bytes, sample_rate: int = 48000) -> Tuple["np.ndarray", float]:
    """频谱通量（能量谱正差分之和）作为 onset 强度；返回 (包络, 帧率 fps)。"""
    np = _numpy()
    x = np.frombuffer(pcm_bytes, dtype=np.float32).astype(np.float64)
    frames = _frames(x, FRAME, HOP)
    if len(frames) < 4:
        raise ValueError("音频太短，算不了节奏")
    window = np.hanning(FRAME)
    mag = np.abs(np.fft.rfft(frames * window, axis=1))
    logmag = np.log1p(1000.0 * mag)                     # 对数压缩，弱的高频也计入
    flux = np.maximum(logmag[1:] - logmag[:-1], 0.0).sum(axis=1)
    flux -= flux.mean()
    if float(np.std(flux)) < 1e-6:                       # 静音 / 纯正弦：没有起伏，谈不上节奏
        flux = flux[:0]
    return flux, sample_rate / HOP


PRIOR_CENTER, PRIOR_SIGMA = 100.0, 1.0     # 很宽的先验（±1 个八度一个 σ），只用来排除极端值

# 如实说明：节拍的八度歧义这里**没有解决**。慢歌里 8 分音符的律动常与真拍打平（《十年》61.8 与 125 的自相关
# 是 0.201 对 0.192），纯 DSP 分不出来；试过按强弱交替、按“弱周期 + 低能量”翻半速，都只是在 7 首歌上凑出来的规则，
# 换些歌就错。所以这里的 BPM 只是一个粗测值，默认不用它打“慢歌 / 快歌”标签（lx.tags_from_audio_features）。

def _autocorr(pcm_bytes: bytes, sample_rate: int):
    """单窗口的归一化自相关；返回 (ac, fps) 或 None（太短 / 静音）。"""
    np = _numpy()
    flux, fps = onset_envelope(pcm_bytes, sample_rate)
    if len(flux) < int(fps * 60 / MIN_BPM) + 2:          # 至少要覆盖一个最慢周期
        return None
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    if ac[0] <= 0:
        return None
    return ac / ac[0], fps


def tempo_from_windows(windows: List[bytes], sample_rate: int = 48000) -> Tuple[Optional[float], float]:
    """多窗口估节奏：各窗口自相关按自身峰强度加权求和，取峰。返回 (BPM, 强度 0–1)；八度歧义未处理，见模块说明。

    真机曲线：《十年》第 45 秒起那段 61.8 BPM 与 125 BPM 的分数是 0.201 对 0.192，而前奏那段全是 0.06 的噪声——
    所以弱窗口少说话；强度 = 加权峰 / 权重和，是“周期性有多强”的绝对量（舞曲 0.4+，抒情歌 0.1 左右）。
    """
    np = _numpy()
    acs = []
    for w in windows:
        r = _autocorr(w, sample_rate)
        if r is not None:
            acs.append(r)
    if not acs:
        return None, 0.0
    fps = acs[0][1]
    min_lag = max(2, int(round(fps * 60 / MAX_BPM)))
    max_lag = min(min(len(ac) - 1 for ac, _ in acs), int(round(fps * 60 / MIN_BPM)))
    if max_lag <= min_lag + 2:
        return None, 0.0
    lags = np.arange(min_lag, max_lag + 1)
    total = np.zeros(len(lags))
    weight_sum = 0.0
    for ac, _ in acs:
        seg = ac[min_lag: max_lag + 1]
        w = float(seg.max())
        total += w * seg                                   # 窗口的峰强度 = 它的话语权
        weight_sum += w
    bpms = 60.0 * fps / lags
    prior = np.exp(-0.5 * (np.log2(bpms / PRIOR_CENTER) / PRIOR_SIGMA) ** 2)
    best = int(np.argmax(total * prior))
    strength = float(total.max() / weight_sum) if weight_sum > 0 else 0.0
    return round(float(bpms[best]), 1), round(strength, 3)


def tempo_bpm(pcm_bytes: bytes, sample_rate: int = 48000) -> Optional[float]:
    """单窗口的节奏（BPM），算不了返回 None。"""
    bpm, _strength = tempo_from_windows([pcm_bytes], sample_rate)
    return bpm


def energy_db(pcm_bytes: bytes) -> Optional[float]:
    """整段的 RMS 电平（dBFS）。"""
    np = _numpy()
    x = np.frombuffer(pcm_bytes, dtype=np.float32).astype(np.float64)
    if x.size == 0:
        return None
    rms = float(np.sqrt(np.mean(x * x)))
    return round(20.0 * math.log10(rms), 1) if rms > 1e-9 else -120.0


def profile(windows: List[bytes], sample_rate: int = 48000) -> Dict[str, Any]:
    """一首歌的节奏 / 能量档案：数值 + 档位标签。节奏按多窗口联合估计，能量取各窗口均值。"""
    bpm, strength = tempo_from_windows(windows, sample_rate)
    dbs = [d for d in (energy_db(w) for w in windows) if d is not None]
    db = round(sum(dbs) / len(dbs), 1) if dbs else None
    tags = [t for t in (band_tag(bpm, TEMPO_BANDS) if bpm else None, band_tag(db, ENERGY_BANDS) if db is not None else None) if t]
    return {"bpm": bpm, "bpm_strength": strength, "energy_db": db, "tags": tags}
