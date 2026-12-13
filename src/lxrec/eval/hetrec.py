"""真实公开数据对照实验：Last.fm HetRec 2011（艺人粒度）。

目的：受控合成基准里的“标签层 vs 协同层 vs 融合”的相对关系，在真实共听数据和真实标签上是否还成立。

协议（尽量贴近该数据集的学术基线，便于对照量级）：
- 条目 = 艺人（17632），交互 = 用户-艺人播放次数；
- 按用户随机 8:2 划分；对**全库**排序（排除该用户训练集里的艺人）；
- 指标：Recall@10（命中数 / 留出数）、NDCG@10、P@10；
- 融合权重在独立的验证用户上选，测试用户不参与。

没有音频层：该数据集不含音频，所以这里的“融合”= 标签 + 协同两层。
"""
from __future__ import annotations

import math
import random
import time
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import Config
from ..data import lastfm_adapter
from ..rec.engine import Engine, Query


def _ndcg(hits: Sequence[bool], k: int = 10) -> float:
    dcg = sum((2 ** int(h) - 1) / math.log2(i + 2) for i, h in enumerate(hits[:k]))
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(k, sum(1 for h in hits if h) or 0))) or dcg
    return dcg / ideal if ideal else 0.0


def user_query(uid: str, counts: Dict[str, Dict[str, float]], catalog) -> Query:
    """用户查询：训练集里听过的艺人（按播放次数）+ 这些艺人身上被播放次数加权最多的标签。"""
    items = sorted(counts[uid].items(), key=lambda kv: -kv[1])
    tag_weights: Counter = Counter()
    for aid, n in items[:40]:
        track = catalog.get(aid)
        if track:
            for tag in track.tags:
                tag_weights[tag] += n
    tags = [t for t, _ in tag_weights.most_common(15)]
    return Query(f"user:{uid}", None, tags, items[:60])


def evaluate(cfg: Config, data_dir, n_val_users: int = 200, n_test_users: int = 300,
             seed: Optional[int] = None) -> Dict[str, Any]:
    t0 = time.time()
    data = lastfm_adapter.prepare(data_dir, seed or int(cfg.get("dataset.seed")))
    catalog, train, test, counts = data["catalog"], data["train"], data["test"], data["counts"]
    eng = Engine.build(catalog, cfg, train)
    users = sorted(test.keys())
    rng = random.Random(int(seed or cfg.get("dataset.seed")))
    rng.shuffle(users)
    val_users, test_users = users[:n_val_users], users[n_val_users:n_val_users + n_test_users]

    def run(uid: str, layers: Sequence[str], weights: Optional[Dict[str, float]]) -> Dict[str, float]:
        seen = set(counts[uid])
        truth = set(test[uid])
        q = user_query(uid, counts, catalog)
        recs = eng.recommend(q, n=10, layers=layers, exclude=seen, rng=random.Random(1), epsilon=0.0,
                             weights=weights, now=0.0)
        ids = [r.track_id for r in recs]
        hits = [t in truth for t in ids]
        hit = sum(hits)
        return {"recall@10": hit / len(truth), "ndcg@10": _ndcg(hits), "p@10": hit / 10}

    def average(rows: Sequence[Dict[str, float]]) -> Dict[str, float]:
        return {k: round(sum(r[k] for r in rows) / len(rows), 4) for k in rows[0]}

    # 1) 协同层超参：验证用户上按“协同层单层 Recall@10”选
    cf_grid = cfg.get("eval.cf_grid", {})
    cf_rows: List[Dict[str, Any]] = []
    cf_best: Tuple[float, Dict[str, Any]] = (-1.0, {})
    for weighting in cf_grid.get("weighting", ["binary"]):
        for shrink in cf_grid.get("shrink", [0]):
            for top_k in cf_grid.get("top_k", [0]):
                eng.cf.configure(shrink, top_k, weighting)
                score = average([run(u, ["cf"], None) for u in val_users])["recall@10"]
                cf_rows.append({"weighting": weighting, "shrink": shrink, "top_k": top_k, "recall@10": score})
                if score > cf_best[0]:
                    cf_best = (score, {"weighting": weighting, "shrink": shrink, "top_k": top_k})
    eng.cf.configure(cf_best[1]["shrink"], cf_best[1]["top_k"], cf_best[1]["weighting"])

    # 2) 融合权重：验证用户上网格搜索（按 Recall@10）
    grid = cfg.get("eval.weight_grid", [])
    best: Tuple[float, Dict[str, float]] = (-1.0, {})
    tried: List[Tuple[str, float]] = []
    for wt in grid:
        for wc in grid:
            weights = {"audio": 0.0, "tag": float(wt), "cf": float(wc)}
            score = average([run(u, ["tag", "cf"], weights) for u in val_users])["recall@10"]
            tried.append((f"tag={wt:g}, cf={wc:g}", score))
            if score > best[0]:
                best = (score, weights)
    weights = best[1]

    # 2) 测试用户上评估
    results: Dict[str, Dict[str, float]] = {}
    for name, layers, w in (("popularity", [], {"audio": 0.0, "tag": 0.0, "cf": 0.0}),
                             ("tag", ["tag"], None), ("cf", ["cf"], None), ("fusion", ["tag", "cf"], weights)):
        results[name] = average([run(u, layers, w) for u in test_users])
    return {
        "available": True, "dataset": data["meta"], "protocol": "按用户随机 8:2 划分；对全库排序（排除训练集艺人）；融合权重在验证用户上选取",
        "n_val_users": len(val_users), "n_test_users": len(test_users),
        "cf_selection": {"selected": cf_best[1], "best_val_recall@10": round(cf_best[0], 4), "grid_results": cf_rows},
        "fusion_weights": weights, "best_val_recall@10": round(best[0], 4),
        "val_grid": [[n, round(s, 4)] for n, s in tried],
        "results": results, "seconds": round(time.time() - t0, 1),
    }


def try_evaluate(cfg: Config, data_dir, **kwargs) -> Dict[str, Any]:
    """数据已下载则评估；否则返回不可用及原因（评测主流程不因缺网而失败）。"""
    try:
        return evaluate(cfg, data_dir, **kwargs)
    except Exception as exc:  # 未下载 / 网络不可达 / 文件损坏
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
