"""可复现受控基准生成器（固定随机种子）。

设计原则（写进评测报告）：
1. 生成过程有“隐藏真值”（每首歌的潜变量、流派、情绪；用户的真实口味向量、跨流派关联）。
2. 模型只能看到“有损观测”：带噪的音频 embedding、稀疏且有噪声的标签、共听交互。
3. 评测标签由隐藏真值按规则生成（同子流派，或同流派且同情绪）。
这样标签与模型输入不直接同源，消融对比才有意义。

注意：这里的歌曲/艺人全部是程序生成的**虚构**条目，只用于验证流水线与相对效果，
不代表任何真实曲库上的绝对精度。真实数据走 data/lastfm_adapter.py。
"""
from __future__ import annotations

import bisect
import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..catalog import Catalog, Track
from ..config import Config
from ..linalg import add_scaled, dot, normalize

GENRES: Dict[str, List[str]] = {
    "pop": ["dream pop", "indie pop", "synth pop", "city pop", "teen pop"],
    "rock": ["punk", "post-rock", "shoegaze", "classic rock", "grunge"],
    "hip hop": ["boom bap", "trap", "conscious hip hop", "lo-fi hip hop"],
    "electronic": ["house", "techno", "synthwave", "drum and bass", "ambient techno"],
    "rnb": ["neo soul", "alternative rnb", "funk"],
    "jazz": ["bebop", "cool jazz", "jazz fusion", "smooth jazz"],
    "classical": ["baroque", "romantic era", "modern classical", "chamber music"],
    "folk": ["indie folk", "bluegrass", "acoustic folk"],
    "metal": ["thrash metal", "doom metal", "black metal", "prog metal"],
    "country": ["outlaw country", "country pop", "americana"],
    "blues": ["delta blues", "electric blues"],
    "reggae": ["roots reggae", "dub", "dancehall"],
    "latin": ["bossa nova", "reggaeton", "salsa"],
    "ambient": ["drone", "new age", "space ambient"],
}
MOODS = ["energetic", "calm", "melancholic", "romantic", "aggressive", "cheerful", "dark", "uplifting"]
TAG_VOCAB = [
    "guitar", "piano", "synthesizer", "strings", "drums", "saxophone", "trumpet", "violin", "cello",
    "flute", "bass", "organ", "female vocals", "male vocals", "duet", "choir", "instrumental",
    "acoustic", "electric", "80s", "90s", "lo-fi", "orchestral", "experimental", "melodic",
    "heavy", "groove", "slow tempo", "fast tempo", "reverb-heavy", "live recording", "studio",
    "hypnotic", "atmospheric", "raw", "polished", "improvised", "layered", "minimal",
    "lush", "dense", "sparse", "warm", "cold", "bright", "mellow", "nostalgic", "futuristic",
    "vintage", "danceable", "cinematic", "folk roots", "southern", "urban", "noisy", "ambient pads",
    "distorted", "rhythmic", "syncopated", "harmonies", "complex time signatures", "modal",
    "prog", "stripped-down", "uplifting", "dark atmosphere", "summer", "rainy day", "night drive",
    "meditative", "energetic",
]

ADJ = ["Silent", "Broken", "Golden", "Wild", "Neon", "Hollow", "Distant", "Restless", "Paper",
       "Electric", "Fading", "Crimson", "Lunar", "Static", "Velvet", "Wandering", "Bitter",
       "Endless", "Quiet", "Frantic", "Amber", "Forgotten", "Burning", "Tidal", "Hollow", "Iron"]
NOUN = ["Horizon", "Letters", "Parade", "Machines", "Garden", "Echoes", "Harbor", "Wires", "Season",
        "Motel", "Satellite", "Rivers", "Circus", "Windows", "Valley", "Signals", "Carousel",
        "Shoreline", "Mirrors", "Giants", "Avenue", "Comets", "Orchard", "Lanterns", "Thunder"]
ARTIST_NOUNS = ["Foxes", "Statues", "Pilots", "Architects", "Ghosts", "Tides", "Sparrows", "Mirrors",
                "Engines", "Sailors", "Wolves", "Monuments", "Orchids", "Comets", "Thieves", "Lanterns"]
ARTIST_ADJ = ["Velvet", "Hollow", "Electric", "Quiet", "Crimson", "Neon", "Wandering", "Restless",
              "Amber", "Static", "Golden", "Distant", "Bitter", "Frantic", "Paper", "Tidal"]
FIRST = ["Mara", "Jonas", "Iris", "Theo", "Nova", "Ren", "Sena", "Cato", "Lena", "Kai", "Ada", "Finn",
         "Yara", "Milo", "June", "Otis", "Zoe", "Arun", "Nia", "Bo"]


def _unit(dim: int, rng: random.Random) -> List[float]:
    """随机单位向量（方向均匀分布）。"""
    return normalize(_gauss(dim, rng, 1.0))


def _gauss(dim: int, rng: random.Random, sigma: float) -> List[float]:
    return [rng.gauss(0.0, sigma) for _ in range(dim)]


def _categorical(rng: random.Random, weights: Sequence[float]) -> int:
    r = rng.random() * sum(weights)
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if r <= acc:
            return i
    return len(weights) - 1


def generate(cfg: Config, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    p: Dict[str, Any] = dict(cfg.get("dataset", {}))
    p.update(params or {})
    rng = random.Random(int(p["seed"]))
    d = int(p["dim"])
    genres = list(GENRES)
    subs = [(g, s) for g in genres for s in GENRES[g]]

    # ---------- 隐藏的潜空间 ----------
    # 约定：下面所有“质心/噪声分量”都是**单位向量**，混合权重就是它在合成向量里的范数占比。
    # （曾因个别分量未归一化导致噪声压过信号，tests/test_generator.py 对此有断言。）
    genre_base = {g: _gauss(d, rng, 1.0) for g in genres}
    # 子流派质心 = 流派基向量 + 扰动，保证同流派的子流派彼此更接近
    sub_c = {s: normalize([b + rng.gauss(0.0, 0.6) for b in genre_base[s[0]]]) for s in subs}
    mood_c = {m: _unit(d, rng) for m in MOODS}
    sub_mood_p = {s: [rng.gammavariate(0.8, 1.0) for _ in MOODS] for s in subs}
    tag_pop = {w: rng.paretovariate(1.4) for w in TAG_VOCAB}
    sub_pool = {s: rng.sample(TAG_VOCAB, 7) for s in subs}

    # ---------- 跨流派关联（惊喜度的隐藏真值）----------
    assoc: Dict[str, set] = defaultdict(set)
    while sum(len(v) for v in assoc.values()) // 2 < int(p["n_assoc"]):
        a, b = rng.choice(subs), rng.choice(subs)
        if a[0] != b[0] and a[1] != b[1] and b[1] not in assoc[a[1]]:
            assoc[a[1]].add(b[1])
            assoc[b[1]].add(a[1])

    # ---------- 艺人与歌曲 ----------
    artists = []
    for i in range(int(p["n_artists"])):
        primary = rng.choice(subs)
        secondary = None
        if rng.random() < 0.15:
            cross = [s for s in subs if s[0] != primary[0]]
            same = [s for s in subs if s[0] == primary[0] and s != primary]
            secondary = rng.choice(cross if rng.random() < 0.7 else same)
        artists.append({
            "id": f"a{i:04d}",
            "name": _artist_name(rng),
            "primary": primary,
            "secondary": secondary,
            "offset": _unit(d, rng),
            "pop": rng.lognormvariate(0.0, 0.8),
        })

    tracks: List[Track] = []
    audio: Dict[str, List[float]] = {}
    latent: Dict[str, List[float]] = {}
    for j in range(int(p["n_tracks"])):
        art = rng.choice(artists)
        use_secondary = art["secondary"] is not None and rng.random() < 0.5
        sub = art["secondary"] if use_secondary else art["primary"]
        mood = MOODS[_categorical(rng, sub_mood_p[sub])]
        # 混合权重定义在“向量范数”层面：各分量都是单位向量，权重即其在潜向量中的占比。
        # 子流派信号必须明显大于噪声，否则“同子流派”标签连完美 embedding 都预测不了，
        # 那样的基准既不真实也无法区分各层。
        z = [float(p["sub_weight"]) * v for v in sub_c[sub]]
        add_scaled(z, mood_c[mood], float(p["mood_weight"]))
        add_scaled(z, _unit(d, rng), float(p["track_noise"]))
        add_scaled(z, art["offset"], float(p["artist_offset_weight"]))
        z = normalize(z)

        tags: List[str] = []
        if rng.random() > float(p["tag_missing_rate"]):
            if rng.random() > float(p["tag_dropout"]):
                tags.append(sub[1])
            if rng.random() > float(p["tag_dropout"]):
                tags.append(sub[0])
            if rng.random() < float(p["mood_tag_rate"]):
                tags.append(mood)
            for word in rng.sample(sub_pool[sub], rng.randint(2, 4)):
                tags.append(rng.choice(TAG_VOCAB) if rng.random() < float(p["tag_noise"]) else word)

        tid = f"t{j:05d}"
        latent[tid] = z
        if rng.random() > float(p["audio_missing_rate"]):
            # 音频 embedding = 潜向量 + 模型未捕捉到的声学变化
            emb = list(z)
            add_scaled(emb, _unit(d, rng), float(p["audio_noise"]))
            audio[tid] = normalize(emb)
        tracks.append(Track(
            id=tid, title=_title(rng, j), artist_id=art["id"], artist_name=art["name"],
            album=f"{art['name']} Album {rng.randint(1, 3)}", mbid=None,
            genre=sub[0], subgenre=sub[1], mood=mood, tags=tags,
            popularity=art["pop"] * rng.lognormvariate(0.0, 0.6), duration=rng.randint(150, 330),
        ))

    mx = max(t.popularity for t in tracks)
    for t in tracks:
        t.popularity = t.popularity / mx
    pop_by_id = {t.id: t.popularity for t in tracks}
    ids = [t.id for t in tracks]

    # ---------- 模拟用户与共听交互 ----------
    users: Dict[str, Dict[str, Any]] = {}
    interactions: List[Dict[str, Any]] = []
    # 时间基准必须固定：用 time.time() 会让两次生成的交互时间戳不同，数据集就不可复现了
    now = float(p.get("base_ts", 1796035200))        # 默认 2026-12-01 00:00:00 UTC
    horizon = int(p["history_days"]) * 86400
    for u in range(int(p["n_users"])):
        uid = f"u{u:04d}"
        chosen = [rng.choice(subs)]
        while len(chosen) < rng.randint(2, 4):
            linked = sorted(assoc[chosen[-1][1]])
            if linked and rng.random() < float(p["assoc_prob"]):
                # 口味混合时以一定概率选“关联子流派”，制造跨流派的共听结构
                target = rng.choice(linked)
                cand = next(s for s in subs if s[1] == target)
            else:
                cand = rng.choice(subs)
            if all(cand[1] != c[1] for c in chosen):
                chosen.append(cand)

        taste = [0.0] * d
        for s in chosen:
            add_scaled(taste, sub_c[s], float(p["sub_weight"]))
            add_scaled(taste, mood_c[MOODS[_categorical(rng, sub_mood_p[s])]], float(p["mood_weight"]))
        taste = normalize(taste)
        # 每个用户还有一部分“说不清道不明”的私人偏好（隐藏因子）：
        # 协同过滤能从行为里学到它，而内容/标签层学不到——这正是协同层存在的理由。
        hidden = _unit(d, rng)
        aff = normalize([t + float(p["hidden_weight"]) * h for t, h in zip(taste, hidden)])

        affin = [dot(aff, latent[tid]) for tid in ids]
        top = max(affin)
        temp = float(p["temperature"])
        scores = [(a - top) / temp + float(p["pop_weight"]) * math.log1p(100.0 * pop_by_id[tid])
                  for a, tid in zip(affin, ids)]
        weights = [math.exp(s) for s in scores]
        cdf = list(weights)
        for i in range(1, len(cdf)):
            cdf[i] += cdf[i - 1]
        total = cdf[-1]

        ts = now - horizon + rng.uniform(0, 3 * 86400)
        for _ in range(rng.randint(int(p["plays_min"]), int(p["plays_max"]))):
            ts += rng.expovariate(1.0 / 300.0) if rng.random() > 0.03 else rng.uniform(2 * 3600, 3 * 86400)
            idx = bisect.bisect(cdf, rng.random() * total)
            interactions.append({"user": uid, "track": ids[idx], "ts": int(ts)})
        users[uid] = {"taste": taste, "aff": aff, "subgenres": [s[1] for s in chosen]}

    interactions.sort(key=lambda e: e["ts"])
    meta = {
        "synthetic": True,
        "seed": int(p["seed"]),
        "params": p,
        "associations": sorted({tuple(sorted((a, b))) for a, v in assoc.items() for b in v}),
        "n_genres": len(genres),
        "n_subgenres": len(subs),
    }
    truth = {"users": users, "assoc": {k: sorted(v) for k, v in assoc.items()},
             "sub_c": {f"{g}|{s}": v for (g, s), v in sub_c.items()}, "mood_c": mood_c,
             "latent": latent}
    return {"catalog": Catalog({t.id: t for t in tracks}, audio, meta), "interactions": interactions,
            "truth": truth, "latent": latent}


def _title(rng: random.Random, idx: int) -> str:
    style = rng.random()
    if style < 0.35:
        return f"{rng.choice(ADJ)} {rng.choice(NOUN)}"
    if style < 0.55:
        return f"{rng.choice(NOUN)} of {rng.choice(NOUN)}"
    if style < 0.7:
        return f"No {rng.choice(NOUN)}"
    if style < 0.85:
        return f"{rng.choice(['Run', 'Hold', 'Chase', 'Lose', 'Keep'])}ing {rng.choice(NOUN)}"
    return f"{rng.choice(ADJ)} {rng.choice(NOUN)} {rng.randint(2, 9)}"


def _artist_name(rng: random.Random) -> str:
    style = rng.random()
    if style < 0.3:
        return f"The {rng.choice(ARTIST_NOUNS)}"
    if style < 0.5:
        return f"{rng.choice(ARTIST_ADJ)} {rng.choice(ARTIST_NOUNS)}"
    if style < 0.7:
        return f"{rng.choice(FIRST)} & The {rng.choice(ARTIST_NOUNS)}"
    if style < 0.85:
        return f"{rng.choice(FIRST)} {rng.choice(['Vega', 'Reyes', 'Klein', 'Okafor', 'Sato', 'Lind', 'Moreau'])}"
    return f"{rng.choice(FIRST)}{rng.choice(['', ''])} {rng.choice(['Duo', 'Trio', 'Project', 'Band'])}"


def write_bundle(bundle: Dict[str, Any], cfg: Config) -> None:
    catalog = bundle["catalog"]
    catalog.save(cfg.path("paths.catalog_file"))
    catalog.save_embeddings(cfg.path("paths.embeddings_file"))
    itf = cfg.path("paths.interactions_file")
    itf.parent.mkdir(parents=True, exist_ok=True)
    with itf.open("w", encoding="utf-8") as fh:
        for row in bundle["interactions"]:
            fh.write(json.dumps(row) + "\n")
    cfg.path("paths.truth_file").write_text(json.dumps(bundle["truth"]), "utf-8")


def load_bundle(cfg: Config) -> Dict[str, Any]:
    catalog = Catalog.load(cfg.path("paths.catalog_file"), cfg.path("paths.embeddings_file"))
    interactions = [json.loads(line) for line in
                    cfg.path("paths.interactions_file").read_text("utf-8").splitlines() if line.strip()]
    truth_path = cfg.path("paths.truth_file")
    truth = json.loads(truth_path.read_text("utf-8")) if truth_path.exists() else None
    return {"catalog": catalog, "interactions": interactions, "truth": truth}


def ensure_bundle(cfg: Config, force: bool = False) -> Dict[str, Any]:
    """有则加载，无则生成；保证同一 seed 得到逐字节相同的数据。"""
    if not force and cfg.path("paths.catalog_file").exists():
        bundle = load_bundle(cfg)
        saved = bundle["catalog"].meta.get("params") or {}
        wanted = {k: v for k, v in cfg.get("dataset", {}).items() if k in saved}
        if all(saved.get(k) == v for k, v in wanted.items()):      # 数据集参数未变 → 直接复用
            return bundle
        # 参数变了：旧数据不可比，重新生成。这会替换 data_dir 里的基准文件——必须说出来，不能悄悄删
        changed = ", ".join(f"{k}: {saved.get(k)} → {v}" for k, v in wanted.items() if saved.get(k) != v)
        print(f"警告：数据集参数与 {cfg.path('paths.data_dir')} 里已有数据不一致（{changed}），"
              f"正在重新生成并替换基准文件；想保留旧数据请把 paths.data_dir 指到别的目录。", file=sys.stderr)
        for key in ("catalog_file", "embeddings_file", "interactions_file", "truth_file"):
            cfg.path(f"paths.{key}").unlink(missing_ok=True)
    bundle = generate(cfg)
    write_bundle(bundle, cfg)
    return bundle


def split_interactions(interactions: List[Dict[str, Any]], ratio: float
                       ) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]], Dict[str, Dict[str, float]]]:
    """按用户、按时间留出后 ratio 比例作为测试集。

    返回：(训练交互, {user: [测试歌曲...]}, {user: {track: 播放次数}})。
    """
    by_user: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for e in interactions:
        by_user[e["user"]].append(e)
    train: List[Dict[str, Any]] = []
    test: Dict[str, List[str]] = {}
    counts: Dict[str, Dict[str, float]] = {}
    for uid, rows in by_user.items():
        rows.sort(key=lambda r: r.get("ts", 0))
        cut = max(1, int(len(rows) * (1.0 - ratio)))
        train.extend(rows[:cut])
        test[uid] = [r["track"] for r in rows[cut:]]
        c: Dict[str, float] = defaultdict(float)
        for r in rows[:cut]:
            c[r["track"]] += 1.0
        counts[uid] = dict(c)
    return train, test, counts
