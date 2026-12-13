"""命令行入口冒烟测试：在临时目录里从零 init / recommend / probe，不读写仓库的 data/，不拉起洛雪。"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
TINY = {"n_tracks": 120, "n_artists": 30, "n_users": 30, "plays_min": 10, "plays_max": 20}


def run(*args, timeout: int = 300) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run([sys.executable, "-m", "lxrec.cli", *args], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=timeout)


def closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def payloads(stdout: str) -> list:
    """从输出里取出所有 lxmusic:// 链接并解出其 JSON 参数。"""
    return [json.loads(unquote(line.split(" ", 2)[-1].split("data=", 1)[1]))
            for line in stdout.splitlines() if "lxmusic://" in line]


class Cli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.cfg = cls.tmp / "config.json"
        cls.cfg.write_text(json.dumps({
            "paths": {"data_dir": str(cls.tmp / "data"), "output_dir": str(cls.tmp / "out")},
            "dataset": TINY,
        }), "utf-8")
        cls.files = ("catalog.json", "embeddings.json", "interactions.jsonl", "truth.json")

    @classmethod
    def tearDownClass(cls):
        import shutil

        shutil.rmtree(cls.tmp, ignore_errors=True)

    def lxrec(self, *args, check=True) -> subprocess.CompletedProcess:
        result = run("--config", str(self.cfg), *args)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result

    def seed(self, index: int = 0) -> dict:
        catalog = json.loads((self.tmp / "data" / "catalog.json").read_text("utf-8"))
        return catalog["tracks"][index]

    def recommend(self, index: int, *extra: str) -> str:
        seed = self.seed(index)
        return self.lxrec("recommend", "--demo", "--seed", seed["title"], "--singer", seed["artist_name"],
                          "--n", "3", *extra).stdout

    def test_01_init_from_scratch_and_regenerate_byte_identical(self):
        """在独立目录里从零生成；重复生成逐字节相同；仓库自带的基准数据不能被碰。"""
        repo_data = {p: p.read_bytes() for p in (ROOT / "data").glob("*") if p.is_file()}
        out = self.lxrec("init").stdout
        self.assertIn("受控基准已就绪", out)
        for name in self.files:
            self.assertTrue((self.tmp / "data" / name).exists(), name)
        before = {name: (self.tmp / "data" / name).read_bytes() for name in self.files}
        self.lxrec("init", "--force")
        for name in self.files:
            self.assertEqual((self.tmp / "data" / name).read_bytes(), before[name], f"{name} 重新生成后应逐字节相同")
        for path, content in repo_data.items():
            self.assertEqual(path.read_bytes(), content, f"仓库的 {path.name} 不应被自定义 data_dir 的 init 改写")

    def test_02_recommend_demo_with_dry_run_push(self):
        out = self.recommend(0, "--push", "--dry-run")
        self.assertIn("演练（未拉起洛雪）", out)                              # 演练不冒充“已推送”
        pushed = payloads(out)
        self.assertEqual(len(pushed), 3)
        self.assertEqual([p["playLater"] for p in pushed], [True, True, True])   # 默认进“稍后播放”
        payload = json.loads(self.recommend(0, "--json"))
        self.assertEqual((pushed[0]["name"], pushed[0]["singer"]),
                         (payload["items"][0]["title"], payload["items"][0]["singer"]))
        for p in pushed:                                                        # 只传歌曲元数据，不带任何平台 ID
            self.assertLessEqual(set(p), {"name", "singer", "albumName", "interval", "playLater"})

        self.assertEqual([row["rank"] for row in payload["items"]], [1, 2, 3])
        self.assertNotIn(self.seed(0)["id"], [row["track_id"] for row in payload["items"]])   # 种子自身不进结果
        for row in payload["items"]:
            self.assertIn("recommend_source", row)                              # 归因字段随结果一起输出
            self.assertIn("strategy_id", row)
            self.assertTrue(row["push_url"].startswith("lxmusic://music/searchPlay?data="))

    def test_03_now_plays_first_immediately_and_queues_the_rest(self):
        lines = [line for line in self.recommend(1, "--push", "--dry-run", "--now").splitlines() if "lxmusic://" in line]
        self.assertEqual(len(lines), 3)
        self.assertIn("立刻播放", lines[0])
        self.assertNotIn("立刻播放", lines[1])
        self.assertEqual([p["playLater"] for p in payloads("\n".join(lines))], [False, True, True])

    def test_04_real_mode_with_empty_catalog_explains_itself(self):
        result = self.lxrec("recommend", "--seed", "随便", "--n", "3", check=False)
        self.assertEqual(result.returncode, 1)                                 # 空目录：明确说原因，而不是打印空表
        self.assertIn("边播边长", result.stdout)
        self.assertIn("--demo", result.stdout)
        self.assertTrue((self.tmp / "data" / "lxrec.db").exists())             # 真实模式的事件库跟着 data_dir 走

    def test_05_probe_reports_connection_refused_on_a_closed_port(self):
        result = self.lxrec("probe", "--host", "127.0.0.1", "--port", str(closed_port()), check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("被拒绝", result.stdout)
        self.assertIn("开放 API", result.stdout)
        self.assertEqual(payloads(result.stdout)[0]["playLater"], True)        # 顺便给出 Scheme URL 示例

    def test_06_changed_dataset_params_in_the_same_dir_warn_before_replacing(self):
        """同一个 data_dir 里参数变了会替换基准文件：必须先在 stderr 里说清楚，不能悄悄删。"""
        other = self.tmp / "config2.json"
        other.write_text(json.dumps({"paths": {"data_dir": str(self.tmp / "data"), "output_dir": str(self.tmp / "out")},
                                     "dataset": {**TINY, "n_tracks": TINY["n_tracks"] + 40}}), "utf-8")
        result = run("--config", str(other), "init")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("警告", result.stderr)
        self.assertIn("n_tracks", result.stderr)
        regenerated = json.loads((self.tmp / "data" / "catalog.json").read_text("utf-8"))
        self.assertEqual(regenerated["meta"]["params"]["n_tracks"], TINY["n_tracks"] + 40)
        self.assertEqual(run("--config", str(other), "init").stderr, "")        # 参数一致时不再有任何警告


if __name__ == "__main__":
    unittest.main()
