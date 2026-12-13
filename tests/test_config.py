"""配置加载与路径解析：相对路径跟随各自的基准目录；本地配置深合并覆盖默认值。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lxrec.config import PROJECT_ROOT, Config, deep_merge  # noqa: E402


class Paths(unittest.TestCase):
    def test_default_layout_is_data_and_outputs_under_project_root(self):
        cfg = Config.load()
        self.assertEqual(cfg.path("paths.data_dir"), PROJECT_ROOT / "data")
        self.assertEqual(cfg.path("paths.output_dir"), PROJECT_ROOT / "outputs")
        self.assertEqual(cfg.path("paths.catalog_file"), PROJECT_ROOT / "data" / "catalog.json")
        self.assertEqual(cfg.path("paths.db_file"), PROJECT_ROOT / "data" / "lxrec.db")
        self.assertEqual(cfg.path("paths.events_export_file"), PROJECT_ROOT / "outputs" / "events_export.jsonl")

    def test_files_follow_their_base_directory(self):
        """回归：数据文件曾各自相对项目根解析，只改 data_dir 会把基准数据写回仓库目录。"""
        cfg = Config.load().override("paths.data_dir", "/elsewhere/lxrec-data").override("paths.output_dir", "/elsewhere/out")
        for key, name in (("catalog_file", "catalog.json"), ("embeddings_file", "embeddings.json"),
                          ("interactions_file", "interactions.jsonl"), ("truth_file", "truth.json"), ("db_file", "lxrec.db")):
            self.assertEqual(cfg.path(f"paths.{key}"), Path("/elsewhere/lxrec-data") / name, key)
        self.assertEqual(cfg.path("paths.events_export_file"), Path("/elsewhere/out") / "events_export.jsonl")
        self.assertEqual(cfg.path("paths.data_dir"), Path("/elsewhere/lxrec-data"))

    def test_explicit_file_path_wins(self):
        cfg = Config.load().override("paths.data_dir", "/elsewhere").override("paths.db_file", "events/my.db")
        self.assertEqual(cfg.path("paths.db_file"), Path("/elsewhere/events/my.db"))
        absolute = cfg.override("paths.db_file", "/tmp/custom.db")
        self.assertEqual(absolute.path("paths.db_file"), Path("/tmp/custom.db"))


class LocalConfig(unittest.TestCase):
    def test_local_config_deep_merges_and_does_not_touch_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.json"
            local.write_text(json.dumps({"signals": {"weights": {"like": 9.0}}, "rec": {"same_artist_max": 3}}), "utf-8")
            cfg = Config.load(str(local))
            self.assertEqual(cfg.get("signals.weights.like"), 9.0)
            self.assertEqual(cfg.get("signals.weights.quick_skip"), -1.0)      # 没覆盖的保持默认
            self.assertEqual(cfg.get("rec.same_artist_max"), 3)
            self.assertEqual(cfg.source, local)
        self.assertEqual(Config.load().get("signals.weights.like"), 5.0)       # 默认配置不受影响

    def test_override_returns_a_copy(self):
        base = Config.load()
        changed = base.override("signals.weights.like", 1.0)
        self.assertEqual(changed.get("signals.weights.like"), 1.0)
        self.assertEqual(base.get("signals.weights.like"), 5.0)

    def test_deep_merge_merges_nested_dicts_and_replaces_other_values(self):
        merged = deep_merge({"a": {"x": 1, "y": 2}, "list": [1, 2]}, {"a": {"y": 3}, "list": [9]})
        self.assertEqual(merged, {"a": {"x": 1, "y": 3}, "list": [9]})


if __name__ == "__main__":
    unittest.main()
