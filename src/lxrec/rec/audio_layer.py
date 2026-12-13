"""第一层：预训练音频 embedding（CLAP / MuQ / MuQ-MuLan 等）。

真实部署时，embedding 由开源音频模型对本地音频离线预计算得到（加分项：降低实时推理压力），
存成 {track_id: [float,...]} 后由本层加载。本层只做向量检索，不关心模型来源。

版权边界：embedding 只对用户本地拥有/有权访问的音频计算；本系统不抓取、不缓存、不分发音频。

可插拔：
- embed_with_muq() / embed_with_clap()：需要 torch 及对应模型库，未安装时给出明确报错。
  这两个函数依赖第三方库，本次交付环境未安装，因此**未经实机验证**，接口按各自官方 README 写成。
- 没有任何音频 embedding 时退化为“标签哈希特征”，并标记 degraded=True（在看板和报告里明示）。
"""
from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List, Optional, Sequence

from ..catalog import Catalog
from ..config import Config
from ..linalg import Vector, dot, norm, normalize, zeros

PROVIDERS = ("muq", "mulan", "clap", "mert", "precomputed", "tag-hash")


def embed_with_clap(audio_path: str, seconds: float = 30.0, start: float = 15.0) -> Vector:
    """本地音频文件 → LAION-CLAP 512 维向量（需要 .venv-audio：torch、laion-clap；ffmpeg 解码）。"""
    from ..lx.audio_capture import decode_pcm
    from ..lx.clap_embed import ClapEmbedder

    with open(audio_path, "rb") as fh:
        pcm = decode_pcm(fh.read(), seconds=seconds, start=start)
    return ClapEmbedder().embed_pcm(pcm)


def embed_with_muq(audio_path: str) -> Vector:
    """MuQ-MuLan（腾讯 OpenMuQ，权重 CC-BY-NC-4.0，仅限非商用）。**未实现**：本环境未安装、未经实机验证；
    接口与 embed_with_clap 相同（48 kHz 单声道 → 归一化向量），换模型时照着 ClapEmbedder 写一个即可。"""
    try:
        import librosa  # noqa: F401
        import torch  # noqa: F401
        from muq import MuQMuLan  # noqa: F401
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的提示
        raise RuntimeError("未安装 MuQ 依赖：pip install torch librosa muq（权重 CC-BY-NC 4.0）") from exc
    raise NotImplementedError("MuQ-MuLan 接入尚未实现；当前真实音频向量走 LAION-CLAP（lxrec embed-audio / embed_with_clap）")


class AudioLayer:
    """向量层：查询向量与目录向量做余弦相似。"""

    name = "audio"

    def __init__(self, vectors: Dict[str, Vector], provider: str, degraded: bool, reason: str = ""):
        self.vectors: Dict[str, Vector] = {k: normalize(v) for k, v in vectors.items()}
        self.provider = provider
        self.degraded = degraded
        self.reason = reason
        self._ids: List[str] = list(self.vectors.keys())
        self._mat: List[Vector] = [self.vectors[k] for k in self._ids]
        self._refresh_nonzero()

    def _refresh_nonzero(self) -> None:
        self._nz_ids: List[str] = []
        self._nz_mat: List[Vector] = []
        for tid, vec in zip(self._ids, self._mat):
            if any(vec):
                self._nz_ids.append(tid)
                self._nz_mat.append(vec)

    @property
    def dim(self) -> int:
        return len(self._mat[0]) if self._mat else 0

    @classmethod
    def from_catalog(cls, catalog: Catalog, cfg: Config) -> "AudioLayer":
        if catalog.audio:
            provider = str(catalog.meta.get("embedding_provider", "precomputed"))
            return cls(catalog.audio, provider, False)
        # 降级：没有音频 embedding 时，用标签哈希特征顶替，并在报告/看板里明示
        dim = int(cfg.get("rec.audio_fallback_dim", 64) or 64)
        vectors = {tid: hash_tags(t.tags, dim) for tid, t in catalog.tracks.items()}
        return cls(vectors, "tag-hash", True,
                   "目录里没有音频 embedding：已退化为标签哈希特征（不含真实声学信息）")

    def vector(self, track_id: str) -> Optional[Vector]:
        return self.vectors.get(track_id)

    def has_signal(self, track_id: str) -> bool:
        vec = self.vectors.get(track_id)
        return bool(vec and any(vec))

    def scores(self, query: Vector) -> Dict[str, float]:
        """只对真正拥有非零向量的候选打分；零向量查询返回空（不窃取融合权重）。"""
        if not query or not self._nz_ids or norm(query) < 1e-9:
            return {}
        q = normalize(query)
        qlen = len(q)
        return {tid: dot(q, v) for tid, v in zip(self._nz_ids, self._nz_mat) if len(v) == qlen}

    def add(self, track_id: str, vec: Vector) -> None:
        if track_id in self.vectors:
            return
        nv = normalize(vec)
        self.vectors[track_id] = nv
        self._ids.append(track_id)
        self._mat.append(nv)
        if any(nv):
            self._nz_ids.append(track_id)
            self._nz_mat.append(nv)

    def set(self, track_id: str, vec: Vector) -> None:
        """写入或替换一首歌的向量（真实音频向量算出来了、标签变了要重算哈希特征时用）。"""
        nv = normalize(vec)
        self.vectors[track_id] = nv
        if track_id in self._ids:
            self._mat[self._ids.index(track_id)] = nv
        else:
            self._ids.append(track_id)
            self._mat.append(nv)
        self._refresh_nonzero()

    def describe(self) -> Dict[str, Any]:
        # CLAP 模式下没算过的歌是零向量（中性），不算“覆盖”
        covered = len(self.vectors) if self.provider != "clap" else sum(1 for v in self.vectors.values() if any(v))
        return {"provider": self.provider, "degraded": self.degraded, "reason": self.reason, "coverage": covered}


def hash_tags(tags: Sequence[str], dim: int) -> Vector:
    """特征哈希：把标签变成定长向量（降级路径 / 多样性去重用）。"""
    vec = zeros(dim)
    uniq = list(dict.fromkeys(tags))          # 去重但保持顺序：同一格子里 +/− 的累加顺序不能随哈希种子变
    for tag in uniq:
        h = hashlib.md5(tag.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if h[4] % 2 == 0 else -1.0
        vec[idx] += sign / math.sqrt(1 + len(uniq))
    return normalize(vec)


def feature_map(catalog: Catalog, audio: AudioLayer) -> Dict[str, Vector]:
    """给 MMR 多样性去重用的全量特征：优先音频向量，缺失的用标签哈希。"""
    dim = len(next(iter(audio.vectors.values()))) if audio.vectors else 64
    return {tid: audio.vectors.get(tid) or hash_tags(t.tags or [tid], dim)
            for tid, t in catalog.tracks.items()}
