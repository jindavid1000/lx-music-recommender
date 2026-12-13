"""Last.fm HetRec 2011 真实公开数据适配器（可选，需要联网下载一次）。

数据集：hetrec2011-lastfm-2k（GroupLens / HetRec 2011），1892 用户 / 17632 艺人 /
92834 条“用户-艺人-播放次数”记录 / 11946 个标签。粒度是**艺人**，不含音频。

用途：给“协同层 + 标签层”提供一份真实数据上的对照实验；它和受控基准互为印证：
- 受控基准：三层齐全、真值可控，用于消融与机制验证；
- HetRec：真实共听与真实标签，用于检查“标签 vs 协同 vs 融合”的相对关系在真实数据上是否成立。

数据集本身不含时间戳（user_artists 只有播放次数），因此采用学术界对该数据集常用的
“按用户随机 8:2 划分、对全库排序”口径（与 RecBole 系列基线的 LastFM 设置同一族，但不逐项等同）。
"""
from __future__ import annotations

import csv
import io
import json
import random
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..catalog import Catalog, Track

HETREC_URL = "https://files.grouplens.org/datasets/hetrec2011/hetrec2011-lastfm-2k.zip"


def download(target_dir: Path, url: str = HETREC_URL, timeout: int = 60) -> Path:
    # 压缩包内没有顶层目录，所以固定解压到独立子目录，避免 .dat 文件散落在数据根目录
    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = target_dir / "hetrec2011-lastfm-2k.zip"
    if not zip_path.exists():
        with urllib.request.urlopen(url, timeout=timeout) as resp, zip_path.open("wb") as fh:
            fh.write(resp.read())
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(target_dir)
    return target_dir


def read_rows(path: Path) -> List[List[str]]:
    """读取 HetRec 的制表符分隔文件（latin-1 编码，首行表头）。"""
    text = path.read_text("latin-1")
    return list(csv.reader(io.StringIO(text), delimiter="\t"))[1:]


def load(target_dir: Path, seed: int = 20261205, min_listens: int = 1
         ) -> Tuple[Catalog, List[Dict[str, Any]], Dict[str, List[str]], Dict[str, Dict[str, float]]]:
    """返回 (艺人目录, 训练交互, 测试集, 每用户训练播放次数)。"""
    artists: Dict[str, str] = {}
    for row in read_rows(target_dir / "artists.dat"):
        if len(row) >= 2:
            artists[row[0]] = row[1].strip()

    tag_names: Dict[str, str] = {}
    for row in read_rows(target_dir / "tags.dat"):
        if len(row) >= 2:
            tag_names[row[0]] = row[1].strip()

    item_tags: Dict[str, List[str]] = defaultdict(list)
    for row in read_rows(target_dir / "user_taggedartists.dat"):
        if len(row) >= 3 and row[1] in artists:
            tag = tag_names.get(row[2])
            if tag and tag not in item_tags[row[1]]:
                item_tags[row[1]].append(tag)

    plays: Dict[Tuple[str, str], int] = {}
    for row in read_rows(target_dir / "user_artists.dat"):
        if len(row) >= 3 and int(row[2]) >= min_listens:
            plays[(row[0], row[1])] = int(row[2])

    total = defaultdict(float)
    for (_, aid), n in plays.items():
        total[aid] += n
    mx = max(total.values()) if total else 1.0

    tracks = [Track(id=aid, title=name, artist_id=aid, artist_name=name,
                    tags=sorted(item_tags.get(aid, []))[:30], popularity=total.get(aid, 0.0) / mx)
              for aid, name in artists.items()]
    catalog = Catalog({t.id: t for t in tracks})

    by_user: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
    for (uid, aid), n in plays.items():
        by_user[uid].append((aid, float(n)))

    rng = random.Random(seed)
    train: List[Dict[str, Any]] = []
    test: Dict[str, List[str]] = {}
    counts: Dict[str, Dict[str, float]] = {}
    for uid, items in by_user.items():
        if len(items) < 5:           # 交互太少的用户不参与划分（无法稳定留出）
            continue
        shuffled = list(items)
        rng.shuffle(shuffled)
        cut = max(1, int(len(shuffled) * 0.8))
        head, tail = shuffled[:cut], shuffled[cut:]
        if not head or not tail:
            continue
        for aid, n in head:
            train.append({"user": uid, "track": aid, "weight": n})
        test[uid] = [aid for aid, _ in tail]
        counts[uid] = {aid: n for aid, n in head}
    return catalog, train, test, counts


def prepare(data_dir: Path, seed: int = 20261205) -> Dict[str, Any]:
    """下载（若缺）并加载，返回统一结构。"""
    target = data_dir / "hetrec2011-lastfm-2k"
    if not (target / "artists.dat").exists():
        download(data_dir)
    catalog, train, test, counts = load(target, seed)
    meta = {"synthetic": False, "name": "Last.fm HetRec 2011 (artist level)", "n_items": len(catalog),
            "n_users": len(counts), "n_interactions": len(train),
            "n_tagged": sum(1 for t in catalog.tracks.values() if t.tags)}
    return {"catalog": catalog, "train": train, "test": test, "counts": counts, "meta": meta}
