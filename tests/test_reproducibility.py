"""可复现性：同一条流水线在不同进程、不同哈希种子（PYTHONHASHSEED）下必须给出逐位相同的结果。

背景：Python 字符串 set 的迭代顺序每个进程都不同。凡是“按 set 顺序做浮点累加”的地方，
同标签的两首歌分数会差最后一位，并列的先后随进程变化，评测数字就会在末位抖动。
这里把标签层原始分数、特征哈希向量、以及一段闭环仿真的结果一起做摘要，任何一处随哈希变化都会被抓住。
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 在子进程里跑一小段完整流水线，输出摘要；不读写 data/ 目录
PROBE = r"""
import hashlib, json, random, sys
sys.path.insert(0, "src")
from lxrec.config import Config
from lxrec.data import generator as G
from lxrec.eval import benchmark as B
from lxrec.rec.audio_layer import hash_tags

cfg = Config.load()
tiny = {"n_tracks": 200, "n_artists": 50, "n_users": 60, "plays_min": 20, "plays_max": 40}
bench = B.Bench.from_bundle(cfg, G.generate(cfg, tiny))
out = {}
raw_tag, raw_hash = {}, []
for s in bench.sample(10, bench.catalog.ids(), "probe"):
    ls = bench.engine.layer_scores(bench.engine.query_from_track(s))
    raw_tag[s] = ls.get("tag", {})                      # 浮点累加的原始结果：最后一位不同都会被发现
    out[s] = [r.track_id for r in bench.engine.similar(s, n=10, rng=random.Random(1), epsilon=0.0)]
for tags in (["rock", "guitar", "fast", "rock", "blues"], ["a", "b"], []):
    raw_hash.append(hash_tags(tags, 16))                # 特征哈希：同一格子里 +/− 的累加顺序
users = bench.sample(4, sorted(bench.test.keys()), "c2")
conv = bench.run_convergence(users, 4, 0.1, B.arm_config(cfg, "all_signals"))
payload = {"tag": raw_tag, "hash": raw_hash, "recs": out,
           "signal_counts": conv["signal_counts"], "per_step": conv["per_step"]}
print(hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest())
"""


def run_probe(hash_seed: str) -> str:
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    proc = subprocess.run([sys.executable, "-c", PROBE], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise AssertionError(f"探针进程失败（PYTHONHASHSEED={hash_seed}）：\n{proc.stderr}")
    return proc.stdout.strip()


class HashSeedIndependence(unittest.TestCase):
    def test_pipeline_digest_is_identical_across_hash_seeds(self):
        digests = {seed: run_probe(seed) for seed in ("1", "2", "314159")}
        for seed, digest in digests.items():
            self.assertRegex(digest, r"^[0-9a-f]{40}$", "探针应输出一行 40 位十六进制摘要")
        self.assertEqual(len(set(digests.values())), 1, f"不同哈希种子下结果不同：{digests}")


if __name__ == "__main__":
    unittest.main()
