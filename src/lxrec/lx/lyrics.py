"""歌词推断情绪标签（本机、可选、粗规则）。趁一首歌正在洛雪里播放时，开放 API 的 /lyric-all 能取到它的歌词；
按一个透明的中文关键词表推断情绪，**只把标签写进目录**（“歌词情绪:伤感”），歌词本身不落盘。

规则：每个关键词最多记 2 次（同一个词重复十遍不算十种证据）；只取最强的 1 个情绪，且命中 ≥ 3、占全部命中的
35% 以上才算（真机上“伤感 + 轻松”同时出现太矛盾，所以不做多选）。它分不清反讽与叙事，但华语流行歌词的
“伤感 / 思念 / 甜蜜 / 励志”这几类相当模式化，比没有逐首歌的内容信号要好。
"""
from __future__ import annotations

import re
from typing import Dict, List

LRC_TAG = re.compile(r"\[[^\]]*\]{1,2}")          # [mm:ss.xx] 与 [ti:…][ar:…] 元数据

MOOD_LEXICON: Dict[str, tuple] = {
    "伤感": ("心碎", "眼泪", "泪", "离别", "离开", "受伤", "遗憾", "孤独", "寂寞", "失去", "再见", "疼", "痛", "哭",
           "悲伤", "难过", "心痛", "眼眶", "挽留", "分手", "遗忘", "忘掉", "绝望", "惋惜", "心酸", "坠落", "心灰"),
    "思念": ("想念", "思念", "怀念", "远方", "好久不见", "回忆", "当年", "从前", "那年", "曾经", "记得", "想你",
           "旧时光", "昨天", "往事", "故乡", "旧梦", "时光"),
    "甜蜜": ("爱你", "恋人", "拥抱", "亲吻", "甜", "心动", "浪漫", "牵手", "甜蜜", "喜欢你", "着迷", "幸福", "恋爱",
           "情人", "爱上", "陪伴", "依偎", "温柔", "心跳"),
    "励志": ("梦想", "勇敢", "坚持", "飞翔", "追逐", "不怕", "相信自己", "努力", "前方", "希望", "奇迹", "拼命",
           "永不放弃", "翅膀", "逆风", "闯", "站起来", "光芒", "明天"),
    "热血": ("燃烧", "疯狂", "尖叫", "跳动", "摇滚", "炸", "节奏", "舞动", "摆动", "派对", "放纵", "嘶吼", "沸腾"),
    "轻松": ("夏日", "旅行", "散步", "悠闲", "微风", "午后", "咖啡", "海边", "假期", "笑着", "口哨", "晴天", "踏青", "兜风"),
    "愤怒": ("讨厌", "愤怒", "恨", "吵", "滚", "吼", "反抗", "叛逆", "压抑", "窒息", "挣扎", "虚伪", "谎言", "受够", "凭什么"),
}
PREFIX = "歌词情绪:"


def strip_lrc(text: str) -> str:
    """去掉时间戳与元数据行，只留歌词正文。"""
    lines = []
    for line in (text or "").splitlines():
        if re.fullmatch(r"(\[[^\]]*\])+\s*", line):                # 纯元数据行 [ti:…] / [ar:…]
            continue
        lines.append(LRC_TAG.sub("", line))
    return "\n".join(lines)


def mood_scores(text: str) -> Dict[str, int]:
    """各情绪的命中分：每个关键词最多记 2 次；长词命中后从正文里拿掉，免得“眼泪”又给“泪”记一次。"""
    body = strip_lrc(text)
    scores = {}
    for mood, words in MOOD_LEXICON.items():
        score = 0
        rest = body
        for word in sorted(words, key=len, reverse=True):
            n = rest.count(word)
            if n:
                score += min(n, 2)
                rest = rest.replace(word, "\x00")
        scores[mood] = score
    return scores


def mood_tags(text: str, top: int = 1, min_hits: int = 3, min_share: float = 0.35) -> List[str]:
    """返回 ["歌词情绪:伤感"]（最多 top 个）；命中太少或不集中时返回空。"""
    scores = mood_scores(text)
    total = sum(scores.values())
    if total < min_hits:
        return []
    ranked = sorted(((m, n) for m, n in scores.items() if n >= min_hits and n / total >= min_share),
                    key=lambda mn: (-mn[1], mn[0]))
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return []                                             # 打平：分不清就不贴
    return [PREFIX + mood for mood, _n in ranked[:top]]
