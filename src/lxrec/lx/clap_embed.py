"""LAION-CLAP 音频向量 + 零样本标签（需要音频环境：torch / laion-clap，在 .venv-audio 里）。

- 模型：LAION-CLAP，检查点 630k-audioset-best（HTSAT，768 维音频 / RoBERTa，投影到 512 维）。
  这个包（laion-clap 1.1.x）自带的配置名对不上检查点：HTSAT-base 是 1024 维，实际完全匹配的是 **HTSAT-tiny**
  （逐项核对过 197 个参数张量，0 处不一致），加载时还得去掉 position_ids、关闭 strict、并处理 torch>=2.6 的 weights_only。
- 向量：48 kHz 单声道 PCM → 512 维，L2 归一。本层只做向量检索，不关心模型来源。
- 零样本标签：用一组英文提示词（"sad music" / "female vocals singing" / "piano playing"…）算余弦，
  组内 softmax(100·cos) 取概率过阈值的，写成 "情绪:伤感" 这样的标签。**这是粗标签**：CLAP 的零样本分类
  本来就不精确，提示词也不全；它比没有逐首歌的内容信号好，但不能当成人工标注。

版权边界：音频只在内存里流一遍（和洛雪播放时一样），算完即丢；本系统不抓取、不缓存、不分发音频。
"""
from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PROVIDER = "clap"
DIM = 512
CHECKPOINT = "630k-audioset-best.pt"
# (组名, {标签: 英文提示词}, 组内概率下限, 最多取几个)
# 提示词按华语流行的实际情况挑：流派标签（mandopop / pop）对同一曲库没有区分度，能区分的是
# 情绪、人声、配器与编曲方式。英文提示词——LAION-CLAP 的文本编码器是英文 RoBERTa。
PROMPT_GROUPS: List[Tuple[str, Dict[str, str], float, int]] = [
    ("情绪", {"伤感": "a sad and sorrowful song", "欢快": "a happy and upbeat song", "浪漫": "a romantic love song",
              "忧郁": "a melancholic and gloomy song", "活力": "an energetic and exciting song",
              "舒缓": "a calm, soothing and relaxing song",
              "励志": "a hopeful and uplifting anthem", "孤独": "a lonely and isolated song",
              "梦幻": "a dreamy and ethereal song", "暗黑": "a dark and brooding song",
              "愤怒": "an angry and aggressive song", "甜蜜": "a sweet and adorable love song"}, 0.15, 1),
    ("人声", {"男声": "a male singer singing", "女声": "a female singer singing",
              "纯音乐": "instrumental music with no singing", "合唱": "a choir singing together"}, 0.99, 1),
    ("编曲", {"钢琴": "piano playing", "木吉他": "acoustic guitar strumming", "电吉他": "electric guitar with distortion",
              "弦乐": "orchestral strings and violin", "电子": "electronic synthesizer and drum machine",
              "摇滚乐队": "a rock band with drums and electric guitar", "说唱": "rap vocals with hip hop beat",
              "民谣": "acoustic folk music with acoustic instruments", "爵士": "jazz music with saxophone and swing",
              "R&B": "rhythm and blues with groovy bassline and soft drums",
              "国风": "traditional Chinese instruments like guzheng and erhu", "舞曲": "danceable music with a four on the floor beat",
              "原声": "acoustic music without electronic instruments", "现场": "a live recording with audience applause"}, 0.15, 1),
]
PROMPT_TEMPLATE = "This is a recording of {}."
# 组内规则：只取最强的 1 个，且余弦 ≥ 组的下限、领先第二名 ≥ MIN_MARGIN。真机上“怀旧”7 首里 6 首第一、
# 第二名常只差 0.01——那不是信号，是 CLAP 对华语流行的模糊；拿不准就不贴标签。
MIN_MARGIN = 0.03


def softmax(xs: Sequence[float]) -> List[float]:
    m = max(xs)
    exps = [math.exp(x - m) for x in xs]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def select_tags(cosines: Dict[str, Dict[str, float]], groups: Sequence[Tuple[str, Dict[str, str], float, int]] = PROMPT_GROUPS,
                margin: float = MIN_MARGIN) -> List[str]:
    """从各组标签的余弦里选标签（纯函数，便于测试）。人声组交给 vocal_tag；其余组只取最强 1 个，
    且要 ≥ 组下限、领先第二名 ≥ margin（最多 max_tags 个，每个都要满足）。"""
    tags: List[str] = []
    for group, prompts, min_cos, max_tags in groups:
        sims = cosines.get(group) or {}
        if group == "人声":
            vocal = vocal_tag(sims, threshold=min_cos)
            if vocal:
                tags.append(vocal)
            continue
        ranked = sorted(((n, sims[n]) for n in prompts if n in sims), key=lambda ns: -ns[1])
        for k, (name, cos) in enumerate(ranked[:max_tags]):
            runner_up = ranked[k + 1][1] if k + 1 < len(ranked) else -1.0
            if cos >= min_cos and cos - max(runner_up, min_cos - margin) >= margin:
                tags.append(f"{group}:{name}")
    return tags


def vocal_tag(vocals: Dict[str, float], threshold: float = 0.99) -> Optional[str]:
    """音频只判一件事：是不是纯音乐（“纯音乐”的组内 softmax(100·cos) 概率 ≥ threshold）。

    男声 / 女声不用 CLAP 判——真机上《冻结》被判成女声、《我很想爱他》《一眼万年》被判成纯音乐：华语男歌手的
    高音它分不清，人声稀疏的段落又像器乐。softmax(100·cos) 很尖，所以门槛定 0.99（≈ 余弦领先第二名 0.05）；
    男女声改由 MusicBrainz 的艺人性别给出（enrich.catalog_vocals）。
    """
    if "纯音乐" not in vocals:
        return None
    names = list(vocals)
    probs = softmax([100.0 * vocals[n] for n in names])
    return "人声:纯音乐" if probs[names.index("纯音乐")] >= threshold else None


# 由 embed-audio 管理、每次重算整体替换的标签（旧标签只加不减，几轮下来一首歌会挂上互相矛盾的十几个标签）
AUDIO_TAG_PREFIXES = ("情绪:", "编曲:", "风格:", "节奏:", "能量:", "歌词情绪:")
AUDIO_TAG_EXACT = ("人声:纯音乐",)


def strip_audio_tags(tags: List[str]) -> List[str]:
    return [t for t in tags if not t.startswith(AUDIO_TAG_PREFIXES) and t not in AUDIO_TAG_EXACT]


class ClapEmbedder:
    """torch / laion_clap 只在这里导入：核心包与测试都不需要它们。"""

    def __init__(self, device: str = "cpu"):
        try:
            import numpy as np
            import torch
            argv, sys.argv = sys.argv, [sys.argv[0]]        # laion_clap 导入时会解析命令行参数，先把参数藏起来
            try:
                import laion_clap
            finally:
                sys.argv = argv
        except ImportError as exc:                       # pragma: no cover - 环境说明
            raise RuntimeError("需要音频环境：python3.11 -m venv .venv-audio && .venv-audio/bin/pip install "
                               f"torch torchaudio torchvision laion-clap==1.1.5 soundfile（缺少 {exc.name}）") from exc
        self.np, self.torch = np, torch
        original_load = torch.load
        torch.load = lambda *a, **k: original_load(*a, **{**k, "weights_only": False})   # 旧检查点含 numpy 标量
        from laion_clap.clap_module.factory import load_state_dict

        self.model = laion_clap.CLAP_Module(enable_fusion=False, amodel="HTSAT-tiny", device=device)
        ckpt = Path(laion_clap.__file__).parent / CHECKPOINT
        if not ckpt.exists():
            self.model.load_ckpt(model_id=1, verbose=False)   # 首次下载 1.86 GB 到包目录
        else:
            state = load_state_dict(str(ckpt), skip_params=True)
            state.pop("text_branch.embeddings.position_ids", None)
            self.model.model.load_state_dict(state, strict=False)
        torch.load = original_load
        self._text_cache: Dict[str, List[List[float]]] = {}

    # ---------- 向量 ----------
    def embed_pcm(self, pcm_bytes: bytes) -> List[float]:
        """pcm_bytes：48 kHz 单声道 float32 little-endian 原始 PCM（audio_capture.decode_pcm 的输出）。"""
        samples = self.np.frombuffer(pcm_bytes, dtype=self.np.float32)
        if samples.size < 4800:
            raise ValueError("音频太短（不足 0.1 秒）")
        emb = self.model.get_audio_embedding_from_data(x=samples[self.np.newaxis, :])
        vec = self.np.asarray(emb, dtype=self.np.float32).reshape(-1)
        norm = float(self.np.linalg.norm(vec)) or 1.0
        return [float(x) for x in (vec / norm).tolist()]

    def text_unit(self, prompts: Iterable[str]) -> List[List[float]]:
        wanted = list(dict.fromkeys(prompts))
        missing = [p for p in wanted if p not in self._text_cache]
        if missing:
            emb = self.model.get_text_embedding([PROMPT_TEMPLATE.format(p) for p in missing], tokenizer=None)
            emb = self.np.asarray(emb, dtype=self.np.float32)
            norms = self.np.linalg.norm(emb, axis=1, keepdims=True)
            emb = emb / self.np.where(norms > 0, norms, 1.0)
            for p, row in zip(missing, emb):
                self._text_cache[p] = [float(x) for x in row.tolist()]
        return [self._text_cache[p] for p in wanted]

    def cosines(self, vec: Sequence[float]) -> Dict[str, Dict[str, float]]:
        v = self.np.asarray(vec, dtype=self.np.float32)
        out: Dict[str, Dict[str, float]] = {}
        for group, prompts, _min, _max in PROMPT_GROUPS:
            names = list(prompts)
            text = self.np.asarray(self.text_unit(prompts[n] for n in names), dtype=self.np.float32)
            sims = (text @ v).tolist()
            out[group] = {n: float(s) for n, s in zip(names, sims)}
        return out

    def profile(self, windows: Sequence[bytes]) -> Dict[str, Any]:
        """一首歌的音频档案：多窗口平均向量（相似度用）+ 各窗口平均余弦选出的标签（含人声判定）。"""
        if not windows:
            raise ValueError("没有可用的音频窗口")
        vecs = [self.np.asarray(self.embed_pcm(w), dtype=self.np.float32) for w in windows]
        mean = self.np.mean(vecs, axis=0)
        mean = mean / (float(self.np.linalg.norm(mean)) or 1.0)
        per_window = [self.cosines(v) for v in vecs]
        cos: Dict[str, Dict[str, float]] = {}
        for group in per_window[0]:
            cos[group] = {name: float(self.np.mean([pw[group][name] for pw in per_window])) for name in per_window[0][group]}
        return {"vector": [float(x) for x in mean.tolist()], "cosines": cos, "tags": self.tags_for_cosines(cos, len(windows))}

    def tags_for_cosines(self, cos: Dict[str, Dict[str, float]], n_windows: int = 1) -> List[str]:
        """标签 = 情绪 / 编曲两组按阈值选 + 人声三选一（vocal_tag）。"""
        tags = [t for t in select_tags(cos) if not t.startswith("人声:")]
        vocal = vocal_tag(cos.get("人声") or {})
        return tags + ([vocal] if vocal else [])

    def tags_for(self, vec: Sequence[float]) -> List[str]:
        return self.tags_for_cosines(self.cosines(vec), 1)
