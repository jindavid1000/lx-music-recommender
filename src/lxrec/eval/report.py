"""把评测结果字典渲染成 Markdown 表格与 SVG 曲线。

同一份结果写两处：outputs/eval_report.md（完整报告）与 docs/ 里带标记的章节，
保证交付文档里的数字与 results.json 逐项一致（都是这段代码生成的）。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import Config

ARM_LABELS = {"explicit_strict": "仅显式（喜欢/不喜欢/歌单）", "explicit_manual": "显式 + 主动点播",
              "all_signals": "全部信号（默认）", "all_signals_no_noise_filter": "全部信号，关闭噪音过滤",
              "hi_fail_all_signals": "全部信号，音源失败率 30%", "hi_fail_no_noise_filter": "全部信号，音源失败率 30%，关闭噪音过滤",
              "default": "默认", "no_decay": "关闭时间衰减", "exploration_off": "探索关闭（ε=0）",
              "exploration_high": "探索加强（ε=0.2）", "lowfreq_default": "低频用户：默认",
              "lowfreq_no_decay": "低频用户：关闭时间衰减"}

def _gap_label(seconds: float) -> str:
    if seconds >= 86400:
        return f"每 {seconds / 86400:g} 天一次"
    return f"每 {seconds / 3600:g} 小时一次"

# 公开可复现的外部参照（调研阶段查到的出处；都不是“主流 App 生产基线”，见 docs/05 的说明）
EXTERNAL_BASELINES = [
    ("aMOUR 编码器横评", "FMA-small（999 首 / 8 流派）", "同流派 P@10", "MuQ-MuLan 0.582；MuQ 0.450；MERT 0.359；OMAR 0.353；CLAP 0.201；随机 0.125",
     "GitHub Epwo/aMOUR README（社区项目，非同行评审）"),
    ("ACM RecSys Challenge 2018", "Spotify Million Playlist", "播放列表续播：R-precision / NDCG", "冠军 0.2241 / 0.3946",
     "Zamani et al., 2018（arXiv:1810.01520）"),
    ("RecBole-GNN 基线", "Last.fm（HetRec 2011，艺人粒度）", "全排序 8:1:1，Recall@10", "BPR 0.1761；NGCF 0.1960；LightGCN 0.2064",
     "GitHub RUCAIBox/RecBole-GNN results/social/lastfm.md"),
]


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    out = ["| " + " | ".join(str(h) for h in headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(out) + "\n"


def pct(x: float) -> str:
    return f"{x * 100:.1f}%"


# ---------------------------------------------------------------- SVG 曲线
def svg_chart(series: Sequence[Tuple[str, List[float], str, bool]], title: str, ylabel: str,
              width: int = 760, height: int = 400) -> str:
    """series: [(名称, 数值序列, 颜色, 是否虚线)]"""
    ml, mt, mr, mb = 62, 48, 24, 46
    pw, ph = width - ml - mr, height - mt - mb
    n = max(len(v) for _, v, _, _ in series)
    values = [x for _, v, _, _ in series for x in v]
    lo = math.floor((min(values) - 0.02) * 10) / 10
    hi = math.ceil((max(values) + 0.02) * 10) / 10
    if hi - lo < 0.1:
        hi = lo + 0.1

    def x(i: int) -> float:
        return ml + (i / max(n - 1, 1)) * pw

    def y(v: float) -> float:
        return mt + ph - (v - lo) / (hi - lo) * ph

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}" font-family="-apple-system, PingFang SC, Microsoft YaHei, sans-serif" font-size="12">',
             f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
             f'<text x="{ml}" y="22" font-size="15" font-weight="600" fill="#111827">{title}</text>']
    for k in range(6):
        v = lo + (hi - lo) * k / 5
        yy = y(v)
        parts.append(f'<line x1="{ml}" y1="{yy:.1f}" x2="{ml + pw}" y2="{yy:.1f}" stroke="#e5e7eb"/>')
        parts.append(f'<text x="{ml - 8}" y="{yy + 4:.1f}" text-anchor="end" fill="#6b7280">{v:.2f}</text>')
    ticks = list(range(1, n + 1, max(n // 10, 1)))
    if ticks[-1] != n:
        ticks.append(n)
    for t in ticks:
        parts.append(f'<text x="{x(t - 1):.1f}" y="{mt + ph + 18}" text-anchor="middle" fill="#6b7280">{t}</text>')
    parts.append(f'<text x="{ml + pw / 2:.1f}" y="{height - 8}" text-anchor="middle" fill="#374151">交互步数</text>')
    parts.append(f'<text x="16" y="{mt + ph / 2:.1f}" text-anchor="middle" fill="#374151" '
                 f'transform="rotate(-90 16 {mt + ph / 2:.1f})">{ylabel}</text>')
    lx = ml + 12
    for name, vals, color, dashed in series:
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        points = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.2"{dash} points="{points}"/>')
        parts.append(f'<line x1="{lx}" y1="{mt + 4}" x2="{lx + 22}" y2="{mt + 4}" stroke="{color}" stroke-width="2.2"{dash}/>')
        parts.append(f'<text x="{lx + 28}" y="{mt + 8}" fill="#111827">{name}</text>')
        lx += 28 + 7.5 * len(name) + 26
    parts.append("</svg>")
    return "\n".join(parts)


# ---------------------------------------------------------------- 各实验表格
def e1_table(e1: Dict[str, Any]) -> str:
    order = ["random", "popularity", "tag", "audio", "cf", "tag+audio", "tag+cf", "audio+cf", "fusion", "fusion_no_serendipity"]
    names = {"random": "随机", "popularity": "热度榜", "tag": "标签层", "audio": "音频层", "cf": "协同层",
             "tag+audio": "标签+音频", "tag+cf": "标签+协同", "audio+cf": "音频+协同", "fusion": "三层融合",
             "fusion_no_serendipity": "三层融合（关闭惊喜位）"}
    rows = []
    for key in order:
        r = e1[key]
        rows.append([names[key], f"{r['p@10']:.3f}（{r.get('p@10_ci', ('', ''))[0]:.3f} – {r.get('p@10_ci', ('', ''))[1]:.3f}）",
                     f"{r['genre_p@10']:.3f}", f"{r['cross_same_mood@10']:.3f}",
                     f"{r['planted_assoc@10']:.3f}", f"{r['artist_div@20']:.2f}", f"{r['subgenres@20']:.1f}",
                     f"{r['max_per_artist@20']:.1f}", pct(r["coverage@20"])])
    text = table(["配置", "相关性 P@10（bootstrap 95% 区间）", "同流派 P@10", "跨流派同情绪@10", "跨流派关联命中@10（预埋）",
                  "不同艺人占比@20", "子流派数@20", "单艺人最多@20", "目录覆盖率@20"], rows)
    ls = e1["label_stats"]
    text += (f"\n标注口径：与种子歌“同子流派，或同流派且同情绪”记为相关。每首种子歌平均有 {ls['relevant_pool_mean']} 首相关歌，"
             f"随机命中的期望 P@10 = {ls['random_p10_expected']}。"
             "“跨流派关联命中”指推荐落在与种子歌**不同流派**、非同艺人、且被预埋为“听众重合”的子流派里——"
             "这是低概率事件（约 1%–2%），所以务必连同区间一起看，不要只看点估计。"
             "“三层融合（关闭惊喜位）”是消融对照：同样的三层与权重，只是探索位改成随机取。\n")
    return text


def e2_table(e2: Dict[str, Any], arms: Sequence[str]) -> str:
    order = ["random", "popularity", "tag", "audio", "cf", "tag+audio", "tag+cf", "audio+cf", "fusion"]
    names = {"random": "随机", "popularity": "热度榜", "tag": "标签层", "audio": "音频层", "cf": "协同层",
             "tag+audio": "标签+音频", "tag+cf": "标签+协同", "audio+cf": "音频+协同", "fusion": "三层融合"}
    rows = []
    for key in order:
        row = [names[key]]
        for arm in arms:
            r = e2[f"{key}|{arm}"]
            row += [f"{r['hit_rate@10']:.3f}", f"{r['p@10']:.3f}", f"{r['recall@20']:.3f}"]
        r = e2[f"{key}|{arms[-1]}"]
        row += [f"{r['artist_div@20']:.2f}", f"{r['subgenres@20']:.1f}"]
        rows.append(row)
    head = ["配置"]
    for arm in arms:
        head += [f"{ARM_LABELS[arm]}：命中率@10", "P@10", "召回@20"]
    head += ["不同艺人@20", "子流派数@20"]
    return table(head, rows) + "\n真值：每个用户按时间留出的后 20% 真实播放。命中率@10 = 至少命中一首的用户占比。\n"


def e3_tables(e3: Dict[str, Any], steps: int) -> str:
    rows = []
    for arm in ("explicit_strict", "explicit_manual", "all_signals", "all_signals_no_noise_filter",
                "hi_fail_all_signals", "hi_fail_no_noise_filter"):
        s, pol = e3[arm]["summary"], e3[arm]["pollution"]
        rows.append([ARM_LABELS[arm], f"{s['first']['cos_pref_taste']:.3f} → {s['last']['cos_pref_taste']:.3f}",
                     f"{s['first']['cos_list_pref']:.3f} → {s['last']['cos_list_pref']:.3f}",
                     f"{s['first']['cum_recall']:.3f} → {s['last']['cum_recall']:.3f}",
                     f"{s['auc']['cos_pref_taste']:.3f}", f"{s['auc']['cum_recall']:.3f}",
                     f"{sum(e3[arm]['per_step']['recall@10']) / len(e3[arm]['per_step']['recall@10']):.3f}",
                     f"{e3[arm]['subgenre_coverage']}", str(pol["false_quick_skips"]), str(pol["tracks_falsely_hard_excluded"])])
    text = table(["信号方案", "cos(偏好, 真实口味) 首3步 → 末3步", "cos(推荐列表, 偏好) 首3步 → 末3步",
                   "累计召回 首3步 → 末3步", "AUC 偏好质量", "AUC 累计召回", "每步列表命中@10（均值）",
                   f"{steps} 步内覆盖的子流派数",
                   "音源失败被误记为跳过（次）", "因此被错误硬排除（首）"], rows)
    text += (f"\n“每步列表命中@10”是每张下发列表里命中留出播放的比例；“累计召回”统计 {steps} 步内每首留出的歌是否至少被推荐到一次。"
             "两者衡量不同的东西：前者是单张列表的相关性，后者是随时间的覆盖。靠把展示过的歌一路埋掉也能把累计召回刷高，"
             "但每张列表的命中会明显下降——所以两列要一起看。\n")
    text += ("\n“误记为跳过”只有关闭噪音过滤的对照臂才会出现：它把音源解析失败当成“用户放了几秒就切走”，"
             "同一首失败 3 次就会被永久拉黑。后两行把音源失败率调到 30%（洛雪依赖外部音源脚本时并不罕见），放大这一效应。\n")
    text += ("\n说明：首/末取 3 步平均以消除单步抖动；AUC 为整条曲线下的面积（按步长归一），越大越好。"
             "“cos(推荐列表, 偏好)”在纯个性化排序上度量（不带防重复惩罚与探索），因为实际下发的列表会压低最近听过的歌，"
             "直接量会被这一机制污染。\n")
    per = e3["all_signals"]["per_step"]
    step_arms = ("explicit_strict", "explicit_manual", "all_signals", "all_signals_no_noise_filter",
                 "hi_fail_all_signals", "hi_fail_no_noise_filter")
    rows = []
    for i in range(steps):
        rows.append([i + 1] + [f"{e3[a]['per_step'][m][i]:.3f}" for a in step_arms for m in ("cos_pref_taste", "cum_recall")])
    text += "\n逐步数值（每格：cos(偏好, 真实口味) / 累计召回）：\n\n"
    head = ["步"]
    for arm in step_arms:
        head += [f"{ARM_LABELS[arm]} 偏好", f"{ARM_LABELS[arm]} 召回"]
    text += table(head, rows)
    return text


def e4_table(e4: Dict[str, Any], runs: int) -> str:
    rows = []
    for key, name in (("exploration_off", "探索关闭（ε=0）"), ("exploration_default", "探索开启（默认 ε）")):
        r = e4[key]
        rows.append([name, f"{r['mean_jaccard']:.3f}", f"{r['min_jaccard']:.3f} – {r['max_jaccard']:.3f}",
                     f"{r['distinct_items_over_runs']:.1f} / {runs * r['list_size']}",
                     f"{r['p@10']:.3f}", pct(r.get("relevance_drop_vs_off", 0.0)) if "relevance_drop_vs_off" in r else "—"])
    return table(["配置", "多次请求两两 Jaccard 均值", "最小 – 最大", f"{runs} 次请求出现的不同歌曲数", "相关性 P@10", "相对关闭探索的相关性下降"], rows)


def profile_table(grid: Dict[str, Any]) -> str:
    rows = []
    for name, r in grid.items():
        s = r["summary"]
        rows.append([name, f"{s['last']['cos_pref_taste']:.3f}", f"{s['auc']['cum_recall']:.3f}",
                     f"{s['auc']['artist_div@10']:.2f}", f"{s['auc']['subgenres@10']:.2f}",
                     pct(s["auc"]["top1_subgenre_share"]), str(r["subgenre_coverage"]),
                     f"{s['last']['cum_recall']:.3f}"])
    return table(["方案", "末段 cos(偏好, 真实口味)", "累计召回 AUC", "不同艺人占比@10 AUC", "子流派数@10 AUC",
                  "最大子流派占比（越低越不窄）", "覆盖子流派数", "末段累计召回"], rows)


def drift_table(grid: Dict[str, Any], steps: int) -> str:
    """口味漂移场景：漂移之后的偏好质量与累计召回，用来看时间衰减与探索的作用。"""
    rows = []
    for name, r in grid.items():
        s, d = r["summary"], r["drift_step"]
        rows.append([ARM_LABELS.get(name, name), _gap_label(r.get("step_seconds", 0)), str(d),
                     f"{s['first']['cos_pref_taste']:.3f}",
                     f"{s['per_drift_cos']:.3f}", f"{s['last']['cos_pref_taste']:.3f}",
                     f"{s['post_drift']['cum_recall']:.3f}", f"{s['last']['cum_recall']:.3f}",
                     str(r["subgenre_coverage"])])
    return table(["方案", "每步间隔", "漂移发生在第几步", "漂移前 cos(偏好, 口味)", "漂移后第一步", "末段",
                   "漂移后累计召回均值", "末段累计召回", f"{steps} 步内覆盖的子流派数"], rows)


def verdict_table(verdict: List[Dict[str, Any]]) -> str:
    rows = [[r["id"], r["metric"], r["value"], r["line"], "通过" if r["pass"] else "**未达标**", r.get("note", "")]
            for r in verdict]
    return table(["编号", "指标", "实测", "达标线", "判定", "备注"], rows)


def render_results(results: Dict[str, Any], cfg: Config) -> str:
    meta = results["meta"]
    sel = results["weight_selection"]
    c, ds, t = meta["catalog"], meta["dataset"], meta["layers"]
    lines: List[str] = []
    lines.append("## 1. 评测设置\n")
    lines.append(table(["项目", "取值"], [
        ["数据", "受控合成基准（固定种子，虚构歌曲/艺人；真实公开数据对照见第 12 节）"],
        ["随机种子 / 潜空间维度", f"{ds['seed']} / {ds['dim']}"],
        ["目录规模", f"{c['n_tracks']} 首歌，{c['n_genres']} 个流派，{c['n_subgenres']} 个子流派"],
        ["音频 embedding 覆盖", f"{c['audio_coverage']} / {c['n_tracks']}（{pct(c['audio_coverage'] / c['n_tracks'])}）"],
        ["有标签的歌", f"{c['tagged']} / {c['n_tracks']}（{pct(c['tagged'] / c['n_tracks'])}）"],
        ["用户 / 训练交互", f"{ds['n_users']} 人 / {c['train_interactions']} 次播放"],
        ["三层状态", f"音频：{t['audio']['provider']}（降级={t['audio']['degraded']}）；"
                     f"标签：{t['tag']['n_tags']} 个标签，图谱边 {t['tag']['graph_edges']}；"
                     f"协同：{t['cf']['n_users']} 用户 / {t['cf']['n_items']} 条目（{t['cf']['method']}）"],
        ["测试种子 / 验证种子", f"{meta['n_test_seeds']} / {meta['n_val_seeds']}（两者不重叠）"],
        ["个性化用户数 / 收敛用户数 / 权重实验用户数", f"{meta['n_users']} / {meta['n_conv_users']} / {meta['n_weight_users']}"],
        ["收敛实验步数", f"{meta['steps']} 步"],
        ["各阶段耗时（秒）", "、".join(f"{k} {v}" for k, v in meta["timing_seconds"].items()) + f"；合计 {meta['total_seconds']}"],
    ]))
    cfsel = results.get("cf_selection") or {}
    if cfsel:
        lines.append("## 2. 协同层超参选择\n")
        lines.append("候选超参（权重口径 / 显著性收缩 / 邻居数）在**验证种子**上按协同层单层 P@10 选取："
                     f"{cfsel['objective']}。\n")
        lines.append(table(["weighting", "shrink", "top_k", "协同层单层 P@10"],
                           [[r["weighting"], r["shrink"], r["top_k"] or "不限", r["p@10"]] for r in cfsel["grid_results"]]))
        chosen = cfsel["selected"]
        lines.append(f"**采用：weighting={chosen['weighting']}，shrink={chosen['shrink']}，"
                     f"top_k={chosen['top_k'] or '不限'}。**换一个曲库时应在新的验证集上重选，不要照搬。\n")
    lines.append("## 3. 融合权重选择\n\n在 {} 首**验证种子**上做 {} 组权重的网格搜索，目标 J = {}。测试种子不参与选择。\n".format(
        sel['n_val_seeds'], sel['n_candidates'], sel['objective_def']))
    lines.append(table(["候选", "audio", "tag", "cf", "验证集 J"],
                       [["默认权重", sel["default_weights"]["audio"], sel["default_weights"]["tag"], sel["default_weights"]["cf"], sel["default_objective"]],
                        ["搜索得到（采用）", sel["weights"]["audio"], sel["weights"]["tag"], sel["weights"]["cf"], sel["objective"]]]))
    lines.append("## 4. E1 冷启动：相关性 / 多样性 / 惊喜度\n")
    lines.append(e1_table(results["e1_cold_start"]))
    lines.append("## 5. E2 个性化（有播放历史）\n")
    lines.append(e2_table(results["e2_personalized"], ("explicit_strict", "all_signals")))
    lines.append(f"## 6. E3 个性化收敛：{meta['steps']} 步交互闭环\n")
    lines.append(e3_tables(results["e3_convergence"], meta["steps"]))
    lines.append("![收敛曲线：偏好向量与真实口味的相关度](convergence_taste.svg)\n")
    lines.append("![收敛曲线：留出播放的累计召回](convergence_recall.svg)\n")
    lines.append("## 7. E4 稳定性\n")
    lines.append(e4_table(results["e4_stability"], int(cfg.get("eval.stability_runs", 10))))
    lines.append(f"## 8. E5 信号权重方案（同一批用户、同样 {meta['steps']} 步）\n")
    lines.append(profile_table(results["e5_weight_profiles"]))
    lines.append("## 9. E5b 口味漂移场景：时间衰减与探索有没有用\n")
    lines.append("同一个用户、同样的推荐，中途（步数的一半处）让口味整体换掉。这时“旧口味的事件”会变成干扰："
                 "带时间衰减的偏好应该跟得更快；带探索的推荐更容易碰到新口味。"
                 "前四行是常听用户（每 12 小时一次，约 15 天，远小于 30 天半衰期），后两行是低频用户"
                 "（每 3 天一次，约 90 天，衰减才真正起作用）。\n")
    drift = results.get("e5b_taste_drift") or {}
    for r in drift.values():
        ps = r["per_step"]["cos_pref_taste"]
        r["summary"]["per_drift_cos"] = ps[r["drift_step"]]
    if drift:
        lines.append(drift_table(drift, meta["steps"]))
    lines.append("## 10. E6 探索因子 ε（口味不变）\n")
    lines.append(profile_table(results["e6_exploration"]))
    lines.append("## 11. E7 冷启动 vs 暖启动\n")
    cw = results["e7_cold_vs_warm"]
    lines.append(table(["场景", f"P@10（{cw.get('label', '落在用户真实偏好子流派')}）"],
                       [["仅单首种子歌（无历史）", cw["cold_seed"]], ["完整历史 + 全部信号", cw["warm"]],
                        ["热度榜（对照）", cw["popularity"]], ["随机（对照）", cw["random"]],
                        [f"冷/暖比值（{cw['n_users']} 名用户）", cw["cold_over_warm"]],
                        [f"其中：种子歌恰好是偏好子流派（占 {pct(cw.get('share_seed_in_favorites', 0))}）", cw.get("cold_seed_in_favorites")],
                        ["其中：种子歌不是偏好子流派", cw.get("cold_seed_outside")]]))
    het = results.get("e8_hetrec") or {}
    lines.append("## 12. E8 真实公开数据对照（Last.fm HetRec 2011）\n")
    if het.get("available"):
        dsx, rs = het["dataset"], het["results"]
        cfs = het["cf_selection"]["selected"]
        lines.append(table(["项目", "取值"], [
            ["数据", f"真实数据：{dsx['n_items']} 位艺人，{dsx['n_users']} 名用户，{dsx['n_interactions']} 条训练交互，"
                     f"{dsx['n_tagged']} 位艺人有标签"],
            ["协议", het["protocol"]],
            ["验证 / 测试用户数", f"{het['n_val_users']} / {het['n_test_users']}"],
            ["协同层超参（验证集选）", f"weighting={cfs['weighting']}，shrink={cfs['shrink']}，top_k={cfs['top_k'] or '不限'}"],
            ["融合权重（验证集选）", f"tag={het['fusion_weights']['tag']:g}，cf={het['fusion_weights']['cf']:g}"],
            ["耗时（秒）", het["seconds"]],
        ]))
        lines.append(table(["配置", "Recall@10", "NDCG@10", "P@10"],
                           [[k, v["recall@10"], v["ndcg@10"], v["p@10"]] for k, v in rs.items()]))
        lines.append("该数据集**没有音频**，所以这里只有标签层 + 协同层两层；艺人粒度；不含任何行为信号（没有播放事件）。"
                     "它是“标签 vs 协同 vs 融合”在真实数据上的一次对照，范围有限但数据是真的。\n")
    else:
        lines.append(f"**不可用**：{het.get('reason', '未运行')}\n")
    lines.append("## 13. 达标判定\n")
    lines.append(verdict_table(results["verdict"]))
    lines.append(f"**总结论：{'全部达标' if results.get('all_pass') else '存在未达标项，见上表与差距说明'}。**\n")
    lines.append("## 14. 外部参照（公开、可复现的学术/社区基线）\n")
    lines.append(table(["来源", "数据集", "任务 / 口径", "数值", "出处"], EXTERNAL_BASELINES))
    lines.append("这些数值与本报告**不直接可比**：任务定义（同流派 vs 同子流派+情绪）、候选集规模、"
                 "划分方式、负例定义都不同。它们只回答“本方案用到的公开基线大概在什么量级”。"
                 "主流 App 的生产基线没有公开数据，详见 docs/05。\n")
    return "\n".join(lines)


def write_outputs(results: Dict[str, Any], cfg: Config, root: Optional[Path] = None) -> Dict[str, Path]:
    root = root or Path(__file__).resolve().parents[3]
    out_dir = Path(cfg.get("paths.output_dir"))
    out_dir = out_dir if out_dir.is_absolute() else root / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), "utf-8")

    e3, steps = results["e3_convergence"], results["meta"]["steps"]
    arms = [("explicit_strict", "#dc2626", False), ("explicit_manual", "#d97706", False),
            ("all_signals", "#2563eb", False), ("all_signals_no_noise_filter", "#9333ea", True)]
    for metric, fname, title, ylabel in (
            ("cos_pref_taste", "convergence_taste.svg", "收敛曲线：偏好向量与用户真实口味的相关度", "cos(偏好, 真实口味)"),
            ("cum_recall", "convergence_recall.svg", "收敛曲线：留出播放的累计召回", "累计召回")):
        (out_dir / fname).write_text(svg_chart(
            [(ARM_LABELS[a], e3[a]["per_step"][metric], color, dash) for a, color, dash in arms],
            title, ylabel), "utf-8")

    body = render_results(results, cfg)
    quick = results["meta"].get("quick")
    banner = ("> **这是 quick 冒烟模式的结果，样本被大幅缩小，不能用于验收。**\n\n" if quick else "")
    report = (f"# 离线评测实测报告（自动生成）\n\n{banner}"
              f"生成方式：`lxrec eval`；全部数字来自 `outputs/results.json`，可按 docs/02 的步骤逐条复现。\n\n"
              f"> 边界：本报告的基准是**受控合成数据**（机制验证），不等价于“在真实曲库上达到主流 App 水平”。"
              f"哪些结论可以外推、哪些不可以，见 docs/05。\n\n{body}")
    (out_dir / "eval_report.md").write_text(report, "utf-8")
    return {"json": out_dir / "results.json", "report": out_dir / "eval_report.md",
            "svg_taste": out_dir / "convergence_taste.svg", "svg_recall": out_dir / "convergence_recall.svg"}


def update_marked_section(path: Path, marker: str, content: str) -> bool:
    """把 path 中 <!-- marker:START --> … <!-- marker:END --> 之间的内容替换掉。"""
    if not Path(path).exists():
        return False
    text = Path(path).read_text("utf-8")
    start, end = f"<!-- {marker}:START -->", f"<!-- {marker}:END -->"
    if start not in text or end not in text:
        return False
    head, rest = text.split(start, 1)
    _, tail = rest.split(end, 1)
    Path(path).write_text(head + start + "\n" + content.strip() + "\n" + end + tail, "utf-8")
    return True
